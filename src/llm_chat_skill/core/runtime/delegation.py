"""委派判据 —— 这个任务该不该拆出去做（docs/29 §4）。

## 为什么要一个独立模块

用户的要求是"**看任务的复杂程度**决定要不要委派"。这句话落到代码上是两个
反向的失败模式：

- 该拆的没拆 → 一个节点硬扛三类活，上下文爆炸、预算撞墙；
- 不该拆的拆了 → 多两轮上下文交接、多两次 LLM 规划，小任务被拖慢三倍。

所以判据必须是**双向**的，而且必须**可测**。这里做成纯函数：
不调 LLM、不读配置、不做 IO。判据错了能复现，不靠"看日志感觉一下"。

## 两级结构：硬否决 + 打分

- **硬否决**（V1~V5）：命中任一直接不派，没得商量。包括"没有委派授权"、
  "深度到顶"、"预算不够铺开"、"树已满"、"上级标了原子任务"。
  这几条不是"扣分项"—— 它们是物理约束，扣到负分也没意义。
- **打分**：七项特征加权，`score >= threshold` 才派。强串行和单一目标会**减分**，
  这是"不该拆时不拆"的落点。

## 模型只有提议权

`facts["llm_proposal"]` 最多让分数 +1（且要 `llm_hint_enabled`），
**一条硬否决都绕不过**。这和 `docs/28` 把"模型自评"降级成 L3 默认关是同一个判断：
模型在"要不要拆"上同样偏乐观，判断权必须在确定性规则手里。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ===== 委派形态 =====
KIND_PARALLEL = "parallel"      # 拆成几块并行做
KIND_SPECIALIST = "specialist"  # 拆给不同岗位（检索 / 实现 / 审查）
KIND_SUPERVISE = "supervise"    # 派一个协调者出去统筹（多道工序、需要盯着）
KIND_NONE = "none"

#: 硬否决代码（进事件，便于统计"为什么这个任务没拆"）
VETO_NO_CAPABILITY = "no_capability"
VETO_DEPTH_LIMIT = "depth_limit"
VETO_BUDGET_FLOOR = "budget_floor"
VETO_TREE_FULL = "tree_full"
VETO_MARKED_ATOMIC = "marked_atomic"

# ===== 特征词表 =====
#
# 这些是**缺省**抽取方式（`facts` 没给时用）。规划层若能直接给出
# `parallel_items` / `capability_kinds`，精度会高得多 —— 正则只是兜底。
_PARALLEL_MARKERS: Tuple[str, ...] = (
    "分别", "各自", "同时", "并行", "另外还要", "并且还要", "以及还要", "都要",
)
_SERIAL_MARKERS: Tuple[str, ...] = ("先", "再", "然后", "最后", "接着")
#: 协调者标记：出现这些说明"不是三件事，是一件大事的多道工序，得有人盯着"
_SUPERVISE_MARKERS: Tuple[str, ...] = (
    "搞定", "从头到尾", "全权", "负责到底", "统筹", "安排人", "分工",
    "协调", "直接验收", "跑通整个", "整体交付",
)
#: 验收/复核类字样 —— 多产物 + 这些词 = 需要统一验收
_REVIEW_MARKERS: Tuple[str, ...] = ("验收", "复核", "检查", "审查", "核对", "评审", "对比")
#: 范围词：出现这些说明"这块面不小"，是"该有人统筹"的弱信号
_SCOPE_MARKERS: Tuple[str, ...] = (
    "方案", "系统", "整个", "全流程", "模块", "项目", "架构", "流程", "链路",
)

#: 岗位能力关键词（粗判"这件活是不是需要不同的人"）
_CAP_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "检索": ("查", "搜索", "检索", "调研", "找", "资料", "文献", "来源", "政策"),
    "实现": ("写代码", "实现", "开发", "改代码", "修复", "跑通", "脚本", "函数", "接口", "造一个"),
    "审查": ("审查", "验收", "检查", "复核", "核对", "评审", "对比", "评估"),
    "汇报": ("报告", "汇总", "整理成", "文档", "说明书", "总结", "写一份"),
}

#: 有序列表项：`1.` / `1、` / `1)` / `-` / `*` / `•` 开头
_ITEM_PATTERN = re.compile(r"^\s*(?:\d+[.、)]|[-*•])\s+", re.M)


@dataclass(frozen=True)
class DelegationPolicy:
    """判据参数。全部可配，但**不在这里读配置** —— 由调用方传。"""

    #: 达到这个分数才派
    score_threshold: int = 3
    #: 灰区宽度：`[threshold - margin, threshold)` 之间允许 LLM 提议加 1 分。
    #: 默认 0 = 没有灰区（docs/29 K3）。
    score_margin: int = 0
    #: 单个子任务最少要多少步才值得派（不够就自己按优先级做一块）
    min_child_steps: int = 15
    #: 单层最多几个孩子
    max_fanout: int = 4
    #: 树节点总数上限（与 config.subagent_max_tree_nodes 对齐，调用方传）
    max_tree_nodes: int = 12
    #: 是否允许规划层"提议"（默认关）
    llm_hint_enabled: bool = False

    @classmethod
    def from_config(cls) -> "DelegationPolicy":
        """从配置读（配置不可用时回默认值）。"""
        try:
            from llm_chat_skill.infra.config import config

            get = lambda n, d: getattr(config, n, d)  # noqa: E731
            return cls(
                score_threshold=int(get("delegation_score_threshold", 3) or 3),
                score_margin=int(get("delegation_score_margin", 0) or 0),
                min_child_steps=int(get("delegation_min_child_steps", 15) or 15),
                max_fanout=int(get("delegation_max_fanout", 4) or 4),
                max_tree_nodes=int(get("subagent_max_tree_nodes", 12) or 12),
                llm_hint_enabled=bool(get("convergence_llm_judge_enabled", False)),
            )
        except (ImportError, AttributeError, TypeError, ValueError):
            return cls()


@dataclass(frozen=True)
class DelegationDecision:
    """判据结论。"""

    delegate: bool
    kind: str = KIND_NONE
    score: int = 0
    #: 人话理由（否决时写清是哪条硬否决）
    reason: str = ""
    #: 硬否决代码；空 = 不是硬否决否决的（可能是分数不够）
    vetoed_by: str = ""
    #: 建议的子任务（留空：真正的拆分要规划层来做，这里不越权）
    suggested: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "delegate": self.delegate,
            "kind": self.kind,
            "score": self.score,
            "reason": self.reason,
            "vetoed_by": self.vetoed_by,
        }


# ===== 特征抽取（缺省实现，facts 优先） =====


def _parallel_items(goal: str, facts: Dict[str, Any]) -> List[str]:
    """并列交付物。`facts["parallel_items"]` 优先，否则数有序列表项。"""
    given = facts.get("parallel_items")
    if isinstance(given, (list, tuple)):
        return [str(x) for x in given if str(x or "").strip()]
    items = _ITEM_PATTERN.findall(goal)
    if len(items) >= 2:
        return [str(i) for i in items]
    # 没有列表但有"分别/各自/同时"这类标记，说明也是在讲多件事
    if any(m in goal for m in _PARALLEL_MARKERS) and len(goal) >= 20:
        return ["(并列项)", "(并列项)"]
    return []


def _capability_kinds(goal: str, facts: Dict[str, Any]) -> List[str]:
    """这件活需要几类岗位。抽不到就返回空 —— **不惩罚**（抽不到 ≠ 不需要）。"""
    given = facts.get("capability_kinds")
    if isinstance(given, (list, tuple)):
        return sorted({str(k) for k in given if str(k or "").strip()})
    hits: List[str] = []
    for name, words in _CAP_KEYWORDS.items():
        if any(w in goal for w in words):
            hits.append(name)
    return hits


def _serial_chain(goal: str, facts: Dict[str, Any]) -> bool:
    """强串行？`facts["serial_chain"]` 优先，否则数"先/再/然后"。"""
    given = facts.get("serial_chain")
    if isinstance(given, bool):
        return given
    return sum(1 for m in _SERIAL_MARKERS if m in goal) >= 3


def _is_supervisor_task(goal: str) -> bool:
    """是不是"一件大事，要有人统筹"（强信号）。

    和 `_needs_unified_review` 的区别：后者只说明"多个产物要一起验收"，
    前者说明"任务本身就该派个协调者出去"。
    """
    return any(m in goal for m in _SUPERVISE_MARKERS)


def _needs_unified_review(goal: str) -> bool:
    """多产物需不需要统一验收（弱信号）。"""
    return any(m in goal for m in _REVIEW_MARKERS)


def _wide_scope(goal: str) -> bool:
    """涉及面是不是比较广（"方案/系统/全流程"这类范围词）。"""
    return any(m in goal for m in _SCOPE_MARKERS)


def _is_single_object(goal: str) -> bool:
    """目标单一：没有并列标记、没有列表项、也不长。

    `_is_supervisor_task` 为真时**不算单一** —— "把这个从头到尾搞定"读起来
    是一个目标，但它是一件大事，不是一件小事。
    """
    if _is_supervisor_task(goal):
        return False
    if any(m in goal for m in _PARALLEL_MARKERS):
        return False
    if _ITEM_PATTERN.search(goal):
        return False
    return len(goal) < 30


def _decide_kind(
    goal: str,
    items: Sequence[str],
    kinds: Sequence[str],
    facts: Dict[str, Any],
) -> str:
    """派的话，派成什么样。

    `supervise` 优先：需要统筹时，正确的动作不是 main 直接派几个 worker，
    而是**派一个协调者出去**由它去拆 —— 这正是用户说的"具有规划能力的
    子智能体，再分配给专门执行的智能体"。
    """
    if _is_supervisor_task(goal):
        return KIND_SUPERVISE
    if len(items) >= 2 and not facts.get("has_dependencies", False):
        return KIND_PARALLEL
    if len(kinds) >= 2:
        return KIND_SPECIALIST
    if _needs_unified_review(goal):
        return KIND_SUPERVISE
    return KIND_NONE


# ===== 主函数 =====


def assess(
    *,
    goal: str,
    role: Any,
    depth: int,
    max_depth: int,
    remaining_steps: int,
    tree_nodes: int,
    policy: Optional[DelegationPolicy] = None,
    facts: Optional[Dict[str, Any]] = None,
) -> DelegationDecision:
    """这个任务该不该拆出去（docs/29 §4）。

    Args:
        goal: 任务目标
        role: 角色画像（鸭子类型，只用 `can_delegate` / `budget.max_steps`）
        depth: 当前层号
        max_depth: 深度上限
        remaining_steps: 本节点还剩多少步
        tree_nodes: 委派树已有多少节点
        policy: 判据参数（None = 默认）
        facts: 规划层给的特征（可选，见 `docs/29` §4.1 表）

    Returns:
        `DelegationDecision`。**永不抛异常** —— 判据挂了只会让任务"不拆"，
        不该让整个任务失败。
    """
    policy = policy or DelegationPolicy()
    facts = dict(facts or {})
    text = str(goal or "")
    remaining = int(remaining_steps or 0)

    # --- 硬否决（V1~V5，顺序即优先级）---
    if not bool(getattr(role, "can_delegate", False)):
        return DelegationDecision(False, KIND_NONE, 0, "这个岗位没有委派授权", VETO_NO_CAPABILITY)

    if int(depth or 0) >= int(max_depth or 0):
        return DelegationDecision(
            False, KIND_NONE, 0, f"已到深度上限（{depth}/{max_depth}）", VETO_DEPTH_LIMIT
        )

    floor = max(1, int(policy.min_child_steps)) * 2
    if remaining < floor:
        return DelegationDecision(
            False, KIND_NONE, 0,
            f"剩余 {remaining} 步不够铺开（至少要 {floor} 步，每块 {policy.min_child_steps}）",
            VETO_BUDGET_FLOOR,
        )

    if int(tree_nodes or 0) >= int(policy.max_tree_nodes or 0):
        return DelegationDecision(
            False, KIND_NONE, 0,
            f"委派树已满（{tree_nodes}/{policy.max_tree_nodes} 个节点）",
            VETO_TREE_FULL,
        )

    if facts.get("marked_atomic"):
        return DelegationDecision(False, KIND_NONE, 0, "上级已标注这是原子任务", VETO_MARKED_ATOMIC)

    # --- 打分 ---
    items = _parallel_items(text, facts)
    kinds = _capability_kinds(text, facts)
    serial = _serial_chain(text, facts)
    score = 0
    why: List[str] = []

    if len(items) >= 2:
        score += 2
        why.append(f"有 {len(items)} 个并列交付物")
    if len(kinds) >= 2:
        score += 2
        why.append(f"需要 {len(kinds)} 类岗位（{'/'.join(kinds)}）")
    if len(items) >= 2 and not facts.get("has_dependencies", False):
        score += 1
        why.append("并列项之间没有依赖，可并行")
    estimated = facts.get("estimated_steps")
    try:
        cap = int(getattr(getattr(role, "budget", None), "max_steps", 30) or 30)
    except (TypeError, ValueError):
        cap = 30
    if estimated and int(estimated) > cap * 0.6:
        score += 1
        why.append(f"预计 {estimated} 步，超过本岗位预算的 60%")
    if _is_supervisor_task(text):
        score += 2
        why.append("任务本身就需要统筹（不是几件小事，是一件大事）")
    elif _needs_unified_review(text) and len(items) >= 2:
        score += 1
        why.append("多个产物需要统一验收")
    if _wide_scope(text):
        score += 1
        why.append("涉及面较广")
    if serial:
        score -= 2
        why.append("强串行（先→再→然后），拆开交接成本更高")
    if _is_single_object(text):
        score -= 1
        why.append("目标单一")

    # --- 灰区：模型只有提议权（+1），绕不过上面的硬否决 ---
    margin = max(0, int(policy.score_margin))
    threshold = int(policy.score_threshold)
    if (
        policy.llm_hint_enabled
        and bool(facts.get("llm_proposal"))
        and threshold - margin <= score < threshold
    ):
        score += 1
        why.append("规划层建议派（灰区，+1）")

    if score < threshold:
        return DelegationDecision(
            False, KIND_NONE, score,
            "；".join(why) or "复杂度不足，自己干更划算",
            "",
        )

    return DelegationDecision(
        True,
        _decide_kind(text, items, kinds, facts),
        score,
        "；".join(why),
        "",
    )
