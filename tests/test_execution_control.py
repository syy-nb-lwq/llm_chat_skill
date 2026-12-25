"""目标循环的执行边界。只使用临时库和本地模拟工具。"""
import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from llm_chat_skill.agents.learning import LearningAgent, ToolTask
from llm_chat_skill.core.memory.session_memory import SessionMemoryStore
from llm_chat_skill.core.runtime.budget_tree import make_root
from llm_chat_skill.core.runtime.goal_runner import run_goal_loop
from llm_chat_skill.core.runtime.session_runtime import Session
from llm_chat_skill.core.runtime.step_ledger import current_ledger
from llm_chat_skill.core.runtime.turn_events import TurnEvents
from llm_chat_skill.infra.db.repos import sessions as repo
from llm_chat_skill.tools.base import ToolResult


def test_write_rolls_back_before_unrelated_commit(tmp_path):
    store = SessionMemoryStore(tmp_path / "rollback.db")
    try:
        store.ensure_session("a")
        with patch.object(repo, "update_message_count", side_effect=sqlite3.OperationalError("probe")):
            with pytest.raises(sqlite3.OperationalError, match="probe"):
                store.append_message("a", "user", "failed")
        assert not store._connect().in_transaction
        store.append_message("b", "user", "ok")
        assert not store.get_messages("a")
        assert store.append_message("a", "user", "ok") == 1
    finally:
        store.close()


def test_multiple_writers_get_distinct_sequence_numbers(tmp_path):
    store = SessionMemoryStore(tmp_path / "shared.db")
    store.ensure_session("a")
    barrier = threading.Barrier(4, timeout=10)

    def writer(n):
        try:
            store._connect()
            barrier.wait()
            return [store.append_message("a", "user", str(n)) for _ in range(5)]
        finally:
            store.close()

    try:
        with ThreadPoolExecutor(4) as pool:
            seq = [i for batch in pool.map(writer, range(4)) for i in batch]
        assert sorted(seq) == list(range(1, 21))
        assert store.count_messages("a") == 20
    finally:
        store.close()


def test_duplicate_legacy_rows_preserved_when_counter_is_behind(tmp_path):
    path = tmp_path / "legacy.db"
    store = SessionMemoryStore(path)
    store.append_message("a", "user", "one")
    store.append_message("a", "user", "two")
    store.close()
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("DROP INDEX uq_session_seq")
        conn.execute("UPDATE session_messages SET seq = 7")
    conn.close()
    store = SessionMemoryStore(path)
    try:
        assert store.append_message("a", "user", "three") == 8
        assert sorted(row.seq for row in store.get_messages("a")) == [7, 7, 8]
    finally:
        store.close()


def _learning(call):
    learning = LearningAgent.__new__(LearningAgent)
    learning.logger = Mock()
    learning.hub = SimpleNamespace(get_tool=lambda _: True, call_tool=call)
    return learning


def _plan(*names, done=True, decision=None):
    return SimpleNamespace(
        tool_tasks=[{"id": f"t{i}", "type": name} for i, name in enumerate(names, 1)],
        goal_done=done, decision_request=decision, selected_skill=None,
    )


@pytest.mark.asyncio
async def test_cancel_joins_all_running_tools_before_next_turn():
    started, completed = set(), set()
    ready = asyncio.Event()

    async def call(name, params):
        started.add(name)
        if len(started) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            completed.add(name)

    runtime = Session("client", Mock())
    learning = _learning(call)
    tasks = [ToolTask(k, k) for k in ("one", "two")]
    observed = []

    async def next_turn():
        observed.append(completed.copy())

    try:
        runtime.submit(lambda: learning.execute_dag(tasks), owner="client")
        await asyncio.wait_for(ready.wait(), 2)
        assert runtime.cancel_turn("other") is None
        runtime.cancel_turn("client")
        runtime.submit(next_turn, owner="client")
        await asyncio.wait_for(runtime.drain(), 2)
        assert observed == [{"one", "two"}]
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_oversized_plan_never_dispatched(enabled):
    plan_fn, execute = AsyncMock(), AsyncMock()
    goal = await run_goal_loop(
        first_plan=_plan("x", "y"), plan_fn=plan_fn, execute_fn=execute,
        max_steps=1, enabled=enabled,
    )
    assert (goal.stop_reason, goal.steps) == ("budget_exhausted", 0)
    execute.assert_not_awaited()
    plan_fn.assert_not_awaited()


@pytest.mark.asyncio
async def test_retries_billed_once_and_cannot_exceed_parent_quota():
    call = AsyncMock(return_value=ToolResult(success=False, error="failed"))
    learning = _learning(call)
    node = make_root(3)
    node.consume(1)
    replan = AsyncMock()
    goal = await run_goal_loop(
        first_plan=_plan("x"), plan_fn=replan,
        execute_fn=lambda _: learning.execute_dag([ToolTask("t1", "x", retry=6)]),
        max_steps=3, budget_node=node,
    )
    assert goal.stop_reason == "budget_exhausted" and not goal.completed
    assert call.await_count == 2 and goal.steps == 3
    assert goal.tool_results["t1"].meta["attempts"] == 2
    assert current_ledger() is None
    replan.assert_not_awaited()


@pytest.mark.asyncio
async def test_goal_timeout_waits_for_tool_cleanup():
    closed = asyncio.Event()

    async def call(*_):
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    goal = await run_goal_loop(
        first_plan=_plan("x"), plan_fn=AsyncMock(), budget_s=0.1,
        execute_fn=lambda _: _learning(call).execute_dag([ToolTask("t1", "x")]),
    )
    assert goal.stop_reason == "budget" and closed.is_set()


@pytest.mark.asyncio
async def test_replan_decision_precedes_every_execution():
    call = AsyncMock(return_value={"t1": ToolResult(success=True)})
    goal = await run_goal_loop(
        first_plan=_plan("read", done=False), execute_fn=call,
        plan_fn=AsyncMock(return_value=_plan("write", decision={"question": "确认？"})),
    )
    assert call.await_count == 1 and goal.steps == 2
    assert not goal.completed and goal.stop_reason == "waiting_user"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_failed_tools_cannot_be_marked_complete(enabled):
    goal = await run_goal_loop(
        first_plan=_plan("x"), plan_fn=AsyncMock(return_value=_plan("y")),
        execute_fn=AsyncMock(return_value={"t1": ToolResult(success=False)}),
        enabled=enabled,
    )
    assert not goal.completed and goal.stop_reason == "failed"
    assert len(goal.tool_results) == (2 if enabled else 1)


@pytest.mark.asyncio
async def test_streaming_applies_backpressure_and_final_is_last():
    received = []
    started, release = asyncio.Event(), asyncio.Event()

    async def callback(event, payload):
        started.set()
        await release.wait()
        received.append(payload["n"])

    emitter = TurnEvents(callback, "exec", "turn")

    async def generate():
        for i in range(150):
            await emitter.send("message_delta", {"n": i})
        emitter("message_final", {"n": 150})
        emitter("message_delta", {"n": 151})
        await emitter.finish()

    task = asyncio.create_task(generate())
    await asyncio.wait_for(started.wait(), timeout=2)
    assert not task.done() and len(emitter._items) <= 64
    release.set()
    await asyncio.wait_for(task, timeout=2)
    assert received == list(range(151))


@pytest.mark.asyncio
async def test_lineage_preserves_each_round_and_uses_executed_tool():
    from llm_chat_skill.core.runtime.agent_turn import TurnPipelineMixin
    from llm_chat_skill.core.runtime.critic import build_execution_context
    from llm_chat_skill.core.runtime.turn_context import TurnContext
    from llm_chat_skill.core.skills.skill_harvest import _build_trajectory, _tool_sequence

    async def call(name, params):
        return ToolResult(success=True)

    agent = TurnPipelineMixin()
    agent.learning = _learning(call)
    agent.dag_enabled = False
    tc = TurnContext(user_input="task", start=0, turn_start=0)
    first, second = _plan("read_file", done=False), _plan("publish_artifact")
    first.tool_tasks[0]["params"] = {"path": "input"}
    second.tool_tasks[0]["params"] = {"title": "output"}
    goal = await run_goal_loop(
        first_plan=first, plan_fn=AsyncMock(return_value=second),
        execute_fn=lambda p: agent._run_plan_tasks(tc, p),
    )
    assert goal.completed and goal.steps == 3
    specs = {t.id: {"type": t.type, "params": t.params} for t in tc.planned_tasks}
    assert list(specs) == list(goal.tool_results) == ["t1", "t1#2"]
    trajectory = _build_trajectory(goal.tool_results, specs)
    assert "read_file(参数键: path)" in trajectory and "publish_artifact(参数键: title)" in trajectory
    stale = {"t1": specs["t1#2"]}
    ctx = build_execution_context("probe", "", "task", None, goal.tool_results, 0, task_specs=stale)
    assert [t.tool for t in ctx.tasks] == ["read_file", "publish_artifact"]
    assert _tool_sequence(goal.tool_results, stale) == ["read_file", "publish_artifact"]
    assert "read_file(无参数)" in _build_trajectory(goal.tool_results, stale)


@pytest.mark.asyncio
async def test_no_double_terminal_and_immediate_first_delta(monkeypatch):
    from llm_chat_skill.api import websocket as ws

    push = AsyncMock()
    monkeypatch.setattr(ws, "push_event", push)
    batcher = ws.DeltaCoalescer("client", max_interval=60, flush_first=True)
    await batcher.send("message_delta", {"delta": "first"})
    push.assert_awaited_once()
    await batcher.send("message_final", {"content": "first"})
    await batcher.send("error", {"message": "late failure"})
    await batcher.send("message_delta", {"delta": "late"})
    await batcher.flush()
    assert [call.args[1] for call in push.await_args_list] == ["message_delta", "message_final"]


@pytest.mark.asyncio
async def test_partial_result_and_skipped_task_cost():
    call = AsyncMock(return_value=ToolResult(success=True))
    tasks = [ToolTask("t1", "one"), ToolTask("t2", "two", depends_on=["absent"])]
    goal = await run_goal_loop(
        first_plan=_plan("one", "two"), plan_fn=AsyncMock(), max_rounds=1,
        execute_fn=lambda _: _learning(call).execute_dag(tasks),
    )
    assert goal.stop_reason == "partial" and not goal.completed
    assert goal.steps == call.await_count == 1


@pytest.mark.asyncio
async def test_cancel_returns_subagent_reservations_after_nested_cleanup(monkeypatch):
    from llm_chat_skill.core.subagents import SubAgentPool, delegation_scope

    ready, cleaned = asyncio.Event(), asyncio.Event()
    node = make_root(120)
    pool = SubAgentPool(max_concurrent=1, timeout_s=5)

    async def nested(*_):
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def work(task, **kwargs):
        await _learning(nested).execute_dag([ToolTask("nested", "read_file")])

    monkeypatch.setattr(pool, "_execute", work)
    with delegation_scope(None, node):
        job = asyncio.create_task(pool.run_many([{"goal": "a"}, {"goal": "b"}]))
        await asyncio.wait_for(ready.wait(), 2)
        assert node.reserved > 0
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    assert cleaned.is_set() and not node.children and node.reserved == 0
