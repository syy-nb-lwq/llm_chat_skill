"""memories / memory_proposals / memories_fts 表（纯 SQL，不做业务判断）。

本模块只放 DDL 与 SQL；连接、事务（提交/回滚）、迁移容错、业务判断
都在调用方（`core.memory_db.MemoryDB`）。所有函数首参都是 `sqlite3.Connection`。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable, List, Optional, Sequence, Tuple

SCHEMA_MEMORIES = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata TEXT DEFAULT '{}',
    embedding BLOB,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    tags TEXT DEFAULT '[]',
    scope TEXT DEFAULT 'user',
    confidence REAL DEFAULT 0.5,
    importance REAL DEFAULT 0.5,
    status TEXT DEFAULT 'active',
    supersedes_id TEXT DEFAULT '',
    source_session_id TEXT DEFAULT '',
    source_turn_id TEXT DEFAULT '',
    normalized_key TEXT DEFAULT '',
    agent_id TEXT DEFAULT ''
)
"""

SCHEMA_PROPOSALS = """
CREATE TABLE IF NOT EXISTS memory_proposals (
    id TEXT PRIMARY KEY,
    agent_id TEXT DEFAULT '',
    type TEXT DEFAULT 'context',
    content TEXT NOT NULL,
    reason TEXT DEFAULT '',
    source TEXT DEFAULT 'agent',
    status TEXT DEFAULT 'pending',
    created_at TEXT NOT NULL,
    decided_by TEXT DEFAULT '',
    decided_at TEXT DEFAULT ''
)
"""

SCHEMA_PROPOSALS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_proposals_status ON memory_proposals(status)"
)

SCHEMA_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    id,
    content,
    content_rowid='rowid',
    tokenize='unicode61'
)
"""

#: 回填缺失的 FTS 索引行（幂等）
BACKFILL_FTS = """
INSERT INTO memories_fts (id, content)
SELECT m.id, m.content FROM memories m
WHERE NOT EXISTS (
    SELECT 1 FROM memories_fts f WHERE f.id = m.id
)
"""

SCHEMA_MEMORIES_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(type)",
    "CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(created_at)",
)

INSERT_MEMORY_SQL = """
INSERT INTO memories (
    id, type, content, metadata, embedding, created_at, updated_at,
    tags, scope, confidence, importance, status,
    supersedes_id, source_session_id, source_turn_id, normalized_key,
    agent_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建表 / 建索引 / 建 FTS / 回填索引行（幂等；不提交，事务由调用方管）。"""
    conn.execute(SCHEMA_MEMORIES)
    conn.execute(SCHEMA_PROPOSALS)
    conn.execute(SCHEMA_PROPOSALS_INDEX)
    conn.execute(SCHEMA_FTS)
    conn.execute(BACKFILL_FTS)
    for stmt in SCHEMA_MEMORIES_INDEXES:
        conn.execute(stmt)


# ---- 迁移辅助（DDL 兼容） ----

def table_columns(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def drop_index(conn: sqlite3.Connection, name: str) -> None:
    conn.execute(f"DROP INDEX IF EXISTS {name}")


def drop_column(conn: sqlite3.Connection, table: str, column: str) -> None:
    conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def add_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


# ---- memories 表 ----

def insert_memory(conn: sqlite3.Connection, values: Sequence[Any]) -> None:
    conn.execute(INSERT_MEMORY_SQL, tuple(values))


def insert_fts(conn: sqlite3.Connection, mid: str, content: str) -> None:
    conn.execute(
        "INSERT INTO memories_fts (id, content) VALUES (?, ?)", (mid, content)
    )


def delete_fts(conn: sqlite3.Connection, mid: str) -> None:
    conn.execute("DELETE FROM memories_fts WHERE id = ?", (mid,))


def select_by_id(conn: sqlite3.Connection, mid: str) -> Optional[Tuple[Any, ...]]:
    return conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()


def search_fts(
    conn: sqlite3.Connection,
    match_query: str,
    *,
    type: Optional[str] = None,
    types: Optional[Sequence[str]] = None,
    scopes: Optional[Sequence[str]] = None,
    agent_id: Optional[str] = None,
    limit: int = 10,
) -> List[Tuple[Any, ...]]:
    """FTS5 MATCH + BM25 排名，返回 `m.*` + bm25_score 尾列。"""
    sql = """
            SELECT m.*, bm25(memories_fts) AS bm25_score
            FROM memories m
            JOIN memories_fts fts ON m.id = fts.id
            WHERE memories_fts MATCH ?
        """
    params: List[Any] = [match_query]
    if type:
        sql += " AND m.type = ?"
        params.append(type)
    if types:
        placeholders = ",".join("?" * len(types))
        sql += f" AND m.type IN ({placeholders})"
        params.extend(types)
    if scopes:
        placeholders = ",".join("?" * len(scopes))
        sql += f" AND m.scope IN ({placeholders})"
        params.extend(scopes)
    if agent_id is not None:
        sql += " AND m.agent_id = ?"
        params.append(agent_id)
    sql += " AND m.status = 'active'"
    sql += " ORDER BY bm25_score LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def select_cjk_candidates(
    conn: sqlite3.Connection,
    *,
    type: Optional[str] = None,
    types: Optional[Sequence[str]] = None,
    scopes: Optional[Sequence[str]] = None,
    agent_id: Optional[str] = None,
    limit: int = 500,
) -> List[Tuple[Any, ...]]:
    """中文打分通道的候选行（只取 id / content / metadata）。"""
    sql = "SELECT id, content, metadata FROM memories WHERE status = 'active'"
    params: List[Any] = []
    if type:
        sql += " AND type = ?"
        params.append(type)
    if types:
        placeholders = ",".join("?" * len(types))
        sql += f" AND type IN ({placeholders})"
        params.extend(types)
    if scopes:
        placeholders = ",".join("?" * len(scopes))
        sql += f" AND scope IN ({placeholders})"
        params.extend(scopes)
    if agent_id is not None:
        sql += " AND agent_id = ?"
        params.append(agent_id)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def select_by_ids(conn: sqlite3.Connection, ids: Sequence[str]) -> List[Tuple[Any, ...]]:
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    return conn.execute(
        f"SELECT * FROM memories WHERE id IN ({placeholders})", list(ids)
    ).fetchall()


def select_with_embedding(
    conn: sqlite3.Connection,
    *,
    type: Optional[str] = None,
    types: Optional[Sequence[str]] = None,
    scopes: Optional[Sequence[str]] = None,
    agent_id: Optional[str] = None,
) -> List[Tuple[Any, ...]]:
    sql = "SELECT * FROM memories WHERE embedding IS NOT NULL AND status = 'active'"
    params: List[Any] = []
    if type:
        sql += " AND type = ?"
        params.append(type)
    if types:
        placeholders = ",".join("?" * len(types))
        sql += f" AND type IN ({placeholders})"
        params.extend(types)
    if scopes:
        placeholders = ",".join("?" * len(scopes))
        sql += f" AND scope IN ({placeholders})"
        params.extend(scopes)
    if agent_id is not None:
        sql += " AND agent_id = ?"
        params.append(agent_id)
    return conn.execute(sql, params).fetchall()


def select_recent_active(
    conn: sqlite3.Connection,
    *,
    type: Optional[str] = None,
    types: Optional[Sequence[str]] = None,
    limit: int = 20,
) -> List[Tuple[Any, ...]]:
    sql = "SELECT * FROM memories WHERE status = 'active'"
    params: List[Any] = []
    if type:
        sql += " AND type = ?"
        params.append(type)
    if types:
        placeholders = ",".join("?" * len(types))
        sql += f" AND type IN ({placeholders})"
        params.extend(types)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def select_by_key(
    conn: sqlite3.Connection, type: str, normalized_key: str
) -> Optional[Tuple[Any, ...]]:
    return conn.execute(
        """
        SELECT * FROM memories
        WHERE type = ? AND normalized_key = ? AND status = 'active'
        ORDER BY created_at DESC LIMIT 1
        """,
        (type, normalized_key),
    ).fetchone()


def supersede(
    conn: sqlite3.Connection, old_id: str, new_id: str, updated_at: str
) -> int:
    cur = conn.execute(
        "UPDATE memories SET status = 'superseded', supersedes_id = ?, updated_at = ? "
        "WHERE id = ?",
        (new_id, updated_at, old_id),
    )
    return cur.rowcount or 0


def mark_deleted(conn: sqlite3.Connection, mid: str, updated_at: str) -> int:
    cur = conn.execute(
        "UPDATE memories SET status = 'deleted', updated_at = ? WHERE id = ?",
        (updated_at, mid),
    )
    return cur.rowcount or 0


def update_content(
    conn: sqlite3.Connection,
    mid: str,
    *,
    content: Optional[str],
    metadata_json: Optional[str],
    updated_at: str,
) -> int:
    """按需更新 content / metadata + updated_at（`content` 为假值时不写）。"""
    updates: List[str] = []
    params: List[Any] = []
    if content:
        updates.append("content = ?")
        params.append(content)
    if metadata_json:
        updates.append("metadata = ?")
        params.append(metadata_json)
    updates.append("updated_at = ?")
    params.append(updated_at)
    params.append(mid)
    cur = conn.execute(
        f"UPDATE memories SET {', '.join(updates)} WHERE id = ?", params
    )
    return cur.rowcount or 0


def delete_memory(conn: sqlite3.Connection, mid: str) -> int:
    cur = conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
    return cur.rowcount or 0


def delete_expired(
    conn: sqlite3.Connection, cutoff_iso: str, profile_types: Iterable[str]
) -> int:
    """按条件删主表 + 同条件摘 FTS 索引，返回主表删除条数。

    画像类永不清理；带 `"important":true` 的也不清。
    """
    profile_types = list(profile_types)
    placeholders = ",".join("?" * len(profile_types))
    where_sql = f"""
            created_at < ?
            AND type NOT IN ({placeholders})
            AND type != 'failure'
            AND id NOT IN (
                SELECT id FROM memories WHERE metadata LIKE '%"important":true%'
            )
        """
    params = (cutoff_iso, *profile_types)
    conn.execute(
        f"DELETE FROM memories_fts WHERE id IN (SELECT id FROM memories WHERE {where_sql})",
        params,
    )
    cur = conn.execute(f"DELETE FROM memories WHERE {where_sql}", params)
    return cur.rowcount or 0


def count_memories(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
    return int(row[0]) if row else 0


def group_by_status(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
    return conn.execute("SELECT status, COUNT(*) FROM memories GROUP BY status").fetchall()


def group_by_type(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
    return conn.execute("SELECT type, COUNT(*) FROM memories GROUP BY type").fetchall()


def count_with_embedding(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL"
    ).fetchone()
    return int(row[0]) if row else 0


def delete_all_memories(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM memories")


def delete_all_fts(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM memories_fts")


# ---- memory_proposals 表 ----

def insert_proposal(conn: sqlite3.Connection, values: Sequence[Any]) -> None:
    conn.execute(
        """
        INSERT INTO memory_proposals (
            id, agent_id, type, content, reason, source,
            status, created_at, decided_by, decided_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(values),
    )


def select_proposals(
    conn: sqlite3.Connection,
    *,
    status: Optional[str] = None,
    agent_id: Optional[str] = None,
    limit: int = 50,
) -> List[Tuple[Any, ...]]:
    sql = "SELECT * FROM memory_proposals"
    clauses: List[str] = []
    params: List[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if agent_id:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def select_proposal(
    conn: sqlite3.Connection, proposal_id: str
) -> Optional[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
    ).fetchone()


def decide_proposal(
    conn: sqlite3.Connection,
    proposal_id: str,
    *,
    status: str,
    decided_by: str,
    decided_at: str,
) -> int:
    cur = conn.execute(
        "UPDATE memory_proposals SET status = ?, decided_by = ?, decided_at = ? "
        "WHERE id = ?",
        (status, decided_by, decided_at, proposal_id),
    )
    return cur.rowcount or 0
