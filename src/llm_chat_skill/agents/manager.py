"""Manager Agent - 流转中枢:意图识别、技能选择、任务规划

分层意图识别(四层,见 `docs/12-意图分层识别方案.md`):

    L0 守卫层   纯规则,0 次 LLM。命中强结构信号就定案。
    L1 判别层   一次 LLM 调用,闭集分类(6 标签),带置信度。
    L2 规划层   LLM 规划工具/技能。**不再输出意图** —— 意图由 L1 给。
    L3 澄清层   低置信 / 指代不明且缺关键信息时提出澄清问题(已落地)

关键点:意图与规划**解耦**。意图错了不再污染规划,规划错了也不再回写意图,
两者可以分别评估、分别优化。

A4 拆分:共享 ContextVar / 小工具在 `agents/manager_shared.py`,L2 规划链在
`agents/manager_planning.py`,记忆/画像辅助在 `agents/manager_memory.py`。
本文件保留 L0/L1 编排与 `plan()`,并 re-export 上述模块的公共名字,
外部 import 路径不变。
"""
from typing import Any, Dict, List, Optional, Tuple

from llm_chat_skill.core.runtime.agent_base import BaseAgent
from llm_chat_skill.agents.confirm import (
    confirm_constraint_block,
    confirm_resumes_pending,
    pending_action_from_context,
)
from llm_chat_skill.agents.intents import (
    classify_l1,
    is_history_question,
    needs_referent_clarification,
    needs_task_plan,
    plan_from_label,
    recent_turns,
    requires_planning,
)
from llm_chat_skill.agents.manager_types import IntentType, PlanResult
from llm_chat_skill.agents.manager_shared import (
    # 这些名字在本模块没有直接调用，但测试与下游用 `from agents.manager import X`
    # 取它们（contextvar 需要在同一处 set/reset），删掉会静默断开外部引用。
    _current_planning_input,  # noqa: F401 (对外 re-export)
    _plan_allowed_tools,      # noqa: F401 (对外 re-export)
    _plan_allowed_skills,     # noqa: F401 (对外 re-export)
    _plan_context_blocks,     # noqa: F401 (对外 re-export)
    _semantic_memory_enabled,
    _l1_enabled,
    _l1_threshold,
    decision_is_clarify,      # noqa: F401 (对外 re-export)
)
from llm_chat_skill.agents.manager_planning import ManagerPlanningMixin
from llm_chat_skill.agents.manager_memory import ManagerMemoryMixin
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.core.memory.memory import get_memory_store
from llm_chat_skill.core.memory.semantic_memory import get_semantic_memory, SemanticMemoryStore
from llm_chat_skill.core.intents.intent_labels import IntentLabel
from llm_chat_skill.core.intents.llm_judge import IntentDecision, get_l1_classifier
from llm_chat_skill.core.intents.intent_detector import (
    get_intent_detector,
)
from llm_chat_skill.skills.manager import get_skill_store
from llm_chat_skill.core.policy.exception_policy import downgrade


#: 这些目录名只是"装东西的格子"，不是工程本身。兜底取证时沿着它们往上爬，
#: 否则「代码写完了吗」会被拿 `docs/` 的目录清单来回答。
_GENERIC_SUBDIRS = frozenset({
    "docs", "doc", "src", "tests", "test", "app", "lib", "core", "tools",
    "utils", "dist", "build", "output", "outputs", "assets", "data", "scripts",
})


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
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> PlanResult:
        """分析用户输入,产出 PlanResult(三层编排)。

        `prior_findings` 是**目标循环**里前几轮已经拿到的结果（空 = 第一轮）。

        L0 负责结构守卫，L1 判别意图与是否需要工具。
        高置信纯文本任务可直接进入回答，其余任务交给 L2 规划。
        确认、核实与决策检查在两条路径上都生效。
        """
        self.logger.info("Manager", "开始意图识别和任务规划")

        # 三层共用的规划参数 —— 拼一次，别在三个分支里各抄一遍
        shared = {
            "session_id": session_id,
            "profile_block": profile_block,
            "prior_findings": prior_findings,
            "allowed_tools": allowed_tools,
            "allowed_skills": allowed_skills,
            "context_blocks": context_blocks,
            "images": images,
        }

        # ===== L0 结构守卫(0 次 LLM) =====
        decided = self._guard_plan(user_input, context) or self._selfquery_plan(user_input)
        if decided is not None:
            return decided

        # ===== 「确认上一轮方案」短路(0 次 LLM) =====
        resumed = await self._plan_confirm_resume(user_input, context, shared)
        if resumed is not None:
            return resumed

        # ===== L1 判别层(一次 LLM 调用,闭集分类) =====
        decision, decided = await self._l1_plan(user_input, context)
        if decided is None and not images and not prior_findings:
            decided = self._direct_text_plan(user_input, decision)
        if decided is not None:
            # 即便 L1 高置信地判成 chitchat/qa，只要这句话是在**断言**某项工作的
            # 状态，也要去核实一次 —— 否则一句"都做完了"就能让 agent 零证据附和。
            return await self._ensure_verified(
                decided, user_input, context, intent_hint=decision, **shared
            )

        # ===== L2 规划层 =====
        plan = await self._llm_plan(user_input, context, intent_hint=decision, **shared)
        if plan is not None:
            if (plan.is_retry or plan.intent == IntentType.RETRY) and is_history_question(user_input):
                return PlanResult(intent=IntentType.TASK, need_llm=True, intent_layer="L2")
            return self._guard_ambiguous_writes(
                await self._ensure_verified(
                    plan, user_input, context, intent_hint=decision, **shared
                ),
                user_input,
            )

        # 规划也没产出 → 兜底
        return self._fallback_plan(decision)

    def _direct_text_plan(self, user_input: str, decision: Optional[IntentDecision]) -> Optional[PlanResult]:
        """只有分类器明确指定且高置信的自包含文字任务可跳过工具规划。"""
        if (
            not decision or decision.label is not IntentLabel.TASK or decision.needs_clarify
            or decision.confidence < max(0.85, self._l1_threshold)
            or decision.slots.get("mode") != "text"
        ):
            return None
        if requires_planning(user_input, decision.slots.get("operation")):
            return None
        return PlanResult(
            intent=IntentType.TASK, intent_detail=decision.reason, need_llm=True,
            intent_layer="L1", intent_confidence=decision.confidence,
            intent_slots=dict(decision.slots),
        )

    async def _plan_decision_resume(
        self,
        user_input: str,
        context: Optional[Context],
        shared: Dict[str, Any],
    ) -> Optional[PlanResult]:
        """用户已对决策卡拍板（点选或自由表达）→ 带决议约束续做原任务。"""
        meta = getattr(context, "metadata", None) or {}
        resolution = meta.get("decision_resolution")
        if not isinstance(resolution, dict):
            return None
        block = str(resolution.get("constraint_block") or "").strip()
        if not block:
            return None
        meta.pop("decision_resolution", None)   # 消费即清空，防止跨轮复用
        self.logger.info("Manager", "用户已拍板决策，按所选方案续做原任务")
        plan = await self._llm_plan(
            user_input, context, intent_hint=None, constraint_block=block, **shared
        )
        if plan is None:
            return self._fallback_plan(None)
        return await self._ensure_verified(
            plan, user_input, context, intent_hint=None, **shared
        )

    async def _plan_confirm_resume(
        self,
        user_input: str,
        context: Optional[Context],
        shared: Dict[str, Any],
    ) -> Optional[PlanResult]:
        """「确认上一轮方案」的短路路径。返回 None = 这一轮不是确认轮。

        ## 为什么要有这条

        实机事故（2026-12-04 15:54 / 15:56）：用户说"好的""按你说的来"，
        L1 判成 `chitchat` → **0 个工具** → agent 又问一遍、或干脆描述了
        一次根本没发生的执行。系统里原本没有"确认"这个概念。

        ## 前提（两道，缺一不可）

        1. 上一轮确实留了个待确认方案 —— 否则"好的"只是一句客套，
           劫持成执行指令是更糟的事；
        2. 开关 `CONFIRM_RESUME_ENABLED` 开着（万一误判，一键退回原行为）。
        """
        # 用户已对决策卡拍板 → 优先于普通「确认上一轮方案」短路
        resumed_decision = await self._plan_decision_resume(user_input, context, shared)
        if resumed_decision is not None:
            return resumed_decision

        pending = pending_action_from_context(context)
        if not pending or not confirm_resumes_pending(user_input, pending):
            return None
        from llm_chat_skill.infra.config import get_confirm_resume_enabled

        if not get_confirm_resume_enabled():
            self.logger.info("Manager", "确认即执行已关闭，按原路径处理")
            return None
        self.logger.info(
            "Manager",
            "识别到确认短语，按上一轮方案继续执行（不再走 chitchat 直答）",
        )
        plan = await self._llm_plan(
            user_input,
            context,
            intent_hint=None,
            constraint_block=confirm_constraint_block(pending),
            **shared,
        )
        if plan is None:
            return self._fallback_plan(None)
        return await self._ensure_verified(
            plan, user_input, context, intent_hint=None, **shared
        )

    async def _ensure_verified(
        self,
        plan: PlanResult,
        user_input: str,
        context: Optional[Context],
        *,
        session_id: str = "",
        intent_hint: Optional[IntentDecision] = None,
        profile_block: str = "",
        prior_findings: str = "",
        allowed_tools: Optional[List[str]] = None,
        allowed_skills: Optional[List[str]] = None,
        context_blocks: Optional[List[Dict[str, Any]]] = None,
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> PlanResult:
        """用户在做**状态断言**时，计划里必须有一步核实。

        ## 为什么单列一层，而不是写进提示词

        实机（2026-12-02 20:46）：用户说「所有的代码都完成了」，L1 判 chitchat
        （0.70）→ 降级 L2 → L2 规划出 **0 个工具** → 直接回答「代码已全部完成」。
        而同一会话一分钟前 agent 自己刚说「`core/`、`tools/` 仍是空的」。

        提示词里加一句"要核实"不够：L2 完全可以在没有任何工具的情况下判 `goal_done`，
        而这条路径**连提示词都没进**（0 工具时 answer 层拿不到任何证据）。
        所以这里做两道：

        1. 带着硬约束**再规划一次**（`VERIFY_CONSTRAINT_BLOCK`）；
        2. 还是 0 工具 → 直接塞一个只读任务，保证至少有一次取证。

        只读任务的名字从 `allowed_tools` 里挑（子智能体只能看到白名单），
        挑不到就不塞 —— 硬塞一个没授权的工具会让整轮 exec 报"工具不存在"。
        """
        from llm_chat_skill.agents.intents import VERIFY_CONSTRAINT_BLOCK, looks_like_state_claim

        if not looks_like_state_claim(user_input):
            return plan
        if plan.tool_tasks:
            return plan            # 已经有动作了，本身就会产生证据

        self.logger.info("Manager", "用户在做状态断言，但计划里没有核实动作 → 追加核实")

        replanned = await self._llm_plan(
            user_input,
            context,
            session_id=session_id,
            intent_hint=intent_hint,
            profile_block=profile_block,
            prior_findings=prior_findings,
            allowed_tools=allowed_tools,
            allowed_skills=allowed_skills,
            context_blocks=context_blocks,
            constraint_block=VERIFY_CONSTRAINT_BLOCK,
            images=images,
        )
        if replanned is not None and replanned.tool_tasks:
            return replanned

        task = self._fallback_verify_task(
            prior_findings, allowed_tools, extra_text=self._recent_text(context)
        )
        if task is not None:
            base = replanned or plan
            base.tool_tasks = [task]
            return base
        return replanned or plan

    @staticmethod
    def _recent_text(context: Optional[Context], limit: int = 4) -> str:
        """最近几条消息的纯文本 —— 兜底取证时用来找"这件事应该落在哪个目录"。

        只看 `prior_findings` 不够：第一轮就断言"都做完了"时它是空的，
        而上一轮回答里往往正好写着工程路径。
        """
        if context is None:
            return ""
        try:
            msgs = [
                (m.content or "").strip()
                for m in context.messages
                if (m.content or "").strip()
            ]
        except (AttributeError, TypeError):
            return ""
        return "\n".join(msgs[-limit:])[:4000]

    @staticmethod
    def _project_dir_of(path_text: str) -> str:
        """从一个提到过的路径，推断"该看哪个目录"。

        `…/agent_engineering/docs/PLAN.md` → `…/agent_engineering`：
        先落到存在的父目录，再沿着通用子目录（docs/src/tests…）往上爬到工程根。
        直接列 `docs/` 只能看到计划书，看不到"代码到底写没写" —— 而后者才是用户
        断言的事。
        """
        import os

        path_text = (path_text or "").strip()
        if not path_text:
            return ""

        cur = path_text if os.path.isdir(path_text) else os.path.dirname(path_text)
        # 路径可能整段都不存在 → 往上找到第一个存在的祖先
        while cur and not os.path.isdir(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                return ""
            cur = parent
        if not cur:
            return ""

        while True:
            parent = os.path.dirname(cur)
            name = os.path.basename(cur).lower()
            if (
                name in _GENERIC_SUBDIRS
                and parent
                and parent != cur
                and os.path.isdir(parent)
            ):
                cur = parent
                continue
            return cur

    def _fallback_verify_task(
        self,
        prior_findings: str,
        allowed_tools: Optional[List[str]],
        extra_text: str = "",
    ) -> Optional[Dict[str, Any]]:
        """兜底取证任务：列一次目录。

        目录从"前面几轮提到过的绝对路径"里取最近的一个；取不到就用授权根。
        **只用一个工具、只看一层** —— 目的是拿证据，不是替 agent 把活干了。
        """
        import re

        allowed = set(allowed_tools) if allowed_tools is not None else None
        tool = ""
        for name in ("list_directory", "directory_tree", "read_text_file"):
            if allowed is None or name in allowed:
                tool = name
                break
        if not tool:
            return None

        target = ""
        haystack = ((prior_findings or "") + "\n" + (extra_text or "")).strip()
        for m in reversed(re.findall(r"[A-Za-z]:[\\/][^\s\"'，,。；;）)]+", haystack)):
            d = self._project_dir_of(m.rstrip("\\/"))
            if d:
                target = d
                break

        if not target:
            try:
                from llm_chat_skill.core.policy.path_resolver import authorized_roots

                roots = authorized_roots()
                workspace = [r for r in roots if r.name == "workspace"]
                picked = (workspace or roots or [None])[0]
                target = str(picked) if picked else ""
            except (ImportError, OSError, RuntimeError) as exc:
                self.logger.warning("Manager", f"取授权根失败: {exc}")
        if not target:
            return None

        return {
            "id": "t_verify",
            "type": tool,
            "params": {"path": target},
            "rationale": "用户在断言工作状态，先看一眼磁盘再回答",
        }

    def _selfquery_plan(self, user_input: str) -> Optional[PlanResult]:
        """「你记得我什么 / 我有哪些偏好」→ 直接依据画像清单回答，不规划工具。

        实机（2026-12-24 M7）：自述型提问被判成 task 后，模型会调
        `read_text_file("agent_preferences.md")` 去翻工作区遗留的旧 md，
        凭过时文件给出与实际长期记忆库不符的清单。这里直接短路到闲聊分支，
        由 `_profile_selfquery_block` 注入权威画像清单。
        """
        try:
            from llm_chat_skill.core.memory.profile_selfquery import is_profile_selfquery
        except ImportError:
            return None
        if not is_profile_selfquery(user_input):
            return None
        return PlanResult(
            intent=IntentType.CHITCHAT,
            intent_detail="用户画像自述，直接依据画像清单回答",
            selected_skill=None,
            tool_tasks=[],
            need_llm=False,
            intent_layer="L0",
            intent_confidence=1.0,
        )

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

        if decision.label is IntentLabel.RETRY and is_history_question(user_input):
            # 回忆对话不授权重放工具，低置信误判也不能进入重试。
            return decision, PlanResult(intent=IntentType.TASK, need_llm=True, intent_layer="L1")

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
                f"L1 判为 task (置信度 {decision.confidence})",
            )
            return decision, None

        # 句子本身是明确写/改文件请求时不能当 retry（否则回"无工具可重试"就结束）
        if decision.label is IntentLabel.RETRY and needs_task_plan(user_input):
            self.logger.info("Manager", "L1 判 retry 但句子是明确写/改请求，改走 L2 规划")
            return None, None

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

    def _guard_ambiguous_writes(self, plan: PlanResult, user_input: str) -> PlanResult:
        """指代不明 + 计划含写操作 → 升级 L3 澄清，不凭猜测改用户文件。"""
        if not needs_referent_clarification(user_input, plan):
            return plan
        self.logger.info(
            "Manager", "L2 计划含写操作，但用户指代不明 → 升级 L3 澄清"
        )
        return PlanResult(
            intent=IntentType.CLARIFY,
            intent_detail="指代对象不明,需要先确认再执行写操作",
            selected_skill=None,
            tool_tasks=[],
            need_llm=False,
            intent_layer="L3",
            intent_confidence=plan.intent_confidence,
            intent_slots={"referent": ""},
            intent_uncertain=True,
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
