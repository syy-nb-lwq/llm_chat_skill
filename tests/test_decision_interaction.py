"""用户决策选择交互（docs/46）回归测试。

覆盖 T1~T9：数据结构、重大决策硬判据、安全拒绝优先、一轮只发一张卡、
点选与自定义意见、幂等与过期、换话题清空、事件契约同源。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from llm_chat_skill.core.intents.decision import (
    DecisionOption,
    DecisionRequest,
    DecisionResolution,
    new_decision_id,
)
from llm_chat_skill.core.policy.decision_policy import (
    DecisionRisk,
    classify_decision_risk,
    decision_constraint_block,
    template_decision,
)
from llm_chat_skill.core.runtime.agent_decisions import DecisionMixin
from llm_chat_skill.core.runtime.events import EV_DECISION_REQUEST, EV_DECISION_RESOLVED
from llm_chat_skill.core.runtime.turn_context import TurnContext


def _make_req(**kw):
    base = dict(
        decision_id="d-test-0001",
        question="要覆盖已有文件吗？",
        risk="major",
        options=[
            DecisionOption("a", "另存为新文件", "保留原文件", "原文件不变", True),
            DecisionOption("b", "覆盖原文件", "", "原内容会被替换"),
            DecisionOption("c", "取消", "", "保持现状"),
        ],
        recommended_id="a",
        pending_action={"summary": "把报告写到 report.md"},
    )
    base.update(kw)
    return DecisionRequest(**base)


class _Host(DecisionMixin):
    """直接测 DecisionMixin 的最小宿主。"""

    def __init__(self):
        self.context = SimpleNamespace(metadata={}, add_assistant_message=lambda text: None)
        self.logger = SimpleNamespace(info=lambda *a, **k: None)
        self.emitted = []

    async def _drain_pending(self, pending):
        for coro in list(pending):
            if asyncio.iscoroutine(coro):
                await coro


def _tc(user_input="", client_meta=None, plan=None):
    return TurnContext(
        user_input=user_input,
        start=0.0,
        turn_start=0.0,
        client_meta=client_meta or {},
        plan=plan,
    )


# ===== T1 数据结构 =====

def test_decision_request_roundtrip_and_normalization():
    req = _make_req()
    d = req.to_dict()
    assert d["allow_custom"] is True
    assert d["recommended_id"] == "a"
    assert "推荐" in req.to_text()
    assert "也可以直接说出你自己的想法" in req.to_text()

    restored = DecisionRequest.from_dict(d)
    assert restored is not None and restored.decision_id == req.decision_id
    assert [o.id for o in restored.options] == ["a", "b", "c"]

    # 多推荐只留第一个；超 4 项截断；无推荐取第一项
    many = {
        "question": "选哪个？",
        "options": [{"id": f"o{i}", "label": f"项{i}", "recommended": True} for i in range(6)],
    }
    fixed = DecisionRequest.from_dict(many)
    assert fixed is not None and len(fixed.options) == 4
    assert sum(1 for o in fixed.options if o.recommended) == 1
    assert fixed.recommended_id == fixed.options[0].id
    assert DecisionRequest.from_dict({"question": "x", "options": [{"label": "只有一个"}]}) is None
    assert DecisionRequest.from_dict("not a dict") is None
    assert new_decision_id().startswith("d-")


# ===== T2 / T3 重大决策判据 =====

def test_classify_major_external_and_destructive(tmp_path, monkeypatch):
    from llm_chat_skill.core.policy import decision_policy as dp

    monkeypatch.setattr(dp, "_safe_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(dp, "_authorized_roots", lambda: [tmp_path])
    user_file = tmp_path / "existing.md"
    user_file.write_text("用户原有内容", encoding="utf-8")

    plan = SimpleNamespace(tool_tasks=[{"name": "write_file", "params": {"path": str(user_file)}}])
    assert classify_decision_risk("把报告覆盖到 existing.md", plan, None) is DecisionRisk.MAJOR
    assert classify_decision_risk("把 existing.md 删掉", None, None) is DecisionRisk.MAJOR
    assert classify_decision_risk("把结果发邮件给张三", None, None) is DecisionRisk.MAJOR
    assert classify_decision_risk("给我几个方案让我选", None, None) is DecisionRisk.NORMAL

    # 本会话自己生成的产物允许迭代覆盖
    ctx = SimpleNamespace(session_id="s-1", metadata={})
    own = tmp_path / "s-1" / "report.md"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("草稿", encoding="utf-8")
    own_plan = SimpleNamespace(tool_tasks=[{"name": "write_file", "params": {"path": str(own)}}])
    assert classify_decision_risk("覆盖 report.md", own_plan, ctx) is DecisionRisk.NONE


def test_classify_none_for_readonly_and_new_file(tmp_path, monkeypatch):
    from llm_chat_skill.core.policy import decision_policy as dp

    monkeypatch.setattr(dp, "_safe_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(dp, "_authorized_roots", lambda: [tmp_path])
    assert classify_decision_risk("读一下 README.md 并总结", None, None) is DecisionRisk.NONE
    new_file = tmp_path / "brand_new.md"
    plan = SimpleNamespace(tool_tasks=[{"name": "write_file", "params": {"path": str(new_file)}}])
    assert classify_decision_risk("写一个 brand_new.md", plan, None) is DecisionRisk.NONE


def test_template_decision_and_constraint_block():
    req = template_decision(DecisionRisk.MAJOR, "把 existing.md 删掉")
    assert req is not None and req.risk == "major" and req.source == "policy"
    assert req.recommended_id == "a"
    assert template_decision(DecisionRisk.NONE, "你好") is None
    block = decision_constraint_block(req, DecisionResolution(
        decision_id=req.decision_id, choice_id="b", choice_label="明确覆盖/删除原文件"
    ))
    assert "用户已选" in block and "不要再就这个问题重复发决策卡" in block
    custom = decision_constraint_block(req, DecisionResolution(
        decision_id=req.decision_id, choice_label="先备份再改", is_custom=True, raw_input="先备份再改"
    ))
    assert "用户自定义意见：先备份再改" in custom


# ===== T5 一轮只发一张卡，零工具调用 =====

@pytest.mark.asyncio
async def test_handle_decision_emits_card_without_tools():
    host = _Host()
    req = _make_req()
    emitted = []
    tc = _tc("把报告覆盖掉", plan=SimpleNamespace(intent_detail="覆盖已有文件"))
    tc.emit = lambda ev, payload: emitted.append((ev, payload))

    text = await host._handle_decision(tc, req)
    assert [e for e, _ in emitted] == [
        "thinking", "message_delta", EV_DECISION_REQUEST, "message_final"
    ]
    assert host.context.metadata["pending_decision"]["decision_id"] == req.decision_id
    assert req.question in text
    assert "推荐" in text
    assert not any(e.startswith("tool_") for e, _ in emitted)


def test_maybe_request_decision_respects_resolution_and_stale():
    host = _Host()
    assert host._maybe_request_decision(_tc("覆盖它", plan=SimpleNamespace(decision_request=_make_req().to_dict()))) is not None
    resolved = _tc("覆盖它", plan=SimpleNamespace(decision_request=_make_req().to_dict()))
    resolved.decision_resolution = DecisionResolution(decision_id="d-test-0001")
    assert host._maybe_request_decision(resolved) is None
    stale = _tc("覆盖它", plan=SimpleNamespace(decision_request=_make_req().to_dict()))
    stale.decision_stale = True
    assert host._maybe_request_decision(stale) is None


# ===== T6 / T7 点选与自定义意见 =====

@pytest.mark.asyncio
async def test_click_option_consumes_pending_and_builds_constraint():
    host = _Host()
    req = _make_req()
    host.context.metadata["pending_decision"] = req.to_dict()
    tc = _tc("另存为新文件", client_meta={"decision_id": req.decision_id, "option_id": "a"})

    host._resolve_pending_decision(tc)
    assert tc.decision_resolution.choice_id == "a"
    assert tc.decision_resolution.is_custom is False
    assert "pending_decision" not in host.context.metadata
    assert "用户已选：另存为新文件" in host.context.metadata["decision_resolution"]["constraint_block"]
    emitted = []
    tc.emit = lambda ev, payload: emitted.append((ev, payload))
    host._emit_decision_resolution(tc)
    assert emitted and emitted[0][0] == EV_DECISION_RESOLVED


@pytest.mark.asyncio
async def test_custom_opinion_never_rejected():
    host = _Host()
    req = _make_req()
    host.context.metadata["pending_decision"] = req.to_dict()
    tc = _tc("先备份到 D:/bak，再把原文件改名", client_meta={"decision_id": req.decision_id})

    host._resolve_pending_decision(tc)
    assert tc.decision_resolution.is_custom is True
    assert tc.decision_resolution.choice_label == "先备份到 D:/bak，再把原文件改名"
    assert "用户自定义意见：先备份到 D:/bak，再把原文件改名" in (
        host.context.metadata["decision_resolution"]["constraint_block"]
    )


# ===== T8 幂等与过期 =====

@pytest.mark.asyncio
async def test_stale_decision_id_ignored_and_not_reapplied():
    host = _Host()
    req = _make_req()
    host.context.metadata["pending_decision"] = req.to_dict()
    tc = _tc("选第一个", client_meta={"decision_id": "d-old-9999", "option_id": "a"})

    host._resolve_pending_decision(tc)
    assert tc.decision_stale is True
    assert tc.decision_resolution is None
    assert host.context.metadata["pending_decision"]["decision_id"] == req.decision_id
    assert "decision_resolution" not in host.context.metadata


# ===== T9 换话题清空 + 事件契约 =====

def test_new_topic_does_not_carry_old_decision():
    host = _Host()
    req = _make_req()
    host.context.metadata["pending_decision"] = req.to_dict()
    tc = _tc("帮我查一下明天北京的天气")
    host._resolve_pending_decision(tc)
    # 自由输入被视为当前决策的自定义回答；一旦消费，下一轮就不再有 pending
    assert "pending_decision" not in host.context.metadata
    next_tc = _tc("再查上海")
    host._resolve_pending_decision(next_tc)
    assert next_tc.decision_resolution is None


def test_decision_events_in_contract():
    from llm_chat_skill.core.runtime.events import ALL_EVENTS, EVENT_CONSTANTS

    assert EV_DECISION_REQUEST in ALL_EVENTS and EV_DECISION_RESOLVED in ALL_EVENTS
    assert EVENT_CONSTANTS["EV_DECISION_REQUEST"] == "decision_request"
    assert EVENT_CONSTANTS["EV_DECISION_RESOLVED"] == "decision_resolved"


# ===== Agent.handle 端到端状态机 =====

@pytest.mark.asyncio
async def test_agent_handle_decision_then_resume(monkeypatch):
    from llm_chat_skill.agents.manager_types import IntentType, PlanResult
    from llm_chat_skill.core.runtime.agent import Agent

    agent = Agent(session_id="s-decision-e2e")
    req = _make_req()
    seen = []
    constraints = []

    async def _plan(user_input, context, **kw):
        constraints.append((context.metadata or {}).get("decision_resolution"))
        if constraints[-1] is not None:
            return PlanResult(intent=IntentType.TASK, intent_detail="按用户选择续做")
        return PlanResult(
            intent=IntentType.TASK,
            tool_tasks=[],
            decision_request=req.to_dict(),
        )

    async def _answer(user_input, tool_results, skill, **kw):
        return "已按你选的方案继续。"

    monkeypatch.setattr(agent.manager, "plan", _plan)
    monkeypatch.setattr(agent, "_stream_answer", _answer)

    events = []
    ans1 = await agent.handle("把已有报告覆盖掉", on_event=lambda ev, p: events.append(ev))
    assert req.question in ans1
    assert EV_DECISION_REQUEST in events
    assert "tool_call" not in events
    assert agent.context.metadata["pending_decision"]["decision_id"] == req.decision_id

    events.clear()
    ans2 = await agent.handle(
        "另存为新文件",
        on_event=lambda ev, p: events.append(ev),
        client_meta={"decision_id": req.decision_id, "option_id": "a"},
    )
    assert EV_DECISION_RESOLVED in events
    assert EV_DECISION_REQUEST not in events
    assert "已按你选的方案继续" in ans2
    assert constraints[-1] is not None
    assert "另存为新文件" in constraints[-1]["constraint_block"]
    assert "pending_decision" not in agent.context.metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["不要覆盖原文件", "请不要覆盖原文件", "取消", "换个话题"])
async def test_negative_choice_never_reaches_planner_or_tools(monkeypatch, reply):
    from unittest.mock import AsyncMock
    from llm_chat_skill.core.runtime.agent import Agent

    agent = Agent(session_id="s-decision-negative")
    agent.context.metadata["pending_decision"] = _make_req().to_dict()
    planner, dispatch = AsyncMock(), AsyncMock()
    monkeypatch.setattr(agent.manager, "plan", planner)
    monkeypatch.setattr(agent.learning, "execute_dag", dispatch)
    await agent.handle(reply)
    planner.assert_not_awaited()
    dispatch.assert_not_awaited()
    assert "decision_resolution" not in agent.context.metadata
    assert "pending_decision" not in agent.context.metadata


@pytest.mark.asyncio
async def test_policy_approval_only_applies_to_one_target(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from llm_chat_skill.agents.manager_types import IntentType, PlanResult
    from llm_chat_skill.core.runtime.agent import Agent
    from llm_chat_skill.tools.base import ToolResult

    agent = Agent(session_id="s-decision-approval")
    first, other = tmp_path / "one.md", tmp_path / "two.md"
    for path in (first, other):
        path.write_text("original", encoding="utf8")

    def plan(path):
        return PlanResult(intent=IntentType.TASK, tool_tasks=[
            {"id": "t1", "type": "write_file", "params": {"path": str(path)}},
        ])

    planner = AsyncMock(side_effect=[plan(first), plan(other), plan(other)])
    execute = AsyncMock(return_value={"t1": ToolResult(success=True)})
    monkeypatch.setattr(agent.manager, "plan", planner)
    monkeypatch.setattr(agent.learning, "execute_dag", execute)
    monkeypatch.setattr(agent, "_stream_answer", AsyncMock(return_value="完成"))
    monkeypatch.setattr(agent, "_persist_turn", lambda tc: None)
    await agent.handle("请更新报告")
    first_card = agent.context.metadata["pending_decision"]

    async def approve(card):
        return await agent.handle(card["options"][1]["label"], client_meta={
            "decision_id": card["decision_id"], "option_id": "b",
        })

    await approve(first_card)
    second_card = agent.context.metadata["pending_decision"]
    assert first_card["decision_id"] != second_card["decision_id"]
    await approve(first_card)
    assert agent.context.metadata["pending_decision"] == second_card
    execute.assert_not_awaited()
    await approve(second_card)
    await approve(second_card)
    assert planner.await_count == 3 and execute.await_count == 1
    assert execute.await_args.args[0][0].params["path"] == str(other)


@pytest.mark.asyncio
async def test_replan_sends_card_without_dispatching_next_tool(monkeypatch):
    from unittest.mock import AsyncMock
    from llm_chat_skill.agents.manager_types import IntentType, PlanResult
    from llm_chat_skill.core.runtime.agent import Agent
    from llm_chat_skill.tools.base import ToolResult

    agent = Agent(session_id="s-decision-replan")
    planner = AsyncMock(side_effect=[
        PlanResult(intent=IntentType.TASK, tool_tasks=[{"type": "read_file"}], goal_done=False),
        PlanResult(intent=IntentType.TASK, tool_tasks=[{"type": "write_file"}],
                   decision_request=_make_req().to_dict()),
    ])
    dispatch = AsyncMock(return_value={"t1": ToolResult(success=True)})
    monkeypatch.setattr(agent.manager, "plan", planner)
    monkeypatch.setattr(agent.learning, "execute_dag", dispatch)
    events = []
    await agent.handle("处理文件", on_event=lambda name, data: events.append(name))
    assert dispatch.await_count == 1
    assert events.count(EV_DECISION_REQUEST) == events.count("message_final") == 1
    assert events[-1] == "message_final"
