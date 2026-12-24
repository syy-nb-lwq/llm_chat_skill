"""Orchestrator Agent - 流转中枢:整合数据、生成回答"""
import re
from typing import Any, Dict, List, Optional, AsyncIterator

from llm_chat_skill.core.runtime.agent_base import BaseAgent
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.agents.confirm import clip_head_tail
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

【事实一致性 - 极易犯错】
- 用户说「刚才 / 上面 / 前面的文档或数字」时,以**本会话历史**里刚得到的结论为准;历史里已经有的数字直接用
- 如果工具结果与会话历史里的数字/结论矛盾,必须在回答里指出矛盾并核对,不要直接覆盖结论或写进文件
- 用户要求「总结今天聊过的所有话题 / 总结整个对话」时,必须覆盖本会话**从头到尾的所有话题**
  (按时间顺序逐项列出),不能只总结最近一两轮;历史里没有的不要编

【实事求是 - 不许补写结果】
- 环境/依赖检测、子智能体回执、工具执行结果,只能转述**工具真实返回**的内容;
  工具没说或失败了就如实说,不能自行补出"检测结果/子任务结论"
- 写「本周项目进展 / 周报」类内容而用户没给事实时,先问要点或明确标注假设,
  不要把工作区里遗留的旧笔记/模板当成本周项目事实
- 用户要求 JSON / 只要某格式时,严格输出可解析内容,不要额外包代码围栏或加说明文字
- 改完文件若发现字段/口径不一致,当轮读回改正,不要把确认再改推给用户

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
            for idx, m in enumerate(window):
                role = "用户" if m["role"] == "user" else "助手"
                content = (m["content"] or "").strip()
                # 最近一条助手消息保留**头尾**：待确认的方案几乎总是写在结尾，
                # 只留头部就等于把方案裁掉了（2026-12-04 实机）。
                is_last_assistant = (
                    idx == len(window) - 1 and m["role"] == "assistant"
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
