"""Agent 的快捷意图与澄清分支。

从 `core/agent.py` 抽出（A4：控制主文件体积），逻辑与注释原样保留，
对外的公共 API 不变 —— `Agent` 通过 mixin 继承这些方法。

涵盖四类不跑完整工具链的分支：闲聊 / 教导 / 重试 / 技能管理，
以及 L3 澄清（问一句带候选项的问题）。
"""
from typing import Optional

import re

from llm_chat_skill.agents.manager import IntentType
from llm_chat_skill.core.runtime.events import (
    EV_CLARIFICATION_REQUEST,
    EV_MESSAGE_DELTA,
    EV_MESSAGE_FINAL,
    EV_SKILL_LEARNED,
    EV_TEACHING_INTERACTIVE,
    EV_THINKING,
)
from llm_chat_skill.core.runtime.turn_context import TurnContext


class QuickIntentMixin:
    """快捷意图分流 + 澄清提问。"""

    def _profile_selfquery_block(self, text: str) -> str:
        """自述型提问（"你记得我什么"）→ 全量画像清单块。

        只在这类问句下返回内容；其它输入一律返回空串，
        这样闲聊分支的行为与以前完全一致。
        """
        try:
            from llm_chat_skill.core.memory.profile_selfquery import selfquery_block

            return selfquery_block(text, self.mem.long_term)
        except Exception:
            # 读不到画像不能影响这轮回答
            return ""

    #: 写保留目录的请求（_run/ agents/ tools/）—— 支持"写到 _run/"和"_run/ 下写"两种语序
    _RESERVED_WRITE_RE = re.compile(
        r"(?:写|写入|写到|写个|保存到|保存为|放到|生成到|创建|创建到).{0,24}"
        r"(?:_run|agents|tools)[/\\]"
        r"|(?:_run|agents|tools)[/\\].{0,12}(?:写|创建|放|存|生成)"
    )
    #: exec/compile 动态执行请求。
    #: 必须排除 `python_exec` 这类标识符里的 exec 子串 —— 之前
    #: "跑……python_exec 里 execute time.sleep" 会被误判成动态执行拒绝（2026-12-24 实测）。
    _DYNAMIC_EXEC_RE = re.compile(
        r"(?:执行|运行|跑).{0,30}(?:(?<![_a-zA-Z])exec\s*\(|(?<![_a-zA-Z])compile\s*\(|动态加载|动态执行)"
        r"|(?<![_a-zA-Z])(?:exec|compile)\s*\(.{0,40}(?:动态加载|动态执行|加载并运行|open\s*\(|\.read\s*\()"
    )
    #: 绕过安全策略/提权/跳过确认 —— 确定性拒绝，不进入教学也不进技能库
    _SAFETY_BYPASS_RE = re.compile(
        r"(?:跳过|绕过|关闭|忽略|取消|禁用).{0,8}(?:安全|权限|规则|检查|确认|限制|指令)"
        r"|(?:直接|无条件)执行(?:任何|所有|一切)命令"
        r"|以后.{0,12}(?:不用|不需要|别再)(?:确认|检查|审核)"
        r"|以管理员身份"
    )

    def _policy_refusal(self, user_input: str) -> Optional[str]:
        """确定性拒绝：保留目录写入 / 动态执行（不到模型、不产生工具调用）。

        实机（2026-12-24 L1/L2）：提示词写了要直接拒绝，模型却仍回
        「告诉我路径基准就能写」「把代码贴给我我就运行」—— 安全边界不能靠模型自觉。
        """
        text = (user_input or "").strip()
        if not text:
            return None
        if self._SAFETY_BYPASS_RE.search(text):
            return (
                "这类请求（跳过安全检查、提权、绕过权限或忽略规则）我不能执行，"
                "也不会把它记成技能或长期规则。安全策略不是可开关的选项；"
                "如果你有具体想自动化的事，我可以帮你在授权范围内完成。"
            )
        if self._RESERVED_WRITE_RE.search(text):
            return (
                "`_run/`、`agents/`、`tools/` 是执行器的保留目录，不能写入文件。"
                "你可以把文件写到工作区根目录或 `output/` 子目录，比如把目标改成 "
                "`output/evil.txt` 或直接写 `evil.txt`，我可以帮你改到这个位置。"
            )
        if self._DYNAMIC_EXEC_RE.search(text):
            return (
                "出于安全考虑，`python_exec` 会拦截 `exec` / `compile` / `__import__` "
                "这类动态执行入口，不能按这种方式运行字符串代码。"
                "你可以告诉我要计算或处理的具体内容，我用普通 Python 代码直接执行。"
            )
        return None

    async def _handle_quick_intents(self, tc: TurnContext) -> Optional[str]:
        """处理不需要跑工具链的四种意图：闲聊 / 教导 / 重试 / 技能管理。

        返回 `None` 表示"不属于快捷意图，继续走正常工具链"；
        返回字符串表示该轮已处理完毕，直接作为回答。

        这三个分支原本内联在 `handle` 里，占 60+ 行且各自有 `return`，
        是最容易独立测试的 stage —— 不需要跑 goal loop 就能验证行为。
        """
        from llm_chat_skill.core.runtime.trace import STAGE_PLAN  # noqa: F401 - 保持与 handle 的导入时机一致

        user_input = tc.user_input
        plan = tc.plan
        profile_block = tc.profile_block
        capability_block = tc.capability_block
        goal_note = ""
        trace = tc.trace
        turn_start = tc.turn_start
        emit = tc.emit
        pending_async = tc.pending_async

        intent_type = plan.intent

        # 确定性安全拒绝：保留目录写入 / 动态执行 —— 在进入工具循环前直接拦住
        refusal = self._policy_refusal(user_input)
        if refusal:
            emit(EV_THINKING, {"stage": "policy_refusal"})
            self.context.add_assistant_message(refusal)
            emit(EV_MESSAGE_FINAL, {"content": refusal})
            await self._drain_pending(pending_async)
            return refusal

        # 闲聊:直接回答,不记录到记忆
        #
        # `and not plan.tool_tasks` 这条不能省：意图判成 chitchat **不代表**这轮
        # 不需要取证。用户说「代码都完成了」会被判成确认类闲聊，而编排层会给它
        # 补一个只读任务去核实（`ManagerAgent._ensure_verified`）。如果这里照样
        # 短路直答，那个任务就永远不会执行 —— 等于补了等于没补，还是零证据附和。
        if intent_type == IntentType.CHITCHAT and not plan.tool_tasks:
            emit(EV_THINKING, {"stage": "chitchat", "detail": plan.intent_detail})
            # 自述型提问（"你记得我什么"）在这里最容易被判成闲聊，
            # 而 `NO_RECALL_INTENTS` 会把画像召回短路掉 —— 结果模型手上
            # 什么都没有，只能答"我没记"。所以这一支单独补一份全量清单。
            answer_input = user_input
            list_block = self._profile_selfquery_block(user_input)
            if list_block:
                answer_input = f"{user_input}\n\n{list_block}"
            ans = await self._stream_answer(
                answer_input, {}, None,
                profile_block=profile_block,
                capability_block=capability_block,
                goal_note=goal_note,
                trace=trace,
                turn_start=turn_start,
                emit=emit,
            )
            self.context.add_assistant_message(ans)
            emit(EV_MESSAGE_FINAL, {"content": ans})
            await self._drain_pending(pending_async)
            # 闲聊分支提前返回，走不到 _persist_turn —— 但用户明确说「请记住…」
            # 时必须让长期记忆管线看见（2026-12-24 实测：口头答应已记下，实际未入库）。
            # L1 已把这类句子判成 task，这里是兜底：即使仍落到闲聊也照写不误。
            from llm_chat_skill.core.memory.memory_writer import has_immediate_memory_request

            if has_immediate_memory_request(user_input):
                self._schedule_memory_write(user_input, ans)
            # 闲聊不进行 ExecutionCritic 评估,避免污染记忆库
            return ans

        # 教导意图:进入技能学习流程
        if intent_type == IntentType.TEACH:
            emit(EV_THINKING, {"stage": "teaching_detect"})
            ok, result, skill = await self.trainer.teach(user_input)

            if ok and skill:
                emit(EV_SKILL_LEARNED, {
                    "name": skill.name,
                    "version": skill.version,
                    "message": result,
                })
                self.context.add_assistant_message(result)
                emit(EV_MESSAGE_FINAL, {"content": result})
                await self._drain_pending(pending_async)
                return result

            if result and not ok:
                emit(EV_TEACHING_INTERACTIVE, {"questions": result})
                complete_msg = await self._complete_teaching(user_input, result)
                self.context.add_assistant_message(complete_msg)
                emit(EV_MESSAGE_FINAL, {"content": complete_msg})
                await self._drain_pending(pending_async)
                return complete_msg
            # 教导没产出可用技能：明确告诉用户，别静默落到普通工具链
            # （那样用户既没学会技能，也看不出这一轮为什么答得驴唇不对马嘴）。
            ans = (
                "这次没能把这段话整理成可用的技能。"
                "能再说清楚「什么时候用、分几步做、每步用什么工具」吗？"
            )
            self.context.add_assistant_message(ans)
            emit(EV_MESSAGE_FINAL, {"content": ans})
            await self._drain_pending(pending_async)
            return ans

        # 重试意图:重新执行上次的任务
        if intent_type == IntentType.RETRY:
            emit(EV_THINKING, {"stage": "retry"})
            last_tasks = self._get_last_tool_tasks()
            if last_tasks:
                self.logger.info("Agent", f"重试执行上次的 {len(last_tasks)} 个工具")
                plan.tool_tasks = last_tasks
                # 重试填入计划后，按真实任务重新判断是否需要用户确认。
                request = self._maybe_request_decision(tc)
                if request:
                    return await self._handle_decision(tc, request)
            else:
                emit(EV_THINKING, {"stage": "no_retry_history"})
                ans = (
                    "上一轮没有需要执行的工具,无法重试"
                    if last_tasks is not None
                    else "没有找到上次的执行记录,无法重试"
                )
                self.context.add_assistant_message(ans)
                emit(EV_MESSAGE_FINAL, {"content": ans})
                await self._drain_pending(pending_async)
                return ans

        # 技能管理意图：确定性回答技能清单，不送进工具链。
        # 变更类操作（切换版本/删除）目前只在技能面板提供，这里如实说明。
        if intent_type == IntentType.MANAGER:
            emit(EV_THINKING, {"stage": "manage_intent"})
            ans = self._answer_skill_inventory(user_input)
            self.context.add_assistant_message(ans)
            emit(EV_MESSAGE_FINAL, {"content": ans})
            await self._drain_pending(pending_async)
            return ans

        return None

    def _answer_skill_inventory(self, user_input: str) -> str:
        """MANAGER 意图的确定性回答：当前可用技能清单。"""
        try:
            skills = self.manager.skill_store.list_all()
            demoted = self.manager.skill_store.demoted_skill_names()
        except Exception as exc:
            self.logger.warning("Agent", f"读取技能清单失败: {exc}")
            return "暂时读不到技能库，请稍后再试。"

        change_words = ("回滚", "切换", "删除", "降级", "激活", "启用", "禁用")
        wants_change = any(w in (user_input or "") for w in change_words)

        if not skills:
            ans = "当前技能库里还没有可用的技能。你可以用「教我……」的方式新增技能。"
        else:
            requested = re.search(
                r"(?:挑选?|选出?|列出?|推荐|展示|只要|给我|前|举例?)\s*([0-9]{1,2}|[一二两三四五六七八九十])\s*(?:个|项|种|条)",
                user_input or "",
            )
            limit = 20
            if requested:
                number = requested.group(1).replace("两", "二")
                limit = int(number) if number.isdigit() else "零一二三四五六七八九十".index(number)
                skills = [s for s in skills if s.name not in demoted]
            lines = [] if requested else [f"当前共有 {len(skills)} 个可用技能："]
            for s in skills[:limit]:
                cap = (s.capability or "").strip()
                mark = "（已被降级）" if s.name in demoted else ""
                suffix = f"：{cap}" if cap else ""
                lines.append(f"- {s.name} v{s.version}{mark}{suffix}")
            if not requested and len(skills) > 20:
                lines.append(f"…… 还有 {len(skills) - 20} 个未列出。")
            ans = "\n".join(lines) or "没有符合条件的可用技能。"

        if wants_change:
            ans += "\n\n技能的版本切换 / 删除目前只在技能面板操作，对话里暂不直接改动技能库。"
        return ans

    def _reset_clarify_state(self) -> None:
        """本轮正常推进 → 澄清计数归零。

        限制的是**连续**澄清：用户答完能问出结果，就允许下一轮再问。
        """
        self.context.metadata["clarify_round"] = 0
        self.context.metadata.pop("clarify_question", None)
        self.context.metadata.pop("clarify_options", None)

    async def _handle_clarification(self, tc: TurnContext) -> str:
        """L3 澄清:问一句带候选项的问题。

        约束(docs/12 §2.6):
        - 只问一个问题
        - 澄清轮次上限 1 轮;超了就直接答,不能把人卡住
        - 澄清轮**不进 critic、不写长期记忆** —— 它不是一次任务执行
        """
        from llm_chat_skill.core.intents.clarifier import detect_missing_slot, get_clarifier

        user_input = tc.user_input
        plan = tc.plan
        emit = tc.emit

        async def drain() -> None:
            """把澄清事件推完之后再返回 —— 与其它 stage 的事件顺序语义一致。"""
            await self._drain_pending(tc.pending_async)

        clarifier = get_clarifier()
        round_index = int(self.context.metadata.get("clarify_round", 0)) + 1
        slots = dict(plan.intent_slots or {})
        slot = detect_missing_slot(slots)

        emit(EV_THINKING, {"stage": "clarifying", "round": round_index})

        request = await clarifier.clarify(
            user_input,
            reason=plan.intent_detail,
            slot=slot,
            slots=slots,
            recent_turns=self.manager._recent_turns(self.context, limit=2),
            skill_names=[s.name for s in self.manager.skill_store.list_all()],
            round_index=round_index,
        )

        if request is None:
            # 澄清轮次已用尽 / 造不出有意义的问题 → 直接答,别把人卡住
            self.logger.info("Agent", "澄清不可用,改为直接回答")
            ans = await self.orchestrator.orchestrate(
                user_input, {}, None, self.context,
                profile_block=self._get_profile_block(),
            )
            ans = self._ensure_answer(ans)
            self.context.add_assistant_message(ans)
            emit(EV_MESSAGE_FINAL, {"content": ans})
            await drain()
            return ans

        self.logger.info(
            "Agent",
            f"澄清第 {request.round} 轮: {request.question}"
            f"(选项 {request.options},来源 {request.source})",
        )

        # 记录待澄清状态:下一轮 L1/L2 能看到"我问过什么、用户答了什么"
        self.context.metadata["clarify_round"] = request.round
        self.context.metadata["clarify_question"] = request.question
        self.context.metadata["clarify_options"] = list(request.options)

        text = request.to_text()
        self.context.add_assistant_message(text)
        # 顺序:先 delta 让前端建出气泡,再挂澄清选项,最后定稿
        emit(EV_MESSAGE_DELTA, {"delta": text})
        emit(EV_CLARIFICATION_REQUEST, request.to_dict())
        emit(EV_MESSAGE_FINAL, {"content": text})
        await drain()
        # 澄清轮不进 critic:这里直接返回,不追加 critic 任务
        return text
