"""Agent 的轮次流水线：规划 → 执行工具链 → 重规划 → 生成回答。

从 `core/agent.py` 抽出（A4：控制主文件体积），逻辑与注释原样保留，
对外的公共 API 不变 —— `Agent` 通过 mixin 继承这些方法。

本模块假定宿主类提供：`manager` / `learning` / `orchestrator` / `dag` /
`dag_enabled` / `context` / `working` / `session_id` / `logger` / `trace_id`，
以及 `_goal_loop_enabled` / `_goal_max_rounds` / `_goal_budget_s` /
`_extract_entities` / `_stream_answer` / `_ensure_answer` /
`_collect_artifacts` 等方法。
"""
import time
from typing import Dict, List

from llm_chat_skill.agents.learning import ToolTask
from llm_chat_skill.agents.manager import IntentType
from llm_chat_skill.core.runtime.events import (
    EV_MESSAGE_DELTA,
    EV_MESSAGE_FINAL,
    EV_PLAN,
    EV_THINKING,
)
from llm_chat_skill.core.runtime.turn_context import TurnContext
from llm_chat_skill.core.policy.exception_policy import downgrade


class TurnPipelineMixin:
    """阶段 1/3/4：规划、执行、合成。"""

    async def _plan_turn(self, tc: TurnContext) -> None:
        """阶段 1：意图规划。结果写回 `tc.plan`。"""
        emit = tc.emit
        self._emit_decision_resolution(tc)   # 上一轮决策已消费 → 通知前端收起卡片
        emit(EV_THINKING, {"stage": "planning"})
        plan_start = time.perf_counter()
        plan = await self.manager.plan(
            tc.user_input,
            self.context,
            session_id=self.session_id,
            profile_block=tc.profile_block,
            images=tc.images,
        )
        tc.plan = plan

        if tc.trace is not None:
            from llm_chat_skill.core.runtime.trace import STAGE_PLAN

            tc.trace.since(STAGE_PLAN, plan_start)
            tc.trace.intent_layer = plan.intent_layer or ""
            tc.trace.intent = str(getattr(plan.intent, "value", plan.intent))
            tc.trace.intent_confidence = float(plan.intent_confidence or 0.0)

        # 工作记忆：计划进工作台，供重规划 / 回答 / 重试读取
        if self.working is not None:
            self.working.set_plan(plan)

    async def _execute_goal_loop(self, tc: TurnContext) -> None:
        """阶段 3：执行工具链（含重规划）。

        一轮规划常常做不完:要造工具、要先查再算、要失败重来。
        循环由规划层的 `goal_done` 驱动 —— 它说"够了"就停,
        所以「你好」「算 1+1」这类请求行为和以前完全一样(只跑一轮)。
        """
        from llm_chat_skill.core.runtime.goal_runner import run_goal_loop

        emit = tc.emit
        emit(EV_PLAN, {
            "intent": tc.plan.intent,
            "skill": tc.skill_name,
            "tasks": tc.plan.tool_tasks,
        })

        # 提取实体,供 Skill DAG 的 params 用 (${user_input.city})
        tc.entities = self._extract_entities(tc.user_input)

        # 让子智能体知道"这是谁在问"、"前面聊到哪了"
        try:
            from llm_chat_skill.core.subagents import default_tree_state, push_tree, set_current_context

            # 共享主对话上下文 —— 否则子智能体不知道"发"指的是什么。
            # 给**快照**而不是本体:子智能体是并发跑的(gather),
            # 共享本体会看到互相穿插的消息列表。快照不带 sink,
            # 也不会把子智能体看到的东西再落一遍库。
            set_current_context(self.context.snapshot())
            # 本次 turn 的委派树名额（docs/29 §5.3）：深度 × 扇出各自合法时
            # 总量仍可能荒谬，节点数是最接近真实成本的那道闸门。
            push_tree(default_tree_state())
            # 预算树根：一次 turn 一个，额度 = 目标循环的步数预算。
            # 关掉开关就退化成"各节点独立记账"（改造前的行为）。
            from llm_chat_skill.infra.config import config as cfg

            if bool(getattr(cfg, "subagent_budget_tree_enabled", True)):
                from llm_chat_skill.core.runtime.budget_tree import make_root, push_budget_node

                push_budget_node(make_root(self._goal_max_steps()))
        except Exception as exc:
            downgrade(exc, where='core/agent.py')

        tools_start = time.perf_counter()
        goal = await run_goal_loop(
            first_plan=tc.plan,
            plan_fn=lambda prior: self._replan(tc, prior),
            execute_fn=lambda p: self._run_plan_tasks(tc, p),
            emit=emit,
            enabled=self._goal_loop_enabled(),
            max_rounds=self._goal_max_rounds(),
            max_steps=self._goal_max_steps(),
            budget_s=self._goal_budget_s(),
            is_clarify=lambda p: getattr(p, "intent", None) == IntentType.CLARIFY,
        )
        tc.goal = goal
        tc.tool_results = goal.tool_results

        # 工作记忆：本轮工具返回 + 最终计划（回答/重试都从这里取，不再靠局部变量传递）
        if self.working is not None:
            self.working.set_tool_results(tc.tool_results)
            self.working.set_plan(tc.plan)
        emit(EV_THINKING, {"stage": "goal_loop_done", **goal.to_dict()})

        # 存储本次 tool_tasks 用于重试
        # 独立字段,不挂在 messages[-1] 上 —— 挂消息会挂错
        # (写到这里时最后一条还是用户消息),而且空列表会被
        # 当成"没有记录",导致重试重跑更早一轮的旧工具。
        self.context.set_last_tool_tasks(tc.plan.tool_tasks)

        if tc.trace is not None:
            from llm_chat_skill.core.runtime.trace import STAGE_TOOLS

            tc.trace.since(STAGE_TOOLS, tools_start)
            tc.trace.tool_count = len(tc.tool_results)
            tc.trace.tool_failed = sum(
                1 for r in tc.tool_results.values() if not getattr(r, "success", True)
            )

    async def _run_plan_tasks(self, tc: TurnContext, plan) -> Dict:
        """执行一份计划里的工具任务（`run_goal_loop` 每轮的 execute_fn）。

        DAG 优先：如果启用了 Skill DAG 且计划关联到了带结构化 steps 的技能，
        先用 `DAGExecutor` 把 `skill.steps` 翻成 ToolTask；翻不出来再退回
        规划层给的 `tool_tasks`。
        """
        emit = tc.emit
        results: Dict = {}
        if not plan.tool_tasks:
            return results
        emit(EV_THINKING, {"stage": "tools_running", "count": len(plan.tool_tasks)})

        async def on_tool_event(event: str, payload: dict):
            emit(event, payload)

        planned_tasks: List[ToolTask] = []
        used_dag = False
        if self.dag_enabled and plan.selected_skill and plan.selected_skill.has_structured_steps():
            skill_tasks, issues = self.dag.skill_to_tasks(plan.selected_skill)
            for i in issues:
                emit(EV_THINKING, {"stage": "dag_skip", "issue": i})
            if skill_tasks:
                planned_tasks = skill_tasks
                used_dag = True
                emit(EV_THINKING, {
                    "stage": "skill_dag_used",
                    "skill": plan.selected_skill.name,
                    "count": len(planned_tasks),
                })

        if not used_dag:
            for i, t in enumerate(plan.tool_tasks):
                task_id = t.get("id") or f"t{i+1}"
                planned_tasks.append(ToolTask(
                    id=task_id,
                    type=t.get("type", ""),
                    params=t.get("params", {}),
                    depends_on=list(t.get("depends_on", []) or []),
                    retry=int(t.get("retry", 0) or 0),
                    timeout_s=int(t.get("timeout_s", 30) or 30),
                    fallback_to=t.get("fallback_to"),
                ))
            # 写文件与运行同名脚本被并列规划时，补上「先写后跑」的依赖
            # （docs/40 P1-1：并行执行导致 python_exec 报「脚本不存在」）
            from llm_chat_skill.core.runtime.plan_deps import fill_script_dependencies

            added = fill_script_dependencies(planned_tasks)
            if added:
                emit(EV_THINKING, {"stage": "deps_filled", "edges": added})
        tc.planned_tasks = planned_tasks
        return await self.learning.execute_dag(
            planned_tasks, on_tool_event,
            user_input={"text": tc.user_input, **tc.entities}
        )

    async def _replan(self, tc: TurnContext, prior_findings: str):
        """目标没做完 → 带着上一轮的结论重新规划，并更新 `tc.plan`。"""
        # 上一轮的结论进工作记忆，重规划时回灌（goal_runner 没给就用已记的）
        if self.working is not None:
            if prior_findings:
                self.working.add_finding(prior_findings)
            prior_findings = prior_findings or self.working.findings_text()
        new_plan = await self.manager.plan(
            tc.user_input,
            self.context,
            session_id=self.session_id,
            profile_block=tc.profile_block,
            prior_findings=prior_findings,
        )
        tc.plan = new_plan
        return new_plan

    async def _synthesize(self, tc: TurnContext) -> str:
        """阶段 4：生成回答、落库、把产物推给前端。"""
        emit = tc.emit
        goal_note = ""
        # 没真的做完时,要把原因交给回答层 —— 不能说得像全成了
        if tc.goal is not None and not tc.goal.completed:
            goal_note = (
                f"注意：这一轮没有完全完成目标（{tc.goal.explanation}，"
                f"共跑了 {tc.goal.rounds} 轮）。回答时必须如实说明"
                f"哪些部分没做成、卡在哪,不要把未完成说成已完成。"
            )
            emit(EV_THINKING, {"stage": "goal_incomplete", "detail": goal_note})
        emit(EV_THINKING, {"stage": "synthesizing"})
        try:
            ans = await self._stream_answer(
                tc.user_input, tc.tool_results, tc.skill,
                images=tc.images,
                profile_block=tc.profile_block,
                capability_block=tc.capability_block,
                goal_note=goal_note,
                trace=tc.trace,
                turn_start=tc.turn_start,
                emit=emit,
            )
        except Exception:
            # 流式通道挂了就退到非流式一次性生成 —— 用户至少能拿到答案
            from llm_chat_skill.core.runtime.answer_filter import filter_answer

            ans = await self.orchestrator.orchestrate(
                tc.user_input, tc.tool_results, tc.skill, self.context,
                profile_block=tc.profile_block,
                capability_block=tc.capability_block,
                goal_note=goal_note,
            )
            ans = filter_answer(ans)  # 同样挡住幻觉的 tool_call 标记
            emit(EV_MESSAGE_DELTA, {"delta": ans})

        ans = self._ensure_answer(ans)
        # 出口硬闸：回答里承诺的文件必须真的存在、真的来自本会话
        # （2026-12-04 实机：工具全挂却回答"成片已经有了"）
        ans = self._verify_deliverables(ans, tc.tool_results)
        # 本轮的工具计划跟着这条助手消息一起落库 —— 会话恢复后
        # 才能知道上一轮调了哪些工具(重试要用)。
        self.context.add_assistant_message(ans, tool_tasks=tc.plan.tool_tasks)
        # 把本轮产物一起给前端 —— 否则"生成的视频/报表"做出来了用户也看不到
        emit(EV_MESSAGE_FINAL, {
            "content": ans,
            "artifacts": self._collect_artifacts(tc.tool_results),
        })

        tc.duration_ms = (time.time() - tc.start) * 1000
        self.logger.info("Agent", f"DONE: {tc.duration_ms:.0f}ms")
        return ans
