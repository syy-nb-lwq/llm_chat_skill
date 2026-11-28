"""Manager Agent - 流转中枢:意图识别、技能选择、任务规划

分层意图识别(四层,见 `docs/12-意图分层识别方案.md`):

    L0 守卫层   纯规则,0 次 LLM。命中强结构信号就定案。
    L1 判别层   一次 LLM 调用,闭集分类(6 标签),带置信度。
    L2 规划层   LLM 规划工具/技能。**不再输出意图** —— 意图由 L1 给。
    L3 澄清层   低置信 / 缺关键信息时提出澄清问题(尚未落地)

关键点:意图与规划**解耦**。意图错了不再污染规划,规划错了也不再回写意图,
两者可以分别评估、分别优化。

A4 拆分:共享 ContextVar / 小工具在 `agents/manager_shared.py`,L2 规划链在
`agents/manager_planning.py`,记忆/画像辅助在 `agents/manager_memory.py`。
本文件保留 L0/L1 编排与 `plan()`,并 re-export 上述模块的公共名字,
外部 import 路径不变。
"""
from typing import Any, Dict, List, Optional, Tuple

from core.agent_base import BaseAgent
from agents.intents import (
    classify_l1,
    plan_from_label,
    recent_turns,
)
from agents.manager_types import IntentType, PlanResult
from agents.manager_shared import (
    _current_planning_input,
    _plan_allowed_tools,
    _plan_allowed_skills,
    _plan_context_blocks,
    _semantic_memory_enabled,
    _l1_enabled,
    _l1_threshold,
    decision_is_clarify,
)
from agents.manager_planning import ManagerPlanningMixin
from agents.manager_memory import ManagerMemoryMixin
from core.context import Context
from core.memory import get_memory_store
from core.semantic_memory import get_semantic_memory, SemanticMemoryStore
from core.intent_labels import IntentLabel
from core.llm_judge import IntentDecision, get_l1_classifier
from core.intent_detector import (
    get_intent_detector,
)
from skills.manager import get_skill_store
from core.exception_policy import downgrade


class ManagerAgent(ManagerPlanningMixin, ManagerMemoryMixin, BaseAgent):
    """Manager Agent - 流转中枢

    职责:
    1. 意图识别 (使用分层架构)
    2. 技能选择(方法论)
    3. 任务规划(工具调用)
    """

    name = "Manager"

    # ToolHub 不可用时的兜底工具列表
    FALLBACK_TOOLS = ["weather_query", "web_search"]

    # --- 技能注入的两阶段召回（docs/18 F0-3）---
    #: 目录里最多列多少个技能（名字 + 一句话能力）
    SKILL_CATALOG_LIMIT = 40
    #: 召回多少个技能的完整方法（详情）
    SKILL_DETAIL_TOP_K = 5

    def __init__(self):
        super().__init__()
        self.skill_store = get_skill_store()
        self.memory_store = get_memory_store()
        self.intent_detector = get_intent_detector()
        # L1 闭集分类器
        self.l1_classifier = get_l1_classifier()
        self._l1_enabled = _l1_enabled()
        self._l1_threshold = _l1_threshold()
        # 语义记忆(延迟初始化)
        self._semantic_memory: Optional[SemanticMemoryStore] = None

    @property
    def semantic_memory(self) -> Optional[SemanticMemoryStore]:
        """延迟获取语义记忆实例"""
        if self._semantic_memory is None and _semantic_memory_enabled():
            try:
                self._semantic_memory = get_semantic_memory()
            except Exception as exc:
                downgrade(exc, where='agents/manager.py')
        return self._semantic_memory

    async def plan(
        self,
        user_input: str,
        context: Optional[Context] = None,
        session_id: str = "",
        profile_block: str = "",
        prior_findings: str = "",
        allowed_tools: Optional[List[str]] = None,
        allowed_skills: Optional[List[str]] = None,
        context_blocks: Optional[List[Dict[str, Any]]] = None,
    ) -> PlanResult:
        """分析用户输入,产出 PlanResult(三层编排)。

        `prior_findings` 是**目标循环**里前几轮已经拿到的结果（空 = 第一轮）。

        - **结构守卫**:只判断"不需理解语义就能确定"的事(空输入 → 澄清)。
          **没有任何"猜用户怎么说"的规则** —— 那种规则会静默地判错,
          而且会抢在 L1 前面把话拿走(真机基线:94.7% vs 97.7%)。
        - **L1 判别层**:**意图的唯一裁决者**。一次 LLM 调用做闭集分类
          (6 标签),带置信度。置信度 ≥ 阈值(默认 0.75)才可定案。
        - **L2 规划层**:规划工具/技能。**不再输出意图** —— 意图由 L1 给。

        低置信时**不放弃**,而是带着 L1 的判断升级到 L2 兜底
        (宁可多调一次工具,也不要漏答)。

        Args:
            user_input: 本轮用户输入
            context:    完整对话上下文(可选)
        """
        self.logger.info("Manager", "开始意图识别和任务规划")

        # ===== L0 结构守卫(0 次 LLM) =====
        decided = self._guard_plan(user_input, context)
        if decided is not None:
            return decided

        # ===== L1 判别层(一次 LLM 调用,闭集分类) =====
        decision, decided = await self._l1_plan(user_input, context)
        if decided is not None:
            return decided

        # ===== L2 规划层 =====
        plan = await self._llm_plan(
            user_input,
            context,
            session_id=session_id,
            intent_hint=decision,
            profile_block=profile_block,
            prior_findings=prior_findings,
            allowed_tools=allowed_tools,
            allowed_skills=allowed_skills,
            context_blocks=context_blocks,
        )
        if plan is not None:
            return plan

        # 规划也没产出 → 兜底
        return self._fallback_plan(decision)

    def _guard_plan(
        self, user_input: str, context: Optional[Context]
    ) -> Optional[PlanResult]:
        """L0 结构守卫：只判断"不需理解语义就能确定"的事（0 次 LLM）。

        现在只有一条规则：空输入 → 澄清。

        **刻意没有任何"猜用户怎么说"的规则** —— 那种规则会静默地判错，
        而且会抢在 L1 前面把话拿走（真机基线：加规则的 94.7% vs 只留空输入
        守卫的 97.7%）。想加规则进来，先拿基线说话。

        Returns:
            定案则返回 `PlanResult`，未定案返回 `None`（继续走 L1）。
        """
        intent_result = self.intent_detector.detect(user_input)
        label = intent_result.label
        if label is None:
            return None

        self.logger.info(
            "Manager", f"结构守卫定案: {label.value} ({intent_result.detail})"
        )
        return self._plan_from_label(
            label,
            detail=intent_result.detail,
            context=context,
            layer="guard",
            confidence=intent_result.confidence,
            slots=intent_result.entities,
        )

    async def _l1_plan(
        self, user_input: str, context: Optional[Context]
    ) -> Tuple[Optional[IntentDecision], Optional[PlanResult]]:
        """L1 判别层：**意图的唯一裁决者**。

        一次 LLM 调用做闭集分类（6 标签）。三种出口：

        - 置信度 < 阈值 → **不定案**，把判断一起升级到 L2 兜底
          （宁可多调一次工具，也不要漏答）；
        - 置信度够 + 非 task → 直接定案；
        - 置信度够 + task → 不定案，交给 L2 规划"怎么做"。

        Returns:
            `(decision, decided)` —— `decided` 非空表示已定案；
            `decision` 无论如何都返回，供 L2 当强约束注入提示词。
        """
        decision = await self._l1_classify(user_input, context)
        if decision is None:
            return None, None

        if decision.confidence < self._l1_threshold:
            # 低置信:不放弃,带 L1 结果升级 L2 兜底(D4)
            self.logger.info(
                "Manager",
                f"L1 置信不足({decision.confidence:.2f},"
                f"判为 {decision.label.value}),升级 L2 兜底",
            )
            return decision, None

        if decision.label is IntentLabel.TASK:
            self.logger.info(
                "Manager",
                f"L1 判为 task (置信度 {decision.confidence}),进入 L2 规划",
            )
            return decision, None

        self.logger.info(
            "Manager",
            f"L1 定案: {decision.label.value} (置信度 {decision.confidence})",
        )
        return decision, self._plan_from_label(
            decision.label,
            detail=decision.reason or f"L1 判别为 {decision.label.value}",
            context=context,
            layer="L1",
            confidence=decision.confidence,
            slots=decision.slots,
        )

    @staticmethod
    def _fallback_plan(decision: Optional[IntentDecision]) -> PlanResult:
        """L2 也没产出计划时的兜底：当成"直接回答"，不要卡住用户。"""
        return PlanResult(
            intent=IntentType.TASK,
            intent_detail="无法规划出具体动作,直接回答",
            selected_skill=None,
            tool_tasks=[],
            intent_layer="L2",
            intent_confidence=decision.confidence if decision else 0.0,
            intent_uncertain=decision is not None,
        )

    def _plan_from_label(
        self,
        label: IntentLabel,
        *,
        detail: str = "",
        context: Optional[Context] = None,
        layer: str = "L1",
        confidence: float = 0.0,
        slots: Optional[Dict[str, Any]] = None,
    ) -> Optional[PlanResult]:
        """标签 → PlanResult（实现在 `agents/intents.py`，独立可测）。"""
        return plan_from_label(
            label, detail=detail, context=context,
            layer=layer, confidence=confidence, slots=slots,
        )

    async def _l1_classify(
        self, user_input: str, context: Optional[Context]
    ) -> Optional[IntentDecision]:
        """L1 闭集分类（实现在 `agents/intents.py`，独立可测）。"""
        return await classify_l1(
            self.l1_classifier,
            user_input,
            context,
            enabled=self._l1_enabled,
            logger=self.logger,
        )

    @staticmethod
    def _recent_turns(context: Optional[Context], limit: int = 2) -> List[Dict[str, str]]:
        """取最近几轮对话（实现在 `agents/intents.py`）。"""
        return recent_turns(context, limit=limit)

    # 注:`should_learn_skill()` / `should_answer_directly()` 已删除。
    #
    # 它们是**纯规则**的意图判断(?是不是 teach / 是不是闲聊),而
    # 1) 生产流程里从来没人调用 —— `analyze()` 走的是 L0/L1 的标签,不是这两个方法
    # 2) 真机基线证明这套规则把准确率从 97.7% 拖到 94.7%
    #
    # 意图现在只有一处判定:`analyze()` 里的 L1,返回 `IntentLabel`。
    # 需要判断"要不要学技能"请看 `plan.intent == IntentType.TEACH`,
    # 需要判断"要不要直接答"请看 `plan.intent == IntentType.CHITCHAT`。

    # 注:原 `_is_simple_intent()` 已删除。
    # 它对 LLM 自己写的自由文本做关键词二次分类 —— 意图已由 L0/L1 闭集判定,
    # 再用关键词解析一遍等于把两套枚举又混到一起(见 docs/12 §3)。
