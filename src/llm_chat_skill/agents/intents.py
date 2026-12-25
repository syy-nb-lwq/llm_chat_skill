"""意图判别层 —— L0 结构守卫 + L1 闭集分类 + 标签→PlanResult 映射。

## 为什么从 ManagerAgent 里拆出来

`plan()` 原本把三件事串在一个函数里：结构守卫、L1 分类、L2 规划。
前两件是**判别**（"这是什么意图"），第三件是**规划**（"该怎么做"）。
判别层不需要 skill_store / memory_store / contextvar，完全可以独立测：

- 给一句输入，断言判成哪个 `IntentLabel`；
- 给一个标签，断言翻成什么 `PlanResult`；

不用构造整个 ManagerAgent（它带 5 个 store 依赖）。

`ManagerAgent.plan()` 现在只做编排：依次调这三个函数，决定何时往下走。

## 分层不变式（与 ARCHITECTURE.md 一致）

- **L0 结构守卫**：只判"不需理解语义就能确定"的事（空输入）。
  **没有任何"猜用户怎么说"的规则** —— 真机基线 94.7%（规则+LLM）vs 97.7%（只有 LLM）。
- **L1 闭集分类**：意图的**唯一裁决者**，6 个标签，带置信度。
- **L2 规划**：只输出"怎么做"，**不再输出意图**。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.core.intents.intent_labels import IntentLabel
from llm_chat_skill.core.intents.llm_judge import IntentDecision
from llm_chat_skill.core.policy.exception_policy import downgrade

# 从 manager 导入类型与 enum，避免循环定义
from llm_chat_skill.agents.manager_types import IntentType, PlanResult


#: L1 标签 → PlanResult.intent 的唯一映射。
#:
#: 两套枚举的字符串值不同（`IntentLabel.MANAGE = "manage"`、
#: `IntentType.MANAGER = "manager"`），所以任何地方都不能直接取 `.value`
#: 当 intent 用 —— 必须经过 `intent_type_for_label()`。
_LABEL_TO_INTENT = {
    IntentLabel.CHITCHAT: IntentType.CHITCHAT,
    IntentLabel.TASK: IntentType.TASK,
    IntentLabel.TEACH: IntentType.TEACH,
    IntentLabel.MANAGE: IntentType.MANAGER,
    IntentLabel.RETRY: IntentType.RETRY,
    IntentLabel.CLARIFY: IntentType.CLARIFY,
}


def intent_type_for_label(label: Optional[IntentLabel]) -> str:
    """把 L1 标签翻成 `PlanResult.intent`（未知标签退回 TASK）。"""
    return _LABEL_TO_INTENT.get(label, IntentType.TASK)


def plan_from_label(
    label: IntentLabel,
    *,
    detail: str = "",
    context: Optional[Context] = None,
    layer: str = "L1",
    confidence: float = 0.0,
    slots: Optional[Dict[str, Any]] = None,
) -> Optional[PlanResult]:
    """把一个意图标签翻成 PlanResult。

    返回 None 表示"这个标签不能直接定案，需要继续往下走 L2"。
    """
    if label is IntentLabel.CHITCHAT:
        return PlanResult(
            intent=IntentType.CHITCHAT,
            intent_detail=detail,
            selected_skill=None,
            tool_tasks=[],
            intent_layer=layer,
            intent_confidence=confidence,
            intent_slots=dict(slots or {}),
        )

    if label is IntentLabel.TEACH:
        return PlanResult(
            intent=IntentType.TEACH,
            intent_detail=detail,
            selected_skill=None,
            tool_tasks=[],
            intent_layer=layer,
            intent_confidence=confidence,
            intent_slots=dict(slots or {}),
        )

    if label is IntentLabel.MANAGE:
        return PlanResult(
            intent=IntentType.MANAGER,
            intent_detail=detail or "技能管理操作",
            selected_skill=None,
            tool_tasks=[],
            need_llm=False,
            intent_layer=layer,
            intent_confidence=confidence,
            intent_slots=dict(slots or {}),
        )

    if label is IntentLabel.RETRY:
        # 重试需要上一轮的执行记录；没有上下文就不能重试
        if not context or len(context) == 0:
            return PlanResult(
                intent=IntentType.TASK,
                intent_detail="重试需要上下文,但没有历史记录",
                selected_skill=None,
                is_retry=True,
                tool_tasks=[],
                need_llm=False,
                intent_layer=layer,
                intent_confidence=confidence,
            )
        return PlanResult(
            intent=IntentType.RETRY,
            intent_detail=detail,
            selected_skill=None,
            is_retry=True,
            need_llm=True,  # 需要 LLM 取上次的 tool_tasks
            intent_layer=layer,
            intent_confidence=confidence,
            intent_slots=dict(slots or {}),
        )

    if label is IntentLabel.CLARIFY:
        # L1 判为"意图不明"且置信度够高 → 直接进 L3 澄清。
        # 置信度不够时由调用方降级到 L2 兜底(见 ManagerAgent.plan()).
        return PlanResult(
            intent=IntentType.CLARIFY,
            intent_detail=detail or "意图不明,需要澄清",
            selected_skill=None,
            tool_tasks=[],
            need_llm=False,
            intent_layer=layer,
            intent_confidence=confidence,
            intent_slots=dict(slots or {}),
        )

    # TASK:交给 L2 规划层
    return None


def is_history_question(user_input: str) -> bool:
    """历史回忆不能作为重放上一轮操作的依据。"""
    return bool(re.search(
        r"(?:有没有|是否|曾经|之前|刚才|刚刚|上次|对话里).{0,20}(?:说过|提过|告诉过|说了|说的|提到|是什么|是多少)|"
        r"(?:我|你)(?:有没有|是否)?(?:告诉过|提过|说过)", user_input or "",
    ))


def requires_planning(user_input: str, operation: Optional[str]) -> bool:
    """L1 高置信 text 的保守检查。只决定是否需要规划，不授予工具权限。"""
    # “不要联网、不要写文件”是限制，不能因此给纯计算任务装入整套工具。
    actions = re.sub(
        r"(?:无需|不用|不要|禁止|不必|不得|不允许|不)"
        r"(?:联网(?:或|和|、|并))?(?:联网|(?:调用|使用)(?:任何)?工具|"
        r"(?:生成|创建|写入?|读写|保存|输出|产生|导出)(?:(?:或|和|、)(?:生成|创建|写入?|保存|导出))*"
        r"(?:任何|新|任何新)?(?:产物)?文件)(?=$|不|[，。；、！,.!;\s])",
        "", user_input,
    )
    # 有明确的语言任务时，引用部分是待处理的材料。保留引号外的并列动作。
    if operation in ("transform", "explain"):
        actions = re.sub(r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"|《[^》]*》', " ", actions)
    if needs_task_plan(actions) or re.search(
        r"附件|下载|导出|工作区|联网|搜索|子助手|子智能体|委派|记住|忘掉|发送|上传|发布|"
        r"保存|生成视频|生成图片|[a-zA-Z0-9_-]+\.(?:csv|xlsx?|docx?|pdf|py|txt|md)\b",
        actions, re.I,
    ):
        return True
    if operation in ("explain", "transform"):
        return bool(re.search(
            r"读取|打开|删除|写入|修改文件|创建文件|调用|启用|停用|运行|执行|调取|实时|最新|"
            r"列出.{0,8}(?:技能|工具)|(?:查|搜)一下", actions,
        ))
    return bool(re.search(r"文件|执行|运行|技能|工具|脚本", actions))


def needs_task_plan(user_input: str) -> bool:
    """L1 误判成 retry 的明确写/改文件请求 —— 应交给 L2 重新规划。

    实机（2026-12-24 L1-21）：「把这个对比写成 markdown 表格存到工作区」
    被判 retry，走了 no_retry_history，任务直接没做。
    """
    text = (user_input or "").strip()
    if not text:
        return False
    import re as _re

    return bool(_re.search(
        r"(?:写成|写进|写到|存入|存成|存到|保存|生成|放到|导出|整理成|换成|改成)"
        r".{0,24}(?:文件|表格|markdown|md|文档|csv|xlsx|txt|工作区|目录|[A-Za-z0-9_\-]+\.\w+)",
        text,
        _re.IGNORECASE,
    ))


async def classify_l1(
    classifier,
    user_input: str,
    context: Optional[Context],
    *,
    enabled: bool,
    logger,
) -> Optional[IntentDecision]:
    """调用 L1 闭集分类器。失败返回 None（由调用方降级到 L2）。"""
    if not enabled:
        return None
    try:
        recent = recent_turns(context, limit=2)
        if recent and recent[-1] == {"role": "user", "content": user_input.strip()[:500]}:
            recent.pop()  # 当前输入会单独发送，不能被误当成上轮历史
        return await classifier.classify(user_input, recent_turns=recent)
    except Exception as exc:
        logger.warning("Manager", f"L1 分类失败: {exc}")
        downgrade(exc, where="agents/intents.py::classify_l1")
        return None


#: 「这件事已经做完了」这类**状态断言**的说法。
#:
#: 为什么要单独识别：实机踩过一次（2026-12-02 20:46）。用户说
#: 「所有的代码都完成了」，而同一会话一分钟前 agent 自己刚说「`core/`、`tools/`
#: 仍是空的」。这句话被 L1 判成 chitchat（0.70）→ 不进 L2 → 零工具调用 →
#: agent 直接回「收到，代码已全部完成」。**只要一句话不像命令，就完全放弃核实。**
_STATE_CLAIM_PATTERNS = (
    r"(都|已经|全部|全都)?(做|写|改|加|弄|装)(完|好|上)(了|啦|吧)?",
    r"(已经|全部|都)?完成(了|啦)?",
    r"已经(存在|有了|删|清理|跑通|通过|可用)",
    r"(删|清理)(掉|除)(了|啦)",
    r"(不存在|没有了|都没有|全空|还是空|空的)",
    r"\b(done|completed|finished|already exists|does not exist)\b",
)

#: 祈使句标志 —— 「帮我完成这个」是任务，不是断言
_IMPERATIVE_MARKERS = ("帮我", "请你", "麻烦", "给我", "替我", "能不能", "可以帮", "再帮我")


def looks_like_state_claim(text: str) -> bool:
    """这句话是不是在**陈述某件工作的状态**（而不是在下命令）。

    只做"要不要去核实"的判断，不判断真假 —— 真假由工具结果说了算。
    """
    import re

    raw = (text or "").strip()
    if not raw:
        return False
    if any(m in raw for m in _IMPERATIVE_MARKERS):
        return False        # 「帮我把它完成」是在派活，不是在断言
    return any(re.search(p, raw, re.I) for p in _STATE_CLAIM_PATTERNS)


#: 追加给规划层的强约束：有断言就必须先核实
VERIFY_CONSTRAINT_BLOCK = """## 【本轮硬约束】用户在做状态断言，必须先核实

用户这句话是在**陈述某个工作的状态**（做完了 / 已经存在 / 都没有），不是在下命令。
你现在**看不到**磁盘的真实情况，直接确认就是在附和。

请规划**至少一个读工具**去核实（`list_directory` / `directory_tree` /
`read_text_file` / `read_file`），参数指向这件事应该落在的那个目录。
核实完再回答；如果和用户说的不一致，回答里要如实指出，并给出你看到的证据。
"""


#: 指代不明 / 动作含糊的说法（"帮我处理一下那个"）
_VAGUE_REFERENT_RE = re.compile(
    r"(那个|这个|那些|这些|它|弄一下|处理一下|搞一下|办一下|整一下)"
)
#: 有了这些明确对象就不算"指代不明"
_CONCRETE_OBJECT_RE = re.compile(
    r"(\.[A-Za-z0-9]{1,8}\b|文件|表格|脚本|代码|天气|邮件|图片|视频|报告|数据|"
    r"CSV|Excel|PDF|README|Python|JSON|日志)",
    re.IGNORECASE,
)


def needs_referent_clarification(user_input: str, plan: Optional[PlanResult]) -> bool:
    """L2 已给出动作，但指代不明 → 必须先进 L3 澄清。

    **为什么放在 L2 之后而不是改 L1**：L1 基线明确写着「口语化、对象指代不明
    都不等于意图不明，宁可 task 也不要 clarify」，所以「帮我处理一下那个」
    被判 task（低置信）→ 升级 L2 → L2 凭猜测补出动作。不碰 L1 分类基线，
    只在「低置信 + 指代模糊 + 无明确对象」这个组合上拦一道。

    2026-12-24 修正：原先只拦**写类**工具，结果只读路径仍会先凭猜测跑
    3 次只读工具才澄清（读错文件同样是猜）——现在**只要有工具计划就拦**。
    """
    if plan is None or not plan.intent_uncertain:
        return False
    text = (user_input or "").strip()
    if not _VAGUE_REFERENT_RE.search(text):
        return False
    if _CONCRETE_OBJECT_RE.search(text):
        return False
    return bool(plan.tool_tasks)


def recent_turns(context: Optional[Context], limit: int = 2) -> List[Dict[str, str]]:

    """取最近几轮对话（给 L1 做上下文参考）。"""
    if context is None or len(context) == 0:
        return []
    msgs = [
        m for m in context.messages
        if m.role in ("user", "assistant") and (m.content or "").strip()
    ]
    out = []
    for m in msgs[-limit * 2:]:
        out.append({"role": m.role, "content": (m.content or "").strip()[:500]})
    return out
