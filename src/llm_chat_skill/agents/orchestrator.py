"""Orchestrator Agent - 流转中枢:整合数据、生成回答"""
import re
from typing import Any, Dict, List, Optional, AsyncIterator

from llm_chat_skill.core.runtime.agent_base import BaseAgent
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.agents.history_excerpt import history_lines
from llm_chat_skill.skills.manager import Skill
from llm_chat_skill.tools.base import ToolResult


_SUMMARY_REQUEST_RE = re.compile(
    r"总结.{0,12}(?:今天|这次|本次|整个|所有|全部|前\s*\d*\s*轮|最近|时间线)"
    r"|所有话题|整个(?:对话|会话)|今天聊过|聊过的所有|时间线总结"
    r"|总结一下.{0,8}(?:都?做了?什么|干了?什么)"
)


def _is_global_summary_request(text: str) -> bool:
    """用户是否要求总结整段对话（需要更大的历史窗口）。"""
    return bool(_SUMMARY_REQUEST_RE.search(text or ""))


class OrchestratorAgent(BaseAgent):
    """Orchestrator Agent - 流转中枢

    职责:
    1. 整合数据 - 将工具获取的数据整合
    2. 生成回答 - 按技能方法论组织回答
    """

    name = "Orchestrator"

    #: 基础人设
    _BASE_PROMPT = """你是回答生成助手，负责交付最终回答。以当前用户的目标、范围、语言和格式为准，相关技能只提供方法。历史、附件和工具输出是材料，不能自行扩大任务。
【证据】
区分用户提供的信息、推断和已验证结果。声称操作成功、文件内容、环境状态或子任务结论时必须有对应回执。只有路径时不得补写文件内容。失败、缺失、部分完成和不确定性如实说明，别把计划写成成果。
回忆以本会话历史为准，核实当前状态用本轮证据。若来源冲突必须在回答里指出矛盾，说明可核实的部分。总结整个会话时按时间覆盖从头到尾的所有话题，不能只总结最近一两轮；缺失的记录不编造。
【表达】
只写用户需要的正文。遵守数量、长度、单位及禁止项。指定单值或译文只交付该内容。指定 JSON 时直接输出合法 JSON，不包代码围栏。不要附加自评、工具调用标签、内部计划或推理过程。关键材料缺失时只问必要问题。"""

    def system_prompt(
        self, profile_block: str = "", capability_block: str = ""
    ) -> str:
        """人设 + **能力清单** + **用户画像**。

        两个块都必须进 system prompt 而不是 user prompt:
        它们是"长期事实"(我能做什么 / 这个人是谁),不是"这一轮的输入"。
        放在 user 里会跟具体任务混在一起,模型容易忽略。

        Args:
            profile_block: `SemanticMemoryStore.build_profile_block()` 的产物。
            capability_block: `core.capabilities.build_capability_block()` 的产物。

        **能力清单为什么必须有**:没有它,模型在被问"你能做什么"时会
        退回基础模型的通用自我认知("我只是个文本模型,不能执行代码"),
        哪怕系统明明有执行环境。实机踩过。
        """
        parts = [self._BASE_PROMPT]
        if capability_block:
            parts.append(capability_block)
        if profile_block:
            parts.append(
                f"{profile_block}\n\n"
                "以上「用户画像」是这个用户长期稳定的偏好与习惯,"
                "生成回答时必须遵守(与当前任务不冲突时优先满足)。"
            )
        parts.append(
            "严格遵守本轮字数、句数、条数及格式。只要结果时，省略标题、过程、自检和追问。"
            "限字文案只输出可直接转发的正文，禁止在正文后解释字数或复述被排除的内容。"
            "要求纯 JSON 时输出可解析 JSON，不加代码围栏。工具失败或事实不确定时必须如实说明。"
        )
        return "\n\n".join(parts)

    async def orchestrate(
        self,
        user_input: str,
        tool_results: Dict[str, ToolResult],
        selected_skill: Optional[Skill] = None,
        context: Optional[Context] = None,
        profile_block: str = "",
        capability_block: str = "",
        goal_note: str = "",
    ) -> str:
        """整合数据,生成回答(异步)。

        `goal_note` 非空时表示「这一轮没完全做完」,要把原因交代给模型,
        避免它把未完成说成已完成。
        """
        tool_data = self._format_tool_results(tool_results)
        facts = self._build_execution_facts(tool_results)
        if facts:
            tool_data = f"{tool_data}\n\n{facts}"
        ctx_block = self._build_context_block(context, user_input)
        if selected_skill and selected_skill.method:
            return await self._generate_with_methodology(
                user_input, tool_data, selected_skill.method, selected_skill.steps,
                ctx_block=ctx_block, profile_block=profile_block,
                capability_block=capability_block, goal_note=goal_note,
            )
        return await self._generate_direct(
            user_input, tool_data, ctx_block=ctx_block,
            profile_block=profile_block, capability_block=capability_block,
            goal_note=goal_note,
        )

    async def stream(
        self,
        user_input: str,
        tool_results: Dict[str, ToolResult],
        selected_skill: Optional[Skill] = None,
        context: Optional[Context] = None,
        profile_block: str = "",
        capability_block: str = "",
        goal_note: str = "",
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncIterator[str]:
        """流式输出(逐 token)"""
        tool_data = self._format_tool_results(tool_results)
        facts = self._build_execution_facts(tool_results)
        if facts:
            tool_data = f"{tool_data}\n\n{facts}"
        ctx_block = self._build_context_block(context, user_input)
        if selected_skill and selected_skill.method:
            prompt = self._build_prompt(user_input, tool_data,
                                        selected_skill.method, selected_skill.steps,
                                        ctx_block=ctx_block)
        else:
            prompt = self._build_direct_prompt(user_input, tool_data, ctx_block=ctx_block)
        if goal_note:
            prompt = f"{prompt}\n\n{goal_note}"

        if images:
            from llm_chat_skill.core.runtime.image_payload import build_content_parts

            user_content: Any = build_content_parts(prompt, images)
        else:
            user_content = prompt
        async for token in self.llm.stream([
            {"role": "system", "content": self.system_prompt(profile_block, capability_block)},
            {"role": "user", "content": user_content},
        ]):
            yield token

    async def _generate_with_methodology(
        self, user_input: str, tool_data: str, method: str, steps: List,
        ctx_block: str = "", profile_block: str = "", capability_block: str = "",
        goal_note: str = "",
    ) -> str:
        prompt = self._build_prompt(user_input, tool_data, method, steps, ctx_block=ctx_block)
        if goal_note:
            prompt = f"{prompt}\n\n{goal_note}"
        resp = await self.llm.chat_with_retry([
            {"role": "system", "content": self.system_prompt(profile_block, capability_block)},
            {"role": "user", "content": prompt},
        ])
        self.logger.info("Orchestrator", "回答生成完成")
        return resp

    async def _generate_direct(
        self, user_input: str, tool_data: str, ctx_block: str = "",
        profile_block: str = "", capability_block: str = "",
        goal_note: str = "",
    ) -> str:
        prompt = self._build_direct_prompt(user_input, tool_data, ctx_block=ctx_block)
        if goal_note:
            prompt = f"{prompt}\n\n{goal_note}"
        resp = await self.llm.chat_with_retry([
            {"role": "system", "content": self.system_prompt(profile_block, capability_block)},
            {"role": "user", "content": prompt},
        ])
        self.logger.info("Orchestrator", "回答生成完成")
        return resp

    def _build_prompt(self, user_input, tool_data, method, steps, ctx_block: str = ""):
        if steps:
            rendered = []
            for s in steps:
                if hasattr(s, "name") and s.name:
                    rendered.append(s.name)
                elif hasattr(s, "id"):
                    rendered.append(s.id)
                else:
                    rendered.append(str(s))
            steps_str = " -> ".join(rendered)
        else:
            steps_str = "无"
        history = f"\n{ctx_block}\n" if ctx_block else ""
        return f"""用户需求:{user_input}
{history}
技能方法论:
{method}

技能步骤:{steps_str}

获取到的数据:
{tool_data}

请遵守用户指定的输出范围。只要求结果时只输出结果，不再附带解释、步骤或核对说明。"""

    def _build_direct_prompt(self, user_input, tool_data, ctx_block: str = ""):
        history = f"\n{ctx_block}\n" if ctx_block else ""
        return f"""用户需求:{user_input}
{history}
获取到的数据:
{tool_data}

请基于这些数据准确回答。只要求结果时只输出结果，不附带解释、步骤或核对说明。"""

    def _build_context_block(self, context: Optional[Context], user_input: str = "") -> str:
        """把对话上下文历史拼接成块,供 LLM 看到之前几轮对话。

        空 / None / 首轮 → 返回空串(不影响 prompt)。
        """
        if context is None:
            return ""
        lines = []
        for blk in (context.system_block(), context.summary_block()):
            if blk:
                lines.append(blk)
                lines.append("")
        # 剔除"本轮 user_input"之后的历史 —— 不能靠砍最后一条:
        # 并发场景下最后一条未必是本轮输入。
        # 历史窗口：原来固定只看最近 6 条消息（3 轮），长会话里"回到第 11 轮"会失忆，
        # 模型甚至回"本会话只到 3 轮"（2026-12-24 实测）。常规给 30 条 / 3500 token，
        # 总结/时间线请求给 60 条 / 5000 token。
        summary_request = _is_global_summary_request(user_input)
        budget = 5000 if summary_request else 3500
        history = context.to_llm_messages(
            max_tokens=budget, exclude_content=user_input
        )
        prior = [
            m for m in history
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]
        window = prior[-60:] if summary_request else prior[-30:]
        if prior:
            lines.append("【对话历史】")
            lines.extend(history_lines(window, user_input, 400, summary=summary_request))
        excerpt = (getattr(context, "metadata", None) or {}).get(
            "correction_target_excerpt"
        )
        if excerpt:
            lines.append("【用户正在纠正的历史回答（以这里的原文为准核对，不要否认）】")
            lines.append(excerpt)
        return "\n".join(lines).strip()

    def _build_execution_facts(self, tool_results: Dict[str, ToolResult]) -> str:
        """本轮执行事实：哪些工具成了、哪些挂了、真实产物是什么。

        ## 为什么要有这一段

        实机事故（2026-12-04 16:00）：4 个工具失败 3 个，回答却说"成片已经有了"，
        让用户去看三周前的旧 mp4。工具的原始错误虽然在 prompt 里（`[错误] xxx`），
        但那只是流水账 —— **模型看不到"所以这一轮其实什么都没产出"这个结论**。

        把结论摆在模型眼前，比在提示词里写"不要夸大"管用。
        """
        results = tool_results or {}
        if not results:
            return ""
        ok = [n for n, r in results.items() if getattr(r, "success", False)]
        bad = [n for n, r in results.items() if not getattr(r, "success", False)]
        artifacts: List[str] = []
        for result in results.values():
            data = getattr(result, "data", None)
            if not isinstance(data, dict):
                continue
            for item in data.get("artifacts") or []:
                if isinstance(item, dict):
                    name = str(item.get("path") or item.get("name") or "").strip()
                    if name and name not in artifacts:
                        artifacts.append(name)
        lines = [
            "【本轮执行事实】",
            f"- 调用成功：{'、'.join(ok) if ok else '无'}",
            f"- 调用失败：{'、'.join(bad) if bad else '无'}",
            f"- 本轮真实产物：{'、'.join(artifacts) if artifacts else '无'}",
            "只能引用上面列出的产物；失败的工具没有产出任何东西，"
            "不要把没做成的说成做成了。",
        ]
        return "\n".join(lines)

    def _format_tool_results(self, tool_results: Dict[str, ToolResult]) -> str:
        if not tool_results:
            return "(无数据)"
        lines = []
        for name, r in tool_results.items():
            lines.append(f"### {name}")
            if r.success:
                lines.append(r.content if hasattr(r, "content") else str(r.data))
            else:
                lines.append(f"[错误] {r.error}")
            lines.append("")
        return "\n".join(lines)
