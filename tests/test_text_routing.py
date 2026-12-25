"""真实对话复现的路由、格式和子任务交付问题。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from llm_chat_skill.agents.manager import ManagerAgent
from llm_chat_skill.agents.manager_types import IntentType, PlanResult
from llm_chat_skill.core.intents.intent_labels import IntentLabel, build_system_prompt
from llm_chat_skill.core.intents.llm_judge import IntentDecision
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.core.runtime.agent_intents import QuickIntentMixin
from llm_chat_skill.core.runtime.answer_filter import single_total_reply, wants_single_total
from llm_chat_skill.core.subagents import SubAgentPool, SubAgentTask


def direct():
    return IntentDecision(label=IntentLabel.TASK, confidence=0.98, slots={"mode": "text"})


def test_compact_intent_prompt_and_conservative_routing():
    assert len(build_system_prompt()) < 1400
    manager = ManagerAgent()
    assert manager._direct_text_plan("把这句话翻译成英语", direct()).need_llm
    assert manager._direct_text_plan("每人35元，一共18人，不要联网，不要写文件", direct())
    for action in ("把上面的内容保存为表格", "读取 a.csv", "请派两个子助手", "发布到工作区"):
        assert manager._direct_text_plan(action, direct()) is None
    low = direct()
    low.confidence = 0.6
    assert manager._direct_text_plan("不确定", low) is None


@pytest.mark.asyncio
async def test_skip_planner_only_for_plain_text(monkeypatch):
    manager = ManagerAgent()
    monkeypatch.setattr(manager, "_l1_classify", AsyncMock(return_value=direct()))
    planner = AsyncMock(return_value=PlanResult(intent=IntentType.TASK))
    monkeypatch.setattr(manager, "_llm_plan", planner)
    plan = await manager.plan("输出一行 JSON，人数为 15")
    assert plan.intent_slots["mode"] == "text"
    planner.assert_not_awaited()
    await manager.plan("描述内容", images=[{"path": "picture.png"}])
    await manager.plan("继续", prior_findings="第一轮执行失败")
    assert planner.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("confidence", [0.4, 0.99])
async def test_question_does_not_replay_previous_tool(monkeypatch, confidence):
    manager = ManagerAgent()
    context = Context()
    context.set_last_tool_tasks([{"type": "write_file"}])
    decision = IntentDecision(label=IntentLabel.RETRY, confidence=confidence)
    monkeypatch.setattr(manager, "_l1_classify", AsyncMock(return_value=decision))
    plan = await manager.plan("我在这个对话里有没有告诉过你读书会的代号？", context)
    assert not plan.is_retry and not plan.tool_tasks and plan.intent == IntentType.TASK


def test_skill_count_and_single_result_contract():
    host = QuickIntentMixin()
    store = Mock()
    store.list_all.return_value = [SimpleNamespace(name=f"s{i}", version="1", capability="说明") for i in range(5)]
    store.demoted_skill_names.return_value = {"s0"}
    host.manager = SimpleNamespace(skill_store=store)
    text = host._answer_skill_inventory("请列一下目前能实际使用的技能，挑三个，每个一句话。")
    assert len(text.splitlines()) == 3 and "s0" not in text
    assert wants_single_total("把乙组订单数量改为4，只告诉我新合计。")
    assert not wants_single_total("告诉我合计和明细")
    assert single_total_reply("新合计：**¥140.00**\n\n以下是过程") == "¥140.00"
    assert single_total_reply("140\n核对失败") == "140\n核对失败"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,ok", [("甲组 630 元", True), ("", False), ("NO_RESULT", False)])
async def test_subagent_requires_a_real_reply(monkeypatch, answer, ok):
    from llm_chat_skill.core import subagents as sa
    manager = ManagerAgent()
    manager.plan = AsyncMock(return_value=PlanResult(intent="task", intent_slots={"mode": "text"}))
    manager.llm = SimpleNamespace(chat=AsyncMock(return_value=answer))
    monkeypatch.setattr("llm_chat_skill.agents.manager.ManagerAgent", lambda: manager)
    task = SubAgentTask(goal="18人，每人35元，求小计", depth=1)
    await SubAgentPool(timeout_s=5)._execute(task)
    assert task.steps == 2
    assert (task.status == sa.STATUS_DONE) == ok
    if ok:
        assert task.result == answer
    else:
        assert task.status == sa.STATUS_FAILED and task.stop_reason != "accepted"


@pytest.mark.asyncio
async def test_empty_plan_without_reply_is_not_success(monkeypatch):
    monkeypatch.setattr(ManagerAgent, "plan", AsyncMock(return_value=PlanResult(intent="task")))
    task = SubAgentTask(goal="查询任务", depth=1)
    await SubAgentPool(timeout_s=5)._execute(task)
    assert task.status == "failed" and task.stop_reason != "accepted"
