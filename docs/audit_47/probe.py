"""Run from the project root with python -B -X utf8 docs/audit_47/probe.py.

Diagnostic observations, not assertions of desired behaviour. Synthetic tools,
an isolated data directory and temporary SQLite files only. No live LLM.
"""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def database(folder):
    from llm_chat_skill.core.memory.session_memory import SessionMemoryStore
    from llm_chat_skill.infra.db.repos import sessions as repo

    store = SessionMemoryStore(folder / "probe.db")
    try:
        store.ensure_session("a")
        with patch.object(repo, "update_message_count", side_effect=sqlite3.OperationalError("probe")):
            try:
                store.append_message("a", "user", "failed")
            except sqlite3.OperationalError as exc:
                if str(exc) != "probe":
                    raise
        opened = store._connect().in_transaction
        store.append_message("b", "user", "unrelated commit")
        with sqlite3.connect(store.db_path) as other:
            actual = other.execute("SELECT count(*) FROM session_messages WHERE session_id='a'").fetchone()[0]
            declared = other.execute("SELECT message_count FROM sessions WHERE session_id='a'").fetchone()[0]
        other.close()
        store.ensure_session("race")
        barrier = threading.Barrier(2, timeout=5)
        select = repo.select_message_count

        def simultaneous_read(conn, sid):
            row = select(conn, sid)
            barrier.wait()
            return row

        def writer(text):
            try:
                return store.append_message("race", "user", text)
            finally:
                store.close()

        with patch.object(repo, "select_message_count", simultaneous_read):
            with ThreadPoolExecutor(2) as pool:
                seq = list(pool.map(writer, ["one", "two"]))
        return dict(unclosed_tx=opened, actual=actual, declared=declared, concurrent_seq=seq)
    finally:
        store.close()


async def cancellation():
    from llm_chat_skill.agents.learning import LearningAgent, ToolTask
    from llm_chat_skill.core.runtime.session_runtime import Session
    from llm_chat_skill.tools.base import ToolResult

    runtime = Session("client", Mock())
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects = []

    async def tool(*args, **kwargs):
        entered.set()
        try:
            await release.wait()
            effects.append("tool-finished")
            return ToolResult(success=True)
        finally:
            finished.set()

    learning = LearningAgent.__new__(LearningAgent)
    learning.logger = Mock()
    learning.execute_tool = tool
    runtime.submit(lambda: learning.execute_dag([ToolTask("one", "fake")]), owner="client")
    await asyncio.wait_for(entered.wait(), 2)
    runtime.cancel_turn("client")
    await asyncio.wait_for(runtime.drain(), 2)
    await runtime.close()
    still_running = not finished.is_set()
    release.set()
    await asyncio.wait_for(finished.wait(), 2)
    return dict(running_after_close=still_running, effects_after_close=effects)


async def goal():
    from llm_chat_skill.core.runtime.goal_runner import run_goal_loop
    from llm_chat_skill.tools.base import ToolResult

    def plan(name, done=True):
        return SimpleNamespace(tool_tasks=[{"type": name}], goal_done=done)

    async def replan(_):
        return plan("second")

    async def failed(p):
        return {p.tool_tasks[0]["type"]: ToolResult(False, error="synthetic")}

    async def batch(p):
        return {t["type"]: ToolResult(True) for t in p.tool_tasks}

    async def decision(_):
        return SimpleNamespace(tool_tasks=[], goal_done=True, decision_request={"question": "choose"})

    failed_goal = await run_goal_loop(first_plan=plan("first"), plan_fn=replan, execute_fn=failed)
    wide = SimpleNamespace(tool_tasks=[{"type": str(i)} for i in range(5)], goal_done=True)
    budget = await run_goal_loop(first_plan=wide, plan_fn=replan, execute_fn=batch, max_steps=1)
    waiting = await run_goal_loop(first_plan=plan("first", False), plan_fn=decision, execute_fn=batch)
    return dict(
        failed_stop=failed_goal.stop_reason,
        failures=sum(not v.success for v in failed_goal.tool_results.values()),
        steps_with_limit_1=budget.steps,
        budget_stop=budget.stop_reason,
        decision_stop=waiting.stop_reason,
    )


async def delivery():
    from llm_chat_skill.api import websocket
    from llm_chat_skill.core.runtime.agent import Agent
    from llm_chat_skill.core.runtime.exec_context import set_exec_context

    agent = Agent.__new__(Agent)
    agent.logger = agent.mem = agent.context = Mock()
    agent.execution_id, agent.turn_id = "e", "t"
    agent.working = None
    agent._exec_tokens = set_exec_context(session_id="probe")
    tc = agent._new_turn_context("hello", None)
    received, midstream = [], {}

    async def receive(conn, event, payload):
        if event == "message_delta":
            await asyncio.sleep(0.01)  # emulate a slower push than the final
        received.append(event)

    async def stream(*args, **kwargs):
        yield "x" * 480
        await asyncio.sleep(0.04)
        midstream.update(queued=len(tc.pending_async), delivered=len(received))
        yield "y" * 480

    agent.orchestrator = SimpleNamespace(stream=stream)
    batcher = websocket.DeltaCoalescer("probe", max_chars=320, max_interval=10)
    tc.emit = agent._make_emitter(batcher.send, tc.pending_async)
    with patch.object(websocket, "push_event", receive):
        await agent._stream_answer(
            "hello",
            {},
            None,
            profile_block="",
            capability_block="",
            goal_note="",
            trace=None,
            turn_start=tc.turn_start,
            emit=tc.emit,
        )
        tc.emit("message_final", {"content": "done"})
        await agent._end_turn(tc)
        await batcher.flush()
    return dict(midstream=midstream, push_completion_order=received)


async def identities():
    from llm_chat_skill.core.runtime.session import SessionManager

    mgr = SessionManager(ttl_s=60)
    mgr.logger = Mock()
    with patch("llm_chat_skill.core.runtime.session.Agent", return_value=object()):
        for i in range(20):
            current = await mgr.issue_identity("tab", "shared")
            runtime = await mgr.get_or_create(current.client_id, session_id="shared")
            current.last_active -= 100
        mgr.resolve_identity("tab")
        runtime.touch()
        await mgr.gc()
        return dict(
            connections=len(mgr.connections.by_conn),
            identities=len(mgr.connections.identities),
            aliases=len(mgr._sessions),
            runtimes=len(mgr._by_session),
        )


async def decision_input():
    from llm_chat_skill.core.intents.decision import DecisionOption, DecisionRequest
    from llm_chat_skill.core.runtime.agent_decisions import DecisionMixin

    obj = DecisionMixin()
    obj.logger = Mock()
    req = DecisionRequest(
        decision_id="test",
        question="如何排版？",
        recommended_id="a",
        options=[DecisionOption("a", "使用表格", recommended=True), DecisionOption("b", "使用段落")],
    )
    out = {}
    for text in ("不要使用表格", "取消", "换个话题"):
        obj.context = SimpleNamespace(metadata={"pending_decision": req.to_dict()})
        tc = SimpleNamespace(user_input=text)
        obj._resolve_pending_decision(tc)
        out[text] = (
            obj.context.metadata.get("decision_resolution", {}).get("constraint_block", "").splitlines()[2:3]
        )
    return out


async def lineage():
    from llm_chat_skill.core.runtime.critic import build_execution_context
    from llm_chat_skill.core.runtime.goal_runner import merge_results
    from llm_chat_skill.core.skills.skill_harvest import _build_trajectory
    from llm_chat_skill.tools.base import ToolResult

    results = {}
    for name in ("read_file", "publish_artifact"):
        merge_results(results, {"t1": ToolResult(True, meta={"tool": name})})
    specs = {"t1": {"type": "publish_artifact"}}
    context = build_execution_context("probe", "", "task", None, results, 0, task_specs=specs)
    return dict(
        real=[r.meta["tool"] for r in results.values()],
        critic=[t.tool for t in context.tasks],
        trajectory=_build_trajectory(results, specs),
    )


async def stalled_loop(folder):
    from llm_chat_skill.core.memory.session_memory import SessionMemoryStore

    store = SessionMemoryStore(folder / "stall.db")
    store.ensure_session("a")
    locked = threading.Event()

    def briefly_hold_write_lock():
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            threading.Event().wait(0.2)
        conn.close()

    thread = threading.Thread(target=briefly_hold_write_lock)
    thread.start()
    try:
        if not locked.wait(2):
            raise RuntimeError("could not set up temporary writer")
        loop = asyncio.get_running_loop()
        tick = loop.create_future()
        start = loop.time()
        loop.call_later(0.01, lambda: tick.set_result(loop.time() - start))
        store.append_message("a", "user", "hello")
        return dict(scheduled_ms=10, observed_ms=round(1000 * await tick))
    finally:
        thread.join()
        store.close()


async def publication(folder):
    from fastapi import HTTPException

    from llm_chat_skill.api.routes.tools import approve_patch
    from llm_chat_skill.core.memory import memory
    from llm_chat_skill.infra.config import config
    from llm_chat_skill.skills import manager

    root = folder / "skills"
    root.mkdir()
    old = root / "demo@1.0.0.yaml"
    old.write_text(
        "name: demo\nversion: 1.0.0\nactive: true\ncapability: sort\n"
        "method: old method\npatterns: [demo]\nsteps: []\n",
        encoding="utf8",
    )
    storage = manager.SkillStore(str(root))
    db = memory.MemoryStore(base_path=folder / "experience")
    db.add_pending_patch(
        memory.SkillPatch(
            id="p",
            trace_id="t",
            timestamp="2026-01-01T00:00:00",
            target_skill="demo",
            patch_type="improve_skill",
            diagnosis="probe",
            confidence=0.9,
            suggestion={"type": "improve_skill", "target_skill": "demo", "method": "new method"},
            status="pending",
        )
    )
    original = manager._atomic_write_yaml

    def fail_new_file(path, data):
        if path != old:
            raise OSError("simulated write failure")
        return original(path, data)

    with (
        patch.object(config, "self_evolution_enabled", True),
        patch.object(memory, "_memory_store", db),
        patch.object(manager, "_store", storage),
        patch.object(manager, "_atomic_write_yaml", fail_new_file),
        patch("llm_chat_skill.tools.hub.get_tool_hub", return_value=Mock(names=lambda: [])),
    ):
        result = await approve_patch("p")
        try:
            await approve_patch("p")
            retry = "returned"
        except HTTPException as exc:
            retry = exc.status_code
        return dict(
            applied=result["applied"],
            status=db.get_patch("p").status,
            retry=retry,
            old_demoted="active: false" in old.read_text(encoding="utf8"),
        )


def history(folder):
    from llm_chat_skill.agents.manager_memory import ManagerMemoryMixin
    from llm_chat_skill.core.memory import session_memory

    store = session_memory.SessionMemoryStore(folder / "lookup.db")
    try:
        query = "之前的蓝色项目方案"
        store.append_message("session", "assistant", query + "是旧方案")
        store.mark_reset("session")
        store.append_message("session", "user", query)
        with patch.object(session_memory, "get_session_memory_store", return_value=store):
            hits = ManagerMemoryMixin._search_session_history(query, "session")
        db = store._connect()
        # Bulk-load a separate synthetic history to measure the lookup, not insertion.
        store.ensure_session("large")
        db.executemany(
            "INSERT INTO session_messages(id, session_id, seq, role, content, created_at) "
            "VALUES (?, 'large', ?, 'user', ?, '2026-01-01')",
            ((str(i), i, f"第{i}条讨论记录，简短的合成对话") for i in range(1, 10001)),
        )
        db.execute("UPDATE sessions SET message_count=10000 WHERE session_id='large'")
        db.commit()
        start = time.perf_counter()
        store.search("large", query, limit=3)
        return dict(hits_after_reset=hits, search_10k_ms=round((time.perf_counter() - start) * 1000))
    finally:
        store.close()


async def main(folder):
    results = {"db": database(folder)}
    results["history"] = history(folder)
    results["stall"] = await stalled_loop(folder)
    for probe in (cancellation, goal, delivery, identities, decision_input, lineage):
        results[probe.__name__] = await probe()
    results["publication"] = await publication(folder)
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    start = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="chat-architecture-") as temp:
        os.environ["LLM_CHAT_SKILL_DATA_DIR"] = temp
        os.chdir(temp)
        try:
            asyncio.run(main(Path(temp)))
        finally:
            os.chdir(start)
