"""ManagerAgent 的共享上下文与小工具。

`ContextVar` / feature flag 放在这里而不是 `agents/manager.py`：
mixin 模块也要用它们，反向 import `manager.py` 会成环。

`agents/manager.py` 仍 re-export 这些名字，外部 import 路径保持不变
（如 `from agents.manager import _plan_allowed_tools`）。
"""
from typing import Any, Dict, List, Optional
from contextvars import ContextVar

from llm_chat_skill.core.intents.intent_labels import IntentLabel
from llm_chat_skill.core.intents.llm_judge import IntentDecision

#: 当前这一轮正在规划的输入（用于技能召回）。
#:
#: 为什么用 contextvar 而不是实例属性：`system_prompt()` 是基类 `think()`
#: 回调的，拿不到入参；而 `ManagerAgent` 是**每个 session 一个实例**，
#: 同一 session 并发两个请求时实例属性会串。
_current_planning_input: ContextVar[str] = ContextVar(
    "dsh_manager_planning_input", default=""
)

#: 本次规划的**工具白名单**（None = 不限制）。
#:
#: 子智能体按角色裁剪工具后传进来 —— planner 的 schema 枚举、
#: 工具签名清单、未知工具过滤都要跟着变。
#:
#: 用 contextvar 而不是实例属性：ManagerAgent 是每 session 一个实例，
#: 同 session 并发两个请求时实例属性会串。
_plan_allowed_tools: ContextVar[Optional[List[str]]] = ContextVar(
    "dsh_manager_allowed_tools", default=None
)
_plan_allowed_skills: ContextVar[Optional[List[str]]] = ContextVar(
    "dsh_manager_allowed_skills", default=None
)
#: 本次规划使用的**上下文块**（来自 ContextBundle）。
#: 给了就用它替代"主对话全量历史"。
_plan_context_blocks: ContextVar[Optional[List[Dict[str, Any]]]] = ContextVar(
    "dsh_manager_context_blocks", default=None
)


# Feature Flag
def _semantic_memory_enabled() -> bool:
    try:
        from llm_chat_skill.infra.config import config
        return bool(config.semantic_memory_enabled)
    except Exception:
        return False


def _l1_enabled() -> bool:
    """L1 判别层是否启用(默认启用)。"""
    try:
        from llm_chat_skill.infra.config import config
        return bool(getattr(config, "intent_l1_enabled", True))
    except Exception:
        return True


def _l1_threshold() -> float:
    """L1 定案所需的最低置信度(默认 0.75)。"""
    try:
        from llm_chat_skill.infra.config import config
        return float(getattr(config, "intent_l1_threshold", 0.75))
    except Exception:
        return 0.75


def decision_is_clarify(decision: Optional[IntentDecision]) -> bool:
    """L1 是否判为"意图不明"。

    只有 L1 明确说了 clarify,规划层又拿不出任何动作时,才值得追问一句 ——
    别的标签(比如低置信的 chitchat)直接答更合适,不该把用户问懵。
    """
    return decision is not None and decision.label is IntentLabel.CLARIFY


# ===== 指代型提问标记 =====
# 出现这些词时,才去检索本会话历史 —— 避免每次都注入噪声
_REFERENTIAL_MARKERS = [
    "上次", "上次那个", "之前", "先前", "刚才", "刚刚", "刚说",
    "那个", "这个", "前面", "方才", "以往", "之前提到",
]


def _has_referential_marker(text: str) -> bool:
    return any(marker in text for marker in _REFERENTIAL_MARKERS)
