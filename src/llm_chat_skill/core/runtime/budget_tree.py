"""预算树 —— 递归委派时"这条链路一共还能花多少"（docs/29 §6）。

## 为什么在 `StepLedger` 之外还要一层

`docs/28` 把预算从「轮」改成「步」，治的是**纵向**失控：一个节点内部
"再查一个文件"不再吃掉一整轮。但允许递归委派之后，会冒出**横向**失控：

    10 个节点各按自己的角色预算烧 120 步 = 1200 步，而 turn 级
    `goal_max_steps` 完全不知情。

这正是同一个 bug 换了个方向。`StepLedger` 管"这一个节点还剩多少步"，
`BudgetNode` 管"这条链路总共还能花多少"——**两层，不合并**。

## 预留制（为什么不是"消耗时上溯"）

如果子节点每消耗一步就加到父的 `used` 上，而父又已经"预留"了一份额度给孩子，
同一笔钱会被算两次，`remaining` 立刻变负。

所以采用**预留 + 结算**：

| 阶段 | 父的账 |
|---|---|
| 派活前 | 不动 |
| `reserve` + `open_child` | `reserved += 授予额`（钱被锁住，父自己不能再花） |
| 子运行中 | 父的账**不动**（子在自己额度内花） |
| 子 `close()` | `reserved -= 子额度`，`used += 子实际消耗`（锁变成实付，余额自动解冻） |

这个模型里三个数永远不重叠：`remaining = quota - used - reserved`。
于是"父的额度含全部后代"就是定义上成立的，不需要靠额外的不变量去守。

## 边界

- 不 import `core.agentkit.*`（可独立单测）；
- 记账失败绝不抛异常给业务（`consume` 只做加法）。
"""
from __future__ import annotations

import contextvars
from typing import Any, Dict, List, Optional

#: 树状态用 contextvar 传递（asyncio 建任务时复制引用，整棵树共享一个对象图）
_budget_var: contextvars.ContextVar[Optional["BudgetNode"]] = contextvars.ContextVar(
    "budget_node", default=None
)


class BudgetNode:
    """委派树上的一个预算节点。

    三个量互不重叠，这是整个模型的关键：

    - `used`：**自身**消耗 + 已结算子树的实际消耗
    - `reserved`：锁定给"还在跑"的子树的额度
    - `quota`：本节点总额度（含子树）
    """

    __slots__ = (
        "node_id", "parent", "quota", "used", "reserved", "children", "settled",
        "_granted", "overdrawn",
    )

    def __init__(
        self,
        node_id: str = "root",
        *,
        parent: Optional["BudgetNode"] = None,
        quota: int = 0,
    ) -> None:
        self.node_id = str(node_id or "root")
        self.parent = parent
        self.quota = max(0, int(quota or 0))
        self.used = 0
        self.reserved = 0
        self.children: Dict[str, "BudgetNode"] = {}
        #: 已结算的子（保留记录供观测，不再参与 remaining 计算）
        self.settled: List[Dict[str, Any]] = []
        #: 已批准但还没 open_child 的额度（child_id → granted）
        self._granted: Dict[str, int] = {}
        #: 超额花掉的步数（子树实际用超了本节点额度）。不静默吞掉，
        #: 留给观测：它意味着"某个孩子超出了它的授予额"，要回头查为什么。
        self.overdrawn = 0

    # ===== 读数 =====

    def remaining(self) -> int:
        """自己还能花多少 = 额度 − 自己花的 − 锁给孩子的。"""
        return max(0, self.quota - self.used - self.reserved)

    def subtree_used(self) -> int:
        """含全部后代的总消耗。

        `used` 里已经有"已结算子树"的部分，所以这里只再加**还在跑**的孩子，
        不会重复计数。
        """
        return self.used + sum(c.subtree_used() for c in self.children.values())

    def quota_of_children(self) -> int:
        return sum(c.quota for c in self.children.values())

    # ===== 预留与开子 =====

    def reserve(
        self,
        child_id: str,
        want: int,
        ratio: float,
        *,
        min_child_steps: int = 0,
    ) -> int:
        """给一个孩子预留额度，返回**实际批准**的步数（0 = 拒绝）。

        批准额 = `min(want, floor(remaining × ratio))`。
        低于 `min_child_steps` 返回 0 —— **不批一个必然做不完的额度**，
        否则等于派出去一个注定失败的活（docs/29 §6.3 R4）。

        **批准即锁定**（`reserved += granted`）：否则连着 reserve 两次都会
        基于同一个 `remaining` 算，加起来能超过父的额度。锁定后
        `open_child` 不再重复加，`release` 可撤回未使用的预留。

        幂等：同一 `child_id` 重复预留返回已批的额度，不叠加。
        """
        existing = self.children.get(child_id)
        if existing is not None:
            return existing.quota
        if child_id in self._granted:
            return self._granted[child_id]

        remain = self.remaining()
        if remain <= 0:
            return 0
        share = max(0.0, min(1.0, float(ratio or 0.0)))
        cap = int(remain * share)
        granted = min(max(0, int(want or 0)), cap)
        floor = max(0, int(min_child_steps or 0))
        if floor and granted < floor:
            return 0
        if granted <= 0:
            return 0
        self._granted[child_id] = granted
        self.reserved += granted
        return granted

    def release(self, child_id: str) -> int:
        """撤回一个"已批准但没开子"的预留，返回释放的步数。"""
        granted = self._granted.pop(child_id, 0)
        if granted:
            self.reserved = max(0, self.reserved - granted)
        return granted

    def open_child(self, child_id: str, granted: int) -> "BudgetNode":
        """用已批准的额度建子节点。

        走 `reserve` 批准过的，额度已经锁在 `reserved` 里，这里不再加；
        直接调用（没走 reserve）时按 `granted` 补锁，保持旧语义可用。
        """
        amount = max(0, int(granted or 0))
        locked = self._granted.pop(str(child_id), None)
        if locked is None:
            self.reserved += amount
        child = BudgetNode(child_id, parent=self, quota=amount)
        self.children[str(child_id)] = child
        return child

    # ===== 记账 =====

    def consume(self, steps: int = 1) -> None:
        """记自己的消耗。**不上溯** —— 上溯会和 `reserved` 重复计算。"""
        n = max(0, int(steps or 0))
        if n:
            self.used += n

    def close(self) -> int:
        """子树收尾：锁变实付，余额解冻。返回归还的步数。

        只加一次（重复调用返回 0）：`parent` 置空即可判定。

        **先收子，再结算自己**（后序）：子还在跑就关父，它之后的消耗会落在
        一个已结算的节点上，永远到不了根 —— 父账看着是平的，实际在透支。
        超额（`subtree_used() > quota`）不掩盖：记进 `overdrawn` 并如实计入
        父的 `used`，让"这条链路花超了"在观测里看得见。
        """
        parent = self.parent
        if parent is None:
            return 0
        for child_id in list(self.children):
            child = self.children.get(child_id)
            if child is not None:
                child.close()

        actual = self.subtree_used()
        unused = max(0, self.quota - actual)
        over = max(0, actual - self.quota)
        if over:
            self.overdrawn += over
        parent.reserved = max(0, parent.reserved - self.quota)
        parent.used += actual
        parent.children.pop(self.node_id, None)
        parent.settled.append({
            "node_id": self.node_id,
            "quota": self.quota,
            "used": actual,
            "returned": unused,
            "overdrawn": over,
        })
        self.parent = None
        return unused

    # ===== 观测 =====

    def snapshot(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "quota": self.quota,
            "used": self.used,
            "reserved": self.reserved,
            "remaining": self.remaining(),
            "subtree_used": self.subtree_used(),
            "overdrawn": self.overdrawn,
            "children": {k: v.snapshot() for k, v in self.children.items()},
            "settled": list(self.settled),
        }

    def to_dict(self) -> Dict[str, Any]:
        """扁平版（给 packet / 日志用，不递归）。"""
        return {
            "node_id": self.node_id,
            "quota": self.quota,
            "used": self.used,
            "reserved": self.reserved,
            "remaining": self.remaining(),
            "subtree_used": self.subtree_used(),
            "overdrawn": self.overdrawn,
        }

    def __repr__(self) -> str:  # pragma: no cover - 排障用
        return (
            f"BudgetNode({self.node_id!r} quota={self.quota} used={self.used} "
            f"reserved={self.reserved} remaining={self.remaining()})"
        )


# ===== contextvar 存取 =====


def current_budget_node() -> Optional[BudgetNode]:
    return _budget_var.get()


def push_budget_node(node: Optional[BudgetNode]):
    """设置本节点的预算节点，返回 token（用完 reset）。"""
    return _budget_var.set(node)


def reset_budget_node(token) -> None:
    try:
        _budget_var.reset(token)
    except (ValueError, RuntimeError):
        # token 已被用过 / 跨上下文：忽略，不影响业务（记账失败不能中断任务）
        pass


def make_root(quota: int, node_id: str = "root") -> BudgetNode:
    """建一棵树根（一次 turn 一个）。"""
    return BudgetNode(node_id, quota=quota)
