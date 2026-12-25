"""子智能体 —— 让主智能体把互不依赖的子目标派出去并行做。

## 为什么需要子智能体（而不是主智能体自己排队做）

1. **并行**：三件互不依赖的事，串行 3×T，并行约为 T
2. **上下文隔离**：子任务的过程（试错、失败重来、一堆工具日志）
   不该污染主对话上下文 —— 主智能体只需要结论
3. **可组合**：一个子智能体失败不影响其他，主智能体可以只重做失败的那个

## 四个必须防住的东西（这是本模块的核心，不是优化）

一个能"复制自己"的系统，出错方式比单线程严重得多：

| 风险 | 防护 |
|---|---|
| 递归爆炸 | `max_depth`（默认 1）：子智能体不能再派子智能体 |
| 并发风暴 | `max_concurrent`（默认 3）：信号量限流 |
| 卡死 | 每个子任务 `timeout_s`（默认 90）：超时标记 `timeout` 并回收 |
| **失败被静默吞掉** | 结果里强制带 `done/failed/timeout` 计数，主智能体据此如实汇报 |

最后一条最要紧：不能出现"三个子任务两个失败，但最终回答说得像全成了"。

## 子智能体不做什么

- **不生成面向用户的回答** —— 只产出事实（findings），语言由主智能体统一组织
- **不写长期记忆** —— 记忆只由主智能体写，避免并发污染用户画像
- **不派更深的任务** —— 到深度上限后 `run_subagents` 从工具表里摘掉
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from contextlib import contextmanager
from contextvars import ContextVar

from llm_chat_skill.core.runtime.events import (
    EV_DELEGATION_DECIDED,
    EV_SUBAGENT_DONE,
    EV_SUBAGENT_PROGRESS,
    EV_SUBAGENT_SPAWNED,
)
from llm_chat_skill.core.subagents.agentkit.runtime import CollaborationSession
from llm_chat_skill.core.runtime.convergence import AttemptPolicy, make_llm_judge, reason_text, run_attempt
from llm_chat_skill.core.runtime.budget_tree import current_budget_node, push_budget_node, reset_budget_node
from llm_chat_skill.core.runtime.step_ledger import StepLedger, use_ledger
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.core.policy.exception_policy import downgrade


#: 当前这一轮的**对话上下文** —— 子智能体必须能看到，否则它不知道在聊什么。
#:
#: 实机踩过：用户说"发"，主智能体知道指的是刚才那个视频任务；
#: 子智能体只拿到"提交视频生成任务"这一句，既不知道是哪个视频，
#: 也不知道前面已经建了哪些文件、试过哪些接口 —— 只能从头猜。
#:
#: 同样用 contextvars 传递（asyncio 任务创建时会复制上下文）。
_current_context: ContextVar[Any] = ContextVar("dsh_subagent_ctx", default=None)


def set_current_context(ctx: Any) -> None:
    """一轮开始时由 Agent 调用。"""
    _current_context.set(ctx)


def get_current_context() -> Any:
    return _current_context.get()


# ===== 委派深度（docs/29 §5.1）=====
#
# `depth` 必须真实传递，不能像旧代码那样在工具层写死 1：
# 写死的话，第三层调工具时算出来还是 1，"深度到顶"的判断整体失效。
# 与 `_current_context` 同一套路（asyncio 建任务时会复制上下文）。
_current_depth: ContextVar[int] = ContextVar("dsh_subagent_depth", default=0)


def current_depth() -> int:
    """当前所在的委派层号：`main` 是 0，它派出去的是 1，再派是 2。"""
    return _current_depth.get()


def push_depth(depth: int):
    """设置本层深度，返回 token（用完必须 reset，放在 finally 里）。"""
    return _current_depth.set(max(0, int(depth)))


# ===== 当前执行者是谁的岗位（docs/29 §3.4 越权校验的输入）=====
#
# 没有它，`build_plan(parent_role=)` 的越权校验就是死代码：
# 调用点拿不到"派活的人是什么角色"，只能不传，校验永远不触发。
_current_role: ContextVar[str] = ContextVar("dsh_subagent_role", default="")


def current_role() -> str:
    """当前执行者的角色 id；main（无岗位）返回空串。"""
    return _current_role.get()


def push_role(role_id: str):
    """设置当前岗位，返回 token（用完必须 reset，放在 finally 里）。"""
    return _current_role.set(str(role_id or ""))


def reset_role(token) -> None:
    try:
        _current_role.reset(token)
    except (ValueError, RuntimeError) as exc:  # token 已用过 / 跨上下文，忽略
        downgrade(exc, where="core/subagents.py::role")


# ===== 委派树容量（docs/29 §5.3 第三道闸门）=====


@dataclass
class TreeState:
    """一次 turn 内的委派树状态。

    为什么单独限制节点数：深度 3 × 扇出 4 理论上有 85 个节点，
    每节点至少 15 步 → 1200+ 步，而深度和扇出**各自都合法**。
    节点总数是最接近真实成本的那道闸门。

    用可变对象 + contextvar 传递：asyncio 复制上下文时拷的是**引用**，
    所以整棵树共享同一个 `ids`，计数才准。
    """

    max_nodes: int = 12
    ids: set = field(default_factory=set)

    def size(self) -> int:
        return len(self.ids)

    def can_grow(self) -> bool:
        return len(self.ids) < max(1, int(self.max_nodes))

    def register(self, node_id: str) -> bool:
        """登记一个节点；满了返回 False（调用方据此拒绝派生）。"""
        if not node_id:
            return False
        if node_id in self.ids:
            return True
        if not self.can_grow():
            return False
        self.ids.add(node_id)
        return True


_tree_state: ContextVar[Optional[TreeState]] = ContextVar("dsh_tree_state", default=None)


@contextmanager
def delegation_scope(context, budget_node):
    """一个目标循环内共享委派上下文，出错或取消同样恢复上层。"""
    state = default_tree_state()
    ctx_token = _current_context.set(context)
    tree_token = push_tree(state)
    budget_token = push_budget_node(budget_node)
    try:
        yield
    finally:
        reset_budget_node(budget_token)
        _tree_state.reset(tree_token)
        _current_context.reset(ctx_token)


def current_tree() -> Optional[TreeState]:
    return _tree_state.get()


def push_tree(state: Optional[TreeState]):
    """设置本 turn 的树状态，返回 token。"""
    return _tree_state.set(state)


def default_tree_state() -> Optional[TreeState]:
    """按配置造一份树状态；配置不可用时退回默认 12 个节点。"""
    try:
        from llm_chat_skill.infra.config import config

        nodes = int(getattr(config, "subagent_max_tree_nodes", 12) or 12)
    except (ImportError, AttributeError, TypeError, ValueError):
        nodes = 12
    return TreeState(max_nodes=max(1, nodes))


def _current_parent_id() -> str:
    """当前执行者是谁 —— 它就是新派生节点的父。

    取 `exec_context.current_agent_id()`：`_run_one` 已经按 `task.id` 设过，
    所以子智能体派活时这里拿到的就是它自己的 id（docs/29 §7.4）。
    """
    try:
        from llm_chat_skill.core.runtime.exec_context import current_agent_id

        return str(current_agent_id() or "")
    except (ImportError, AttributeError):
        return ""


# ===== 状态 =====

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
#: 部分验收项通过（docs/25 决策 #3：可用、解锁下游，但不算完成）
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_TIMEOUT = "timeout"


#: 子智能体默认限制
#:
#: `DEFAULT_MAX_DEPTH=3` 表示"main → 协调者 → 执行者"三层（docs/29 §5.2）。
#: 取 2 的话协调者派不出执行者，分层等于没用；绝大多数 turn 仍然只长到 1 层。
DEFAULT_MAX_DEPTH = 3
DEFAULT_MAX_CONCURRENT = 3
DEFAULT_TIMEOUT_S = 90
#: 步数预算（docs/28 §2：预算单位是 step，不是「轮」）。
#: 角色自己的 `budget.max_steps` 才准，这里只是池子的**上限熔断**。
DEFAULT_SUBAGENT_STEPS = 120
#: cycle 熔断（不是预算）
DEFAULT_SUBAGENT_CYCLES_FUSE = 30


def _llm_judge_enabled() -> bool:
    """L3 策略自评是否用 LLM（默认关：每次要多一次模型调用，成本高）。

    关掉不等于没有 L3 —— 退化成确定性规则（动作签名重复 → 判 stuck），
    仍能防"原地打转"，只是不会主动说"我做不到"。
    """
    try:
        from llm_chat_skill.infra.config import config

        return bool(getattr(config, "convergence_llm_judge_enabled", False))
    except (ImportError, AttributeError):
        return False


#: 发事件时可能踩到的错（回调里抛什么都可能）—— 精确元组，不写裸 except
_EMIT_ERRORS = (AttributeError, TypeError, ValueError, RuntimeError, OSError)


def _delegate_enabled() -> bool:
    """委派授权总开关（docs/29 §13）。

    **异常/缺键一律返回 False**：宁可派不出活，也不要误派。
    这和 `_llm_judge_enabled` 的"关掉更安全"是同一条思路。
    """
    try:
        from llm_chat_skill.infra.config import config

        return bool(getattr(config, "subagent_delegate_enabled", False))
    except (ImportError, AttributeError):
        return False


def _failed_children(task: SubAgentTask) -> List[Dict[str, Any]]:
    """子任务里"没成"的那些。

    `partial` 不算失败：它已经解锁下游（docs/25 决策 #3），
    把它当失败会让父节点反复补做一个本来就不需要全须全尾的任务。
    """
    return [
        c for c in (getattr(task, "children_summary", None) or [])
        if str((c or {}).get("status") or "") not in ("ok", "partial")
    ]


def _reason_line(outcome) -> str:
    """没有 findings 时，至少把"为什么停"说清楚，别留空结论。"""
    parts = [f"（未产出可用结论：{reason_text(outcome.stop_reason)}"]
    if outcome.why:
        parts.append(f"，{outcome.why}")
    parts.append("）")
    return "".join(parts)


def _failure_note(outcome) -> str:
    """失败要能说清"还差哪几项" —— 用户最需要的是这个。"""
    note = f"{reason_text(outcome.stop_reason)}（共 {outcome.cycles} 轮"
    if outcome.grants:
        note += f"，续借 {outcome.grants} 次"
    note += "）"
    failed = outcome.failed_checks()
    if failed:
        items = [f"{f.get('check_id')}: {f.get('detail')}" for f in failed[:3]]
        note += "；未通过: " + "；".join(items)
    if outcome.why:
        note += f"；{outcome.why}"
    return note


@dataclass
class SubAgentTask:
    """一个子任务的状态与结果。"""

    goal: str
    name: str = ""
    id: str = ""
    status: str = STATUS_PENDING
    depth: int = 0
    #: 岗位（角色 id）。决定它能用哪些工具、拿什么上下文。
    role: str = ""
    #: 结构化结论（给主智能体看的"事实"，不是给用户的回答）
    result: str = ""
    error: str = ""
    #: 调过哪些工具（可观测）
    tool_calls: List[str] = field(default_factory=list)
    #: 最近在做什么（进度，供主智能体探测）
    progress: str = ""
    #: 跑了几个 cycle（旧名 rounds 保留兼容读）
    rounds: int = 0
    #: 花了几步（LLM 调用 + 工具执行，docs/28 §2 —— 这才是预算单位）
    steps: int = 0
    #: 终止原因（docs/28 §4.4 的封闭枚举；空 = 还没收尾）
    stop_reason: str = ""
    #: 每条验收断言的判定明细（docs/28 §4.1）
    checks: List[Dict[str, Any]] = field(default_factory=list)
    started_at: float = 0.0
    finished_at: float = 0.0
    #: 本次实际注入的上下文字符数（看"按需投喂"有没有真的生效）
    context_chars: int = 0
    #: 注入日志（哪些块给了、哪些被裁）
    context_dropped: int = 0
    #: 这是第几次尝试（1 = 首次；2+ = 返工，docs/27 §2）
    attempt: int = 1
    #: 图节点 id（返工时 `id` 是 `t0003@r2`，节点仍是 `t0003`）
    node_id: str = ""
    #: 派生它的那个节点（main 派出的为空）。**观测树的唯一依据**（docs/29 §7.4）
    parent_id: str = ""
    #: 它派出去的节点 id（运行期动态追加）
    child_ids: List[str] = field(default_factory=list)
    #: 本节点**有没有派活权**（= 工具表里有没有 run_subagents）。
    #: 注意这是「权限」，不是「事实」—— 有权限但没派，不能算"声称已委派"。
    can_delegate: bool = False
    #: 本节点**实际派了活没有**（`children_summary` 非空，或调过 run_subagents 且成功）。
    #: 只有它为真而 children 为空，才是"假成功"（`runtime._to_packet` 的防伪造校验）。
    delegated: bool = False
    #: 子节点摘要（`ReportPacket.children` 的同一结构，不递归）
    children_summary: List[Dict[str, Any]] = field(default_factory=list)
    #: 协调者自己补做了失败的子任务（docs/29 §8.1，K4）
    self_patched: bool = False

    def __post_init__(self):
        if not self.id:
            self.id = f"sub_{uuid.uuid4().hex[:8]}"
        if not self.name:
            # 用目标前 12 字当名字，方便日志和前端辨认
            self.name = (self.goal or "子任务")[:12]

    @property
    def duration_ms(self) -> float:
        if not self.started_at:
            return 0.0
        end = self.finished_at or time.time()
        return (end - self.started_at) * 1000

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "goal": self.goal,
            "status": self.status,
            "depth": self.depth,
            "role": self.role,
            "result": self.result,
            "error": self.error,
            "tool_calls": list(self.tool_calls),
            "progress": self.progress,
            "rounds": self.rounds,
            "steps": self.steps,
            "stop_reason": self.stop_reason,
            "checks": [dict(c) for c in self.checks],
            "duration_ms": round(self.duration_ms, 1),
            "context_chars": self.context_chars,
            "context_dropped": self.context_dropped,
            "attempt": self.attempt,
            "parent_id": self.parent_id,
            "child_ids": list(self.child_ids),
            "can_delegate": self.can_delegate,
            "delegated": self.delegated,
        }


@dataclass
class SubAgentReport:
    """一批子任务的整体结果(给主智能体汇总用)。"""

    tasks: List[SubAgentTask] = field(default_factory=list)

    @property
    def done(self) -> int:
        return sum(1 for t in self.tasks if t.status == STATUS_DONE)

    @property
    def partial(self) -> int:
        """部分完成 —— 可用（解锁下游），但不算成功（docs/25 决策 #3）。"""
        return sum(1 for t in self.tasks if t.status == STATUS_PARTIAL)

    @property
    def failed(self) -> int:
        return sum(1 for t in self.tasks if t.status == STATUS_FAILED)

    @property
    def timeout(self) -> int:
        return sum(1 for t in self.tasks if t.status == STATUS_TIMEOUT)

    @property
    def all_ok(self) -> bool:
        return bool(self.tasks) and self.done == len(self.tasks)

    def summary_line(self) -> str:
        """一行统计 —— **失败必须出现在这一行里**,不许被吞掉。"""
        partial = f"，部分完成 {self.partial}" if self.partial else ""
        return (
            f"共 {len(self.tasks)} 个子任务："
            f"成功 {self.done}，失败 {self.failed}，超时 {self.timeout}{partial}"
        )

    def as_text(self) -> str:
        """给主智能体读的汇总文本。"""
        parts = [self.summary_line()]
        for t in self.tasks:
            head = f"\n### {t.name}（{t.status}"
            if t.duration_ms:
                head += f"，{t.duration_ms:.0f}ms"
            head += "）"
            parts.append(head)
            parts.append(f"目标：{t.goal}")
            if t.tool_calls:
                parts.append(f"用过的工具：{', '.join(t.tool_calls)}")
            if t.status == STATUS_DONE:
                parts.append(f"结论：{t.result or '（无内容）'}")
            else:
                parts.append(f"失败原因：{t.error or '未知'}")
        if not self.all_ok:
            parts.append(
                "\n注意：有子任务没有成功。回答时必须如实说明哪些没做成、"
                "以及原因，不要把失败说成成功。"
            )
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": len(self.tasks),
            "done": self.done,
            "failed": self.failed,
            "timeout": self.timeout,
            "all_ok": self.all_ok,
            "tasks": [t.to_dict() for t in self.tasks],
        }


class SubAgentPool:
    """子智能体池：负责并发、深度、超时，并提供状态查询。

    它**不关心子智能体内部怎么干活** —— 那是 `_run_one` 的事。
    这里只做调度和边界。
    """

    def __init__(
        self,
        *,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        max_depth: int = DEFAULT_MAX_DEPTH,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_steps: Optional[int] = None,
        max_cycles_fuse: int = DEFAULT_SUBAGENT_CYCLES_FUSE,
        max_rounds: Optional[int] = None,
    ):
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_depth = max(0, int(max_depth))
        self.timeout_s = float(timeout_s)
        # 旧名兼容：max_rounds 当步数用（docs/28 §2 命名迁移）
        steps = max_steps if max_steps is not None else max_rounds
        self.max_steps = max(1, int(steps or DEFAULT_SUBAGENT_STEPS))
        self.max_cycles_fuse = max(1, int(max_cycles_fuse))
        self.logger = get_logger()
        #: id -> 任务(运行中也能查状态)
        self._tasks: Dict[str, SubAgentTask] = {}
        #: 角色表（懒加载）
        self._roles = None

    @property
    def max_rounds(self) -> int:
        """已废弃的旧名，只读（等价于 max_steps）。"""
        return self.max_steps

    # ===== 状态查询 =====

    def get(self, task_id: str) -> Optional[SubAgentTask]:
        return self._tasks.get(task_id)

    def status(self) -> List[Dict[str, Any]]:
        return [t.to_dict() for t in self._tasks.values()]

    def active_count(self) -> int:
        return sum(
            1 for t in self._tasks.values()
            if t.status in (STATUS_PENDING, STATUS_RUNNING)
        )

    # ===== 岗位与上下文 =====

    def _roles_registry(self):
        """角色表（懒加载一次）。"""
        if getattr(self, "_roles", None) is None:
            from llm_chat_skill.core.subagents.agentkit.roles import RoleRegistry, default_roles

            self._roles = RoleRegistry(default_roles())
        return self._roles

    def _resolve_role(self, role_id: str):
        """把角色 id 解析成 `RoleProfile`。

        未知角色 → 退回"通才"并记日志（**不静默** —— 主智能体要知道
        它派了个不存在的岗位）。
        """
        registry = self._roles_registry()
        role = registry.get(role_id) if role_id else None
        if role is None:
            if role_id:
                self.logger.warning(
                    "SubAgent", f"未知角色 '{role_id}'，退回 generalist"
                )
            role = registry.get("generalist")
        return role

    def _all_tool_names(self) -> List[str]:
        try:
            from llm_chat_skill.tools.hub import get_tool_hub

            return list(get_tool_hub().names() or [])
        except Exception:
            return []

    def _tree_can_grow(self, task: SubAgentTask) -> bool:
        """委派树还装得下吗（docs/29 §5.3）。

        没建 `TreeState`（老调用方 / 单测直接调 `_execute`）时**放行** ——
        否则所有旧路径都会因为"闸门缺失"而派不出活，把可选能力变成必需依赖。
        """
        state = current_tree()
        if state is None:
            return True
        if state.can_grow():
            return True
        self.logger.warning(
            "SubAgent",
            f"委派树已满（{state.size()}/{state.max_nodes} 个节点），{task.name} 不再允许派生",
        )
        return False

    def _spawn_allowed(self, task: SubAgentTask, role) -> bool:
        """委派的**物理约束**（不含判据）：能力 → 深度 → 树容量（docs/29 §3.4）。

        单独一个方法是为了能直接测：worker 在任何深度都该是 False，
        coordinator 只在"能力有 + 没到顶 + 树没满"时才是 True。
        """
        return bool(
            _delegate_enabled()
            and getattr(role, "can_delegate", False)
            and task.depth < self.max_depth
            and self._tree_can_grow(task)
        )

    def _register_tree_node(self, node_id: str) -> bool:
        """把一个节点登记进树（占一个名额）。没有树状态时不计数，返回 True。"""
        state = current_tree()
        if state is None:
            return True
        return state.register(node_id)

    def _delegation_policy(self):
        """判据参数（懒加载一次，整池共用）。"""
        if getattr(self, "_policy_cache", None) is None:
            from llm_chat_skill.core.runtime.delegation import DelegationPolicy

            self._policy_cache = DelegationPolicy.from_config()
        return self._policy_cache

    def _min_child_steps(self) -> int:
        """单个子任务最少要多少步才值得派（来自判据参数）。"""
        return max(1, int(getattr(self._delegation_policy(), "min_child_steps", 15) or 15))

    def _reserve_child_steps(self, parent, child_id: str, count: int) -> int:
        """均分可委派步数，尽量给父节点保留一次工具调用和一次重新规划。"""
        count = max(1, count)
        minimum = self._min_child_steps()
        remaining = parent.remaining()
        # 恰好够铺开时仍允许执行，配额结算后未使用的步数会返还。
        headroom = min(2, max(0, remaining - count * minimum))
        want = min(self.max_steps, (remaining - headroom) // count)
        return parent.reserve(child_id, want, 1.0, min_child_steps=minimum)

    def _fanout_limit(self) -> int:
        """本层最多能派几个孩子（docs/29 §5.2）。0 = 不限。

        两道限制取小：`delegation_max_fanout`（全局）与当前岗位的 `max_children`
        （岗位越窄越少）。**只有子智能体派活时才认岗**：main 没有岗位，
        它的规划产物由树节点数（`subagent_max_tree_nodes`）与总预算兜住，
        不在这里卡 —— 否则主链一次派 6 个并列检索会被无条件打回。
        """
        try:
            from llm_chat_skill.infra.config import config as cfg

            limit = int(getattr(cfg, "delegation_max_fanout", 4) or 0)
        except (ImportError, AttributeError, TypeError, ValueError):
            limit = 4
        role_id = current_role()
        if not role_id:
            return 0
        role = self._resolve_role(role_id)
        cap = int(getattr(role, "max_children", 0) or 0)
        if cap > 0:
            limit = min(limit, cap) if limit > 0 else cap
        return max(0, limit)

    def _assess_delegation(self, task: SubAgentTask, role, ledger: StepLedger):
        """判据接入点（docs/29 §4.5）。

        **失败一律按"不拆"处理**：判据挂了只该让任务自己干，
        不该让整个子任务失败（`docs/29` §10 最后一行）。
        """
        from llm_chat_skill.core.runtime.delegation import DelegationDecision, assess

        try:
            state = current_tree()
            return assess(
                goal=task.goal,
                role=role,
                depth=task.depth,
                max_depth=self.max_depth,
                remaining_steps=max(0, int(ledger.max_steps) - int(ledger.steps_used)),
                tree_nodes=state.size() if state is not None else 0,
                policy=self._delegation_policy(),
                facts=dict(getattr(task, "_facts", None) or {}),
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            downgrade(exc, where="core/subagents.py::assess")
            return DelegationDecision(False, "none", 0, f"判据异常，按不拆处理: {exc}")

    async def _emit_delegation(self, on_event, task: SubAgentTask, decision) -> None:
        """把判据结论推给前端 —— **否决也发**，否则查不出"为什么没拆"。"""
        if not on_event:
            return
        try:
            await on_event(EV_DELEGATION_DECIDED, {
                "node_id": task.node_id or task.id,
                "depth": task.depth,
                "parent_id": task.parent_id,
                "role": task.role,
                **decision.to_dict(),
            })
        except _EMIT_ERRORS as exc:
            downgrade(exc, where="core/subagents.py::delegation_event")

    def _allowed_tools(self, role, blocked_tools: set) -> List[str]:
        """这个角色能用哪些工具（= 白名单 ∩ 已注册 − 被禁的）。

        **白名单为空 → 全部工具**（"通才"角色的语义）。
        白名单里一个都没注册上 → 也退回全部（并在日志里说明），
        否则子智能体会因为"没工具可用"而**静默地什么都不做**。
        """
        allow = list(role.tools.allow) if role else []
        if role is not None and getattr(role.tools, "allow_all", False):
            allow = []
        if not allow:
            return [t for t in self._all_tool_names() if t not in blocked_tools]
        registered = set(self._all_tool_names())
        usable = [t for t in allow if t in registered and t not in blocked_tools]
        if not usable:
            self.logger.warning(
                "SubAgent",
                f"角色 {role.role_id} 的白名单一个都没注册上，退回全部工具",
            )
            return [t for t in self._all_tool_names() if t not in blocked_tools]
        return usable

    def _skill_scoped_tools(
        self,
        goal: str,
        role_tools: List[str],
        allowed_skills: Optional[List[str]],
    ) -> tuple:
        """按"任务命中的技能"裁剪工具表 —— 技能优先，而非全量加载。

        用户的核心要求：子智能体执行任务应**先找 skill，skill 里就带着该用的
        tool**，用它裁剪工具集；而不是把全量工具塞进上下文再从中挑 ——
        后者上下文太长，且模型容易在全量工具里选错（工具漂移）。

        规则：
        - 命中技能（受角色 allowed_skills 约束）→ 取这些技能 ``tools_needed()`` 的并集
        - 与**角色白名单取交集**：技能不能越权使用角色本来就不允许的工具
        - 技能清单为空 → 该技能不参与裁剪（退回角色白名单），不破坏旧技能
        - 最终若没有任何技能给出有效清单 → 原样返回角色白名单

        Returns:
            ``(裁剪后的工具名列表, 命中的技能名列表)`` —— 后者用于观测/日志。
        """
        from llm_chat_skill.skills.manager import get_skill_store

        try:
            matched = get_skill_store().match(goal, 3)
        except (ValueError, OSError, RuntimeError):
            matched = []
        if allowed_skills is not None:
            allowed = set(allowed_skills)
            matched = [
                s for s in matched
                if s.name in allowed
                or f"{s.name}@{getattr(s, 'version', '')}" in allowed
            ]
        if not matched:
            return role_tools, []

        allowed_set = set(role_tools)
        tool_set = set()
        hit_names = []
        for s in matched:
            needed = [t for t in (s.tools_needed() if hasattr(s, "tools_needed") else (getattr(s, "required_tools", None) or []))]
            if not needed:
                continue  # 空清单（纯判断技能 / 旧技能）不参与裁剪
            hit_names.append(s.name)
            for t in needed:
                if t in allowed_set:
                    tool_set.add(t)  # 取交集，技能不能越权

        if not tool_set:
            # 命中的技能都给了清单，但和角色白名单无交集 → 保守起见退回角色白名单
            # （否则子智能体会"无工具可用"而静默什么都不做）
            return role_tools, hit_names

        # 保序：按角色白名单的顺序输出，便于稳定与去重
        scoped = [t for t in role_tools if t in tool_set]
        return scoped, hit_names

    def _build_context(
        self,
        *,
        goal: str,
        role,
        agent_id: str,
        allowed_tools: List[str],
        allowed_skills: Optional[List[str]],
        profile_block: str,
        blackboard: Any = None,
        inputs: Optional[List[str]] = None,
    ):
        """装配这个子智能体的上下文包。"""
        from llm_chat_skill.core.subagents.agentkit.sources import ContextBuilder

        builder = ContextBuilder()
        return builder.build(
            # Manager 已按白名单注入工具签名，并在末尾提供工作区清单。
            planner_supplies_catalog=True,
            goal=goal,
            role=role,
            agent_id=agent_id,
            allowed_tools=allowed_tools,
            allowed_skills=allowed_skills,
            profile_block=profile_block,
            context=get_current_context(),
            blackboard=blackboard,
            inputs=inputs,
        )

    # ===== 调度 =====

    async def run_many(
        self,
        specs: List[Dict[str, Any]],
        *,
        depth: int = 0,
        on_event: Optional[Callable] = None,
    ) -> SubAgentReport:
        """并行跑一批子任务。

        Args:
            specs: `[{"goal": "...", "name": "可选"}]`
            depth: 当前深度（子智能体调用时是 1，到上限就不再允许派）
            on_event: 进度回调 `await on_event(event, payload)`
        """
        if depth > self.max_depth:
            # 到深度上限：直接拒绝，而不是悄悄降级 —— 让主智能体知道原因
            report = SubAgentReport()
            for spec in specs:
                t = SubAgentTask(
                    goal=str((spec or {}).get("goal") or ""),
                    name=str((spec or {}).get("name") or ""),
                    depth=depth,
                )
                t.status = STATUS_FAILED
                t.error = f"已达到子智能体深度上限（max_depth={self.max_depth}），不能再派"
                report.tasks.append(t)
            return report

        specs = [s for s in (specs or []) if isinstance(s, dict) and str(s.get("goal") or "").strip()]
        if not specs:
            return SubAgentReport()

        # 单层扇出闸门（docs/29 §5.2）：**整批拒绝，不截断**。
        # 截断会静默丢掉任务，而父节点仍以为"我派了 8 个"—— 那是最难查的假成功。
        limit = self._fanout_limit()
        if limit > 0 and len(specs) > limit:
            report = SubAgentReport()
            for spec in specs:
                t = SubAgentTask(
                    goal=str(spec.get("goal") or ""),
                    name=str(spec.get("name") or ""),
                    depth=depth,
                    role=str(spec.get("role") or ""),
                )
                t.status = STATUS_FAILED
                t.error = (
                    f"扇出超限（{len(specs)} > {limit}），一个都没派。"
                    f"请合并成不超过 {limit} 个任务，或分批派。"
                )
                self._tasks[t.id] = t
                report.tasks.append(t)
            self.logger.warning("SubAgent", f"扇出超限：{len(specs)} > {limit}，整批拒绝")
            return report

        sem = asyncio.Semaphore(self.max_concurrent)
        tasks: List[SubAgentTask] = []
        parent = _current_parent_id()
        parent_bn = current_budget_node()
        for i, spec in enumerate(specs):
            t = SubAgentTask(
                goal=str(spec.get("goal") or "").strip(),
                name=str(spec.get("name") or "").strip(),
                depth=depth,
                role=str(spec.get("role") or "").strip(),
                parent_id=str(spec.get("parent_id") or parent or ""),
            )
            if not self._register_tree_node(t.id):
                t.status = STATUS_FAILED
                t.error = "委派树已满（节点数超过上限），未执行"
            elif parent_bn is not None:
                # 均分剩余额度；不够铺开就如实拒绝（docs/29 §6.3 R4）
                granted = self._reserve_child_steps(parent_bn, t.id, len(specs) - i)
                if granted <= 0:
                    t.status = STATUS_FAILED
                    t.error = f"子树额度不足（每块至少 {self._min_child_steps()} 步）"
                else:
                    t._budget_node = parent_bn.open_child(t.id, granted)
            self._tasks[t.id] = t
            tasks.append(t)

        async def _worker(task: SubAgentTask):
            if task.status == STATUS_FAILED:
                return      # 树满了 / 没额度，不占并发、不发事件（已如实标失败）
            async with sem:
                await self._run_one(task, on_event=on_event)

        try:
            await asyncio.gather(*(_worker(t) for t in tasks), return_exceptions=True)
        finally:
            # 取消和超时也要归还并发子任务预留的额度。
            for task in tasks:
                node = getattr(task, "_budget_node", None)
                if node is not None:
                    node.close()
        return SubAgentReport(tasks=tasks)

    async def run_plan(
        self,
        plan,
        *,
        session: CollaborationSession,
        depth: int = 0,
        on_event: Optional[Callable] = None,
        resume: bool = False,
    ) -> SubAgentReport:
        """按依赖拓扑调度一批子任务（docs/25 §5.2，返工见 docs/27 §6.1）。

        复用 `LearningAgent.execute_dag` 已验证的 pending/running/results 循环，
        **不另写拓扑算法**。依赖满足才启动；上游失败 → 下游标 blocked；
        `_usable()` 允许 ok/partial，只挡 failed/timeout/blocked/cancelled。

        返工（docs/27 §6.1）只改两处：

        - **完成时**：节点不可用且 `session.can_rework()` 为真 → 重新排队，
          **不写 `reports`**（下游因此不会启动）；
        - **启动时**：`session.prepare_attempt()` 决定这次是首次还是返工
          （返工 = 新 `attempt_id` + 带"上次为什么没过"的简报）。

        两个判断故意分开放：完成时只知道"该不该重做"，启动时才知道"上次是哪一次"。
        """
        # 状态常量从 runtime 取（subagents 只 import runtime 一个 agentkit 模块）
        from llm_chat_skill.core.subagents.agentkit.runtime import (
            STATUS_BLOCKED, STATUS_CANCELLED, STATUS_FAILED, STATUS_TIMEOUT,
        )

        briefs = list(getattr(plan, "tasks", []) or [])
        if not briefs:
            return SubAgentReport()

        # 这一批节点共同的父（= 现在执行的是谁）；main 派出的父就是 main
        plan_parent_id = _current_parent_id()

        if depth > self.max_depth:
            report = SubAgentReport()
            for brief in briefs:
                t = SubAgentTask(goal=getattr(brief, "goal", ""), depth=depth)
                t.status = STATUS_FAILED
                t.error = f"已达到子智能体深度上限（max_depth={self.max_depth}）"
                report.tasks.append(t)
            return report

        def _usable(packet) -> bool:
            """partial 允许解锁下游（决策 #3）。"""
            status = str(getattr(packet, "status", "") or "")
            if status in (STATUS_FAILED, STATUS_TIMEOUT, STATUS_BLOCKED, STATUS_CANCELLED):
                return False
            # ok / partial 都算可用；None（无报告）不可用
            return status in ("ok", "partial")

        def _accepted(packet) -> bool:
            """**验收通过**了吗（和"下游能不能用"不是一回事，docs/27 §6.1）。

            `status=ok` 但自检没过（例如没有任何结论）也在这里判为不通过 ——
            否则"假成功"会被当成做完了（docs/17 P1-6 的教训）。
            """
            status = str(getattr(packet, "status", "") or "")
            if status == "partial":
                return True     # 部分成功已解锁下游（决策 #3），不再返工
            return bool(getattr(packet, "ok", False))

        briefs_by_id: Dict[str, Any] = {str(b.task_id): b for b in briefs}
        reports: Dict[str, Any] = {}
        if resume:
            # 续跑：已通过验收的、以及返工额度已用完的节点直接终结，不重跑；
            # 其余（failed/timeout 且还能返工）留在 pending，由 prepare_attempt 接上。
            for node_id, packet in list(session._reports.items()):
                if node_id not in briefs_by_id:
                    continue
                if _accepted(packet) or not session.can_rework(node_id, packet):
                    reports[node_id] = packet

        pending: Dict[str, Any] = {
            tid: b for tid, b in briefs_by_id.items() if tid not in reports
        }
        # running: attempt_id → (node_id, task, future)
        running: Dict[str, Any] = {}
        sem = asyncio.Semaphore(self.max_concurrent)
        tasks: List[SubAgentTask] = []

        from llm_chat_skill.infra.async_tasks import cancel_and_join

        async def _limited(task):
            async with sem:
                return await self._run_one(task, on_event=on_event, session=session)

        try:
            while pending or running:
                for task_id, brief in list(pending.items()):
                    deps = list(getattr(brief, "depends_on", []) or [])
                    if not all(d in reports for d in deps):
                        continue  # 上游未完成（含"正在返工"）→ 不启动
                    blocked = [d for d in deps if not _usable(reports[d])]
                    if blocked:
                        t = SubAgentTask(goal=str(getattr(brief, "goal", "") or ""), depth=depth)
                        t.status = STATUS_BLOCKED
                        t.error = f"上游任务失败或不可用: {', '.join(blocked)}"
                        self._tasks[t.id] = t
                        tasks.append(t)
                        packet = self._blocked_packet(task_id, t)
                        reports[task_id] = packet
                        session._reports[task_id] = packet
                        del pending[task_id]
                        continue

                    del pending[task_id]

                    # --- 子树额度（docs/29 §6.3）---
                    # 按"还剩几个待启动节点"均分，先跑完的把余额还给后面的（R5）。
                    # 额度不足时**如实拒绝**，不静默降级成"自己干"（R4）。
                    budget_node = None
                    parent_bn = current_budget_node()
                    if parent_bn is not None:
                        budget_node = parent_bn.children.get(task_id)
                        if budget_node is None:
                            granted = self._reserve_child_steps(parent_bn, task_id, len(pending) + 1)
                            if granted <= 0:
                                t = SubAgentTask(
                                    goal=str(getattr(brief, "goal", "") or ""),
                                    name=task_id, depth=depth, parent_id=plan_parent_id,
                                )
                                t.status = STATUS_FAILED
                                t.error = (
                                    f"子树额度不足（每块至少 {self._min_child_steps()} 步，"
                                    f"父节点只剩 {parent_bn.remaining()} 步）"
                                )
                                self._tasks[t.id] = t
                                tasks.append(t)
                                self.logger.warning("SubAgent", t.error)
                                reports[task_id] = session.on_task_done(
                                    task_id, {"error": t.error}, status=STATUS_FAILED,
                                    attempt=session.current_attempt(task_id),
                                    attempt_id=session.attempt_id_for(task_id),
                                )
                                continue
                            budget_node = parent_bn.open_child(task_id, granted)

                    # 首次 or 返工？—— 由 session 决定身份与简报（策略在 runtime）
                    prepared = session.prepare_attempt(brief)
                    if prepared is None:
                        # 走到这说明"该重做但额度刚好用完了"（并发下配额被别人吃掉）：
                        # 保留上一份报告当终结，不重跑、不改身份（I17）
                        prev = session.last_report(task_id)
                        if prev is not None:
                            reports[task_id] = prev
                        continue
                    exec_brief, attempt, attempt_id = prepared

                    task = SubAgentTask(
                        goal=str(getattr(exec_brief, "goal", "") or ""),
                        name=str(getattr(exec_brief, "task_id", "") or ""),
                        id=attempt_id,
                        depth=depth,
                        role=str(getattr(exec_brief, "role_id", "") or ""),
                        parent_id=plan_parent_id,
                    )
                    # 把简报挂到 task 上：_execute 用它读 inputs / 验收标准
                    task._brief = exec_brief
                    task._budget_node = budget_node
                    task.attempt = attempt
                    task.node_id = task_id
                    # 返工不占新名额（attempt_id 变了，图节点还是同一个）
                    if not self._register_tree_node(task_id):
                        task.status = STATUS_FAILED
                        task.error = "委派树已满（节点数超过上限），未执行"
                        # 上面已经为它批过额度：不释放就会锁到整个 plan 跑完，
                        # 把后面节点的钱白占着（收尾兜底会关，但那是几十分钟之后）
                        if budget_node is not None:
                            budget_node.close()
                        packet = session.on_task_done(
                            task_id, {"error": task.error}, status=STATUS_FAILED,
                            attempt=attempt, attempt_id=attempt_id,
                        )
                        reports[task_id] = packet
                        self._tasks[task.id] = task
                        tasks.append(task)
                        continue
                    self._tasks[task.id] = task
                    tasks.append(task)
                    coro = _limited(task)
                    running[attempt_id] = (task_id, task, asyncio.create_task(coro))

                if running:
                    done, _ = await asyncio.wait(
                        [item[2] for item in running.values()],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for fut in done:
                        for attempt_id, (node_id, task_obj, task_fut) in list(running.items()):
                            if task_fut is not fut:
                                continue
                            try:
                                payload = fut.result()
                            except Exception as exc:
                                payload = {"status": STATUS_FAILED, "error": str(exc)}
                            status = str((payload or {}).get("status") or STATUS_FAILED)
                            attempt = max(1, int(getattr(task_obj, "attempt", 1) or 1))
                            # 子树收尾：锁变实付、余额解冻（docs/29 §6.3 R5）。
                            # 放在回灌之前 —— 父节点的账在结果落地前就该是对的。
                            budget_child = getattr(task_obj, "_budget_node", None)
                            if budget_child is not None:
                                budget_child.close()
                            # 上一身份：首次是节点 id 本身，之后是 node@r{N-1}
                            prev_id = (
                                node_id if attempt <= 2 else f"{node_id}@r{attempt - 1}"
                            )
                            packet = session.on_task_done(
                                node_id, payload or {},
                                status=status,
                                attempt=attempt,
                                attempt_id=attempt_id,
                                rework_of="" if attempt <= 1 else prev_id,
                            )
                            del running[attempt_id]

                            if not _accepted(packet) and session.can_rework(node_id, packet):
                                # 返工：重新排队，不写 reports → 下游继续等（§6.1）
                                pending[node_id] = briefs_by_id[node_id]
                            else:
                                reports[node_id] = packet
                            break
                elif pending:
                    break  # 剩余都被上游失败卡住，已标 blocked
        finally:
            await cancel_and_join(item[2] for item in running.values())
            # 兜底：异常/提前退出时可能还有未结算的孩子，统一收尾（close 幂等）
            parent_bn_final = current_budget_node()
            if parent_bn_final is not None:
                for tid in list(briefs_by_id):
                    child = parent_bn_final.children.get(tid)
                    if child is not None:
                        child.close()

        return SubAgentReport(tasks=tasks)

    def _blocked_packet(self, task_id: str, task: SubAgentTask):
        """上游失败时下游的报告包（如实标 blocked）。"""
        from llm_chat_skill.core.subagents.agentkit.runtime import STATUS_BLOCKED, ReportPacket

        return ReportPacket(
            task_id=task_id,
            status=STATUS_BLOCKED,
            summary=task.error or "上游失败，未执行",
            findings=[],
            open_questions=[task.error] if task.error else [],
        )

    async def _run_one(self, task: SubAgentTask, *, on_event=None, session: Optional[CollaborationSession] = None) -> None:
        """跑单个子智能体（带超时保护）。"""
        task.status = STATUS_RUNNING
        task.started_at = time.time()
        task.progress = "启动"
        await self._emit(on_event, EV_SUBAGENT_SPAWNED, task)

        # 子智能体有自己的 agent 身份 —— 工具调用按它记账，
        # 将来还能按 agent 隔离工作区（见 core/exec_context.py）。
        # 用户/会话/执行 id 从父任务继承（asyncio 复制上下文）。
        try:
            from llm_chat_skill.core.runtime.exec_context import reset_exec_context, set_exec_context

            _exec_tokens = set_exec_context(agent_id=task.id)
        except Exception:
            _exec_tokens = ()

        # 本节点在自己的执行上下文里，深度 = 自己的层 + 1（docs/29 §5.1）。
        # 孩子在调 run_subagents 时算出来的就是"自己的下一层"，语义与 main 一致。
        depth_token = push_depth(task.depth + 1)
        # 岗位也要进上下文：子智能体派活时，`build_plan` 靠它做 child_roles 越权校验。
        # 不进上下文的话那道校验永远拿不到 parent_role，等于死代码。
        role_token = push_role(self._resolve_role(task.role).role_id)

        # 预算树：本节点如果被分配了额度，它的每步都要记到树上
        budget_node_obj = getattr(task, "_budget_node", None)
        budget_token = push_budget_node(budget_node_obj) if budget_node_obj is not None else None

        try:
            # 兼容承诺：旧调用方 monkeypatch 的 _execute 只接 (task, on_event)，
            # session=None 时不传这个 kwarg，保持原签名与行为（docs/25 §4.2）
            if session is None:
                await asyncio.wait_for(
                    self._execute(task, on_event=on_event),
                    timeout=self.timeout_s,
                )
            else:
                await asyncio.wait_for(
                    self._execute(task, on_event=on_event, session=session),
                    timeout=self.timeout_s,
                )
        except asyncio.TimeoutError:
            task.status = STATUS_TIMEOUT
            task.error = f"超过 {self.timeout_s:.0f}s 未完成"
            task.progress = "超时"
        except asyncio.CancelledError:
            task.status = STATUS_FAILED
            task.error = "被取消"
            raise
        except Exception as exc:
            task.status = STATUS_FAILED
            task.error = f"{type(exc).__name__}: {exc}"
            task.progress = "异常退出"
            self.logger.warning("SubAgent", f"{task.name} 失败: {exc}")
        finally:
            try:
                from llm_chat_skill.core.runtime.exec_context import reset_exec_context

                reset_exec_context(_exec_tokens)
            except Exception as exc:
                downgrade(exc, where='core/subagents.py')
            try:
                _current_depth.reset(depth_token)
            except (ValueError, RuntimeError) as exc:  # token 已用过/跨上下文，忽略
                downgrade(exc, where='core/subagents.py::depth')
            reset_role(role_token)
            if budget_token is not None:
                reset_budget_node(budget_token)
            task.finished_at = time.time()
            await self._emit(on_event, EV_SUBAGENT_DONE, task)

        # 返回给协作层的 payload（run_many 的调用方忽略返回值，run_plan 用它回灌）
        return {
            "status": task.status,
            "result": task.result,
            "error": task.error,
            "findings": [task.result] if task.result else [],
            "tool_calls": list(task.tool_calls),
            "values": {},
            # 收敛信息回传给协作层：黑板键之外还能解释"为什么停"
            "stop_reason": task.stop_reason,
            "steps": task.steps,
            "cycles": task.rounds,
            "checks": [dict(c) for c in task.checks],
            # 子树信息（docs/29 §7.1）：父节点据此判断"这结论是汇总来的还是自己编的"
            "delegated": bool(task.delegated),
            "children": list(getattr(task, "children_summary", []) or []),
            "self_patched": bool(getattr(task, "self_patched", False)),
        }

    async def _execute(self, task: SubAgentTask, *, on_event=None, session: Optional[CollaborationSession] = None) -> None:
        """子智能体主循环：规划 → 执行工具 → 多轮，直到完成或用尽轮次。"""
        from llm_chat_skill.agents.learning import LearningAgent
        from llm_chat_skill.agents.manager import ManagerAgent

        manager = ManagerAgent()
        learning = LearningAgent()

        # --- 岗位（角色）---
        # 角色决定它能用哪些工具、拿多少预算；未知角色退回"通才"。
        role = self._resolve_role(task.role)
        task.role = role.role_id

        # --- 预算账本（提前建：判据要知道"还剩多少步"）---
        # **角色说了算**（docs/28 D2）：旧代码取 min(池子上限, 角色预算)，
        # 把 implementer 的 60 步压成 2，岗位预算整体失效。
        # 现在池子只做"上限熔断"，不压角色。
        ledger = StepLedger.from_budget(role.budget)
        if self.max_steps and ledger.max_steps > self.max_steps:
            ledger.max_steps = self.max_steps
        # 树额度是**额外的上界**（docs/29 §6.4）：两者取小，
        # 并且每记一步都往树上记，父节点才知道这条链路一共花了多少。
        tree_node = current_budget_node()
        if tree_node is not None:
            room = tree_node.remaining()
            if room <= 0:
                # 树已经把这个节点划到了 0 步：**必须拒绝启动**，不能按角色预算照跑。
                # 否则"额度 0 但烧满 60 步"，预算树等于形同虚设，父账被透支。
                task.status = STATUS_FAILED
                task.stop_reason = "budget_exhausted"
                task.error = (
                    f"子树额度已用尽（quota={tree_node.quota}，used={tree_node.used}），未启动"
                )
                task.progress = "未启动：额度不足"
                self.logger.warning("SubAgent", f"{task.name} {task.error}")
                return
            if ledger.max_steps > 0:
                ledger.max_steps = min(ledger.max_steps, max(1, room))
            ledger.bind_tree(tree_node)

        # --- 该不该拆（docs/29 §4）---
        decision = self._assess_delegation(task, role, ledger)
        can_spawn = self._spawn_allowed(task, role) and decision.delegate
        blocked_tools = set() if can_spawn else {"run_subagents", "subagent_status"}
        # 「有权限」和「真派了」是两件事（docs/29 §7.2）：
        # 这里只记权限；`delegated` 只在真的有 children 时置真 ——
        # 否则一个有权但没拆的协调者会被防伪造校验判成"假成功"。
        task.can_delegate = can_spawn
        await self._emit_delegation(on_event, task, decision)

        allowed_tools = self._allowed_tools(role, blocked_tools)
        allowed_skills = list(role.skills) or None

        # --- 技能优先裁剪工具表 ---
        # 先按任务目标匹配技能，用技能声明的 required_tools 裁剪角色白名单，
        # 而不是把角色全量工具都塞进上下文。上下文更短，也避免工具漂移。
        allowed_tools, scoped_skills = self._skill_scoped_tools(
            task.goal, allowed_tools, allowed_skills
        )
        if scoped_skills:
            self.logger.info(
                "SubAgent",
                f"{task.name} 按技能裁剪工具: 命中 {scoped_skills} -> {len(allowed_tools)} 个工具",
            )

        findings: List[str] = []
        text_answer = ""
        goal_text = task.goal
        brief = getattr(task, "_brief", None)
        checks = list(getattr(brief, "checks", None) or [])

        policy = AttemptPolicy.from_config()
        if self.max_cycles_fuse:
            policy.max_cycles_fuse = min(policy.max_cycles_fuse, self.max_cycles_fuse)

        # L3 策略自评要额外一次 LLM 调用；默认关（成本/稳定性），
        # 关掉时退化成确定性规则：动作签名重复 → 判 stuck。
        judge = make_llm_judge(manager.think_json) if _llm_judge_enabled() else None

        async def _plan(cycle_no: int, _prev):
            """一个 cycle 的规划：装配上下文 + 把已有发现回灌。"""
            task.progress = f"第 {cycle_no} 轮规划"
            await self._emit(on_event, EV_SUBAGENT_PROGRESS, task)
            ledger.record_llm("planner")

            # 把已有发现拼进目标，让模型知道已经查到什么
            enriched = goal_text
            if findings:
                enriched = goal_text + "\n\n已完成的部分：\n" + "\n".join(findings)

            # **带用户画像** —— 用户的长期习惯必须影响子智能体怎么做事。
            # 不传的话，子智能体就是个"没人格的执行器"，
            # 和"结合使用者习惯"的定位不一致。
            profile_block = ""
            try:
                profile_block = manager.profile_block()
            except Exception:
                profile_block = ""

            # --- 上下文装配（docs/18 §4.3）---
            # 按角色与任务**装配**一块上下文（带来源、理由、预算、裁剪记录），
            # 并把工具表裁到角色白名单。失败不致命 —— 退回"无上下文块"，
            # 让子智能体至少还能拿到自己的目标。
            context_blocks: Optional[List[Dict[str, Any]]] = None
            try:
                bundle = self._build_context(
                    goal=enriched,
                    role=role,
                    agent_id=task.id,
                    allowed_tools=allowed_tools,
                    allowed_skills=allowed_skills,
                    profile_block=profile_block,
                    blackboard=session.blackboard if session else None,
                    inputs=list(getattr(brief, "inputs", None) or []) if brief else None,
                )
                context_blocks = [b.to_dict() for b in bundle.blocks]
                task.context_chars = bundle.total_chars
                task.context_dropped = len(bundle.dropped)
            except Exception as exc:
                self.logger.warning(
                    "SubAgent", f"{task.name} 上下文装配失败（继续执行）: {exc}"
                )

            return await manager.plan(
                enriched,
                get_current_context(),
                profile_block=profile_block,
                allowed_tools=allowed_tools,
                allowed_skills=allowed_skills,
                context_blocks=context_blocks,
            )

        async def _run(plan) -> Dict[str, Any]:
            """一个 cycle 的执行：过滤越权工具 → 转 ToolTask → 跑 DAG。"""
            nonlocal text_answer
            tasks = list(getattr(plan, "tool_tasks", []) or [])
            if getattr(plan, "decision_request", None):
                return {}
            if (
                not tasks and not checks and not findings and not text_answer
                and (getattr(plan, "intent_slots", None) or {}).get("mode") == "text"
                and getattr(plan, "intent", None) == "task"
                and ledger.can_start(tools=False)
            ):
                # 纯文本任务无需 DAG，但必须实际产出答案，不能拿计划说明充当回执。
                ledger.record_llm("subagent_answer")
                task.progress = "正在生成子任务结论"
                await self._emit(on_event, EV_SUBAGENT_PROGRESS, task)
                reply = await manager.llm.chat([
                    {"role": "system", "content": (
                        "只完成分配给你的目标，遵守范围与格式。只依据任务提供的信息独立给出可核对的结果，保留必要的单位与限制。"
                        "不调用工具，不假装执行动作。信息不足或需要工具时只回复 NO_RESULT。"
                    )},
                    {"role": "user", "content": goal_text},
                ], temperature=0)
                if isinstance(reply, str) and reply.strip() and reply.strip() != "NO_RESULT":
                    text_answer = reply.strip()
                return {}
            # 过滤越权/递归工具
            tasks = [t for t in tasks if (t or {}).get("type") not in blocked_tools]
            if not tasks:
                return {}

            task.progress = f"第 {task.rounds or 1} 轮执行 {len(tasks)} 个工具"
            await self._emit(on_event, EV_SUBAGENT_PROGRESS, task)

            # **必须转成 ToolTask**：`plan.tool_tasks` 是 dict，
            # 而 `execute_dag()` 要的是 ToolTask 对象。
            # 传错会报 `'dict' object has no attribute 'id'` —— 实机踩过。
            from llm_chat_skill.agents.learning import ToolTask

            planned: List[ToolTask] = []
            for i, t in enumerate(tasks):
                if not isinstance(t, dict):
                    continue
                planned.append(ToolTask(
                    id=str(t.get("id") or f"t{i + 1}"),
                    type=str(t.get("type") or ""),
                    params=t.get("params") or {},
                    depends_on=list(t.get("depends_on") or []),
                    retry=int(t.get("retry", 0) or 0),
                    timeout_s=int(t.get("timeout_s", 30) or 30),
                    fallback_to=t.get("fallback_to"),
                ))
            if not planned:
                return {}

            before = ledger.tool_steps
            with use_ledger(ledger):
                results = await learning.execute_dag(planned)
            billed = ledger.tool_steps != before

            for tid, res in (results or {}).items():
                ttype = next(
                    (t.get("type") for t in tasks if (t or {}).get("id") == tid), tid
                )
                if ttype and ttype not in task.tool_calls:
                    task.tool_calls.append(ttype)
                ok = bool(getattr(res, "success", False))
                attempts = (getattr(res, "meta", None) or {}).get("attempts", 1)
                if not billed and ledger.can_start() and attempts:
                    ledger.record_tool(
                        str(ttype or tid), ok=ok,
                        detail="" if ok else str(getattr(res, "error", ""))[:120],
                    )
                # 子树的账（docs/29 §7.1）：派过谁、谁失败，必须落在父节点上，
                # 否则 `_to_packet` 无从判断"这结论是汇总来的还是编的"。
                # **不看 ok**：全部子任务都失败时 ok=False，但"派过、且都挂了"
                # 恰恰是父节点最需要看见的信息 —— 丢掉它等于把失败洗成"没派"。
                data = getattr(res, "data", None)
                if isinstance(data, dict):
                    kids = data.get("children")
                    if isinstance(kids, list):
                        for kid in kids:
                            if isinstance(kid, dict) and kid not in task.children_summary:
                                task.children_summary.append(kid)
                                task.delegated = True
                    if data.get("self_patched"):
                        task.self_patched = True
                    # 调过派活工具**且真的执行了**（有 data）= 它声称派了活。
                    # children 若仍为空，交给 `_to_packet` 判"假成功"。
                    if str(ttype or "") == "run_subagents":
                        task.delegated = True
                if ok:
                    findings.append(self._summarize_result(ttype, res))
            return results or {}

        patch_tried = {"done": False}

        def _fallback(_results, plan) -> bool:
            """没有断言时的旧语义（保持兼容，也让 legacy 开关可回退）。

            没有动作时结束循环，收尾阶段还会核实是否真的产出了结论。
            有断言时这条不参与（L1 说了算）。

            多一条（docs/29 §8.1 走向 b / K4）：有子任务失败、自己还剩步数，
            先别交差 —— 给它**一次**补做的机会；补不动了再如实上报。
            """
            if not getattr(plan, "tool_tasks", None):
                return True
            if not findings:
                return False
            if (
                not patch_tried["done"]
                and _failed_children(task)
                and ledger.steps_remaining() > self._min_child_steps()
            ):
                patch_tried["done"] = True
                task.self_patched = True
                task.progress = "有子任务没成，尝试自己补做"
                return False
            return True

        outcome = await run_attempt(
            goal=goal_text,
            plan_fn=_plan,
            execute_fn=_run,
            checks=checks,
            ledger=ledger,
            policy=policy,
            judge=judge,
            fallback_accepted=_fallback,
        )

        task.steps = ledger.steps_used
        task.rounds = outcome.cycles
        task.stop_reason = outcome.stop_reason
        task.checks = [c.to_dict() for c in outcome.checks]
        if outcome.status == "ok" and not (text_answer or findings or task.checks):
            task.status = STATUS_FAILED
            task.stop_reason = "cannot"
            task.error = "子任务没有返回可用结论"
            task.result = task.error
            task.progress = "未交付结果"
            return
        task.result = text_answer or self._compose(findings) or _reason_line(outcome)
        if outcome.status == "ok":
            task.status = STATUS_DONE
            task.progress = "已完成"
        elif outcome.status == "partial":
            task.status = STATUS_PARTIAL
        else:
            task.status = STATUS_FAILED
            task.error = _failure_note(outcome)

    # ===== 内部 =====

    async def _emit(self, on_event, event: str, task: SubAgentTask) -> None:
        if not on_event:
            return
        try:
            await on_event(event, task.to_dict())
        except Exception as exc:
            downgrade(exc, where='core/subagents.py')
    @staticmethod
    def _action_signature(tasks: List[Dict[str, Any]]) -> str:
        """动作签名：工具名 + 参数（排序后），用来判断是不是在重复同一件事。"""
        import json

        parts = []
        for t in tasks:
            if not isinstance(t, dict):
                continue
            parts.append(
                f"{t.get('type')}::{json.dumps(t.get('params') or {}, sort_keys=True, ensure_ascii=False)}"
            )
        return "|".join(sorted(parts))

    @staticmethod
    def _summarize_result(tool: str, result) -> str:
        """把工具结果压成一行结论（子智能体只回结论，不回原始数据）。"""
        data = getattr(result, "data", None)
        try:
            import json

            blob = json.dumps(data, ensure_ascii=False)
        except Exception:
            blob = str(data)
        if len(blob) > 500:
            blob = blob[:500] + "…"
        return f"- {tool}: {blob}"

    @staticmethod
    def _compose(findings: List[str]) -> str:
        if not findings:
            return ""
        return "查到的事实：\n" + "\n".join(findings)


# ===== 全局单例（主智能体用） =====

_pool: Optional[SubAgentPool] = None


def get_subagent_pool() -> SubAgentPool:
    """全局池（主智能体用）。

    参数**自己从配置读**，不依赖构造默认值：`tools/builtin.py` 注册工具时
    也会刷一遍配置，但那是"注册顺序恰好对"才生效。池子自己读一次，
    两道保险 —— 否则 `subagent_max_depth` 改了却不生效（这次差点踩到）。
    """
    global _pool
    if _pool is None:
        kwargs: Dict[str, Any] = {}
        try:
            from llm_chat_skill.infra.config import config

            kwargs = {
                "max_concurrent": int(config.subagent_max_concurrent),
                "max_depth": int(config.subagent_max_depth),
                "timeout_s": float(config.subagent_timeout_s),
                "max_steps": int(config.subagent_max_steps),
                "max_cycles_fuse": int(config.subagent_max_cycles_fuse),
            }
        except (ImportError, AttributeError, TypeError, ValueError):
            # 干净环境（demo / 单测）：用模块默认值，行为可预期
            kwargs = {}
        _pool = SubAgentPool(**kwargs)
    return _pool


def reset_subagent_pool() -> None:
    global _pool
    _pool = None
