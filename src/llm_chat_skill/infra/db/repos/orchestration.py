"""orchestration_run / orchestration_task 表（纯 SQL，不做业务判断）。

本模块只放 DDL 与 SQL；连接、事务（BEGIN IMMEDIATE / commit）、判活、
快照解析都在调用方（`core.agentkit.store.OrchestrationStore`）。
"""
from __future__ import annotations

import sqlite3
from typing import Any, List, Optional, Sequence, Tuple

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS orchestration_run (
        session_id   TEXT    NOT NULL,
        plan_id      TEXT    NOT NULL,
        status       TEXT    NOT NULL,
        owner_pid    INTEGER NOT NULL,
        heartbeat_at REAL    NOT NULL,
        created_at   REAL    NOT NULL,
        updated_at   REAL    NOT NULL,
        snapshot     TEXT    NOT NULL,
        PRIMARY KEY (session_id, plan_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orchestration_task (
        session_id    TEXT    NOT NULL,
        plan_id       TEXT    NOT NULL,
        node_id       TEXT    NOT NULL,
        attempt_id    TEXT    NOT NULL,
        attempt       INTEGER NOT NULL DEFAULT 1,
        status        TEXT    NOT NULL,
        rework_reason TEXT    NOT NULL DEFAULT '',
        goal          TEXT    NOT NULL DEFAULT '',
        updated_at    REAL    NOT NULL,
        PRIMARY KEY (session_id, plan_id, node_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_run_session_status
        ON orchestration_run(session_id, status, updated_at DESC)
    """,
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建两张表 + 一个索引（幂等；不提交，事务由调用方管）。"""
    for stmt in SCHEMA:
        conn.execute(stmt)


# ---- orchestration_run 表 ----

def upsert_run(
    conn: sqlite3.Connection,
    session_id: str,
    plan_id: str,
    status: str,
    owner_pid: int,
    now: float,
    payload: str,
) -> None:
    """落库批次；created_at 只在首次插入时写入 —— 用 COALESCE 保留原值。"""
    conn.execute(
        """
        INSERT INTO orchestration_run
            (session_id, plan_id, status, owner_pid,
             heartbeat_at, created_at, updated_at, snapshot)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_id, plan_id) DO UPDATE SET
            status=excluded.status,
            owner_pid=excluded.owner_pid,
            heartbeat_at=excluded.heartbeat_at,
            updated_at=excluded.updated_at,
            snapshot=excluded.snapshot
        """,
        (session_id, plan_id, status, owner_pid, now, now, now, payload),
    )


def update_heartbeat(
    conn: sqlite3.Connection, session_id: str, plan_id: str, now: float
) -> int:
    cur = conn.execute(
        "UPDATE orchestration_run SET heartbeat_at=?, updated_at=? "
        "WHERE session_id=? AND plan_id=?",
        (now, now, session_id, plan_id),
    )
    return cur.rowcount or 0


def update_status(
    conn: sqlite3.Connection,
    session_id: str,
    plan_id: str,
    status: str,
    now: float,
) -> int:
    cur = conn.execute(
        "UPDATE orchestration_run SET status=?, heartbeat_at=?, updated_at=? "
        "WHERE session_id=? AND plan_id=?",
        (status, now, now, session_id, plan_id),
    )
    return cur.rowcount or 0


def select_run(
    conn: sqlite3.Connection, session_id: str, plan_id: str
) -> Optional[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT * FROM orchestration_run WHERE session_id=? AND plan_id=?",
        (session_id, plan_id),
    ).fetchone()


def select_unfinished(
    conn: sqlite3.Connection,
    session_id: str,
    running: str,
    interrupted: str,
    limit: int,
) -> List[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT * FROM orchestration_run "
        "WHERE session_id=? AND status IN (?, ?) "
        "ORDER BY updated_at DESC LIMIT ?",
        (session_id, running, interrupted, limit),
    ).fetchall()


def select_expired(
    conn: sqlite3.Connection,
    excluded_statuses: Sequence[str],
    cutoff: float,
    limit: int,
) -> List[Tuple[Any, ...]]:
    """已收尾且过期超过 cutoff 的批次 `(session_id, plan_id)`。"""
    excluded_statuses = list(excluded_statuses)
    marks = ", ".join("?" for _ in excluded_statuses)
    return conn.execute(
        "SELECT session_id, plan_id FROM orchestration_run "
        f"WHERE status NOT IN ({marks}) AND updated_at < ? LIMIT ?",
        (*excluded_statuses, cutoff, limit),
    ).fetchall()


def delete_run(conn: sqlite3.Connection, session_id: str, plan_id: str) -> int:
    cur = conn.execute(
        "DELETE FROM orchestration_run WHERE session_id=? AND plan_id=?",
        (session_id, plan_id),
    )
    return cur.rowcount or 0


# ---- orchestration_task 表（快照的节点投影） ----

def upsert_task(conn: sqlite3.Connection, values: Sequence[Any]) -> None:
    conn.execute(
        """
        INSERT INTO orchestration_task
            (session_id, plan_id, node_id, attempt_id, attempt,
             status, rework_reason, goal, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_id, plan_id, node_id) DO UPDATE SET
            attempt_id=excluded.attempt_id,
            attempt=excluded.attempt,
            status=excluded.status,
            rework_reason=excluded.rework_reason,
            goal=excluded.goal,
            updated_at=excluded.updated_at
        """,
        tuple(values),
    )


def delete_tasks_for_run(conn: sqlite3.Connection, session_id: str, plan_id: str) -> int:
    cur = conn.execute(
        "DELETE FROM orchestration_task WHERE session_id=? AND plan_id=?",
        (session_id, plan_id),
    )
    return cur.rowcount or 0
