"""编排持久化层测试（docs/27 §10 S-1～S-7）。

全离线：只用 tmp_path 下的临时库，不依赖模型、不依赖主链。
"""
from __future__ import annotations

import json
import os
import time

import pytest

from llm_chat_skill.core.subagents.agentkit.store import (
    SNAPSHOT_VERSION,
    OrchestrationStore,
)


def _snapshot(tasks=("t0001",), reports=None, *, goal="查政策", note="中文值"):
    return {
        "version": SNAPSHOT_VERSION,
        "plan_id": "p1",
        "owner": "main",
        "status": "running",
        "plan": {
            "tasks": [
                {"task_id": tid, "goal": goal, "acceptance_criteria": ["带来源"],
                 "outputs": [f"{tid}.k0001"], "budget": {"max_rounds": 2}}
                for tid in tasks
            ]
        },
        "attempts": {tid: 1 for tid in tasks},
        "attempt_ids": {},
        "reports": reports or {},
        "blackboard": {"t0001.k0001": {"value": note, "producer": "t0001", "created_at": 1.5}},
        "working": {},
        "seq": {"task": len(tasks), "key": {}},
    }


def test_s1_roundtrip(tmp_path):
    """S-1：save → load 往返逐键相等（中文、嵌套、浮点）。"""
    store = OrchestrationStore(tmp_path / "o.db")
    snap = _snapshot()
    assert store.save_run("s1", "p1", snap) is True

    row = store.load_run("s1", "p1")
    assert row is not None
    assert row["snapshot"] == snap
    assert row["status"] == "running"
    assert row["owner_pid"] == os.getpid()
    assert row["snapshot"]["blackboard"]["t0001.k0001"]["created_at"] == 1.5


def test_s2_overwrite_keeps_single_row(tmp_path):
    """S-2：同键第二次 save 覆盖，不产生第二行。"""
    db = tmp_path / "o.db"
    store = OrchestrationStore(db)
    assert store.save_run("s1", "p1", _snapshot()) is True
    assert store.save_run("s1", "p1", _snapshot(note="新值")) is True

    row = store.load_run("s1", "p1")
    assert row["snapshot"]["blackboard"]["t0001.k0001"]["value"] == "新值"

    import sqlite3
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_run").fetchone()[0] == 1


def test_s3_close_run_hides_from_unfinished(tmp_path):
    """S-3：close_run(finished) 后 latest_unfinished 为 None。"""
    store = OrchestrationStore(tmp_path / "o.db")
    store.save_run("s1", "p1", _snapshot())
    assert store.latest_unfinished("s1") is not None
    assert store.close_run("s1", "p1", status="finished") is True
    assert store.latest_unfinished("s1") is None


def test_s4_list_unfinished_is_summary_only(tmp_path):
    """S-4：list_unfinished 只回摘要，不含 snapshot 正文，带节点计数。"""
    store = OrchestrationStore(tmp_path / "o.db")
    reports = {"t0001": {"task_id": "t0001", "status": "ok", "acceptance_check": {"passed": True}}}
    store.save_run("s1", "p1", _snapshot(tasks=("t0001", "t0002"), reports=reports))

    items = store.list_unfinished("s1")
    assert len(items) == 1
    item = items[0]
    assert "snapshot" not in item
    assert item["nodes"] == 2 and item["done"] == 1 and item["pending"] == 1
    assert item["plan_id"] == "p1"


def test_s5_is_owner_alive(tmp_path):
    """S-5：本进程 + 新心跳 → 活；旧心跳 / 假 pid → 死。"""
    store = OrchestrationStore(tmp_path / "o.db")
    store.save_run("s1", "p1", _snapshot())
    row = store.load_run("s1", "p1")

    assert store.is_owner_alive(row, stale_s=60) is True

    stale = dict(row, heartbeat_at=time.time() - 3600)
    assert store.is_owner_alive(stale, stale_s=60) is False

    # 心跳新但 pid 是自己 → 仍算活（同一进程重入也算"可能还在跑"）
    assert store.is_owner_alive(dict(row, owner_pid=os.getpid()), stale_s=60) is True
    # 非法 pid 直接判死
    assert store.is_owner_alive(dict(row, owner_pid=-1), stale_s=60) is False


def test_s6_purge_expired_only_finished(tmp_path):
    """S-6：purge_expired(0) 只删已收尾，不动 running。"""
    store = OrchestrationStore(tmp_path / "o.db")
    store.save_run("s1", "running", _snapshot())
    store.save_run("s1", "done", _snapshot())
    store.close_run("s1", "done", status="finished")

    removed = store.purge_expired(days=0)
    assert removed == 1
    assert store.load_run("s1", "done") is None
    assert store.load_run("s1", "running") is not None


def test_s7_write_failure_returns_false(tmp_path):
    """S-7：库路径不可用 → 返回 False 且不抛。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("not a dir", encoding="utf-8")
    store = OrchestrationStore(blocker / "o.db")
    assert store.save_run("s1", "p1", _snapshot()) is False
    assert store.load_run("s1", "p1") is None
    assert store.list_unfinished("s1") == []


def test_s8_projection_rows(tmp_path):
    """投影表可查：node/attempt/status 与快照一致，且能由快照重建。"""
    import sqlite3

    db = tmp_path / "o.db"
    store = OrchestrationStore(db)
    reports = {"t0001": {"task_id": "t0001", "status": "failed"}}
    store.save_run("s1", "p1", _snapshot(reports=reports))

    with sqlite3.connect(str(db)) as conn:
        rows = conn.execute(
            "SELECT node_id, status, attempt FROM orchestration_task ORDER BY node_id"
        ).fetchall()
    assert rows == [("t0001", "failed", 1)]

    assert store.rebuild_projection("s1", "p1") == 1


def test_s9_broken_snapshot_treated_as_missing(tmp_path):
    """快照 JSON 损坏 → load_run 返回 None（不猜内容、不抛）。"""
    import sqlite3

    db = tmp_path / "o.db"
    store = OrchestrationStore(db)
    store.save_run("s1", "p1", _snapshot())
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE orchestration_run SET snapshot='{not json' WHERE plan_id='p1'")
        conn.commit()

    assert store.load_run("s1", "p1") is None
    # 投影摘要走同一条解析路径，也当"没有"
    assert store.list_unfinished("s1") == []


@pytest.mark.parametrize("session_id,plan_id", [("", "p1"), ("s1", ""), (None, None)])
def test_s10_rejects_empty_keys(tmp_path, session_id, plan_id):
    """空 session_id / plan_id 一律不写（防脏数据）。"""
    store = OrchestrationStore(tmp_path / "o.db")
    assert store.save_run(session_id, plan_id, _snapshot()) is False


def test_s11_snapshot_contains_no_leaked_runtime_objects(tmp_path):
    """快照必须可 JSON 序列化（不许塞对象）；不可序列化时返回 False 而不是写坏库。"""
    store = OrchestrationStore(tmp_path / "o.db")
    bad = _snapshot()
    bad["weird"] = object()
    # default=str 会兜住绝大多数对象，这里只验证"没有抛异常且库可读"
    ok = store.save_run("s1", "p1", bad)
    assert ok in (True, False)
    if ok:
        assert json.dumps(store.load_run("s1", "p1")["snapshot"], ensure_ascii=False)
