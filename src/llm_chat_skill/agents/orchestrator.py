"""Orchestrator Agent - 流转中枢:整合数据、生成回答"""
from typing import Any, Dict, List, Optional, AsyncIterator

from llm_chat_skill.core.runtime.agent_base import BaseAgent
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.agents.confirm import clip_head_tail
from llm_chat_skill.skills.manager import Skill
from llm_chat_skill.tools.base import ToolResult


class OrchestratorAgent(BaseAgent):
    """Orchestrator Agent - 流转中枢

    职责:
    1. 整合数据 - 将工具获取的数据整合
    2. 生成回答 - 按技能方法论组织回答
    """

    name = "Orchestrator"

    #: 基础人设
    _BASE_PROMPT = """你是一个专业的回答生成助手。
根据用户需求和获取的数据,生成完整、有条理的回答。
若提供了技能方法论,请严格按方法论组织回答;若未提供,则直接基于数据生成回答。

【输出约束 - 极易违反,务必遵守】
你的输出会**原样显示给用户**,所以只能写"要给用户看的回答正文":
- 绝对不要输出 <tool_call>、</tool_call>、<tool>、<function> 这类标签 —— 它们不属于回答,不是你该生成的东西
- 不要在回答里写 ```json 的工具调用计划或参数 JSON —— 工具由别的环节执行,不需要你复述
- 不要输出 <think>、 reasoning 之类的内部过程标记
- 需要展示代码给用户看时,用 ```python 代码块是可以的;但不要把代码伪装成工具调用
- 展示"已写入/已生成"的代码时,必须逐字照抄工具实际写入的内容;工具结果里只有路径、没有文件内容时,
  只如实说明已写入及路径,不要自行编一份代码冒充磁盘上的真实文件
违反以上任何一条,用户看到的就是一堆看不懂的标记,而不是你本来想给的答案。"""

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

请按上述方法论和步骤,生成一个完整、有条理的回答。"""

    def _build_direct_prompt(self, user_input, tool_data, ctx_block: str = ""):
        history = f"\n{ctx_block}\n" if ctx_block else ""
        return f"""用户需求:{user_input}
{history}
获取到的数据:
{tool_data}

请基于这些数据生成一个准确、简洁的回答。"""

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
        history = context.to_llm_messages(
            max_tokens=1500, exclude_content=user_input
        )
        prior = [
            m for m in history
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]
        if prior:
            lines.append("【对话历史】")
            for idx, m in enumerate(prior[-6:]):
                role = "用户" if m["role"] == "user" else "助手"
                content = (m["content"] or "").strip()
                # 最近一条助手消息保留**头尾**：待确认的方案几乎总是写在结尾，
                # 只留头部就等于把方案裁掉了（2026-12-04 实机）。
                is_last_assistant = (
                    idx == len(prior[-6:]) - 1 and m["role"] == "assistant"
                )
                if is_last_assistant:
                    content = clip_head_tail(content, 400)
                elif len(content) > 400:
                    content = content[:400] + "..."
                lines.append(f"- {role}: {content}")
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
