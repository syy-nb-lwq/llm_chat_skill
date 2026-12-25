"""Manager 的 L2 规划链（自 `agents/manager.py` 拆出）。

包含：工具签名 / 规划 schema 与提示词组装、`_llm_plan` 调用链、
技能解析与两阶段召回、模型输出 → `PlanResult` 的翻译。

`ManagerAgent` 通过 mixin 继承这些方法，对外公共 API 完全不变。
"""
import re
from typing import Any, Dict, List, Optional, Tuple

from llm_chat_skill.agents.intents import intent_type_for_label
from llm_chat_skill.agents.manager_shared import (
    _current_planning_input,
    _plan_allowed_skills,
    _plan_allowed_tools,
    _plan_context_blocks,
    _l1_threshold,
    decision_is_clarify,
)
from llm_chat_skill.agents.manager_types import IntentType, PlanResult
from llm_chat_skill.agents.prompts import (
    build_plan_schema,
    build_plan_system_prompt,
    build_plan_tail,
    facts_block,
    health_block,
    workspace_block,
)
from llm_chat_skill.agents.history_excerpt import history_lines
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.core.intents.llm_judge import IntentDecision
from llm_chat_skill.skills.manager import Skill


# 仅压缩已知内置工具。扩展工具缺少可靠的语义映射，始终保留说明。
_TOOL_TOPICS = (
    (r"文件|附件|表格|文档|读取|下载|导出|工作区|csv|xlsx?|pdf|docx?|pptx?",
     "read_file read_document locate_document publish_artifact python_exec"),
    (r"网页|链接|搜索|联网|网址|https?://|检索|查询", "web_search web_fetch"),
    (r"天气|气温|下雨|预报", "weather_query"),
    (r"子助手|智能体|委派|并行|回执|分工", "run_subagents resume_subagents subagent_status"),
    (r"脚本|编程|代码|运行|执行|python|计算", "python_exec write_script list_scripts"),
    (r"视频|影片|拼接", "video_probe video_concat publish_artifact"),
    (r"记忆|忘记|忘掉", "forget_memory"),
    (r"工具|能力|接口|修复", "create_tool list_created_tools report_capability_gap tool_health repair_tool"),
)
_KNOWN_TOOLS = {name for _, group in _TOOL_TOPICS for name in group.split()}


class ManagerPlanningMixin:
    """L2 规划层：规划工具/技能，并把模型输出翻译成 `PlanResult`。"""

    def _available_tool_names(self) -> List[str]:
        """当前可用工具名(来自 ToolHub,含 MCP / 用户注册的工具)。

        有白名单时**只返回白名单内的** —— 子智能体的 planner 不该看到
        它没有权限的工具（docs/18 §4.2：授权靠裁剪，不靠提示词）。
        """
        try:
            from llm_chat_skill.tools.hub import get_tool_hub

            names = list(get_tool_hub().names() or [])
        except Exception:
            names = []
        allow = _plan_allowed_tools.get()
        if allow is not None:
            allowed = set(allow)
            names = [n for n in names if n in allowed]
        return names or (
            list(self.FALLBACK_TOOLS)
            if allow is None
            else []
        )

    def _tool_signatures(self, *, descriptions_for: Optional[str] = None) -> str:
        """工具签名清单(名字 + 参数 + 一句说明)。

        **为什么不能只给名字**:planner 只看到 `web_fetch` 三个字,
        它不知道参数叫 `url`,于是会把"从结果里选一个链接"这种文字
        塞进参数值里 —— 执行期必然失败。

        实机踩过:造工具时它不知道 `create_tool` 有哪些字段,
        只能凭想象拼,连着两次校验失败。

        格式紧凑(`?` 表示可选),工具多时不至于挤爆上下文。
        """
        details = descriptions_for is not None
        query = descriptions_for or ""
        relevant = {name for pattern, group in _TOOL_TOPICS
                    if re.search(pattern, query, re.I) for name in group.split()}
        relevant.update(name for name in _KNOWN_TOOLS if name in query.lower())
        try:
            from llm_chat_skill.tools.hub import get_tool_hub

            schemas = get_tool_hub().schemas()
        except Exception:
            return "" if details else ", ".join(self._available_tool_names())

        allow = _plan_allowed_tools.get()
        if allow is not None:
            allowed = set(allow)
            schemas = [s for s in schemas if s.name in allowed]

        lines = []
        for sch in schemas:
            try:
                desc = (sch.description or "").strip().partition("\n")[0][:80]
                if details:
                    if sch.name in _KNOWN_TOOLS and (not relevant or sch.name in relevant) and desc:
                        lines.append(f"{sch.name}: {desc}")
                    continue
                parts = []
                for pm in sch.params:
                    mark = "" if getattr(pm, "required", True) else "?"
                    ptype = (getattr(pm, "type", "") or "string").replace("string", "str")
                    parts.append(f"{pm.name}{mark}:{ptype}")
                sig = ",".join(parts)
                suffix = "" if sch.name in _KNOWN_TOOLS else f" — {desc}"
                lines.append(f"- {sch.name}({sig}){suffix}")
            except Exception:
                continue
        return "\n".join(lines) if lines or details else ", ".join(self._available_tool_names())

    @property
    def plan_schema(self) -> Dict:
        """规划 schema —— 模板在 `agents/prompts.py`，这里只提供可用工具名。"""
        return build_plan_schema(self._available_tool_names())

    def _allowed_skills(self) -> List[Skill]:
        """当前可见技能（有白名单就只留白名单内的）。"""
        skills = self.skill_store.list_all()
        allow_skills = _plan_allowed_skills.get()
        if allow_skills is not None:
            allowed = set(allow_skills)
            skills = [
                s for s in skills
                if s.name in allowed or f"{s.name}@{s.version}" in allowed
            ]
        return skills

    def system_prompt(self) -> str:
        """规划提示词 —— **只拼逐轮不变的部分**。

        ## 为什么这里不能有"这一轮才有的东西"

        服务端上下文缓存按**前缀**命中：system prompt 里只要有一处随轮次变动
        （工作区清单 / 工具健康度 / 按 query 召回的技能详情），
        从那一处往后（含整段对话历史）每轮都要重新 prefill。
        实测 system prompt 7k 字符 → 约 3.5s，几乎全是白付的。

        易变块改由 `_plan_tail()` 拼到 user prompt 末尾 —— 位置变了，信息没少。
        技能目录也**不按 query 重排**（重排会让目录顺序每轮不同，同样是缓存杀手）。
        """
        catalog, _detail = self._format_skills_parts(self._allowed_skills(), query="")
        return build_plan_system_prompt(
            tools=self._tool_signatures(),
            skills_catalog=catalog,
        )

    def _plan_tail(self) -> str:
        """本轮易变块：召回到的技能详情 + 工作区现状 + 工具健康度。

        必须在 `_current_planning_input` 已设置的作用域内调用 ——
        技能召回要看"这一轮在规划什么"。
        """
        query = _current_planning_input.get() or ""
        _catalog, detail = self._format_skills_parts(
            self._allowed_skills(), query=query
        )
        tail = build_plan_tail(
            skill_detail=detail,
            workspace=workspace_block(),
            health=health_block(),
            facts=facts_block(),
        )
        descriptions = self._tool_signatures(descriptions_for=query)
        if descriptions:
            tail = f"{tail}\n【工具说明补充】\n{descriptions}".strip()
        return tail

    async def _llm_plan(
        self,
        user_input: str,
        context: Optional[Context],
        session_id: str = "",
        intent_hint: Optional[IntentDecision] = None,
        profile_block: str = "",
        prior_findings: str = "",
        allowed_tools: Optional[List[str]] = None,
        allowed_skills: Optional[List[str]] = None,
        context_blocks: Optional[List[Dict[str, Any]]] = None,
        constraint_block: str = "",
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[PlanResult]:
        """L2 规划层（受限版入口）。

        受限参数通过 contextvar 传下去，作用域仅限本次规划：
        - `allowed_tools`  —— planner 只能看到这些工具（schema 枚举也变）
        - `allowed_skills` —— 只注入这些技能
        - `context_blocks` —— 用装配好的上下文块替代主对话全量历史
        """
        tokens = []
        try:
            tokens.append(_plan_allowed_tools.set(allowed_tools))
            tokens.append(_plan_allowed_skills.set(allowed_skills))
            tokens.append(_plan_context_blocks.set(context_blocks))
            return await self._llm_plan_inner(
                user_input,
                context,
                session_id=session_id,
                intent_hint=intent_hint,
                profile_block=profile_block,
                prior_findings=prior_findings,
                constraint_block=constraint_block,
                images=images,
            )
        finally:
            for token in reversed(tokens):
                try:
                    token.var.reset(token)
                except Exception as exc:
                    downgrade(exc, where='agents/manager_planning.py')

    async def _llm_plan_inner(
        self,
        user_input: str,
        context: Optional[Context],
        session_id: str = "",
        intent_hint: Optional[IntentDecision] = None,
        profile_block: str = "",
        prior_findings: str = "",
        constraint_block: str = "",
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[PlanResult]:
        """L2 规划层:规划要调哪些工具、用哪个技能。

        **不再输出意图** —— 意图由 L0/L1 判定,这里只负责"怎么做"。
        `intent_hint` 是 L1 的判别结果,作为强约束注入提示词。
        `profile_block` 是调用方(Agent)本轮已取好的画像,空则自己取。

        两步：先问模型（`_ask_planner`），再把模型的话翻成 `PlanResult`
        （`_build_plan_result`）。中间不掺业务判断，各自可单独测。
        """
        enriched_input, llm_plan, error = await self._ask_planner(
            user_input,
            context,
            session_id=session_id,
            intent_hint=intent_hint,
            profile_block=profile_block,
            prior_findings=prior_findings,
            constraint_block=constraint_block,
            images=images,
        )
        if llm_plan is None:
            return PlanResult(
                intent=IntentType.TASK,
                intent_detail=f"LLM 调用失败: {(error or '')[:50]}",
                selected_skill=None,
                tool_tasks=[],
                intent_layer="L2",
                intent_uncertain=True,
            )
        return self._build_plan_result(
            llm_plan, enriched_input=enriched_input, intent_hint=intent_hint
        )

    async def _think_plan_json(
        self,
        prompt: str,
        schema: Dict,
        *,
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict:
        """规划调用：优先流式（可早停 / 截断可救），失败退回普通调用。

        两条路径喂的是同一份 messages（`BaseAgent._build_messages`），
        返回的也是同一种 dict —— 下游 `_build_plan_result` 不需要知道用的是哪条。

        为什么还要留非流式兜底：流式解析对 provider 的实现更敏感
        （有的会先吐 role、有的会分片切在 UTF-8 中间）。出问题不能
        "规划直接不可用"，退回一次普通调用即可。
        """
        from llm_chat_skill.infra.config import config

        if getattr(config, "planner_stream_enabled", True):
            try:
                return await self.think_json_stream(prompt, schema, images=images)
            except Exception as exc:
                downgrade(exc, where="agents/manager_planning.py::_think_plan_json")
                self.logger.warning(
                    "Manager", f"流式规划失败，退回普通调用: {exc}"
                )
        return await self.think_json(prompt, schema, images=images)

    async def _ask_planner(
        self,
        user_input: str,
        context: Optional[Context],
        *,
        session_id: str,
        intent_hint: Optional[IntentDecision],
        profile_block: str,
        prior_findings: str,
        constraint_block: str = "",
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, Optional[Dict[str, Any]], str]:
        """拼提示词、调规划模型。

        Returns:
            `(enriched_input, llm_plan, error)` —— `llm_plan` 为 None 表示调用失败，
            `error` 带原始信息（会进 PlanResult.intent_detail，便于排查）。
            返回值里带上 `enriched_input` 是因为后面判"召回准不准"要用同一份输入。
        """
        # 读取历史教训 hints + 相关画像，拼到 user_input 后面
        #
        # 画像分两条路走：常驻块（偏好/雷区）在 system 里，事实类在这里
        # **按需召回** —— 命中才出现，没命中一个字都不加。
        intent_label = getattr(intent_hint, "label_value", "") if intent_hint else ""
        enriched_input = await self._enrich_with_hints(
            user_input, session_id=session_id, intent=intent_label
        )

        # 用户画像(长期记忆):偏好与雷区**常驻注入**,不依赖 query 命中
        if not profile_block:
            profile_block = self.profile_block()

        try:
            # 让 system_prompt() 知道"这一轮在规划什么" —— 技能召回要用。
            # 用 contextvar 而不是实例属性：ManagerAgent 是每 session 一个实例，
            # 同 session 并发两个请求时实例属性会串。
            _plan_token = _current_planning_input.set(enriched_input)
            try:
                prompt = self._build_user_prompt(
                    enriched_input, context, intent_hint, profile_block,
                    prior_findings=prior_findings,
                    constraint_block=constraint_block,
                )
                # 易变块（技能详情 / 工作区 / 工具健康度）挂在**输入末尾**：
                # 放前面会让 system + 历史这段公共前缀每轮都失效。
                tail = self._plan_tail()
                if tail:
                    prompt = f"{prompt}\n\n{tail}"
                llm_plan = await self._think_plan_json(
                    prompt, self.plan_schema, images=images
                )
            finally:
                _current_planning_input.reset(_plan_token)
        except Exception as e:
            self.logger.error("Manager", f"LLM 规划失败: {e}")
            return enriched_input, None, str(e)
        return enriched_input, llm_plan, ""

    def _resolve_skill(self, skill_name: str, enriched_input: str) -> Optional[Skill]:
        """把模型给的技能名解析成技能对象。解析不了返回 None（不抛）。"""
        if not skill_name:
            return None
        selected_skill = None
        for s in self.skill_store.list_all():
            if s.name == skill_name:
                selected_skill = s
                break
        if selected_skill is None:
            self.logger.warning("Manager", f"选了不存在的技能: {skill_name}")
            return None

        # 选了但**不在召回详情里** → 它只有名字,没有方法细节。
        # 记一笔,用来量"召回准不准"(docs/18 F0-3 的观测点)。
        try:
            recalled = {
                s.name
                for s in self.skill_store.match(enriched_input, self.SKILL_DETAIL_TOP_K)
            }
        except Exception:
            recalled = set()
        if skill_name not in recalled:
            self.logger.info(
                "Manager",
                f"选中的技能未进入召回 top-{self.SKILL_DETAIL_TOP_K}: {skill_name}"
                f"(只有目录信息,没有方法细节)",
            )
            # **没方法细节就别带进本轮。**
            #
            # 提示词里的技能段只对召回 top-k 展开方法，其余只有一行目录名。
            # 于是"选中但没召回"等于选了个空壳：占着 `selected_skill` 的位置、
            # 让下游以为有方法论可用（技能质量账本还会记一次使用），
            # 实际上一句方法都没注入（实机日志 2026-12-02 就有这条）。
            # 例外：技能自带结构化 steps（DAG 能直接执行），那是真能用的。
            try:
                if not selected_skill.has_structured_steps():
                    self.logger.info(
                        "Manager", f"技能 {skill_name} 只有目录信息，本轮不带入"
                    )
                    return None
            except (AttributeError, TypeError) as exc:
                downgrade(exc, where="agents/manager_planning.py::_resolve_skill")
                return None
        return selected_skill

    def _build_plan_result(
        self,
        llm_plan: Dict[str, Any],
        *,
        enriched_input: str,
        intent_hint: Optional[IntentDecision],
    ) -> PlanResult:
        """把规划模型的输出翻成 `PlanResult`。

        五条出口（顺序即优先级）：决策卡 → 重试 → 有工具任务 → 只有技能 → 直答/澄清。
        """
        # 决策卡优先于一切工具任务：模型同时输出 decision 与 tool_tasks 时也只发卡。
        raw_decision = llm_plan.get("decision")
        if raw_decision:
            from llm_chat_skill.core.intents.decision import DecisionRequest

            req = DecisionRequest.from_dict(raw_decision)
            if req is not None:
                self.logger.info(
                    "Manager", f"L2 输出决策卡: {req.question}(推荐 {req.recommended_id})"
                )
                return PlanResult(
                    intent=IntentType.TASK,
                    intent_detail=req.reason or "需要用户拍板",
                    tool_tasks=[],
                    intent_layer="L1" if intent_hint is not None else "L2",
                    intent_confidence=intent_hint.confidence if intent_hint else 0.0,
                    intent_slots=dict(intent_hint.slots) if intent_hint else {},
                    decision_request=req.to_dict(),
                )

        selected_skill = self._resolve_skill(
            llm_plan.get("selected_skill") or "", enriched_input
        )
        plan_detail = llm_plan.get("plan_detail", "") or ""
        if selected_skill:
            self.logger.info("Manager", f"选择技能: {selected_skill.name}")

        goal_done = llm_plan.get("goal_done", True)
        if not isinstance(goal_done, bool):
            goal_done = True
        remaining_note = str(llm_plan.get("remaining_note") or "")
        if goal_done:
            remaining_note = ""

        tool_tasks = self._auto_id_tool_tasks(llm_plan.get("tool_tasks", []) or [])
        tool_tasks, dropped = self._filter_unknown_tools(tool_tasks)
        if dropped:
            self.logger.warning(
                "Manager",
                f"丢弃未知工具的任务: {dropped}(当前可用: {self._available_tool_names()})",
            )
        self.logger.info("Manager", f"规划工具: {len(tool_tasks)} 个")

        # LLM 判断的重试意图
        is_retry = (
            llm_plan.get("is_retry") is True
            and intent_hint is not None
            and intent_hint.label.value == "retry"
            and intent_hint.confidence >= self._l1_threshold
            and not intent_hint.needs_clarify
        )
        if is_retry:
            self.logger.info("Manager", "L2 判断: 重试意图")

        # 意图层:有 L1 判别结果 → 意图来自 L1;没有 → L1 失败,退到 L2 兜底
        layer = "L1" if intent_hint is not None else "L2"
        confidence = intent_hint.confidence if intent_hint else 0.0
        uncertain = intent_hint is None or intent_hint.confidence < self._l1_threshold
        slots = dict(intent_hint.slots) if intent_hint else {}

        # 重试优先
        if is_retry:
            return PlanResult(
                intent=IntentType.RETRY,
                intent_detail=plan_detail or "重试上一轮",
                selected_skill=None,
                is_retry=True,
                tool_tasks=tool_tasks,
                intent_layer=layer,
                intent_confidence=confidence,
                intent_uncertain=uncertain,
                intent_slots=slots,
            )

        if tool_tasks:
            return PlanResult(
                intent=IntentType.TASK,
                intent_detail=plan_detail or f"规划了 {len(tool_tasks)} 个工具任务",
                selected_skill=selected_skill,
                tool_tasks=tool_tasks,
                intent_layer=layer,
                intent_confidence=confidence,
                intent_uncertain=uncertain,
                intent_slots=slots,
                goal_done=goal_done,
                remaining_note=remaining_note,
            )

        # M1-02: 即使没有 tool_tasks,只要选中了 selected_skill
        # (纯方法论技能)就允许以 TASK 计划返回。
        if selected_skill is not None:
            return PlanResult(
                intent=IntentType.TASK,
                intent_detail=plan_detail or f"使用技能 {selected_skill.name}",
                selected_skill=selected_skill,
                tool_tasks=[],
                intent_layer=layer,
                intent_confidence=confidence,
                intent_uncertain=uncertain,
                intent_slots=slots,
            )

        # 没有工具也没有技能:意图已由 L0/L1 判定,这里不重新分类,
        # 直接以当前意图返回(由上层走直答流程)。
        #
        # 但有一种情况要进 L3 澄清:**L1 判别时就不确定**(conf < τ₁),
        # 规划层也没找出任何可执行的动作 —— 这时"硬答"就是猜,
        # 不如问一句(docs/12 §2.5)。
        if (uncertain and decision_is_clarify(intent_hint)) or (intent_hint and intent_hint.needs_clarify):
            return PlanResult(
                intent=IntentType.CLARIFY,
                intent_detail=plan_detail or "意图不明且规划不出动作,需要澄清",
                selected_skill=None,
                tool_tasks=[],
                intent_layer=layer,
                intent_confidence=confidence,
                intent_uncertain=True,
                intent_slots=slots,
            )

        return PlanResult(
            intent=(
                intent_type_for_label(intent_hint.label)
                if intent_hint and intent_hint.label.value not in ("teach", "retry", "manage")
                else IntentType.TASK
            ),
            intent_detail=plan_detail or "无需调用工具,直接回答",
            selected_skill=None,
            tool_tasks=[],
            intent_layer=layer,
            intent_confidence=confidence,
            intent_uncertain=uncertain,
            intent_slots=slots,
        )

    def _build_user_prompt(
        self,
        user_input: str,
        context: Optional[Context],
        intent_hint: Optional[IntentDecision] = None,
        profile_block: str = "",
        prior_findings: str = "",
        constraint_block: str = "",
    ) -> str:
        """把上下文历史对话 + L1 判别结果 + 用户画像 + 前几轮结果拼到 user_input。

        不会破坏现有调用——若 context 为空/None,直接返回原 user_input。
        """
        summary_block = context.summary_block() if context is not None else ""
        system_block = context.system_block() if context is not None else ""
        hint_block = self._build_intent_hint_block(intent_hint)
        findings_block = ""
        if (prior_findings or "").strip():
            findings_block = (
                "## 前几轮已经拿到的结果(不要重复查这些,继续往下做)\n"
                + prior_findings.strip()
            )

        # --- 已装配的上下文块（子智能体路径）---
        #
        # 有了它就用它**替代**主对话全量历史 —— 这就是"上下文按需投喂"
        # (docs/18 §4.3)。每个块都带来源与理由。
        blocks = _plan_context_blocks.get()
        if blocks:
            return self._build_from_blocks(
                user_input, blocks, intent_hint=hint_block,
                findings_block="\n\n".join(
                    x for x in (findings_block, (constraint_block or "").strip()) if x
                ),
            )

        prefix = "\n\n".join(
            x for x in (
                system_block, hint_block, summary_block, profile_block,
                findings_block, (constraint_block or "").strip(),
            ) if x
        )

        if context is None or len(context) == 0:
            return f"{prefix}\n\n{user_input}".strip() if prefix else user_input
        # 剔除"本轮 user_input"之后的历史。
        # 不能靠砍最后一条 —— 子智能体并发跑的时候上下文会被别的分支追加,
        # 最后一条未必是本轮输入,砍错了就把真历史砍了。
        history = context.to_llm_messages(
            max_tokens=2000, exclude_content=user_input
        )
        prior = [
            m for m in history
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]
        lines = []
        if prefix:
            lines.append(prefix)
            lines.append("")
        if not prior:
            lines.append(f"本次用户输入: {user_input}")
            return "\n".join(lines)
        lines.append("以下是此前的对话历史(用户/助手),可能与本次任务相关:")
        window = prior[-6:]
        lines.extend(history_lines(window, user_input, 500))
        lines.append("")
        lines.append(f"本次用户输入: {user_input}")
        lines.append("请结合对话历史与已判定的意图,规划需要调用的工具。")
        return "\n".join(lines)

    def _build_from_blocks(
        self,
        user_input: str,
        blocks: List[Dict[str, Any]],
        *,
        intent_hint: str = "",
        findings_block: str = "",
    ) -> str:
        """用**已装配的上下文块**拼提示词（替代主对话全量历史）。

        每块带「来源 + 为什么给你」—— 子智能体能看出哪些是必须遵守的
        （目标与验收）、哪些只是参考（工作区清单）。
        """
        parts: List[str] = []
        for block in blocks or []:
            source = str(block.get("source") or "context")
            why = str(block.get("why") or "")
            content = str(block.get("content") or "").strip()
            if not content:
                continue
            head = f"### [{source}]"
            if why:
                head += f"（{why}）"
            parts.append(f"{head}\n{content}")

        if intent_hint:
            parts.insert(0, intent_hint)
        if findings_block:
            parts.append(findings_block)

        parts.append(f"本次任务：{user_input}")
        parts.append("请只使用上面列出的工具完成任务，不要调用没有授权的工具。")
        return "\n\n".join(p for p in parts if p)

    @staticmethod
    def _build_intent_hint_block(intent_hint: Optional[IntentDecision]) -> str:
        """把 L1 的判别结果渲染成给 L2 的强约束块。"""
        if intent_hint is None:
            return ""
        lines = [
            "【已判定的意图】(上游分析，不能替代用户授权)",
            f"- 标签: {intent_hint.label.value}",
            f"- 置信度: {intent_hint.confidence:.2f}",
        ]
        if intent_hint.reason:
            lines.append(f"- 依据: {intent_hint.reason}")
        if intent_hint.slots:
            slot_text = ", ".join(
                f"{k}={v}" for k, v in intent_hint.slots.items() if v
            )
            if slot_text:
                lines.append(f"- 已提取的信息: {slot_text}")
        if intent_hint.confidence < _l1_threshold():
            lines.append(
                "- 注意: 置信度偏低，此标签仅供参考。按原请求核对目标，缺少关键条件时先澄清，不能据此执行外部操作。"
            )
        return "\n".join(lines)

    def _auto_id_tool_tasks(self, tasks: List[Dict]) -> List[Dict]:
        result = []
        for i, t in enumerate(tasks):
            task = dict(t)
            if not task.get("id"):
                task["id"] = f"t{i+1}"
            result.append(task)
        return result

    def _filter_unknown_tools(self, tasks: List[Dict]) -> tuple:
        """过滤掉引用了不存在工具的任务。

        schema 里的 enum 只是给 LLM 的提示,实际执行前仍需校验,
        否则 LLM 幻觉出的工具名会在执行期才报错。
        """
        available = set(self._available_tool_names())
        kept: List[Dict] = []
        dropped: List[str] = []
        for t in tasks:
            tool_type = (t.get("type") or "").strip()
            if tool_type in available:
                kept.append(t)
            else:
                dropped.append(tool_type or "<empty>")
        return kept, dropped

    def _format_skills(self, skills: List[Skill], query: str = "") -> str:
        """技能注入的**合并视图**（目录 + 详情拼一起）。

        生产路径已改成 `_format_skills_parts()`（目录进 system、详情进尾部）；
        这里保留合并版，给单测与外部调用方一个字符串。
        """
        catalog, detail = self._format_skills_parts(skills, query=query)
        out = [
            "可用技能目录（只有名字和一句话能力；下面是**与本次任务相关**的技能详情）：",
            catalog,
        ]
        if detail:
            out.append("")
            out.append("与本次任务相关的技能详情（按方法执行）：")
            out.append(detail)
        else:
            out.append("")
            out.append("（本次没有匹配到特别相关的技能，按通用方式规划即可。）")
        return "\n".join(out)

    def _format_skills_parts(
        self, skills: List[Skill], query: str = ""
    ) -> Tuple[str, str]:
        """两阶段召回的**分离版**：`(目录, 详情)`。

        ## 为什么要拆

        目录是"有什么可用"，只要技能库不变就逐轮相同 → 可以进 system prompt
        被上下文缓存命中；详情按当前输入召回，**每轮都可能不同** → 必须放尾部。

        目录**刻意不按 query 重排**：把召回命中的排前面看着贴心，代价是
        目录顺序每轮变化，整段前缀缓存随之失效。命中信息由"详情"表达，
        不需要靠排序再表达一次。
        """
        if not skills:
            return "(暂无技能)", ""

        # --- 阶段一：目录（固定顺序，逐轮不变）---
        catalog: List[str] = []
        for s in skills[: self.SKILL_CATALOG_LIMIT]:
            cap = (s.capability or "").strip().replace("\n", " ")[:80]
            catalog.append(f"- {s.name}" + (f": {cap}" if cap else ""))
        if len(skills) > self.SKILL_CATALOG_LIMIT:
            catalog.append(
                f"- …（另有 {len(skills) - self.SKILL_CATALOG_LIMIT} 个技能未列出，"
                f"需要的话说出技能名）"
            )

        # --- 阶段二：详情（按当前输入召回 top-k）---
        matched: List[Skill] = []
        if query:
            try:
                matched = self.skill_store.match(query, self.SKILL_DETAIL_TOP_K)
            except Exception as exc:
                self.logger.warning("Manager", f"技能召回失败: {exc}")
                matched = []

        detail: List[str] = []
        for s in matched:
            detail.append(f"### {s.name}")
            if s.capability:
                detail.append(f"能力: {s.capability}")
            if s.method:
                detail.append(f"方法: {s.method}")
            steps = getattr(s, "steps", None) or []
            if steps:
                for st in steps[:8]:
                    tool = f" → {st.tool}" if getattr(st, "tool", "") else ""
                    desc = (getattr(st, "description", "") or "").strip()
                    detail.append(f"  {getattr(st, 'id', '')}.{desc}{tool}")
            detail.append("")

        return "\n".join(catalog), "\n".join(detail).strip()
