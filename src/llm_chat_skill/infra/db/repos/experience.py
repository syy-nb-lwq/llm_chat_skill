"""experience 表：长期记忆·经验（纯 SQL，不做业务判断）。

一行一条记录：`payload` 是完整原文，其余列是频繁过滤/排序字段的冗余副本。
本模块只放 DDL 与 SQL；连接、事务、重试、业务判断都在调用方（`core.memory.MemoryStore`）。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS experience (
    id             TEXT PRIMARY KEY,
    kind           TEXT NOT NULL,
    payload        TEXT NOT NULL,
    trace_id       TEXT NOT NULL DEFAULT '',
    scenario       TEXT NOT NULL DEFAULT '',
    intent         TEXT NOT NULL DEFAULT '',
    skill          TEXT NOT NULL DEFAULT '',
    success_rate   REAL,
    latency_ms     REAL,
    user_corrected INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT '',
    confidence     REAL,
    created_at     TEXT NOT NULL,
    decided_at     TEXT NOT NULL DEFAULT '',
    decided_by     TEXT NOT NULL DEFAULT '',
    batch_id       TEXT NOT NULL DEFAULT '',
    content_hash   TEXT NOT NULL DEFAULT '',
    source_path    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_experience_kind    ON experience(kind);
CREATE INDEX IF NOT EXISTS idx_experience_created ON experience(kind, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_experience_status  ON experience(kind, status);
CREATE INDEX IF NOT EXISTS idx_experience_trace   ON experience(trace_id);
CREATE INDEX IF NOT EXISTS idx_experience_hash    ON experience(content_hash);
CREATE INDEX IF NOT EXISTS idx_experience_batch   ON experience(batch_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建表 + 索引（幂等）。"""
    conn.executescript(SCHEMA)


def upsert(conn: sqlite3.Connection, row: Dict[str, Any]) -> int:
    """按 `id` upsert 一整行（列由 row 的键决定）。"""
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    updates = ", ".join(f"{k}=excluded.{k}" for k in row if k != "id")
    cur = conn.execute(
        f"INSERT INTO experience ({cols}) VALUES ({marks}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        tuple(row.values()),
    )
    return cur.rowcount or 0


def select_recent(
    conn: sqlite3.Connection,
    kind: str,
    top_k: int,
    scenario_like: Optional[str] = None,
) -> List[Tuple[Any, ...]]:
    """最近若干条（按 created_at 倒序），可选 scenario LIKE 过滤。"""
    if scenario_like:
        return conn.execute(
            "SELECT payload FROM experience WHERE kind = ? AND scenario LIKE ? "
            "ORDER BY created_at DESC LIMIT ?",
            (kind, scenario_like, top_k),
        ).fetchall()
    return conn.execute(
        "SELECT payload FROM experience WHERE kind = ? "
        "ORDER BY created_at DESC LIMIT ?",
        (kind, top_k),
    ).fetchall()


def select_pending_patches(conn: sqlite3.Connection, kind: str) -> List[Tuple[Any, ...]]:
    """所有 status='pending' 的记录（按 confidence 倒序）。"""
    return conn.execute(
        "SELECT payload FROM experience WHERE kind = ? AND status = 'pending' "
        "ORDER BY confidence DESC",
        (kind,),
    ).fetchall()


def select_payload_by_id(conn: sqlite3.Connection, kind: str, rid: str) -> List[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT payload FROM experience WHERE kind = ? AND id = ?",
        (kind, rid),
    ).fetchall()


def select_monthly_counts(
    conn: sqlite3.Connection, kind: str, *, ordered: bool = False
) -> List[Tuple[Any, ...]]:
    """每月条数：`(月份, count)`。"""
    order = " ORDER BY m" if ordered else ""
    return conn.execute(
        "SELECT substr(created_at, 1, 7) AS m, count(*) FROM experience "
        f"WHERE kind = ? GROUP BY m{order}",
        (kind,),
    ).fetchall()


def select_ids_top_success(
    conn: sqlite3.Connection, kind: str, month: str, limit: int
) -> List[Tuple[Any, ...]]:
    """某月按 success_rate 降序取前 N 个 id。"""
    return conn.execute(
        "SELECT id FROM experience WHERE kind = ? "
        "AND substr(created_at, 1, 7) = ? "
        "ORDER BY success_rate DESC LIMIT ?",
        (kind, month, limit),
    ).fetchall()


def select_ids_by_month(
    conn: sqlite3.Connection, kind: str, month: str
) -> List[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT id FROM experience WHERE kind = ? "
        "AND substr(created_at, 1, 7) = ?",
        (kind, month),
    ).fetchall()


def delete_by_id(conn: sqlite3.Connection, rid: str) -> int:
    cur = conn.execute("DELETE FROM experience WHERE id = ?", (rid,))
    return cur.rowcount or 0


def delete_by_kind_trace(conn: sqlite3.Connection, kind: str, trace_id: str) -> int:
    cur = conn.execute(
        "DELETE FROM experience WHERE kind = ? AND trace_id = ?", (kind, trace_id)
    )
    return cur.rowcount or 0


def select_counts_by_kinds(
    conn: sqlite3.Connection, kinds: Iterable[str]
) -> List[Tuple[Any, ...]]:
    kinds = list(kinds)
    marks = ", ".join("?" for _ in kinds)
    return conn.execute(
        f"SELECT kind, count(*) FROM experience WHERE kind IN ({marks}) GROUP BY kind",
        tuple(kinds),
    ).fetchall()


def select_corrected_count(conn: sqlite3.Connection, kind: str) -> List[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT count(*) FROM experience WHERE kind = ? AND user_corrected = 1",
        (kind,),
    ).fetchall()


def select_count_by_kind(conn: sqlite3.Connection, kind: str) -> List[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT count(*) FROM experience WHERE kind = ?", (kind,)
    ).fetchall()


def select_export_rows(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
    return conn.execute("SELECT id, kind, payload FROM experience").fetchall()


def select_exists(
    conn: sqlite3.Connection, rid: str, digest: str
) -> List[Tuple[Any, ...]]:
    """id 或 content_hash 已存在则返回一行。"""
    return conn.execute(
        "SELECT 1 FROM experience WHERE id = ? OR content_hash = ? LIMIT 1",
        (rid, digest),
    ).fetchall()


def delete_by_batch(conn: sqlite3.Connection, batch_id: str) -> int:
    cur = conn.execute("DELETE FROM experience WHERE batch_id = ?", (batch_id,))
    return cur.rowcount or 0
