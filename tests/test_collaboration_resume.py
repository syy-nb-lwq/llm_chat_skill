"""跨轮续跑测试（docs/27 §10 C-1～C-8）。

不跑真模型：`_run_one` 被替换成"记录执行了谁"，所以"没重跑"等于"没被记录"。
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from llm_chat_skill.core.subagents.agentkit.runtime import (
    CollaborationSession,
    SnapshotError,
    SnapshotVersionError,
)
from llm_chat_skill.core.subagents.agentkit.store import SNAPSHOT_VERSION, OrchestrationStore
from llm_chat_skill.core.subagents import SubAgentPool


def _params():
    return [
        {"id": "A", "goal": "查条款", "outputs": ["条款"]},
        {"id": "B", "goal": "汇总", "depends_on": ["A"], "inputs": ["条款"]},
    ]


def _interrupted_session(tmp_path, *, finish_a=True, a_status="done"):
    """造一个"上一轮跑到一半就没了"的批次，返回 (store, session, plan, ids)。"""
    store = OrchestrationStore(tmp_path / "o.db")
    session = CollaborationSession(
        execution_id="e1", session_id="s1", store=store, plan_id="p1",
    )
    plan, problems = session.build_plan(_params())
    assert not problems, problems
    a, b = (t.task_id for t in plan.tasks)
    session.register(plan)

    if finish_a:
        payload = {"status": a_status, "result": "查到了条款", "findings": ["查到了条款"]}
        if a_status in ("failed", "timeout"):
            payload = {"status": a_status, "error": "没查到", "findings": []}
        session.on_task_done(a, payload, status=a_status)
    return store, session, plan, (a, b)


def _record(pool, monkeypatch, *, result=None):
    seen = []

    async def fake_run_one(task, *, on_event=None, session=None):
        seen.append((task.node_id, task.attempt))
        return result or {"status": "done", "result": "做完了", "findings": ["做完了"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    return seen


# ============================================================
# C-1 已完成节点不重跑，未完成节点继续
# ============================================================

def test_c1_resume_skips_finished_nodes(tmp_path, monkeypatch):
    store, session, plan, (a, b) = _interrupted_session(tmp_path)
    snapshot = store.load_run("s1", "p1")["snapshot"]

    resumed = CollaborationSession.from_snapshot(snapshot, store=store, session_id="s1")
    assert resumed.last_report(a) is not None
    resumed.register(resumed._plan)

    pool = SubAgentPool()
    seen = _record(pool, monkeypatch)
    asyncio.run(pool.run_plan(resumed._plan, session=resumed, depth=0, resume=True))

    assert seen == [(b, 1)], seen        # 只跑了 B，A 一次都没重跑
    assert resumed.last_report(b).ok is True


# ============================================================
# C-2 版本不符 → 拒绝，不猜
# ============================================================

def test_c2_version_mismatch_rejected(tmp_path):
    store, session, plan, _ = _interrupted_session(tmp_path)
    snapshot = dict(store.load_run("s1", "p1")["snapshot"], version=SNAPSHOT_VERSION + 99)

    with pytest.raises(SnapshotVersionError) as err:
        CollaborationSession.from_snapshot(snapshot, store=store, session_id="s1")
    assert "不兼容" in str(err.value)


# ============================================================
# C-3 图不可变（I16）
# ============================================================

def test_c3_plan_is_immutable_across_resume(tmp_path, monkeypatch):
    store, session, plan, (a, b) = _interrupted_session(tmp_path)
    before = plan.to_dict()
    snapshot = store.load_run("s1", "p1")["snapshot"]

    resumed = CollaborationSession.from_snapshot(snapshot, store=store, session_id="s1")
    resumed.register(resumed._plan)
    pool = SubAgentPool()
    _record(pool, monkeypatch)
    asyncio.run(pool.run_plan(resumed._plan, session=resumed, depth=0, resume=True))

    assert resumed._plan.to_dict() == before
    assert resumed.to_snapshot()["plan"] == before


# ============================================================
# C-4 序列号跟着恢复，不与旧节点撞 id（I17）
# ============================================================

def test_c4_seq_continues_after_resume(tmp_path):
    store, session, plan, (a, b) = _interrupted_session(tmp_path)
    snapshot = store.load_run("s1", "p1")["snapshot"]

    resumed = CollaborationSession.from_snapshot(snapshot, store=store, session_id="s1")
    new_id = resumed.issue_task_id()
    assert new_id not in (a, b)
    assert int(new_id.lstrip("t")) > int(b.lstrip("t"))


# ============================================================
# C-5 没有会话上下文 → 明确拒绝
# ============================================================

def test_c5_resume_requires_session_id(monkeypatch):
    from llm_chat_skill.core.runtime.exec_context import set_exec_context, reset_exec_context
    from llm_chat_skill.tools.subagent_tool import ResumeSubAgentsTool

    tokens = set_exec_context(session_id="")
    try:
        result = asyncio.run(ResumeSubAgentsTool().execute())
    finally:
        reset_exec_context(tokens)
    assert result.success is False
    assert "会话上下文" in (result.error or "")


# ============================================================
# C-6 原主人还活着 → 不续跑（防止两份同时在跑）
# ============================================================

def test_c6_refuses_when_owner_alive(tmp_path, monkeypatch):
    from llm_chat_skill.core.runtime import exec_context
    from llm_chat_skill.core.subagents.agentkit import runtime as rt
    from llm_chat_skill.tools.subagent_tool import ResumeSubAgentsTool

    store, session, plan, _ = _interrupted_session(tmp_path)
    # 心跳新鲜 + pid 是本进程 → 视为"可能还在跑"
    assert store.load_run("s1", "p1")["owner_pid"] == os.getpid()

    monkeypatch.setattr(rt, "get_store", lambda: store)
    tokens = exec_context.set_exec_context(session_id="s1")
    try:
        result = asyncio.run(ResumeSubAgentsTool().execute(plan_id="p1"))
    finally:
        exec_context.reset_exec_context(tokens)

    assert result.success is False
    assert "可能仍在执行" in (result.error or "")


# ============================================================
# C-7 跨会话隔离（I21）
# ============================================================

def test_c7_cross_session_isolated(tmp_path):
    store, session, plan, _ = _interrupted_session(tmp_path)
    assert store.load_run("s1", "p1") is not None
    assert store.load_run("s2", "p1") is None
    assert store.latest_unfinished("s2") is None


# ============================================================
# C-8 快照损坏 → 当"找不到"处理，不抛栈
# ============================================================

def test_c8_broken_snapshot_degrades(tmp_path):
    import sqlite3

    store, session, plan, _ = _interrupted_session(tmp_path)
    with sqlite3.connect(str(store.db_path)) as conn:
        conn.execute("UPDATE orchestration_run SET snapshot='{坏 json' WHERE plan_id='p1'")
        conn.commit()

    assert store.load_run("s1", "p1") is None
    with pytest.raises(SnapshotError):
        CollaborationSession.from_snapshot({}, store=store, session_id="s1")


# ============================================================
# 额外：续跑时失败节点带返工额度 → 用新身份重做
# ============================================================

def test_c9_resume_reworks_failed_node_with_new_attempt(tmp_path, monkeypatch):
    store, session, plan, (a, b) = _interrupted_session(tmp_path, a_status="failed")
    snapshot = store.load_run("s1", "p1")["snapshot"]

    resumed = CollaborationSession.from_snapshot(snapshot, store=store, session_id="s1")
    resumed.register(resumed._plan)

    pool = SubAgentPool()
    seen = _record(pool, monkeypatch)
    asyncio.run(pool.run_plan(resumed._plan, session=resumed, depth=0, resume=True))

    assert (a, 2) in seen, seen           # A 用第 2 次身份重做
    assert (b, 1) in seen                 # 成功后 B 正常启动
    assert resumed.last_report(a).attempt_id == f"{a}@r2"


# ============================================================
# 额外：快照可 JSON 往返且带版本号
# ============================================================

def test_c10_snapshot_is_json_serializable(tmp_path):
    store, session, plan, _ = _interrupted_session(tmp_path)
    snapshot = session.to_snapshot()
    text = json.dumps(snapshot, ensure_ascii=False)
    again = json.loads(text)
    assert again["version"] == SNAPSHOT_VERSION
    assert again["plan"]["tasks"][0]["goal"] == "查条款"
    assert again["blackboard"]       # 上游产出落进了快照


# ============================================================
# 额外：`list_resumable` 给状态工具的摘要（§7.3）
# ============================================================

def test_c11_list_resumable_summary(tmp_path):
    from llm_chat_skill.core.subagents.agentkit.runtime import list_resumable

    store, session, plan, _ = _interrupted_session(tmp_path)
    items = list_resumable("s1", store=store)

    assert len(items) == 1
    item = items[0]
    assert item["plan_id"] == "p1"
    assert (item["nodes"], item["done"], item["pending"]) == (2, 1, 1)
    assert item["resumable"] is False          # 本进程还"活着"，别让人续跑同一批
    assert "仍在执行" in item["reason"]


def test_c12_list_resumable_after_heartbeat_expires(tmp_path):
    from llm_chat_skill.core.subagents.agentkit.runtime import list_resumable

    store, session, plan, _ = _interrupted_session(tmp_path)
    # 模拟"上一轮进程已经没了"：心跳很旧
    import sqlite3
    import time
    with sqlite3.connect(str(store.db_path)) as conn:
        conn.execute(
            "UPDATE orchestration_run SET heartbeat_at=? WHERE plan_id='p1'",
            (time.time() - 7200,),
        )
        conn.commit()

    items = list_resumable("s1", store=store)
    assert items[0]["resumable"] is True
    assert items[0]["reason"] == ""
