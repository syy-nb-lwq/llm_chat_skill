"""sessions / session_messages / session_summaries 表（纯 SQL，不做业务判断）。

本模块只放 DDL 与 SQL；连接（每线程复用）、事务（commit）、迁移容错、
业务判断都在调用方（`core.session_memory.SessionMemoryStore`）。
"""
from __future__ import annotations

import sqlite3
from typing import Any, List, Optional, Sequence, Tuple

SCHEMA_SESSIONS = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    message_count INTEGER NOT NULL DEFAULT 0,
    reset_at_seq  INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
)
"""

SCHEMA_MESSAGES = """
CREATE TABLE IF NOT EXISTS session_messages (
    id         TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    turn_id    TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    images     TEXT NOT NULL DEFAULT '',
    usage_json TEXT NOT NULL DEFAULT '',
    artifacts_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
)
"""

SCHEMA_SUMMARIES = """
CREATE TABLE IF NOT EXISTS session_summaries (
    id               TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    cover_until_seq  INTEGER NOT NULL,
    summary          TEXT NOT NULL,
    created_at       TEXT NOT NULL
)
"""

INDEX_SESS_MSG = (
    "CREATE INDEX IF NOT EXISTS idx_sess_msg "
    "ON session_messages(session_id, seq)"
)

INDEX_SESS_SUMMARY = (
    "CREATE INDEX IF NOT EXISTS idx_sess_summary "
    "ON session_summaries(session_id, cover_until_seq)"
)

ADD_TOOL_TASKS_COLUMN = (
    "ALTER TABLE session_messages "
    "ADD COLUMN tool_tasks TEXT NOT NULL DEFAULT ''"
)

#: 用户消息附带的图片（JSON 数组：name/path/mime/url），刷新后要能还原缩略图
ADD_IMAGES_COLUMN = (
    "ALTER TABLE session_messages "
    "ADD COLUMN images TEXT NOT NULL DEFAULT ''"
)

#: 会话列表的标题来源：每个会话 `reset_at_seq` 之后的第一条 user 消息。
#:
#: 一条 SQL 把所有会话一次取完，**不要按会话循环查** —— 每次 _connect 都是
#: 一次新连接，会话攒到几百条时打开列表能明显卡住。
#: 子查询先算出每个会话的最小 seq（只算 reset 之后的），再回表取内容；
#: `session_messages.seq` 在会话内唯一，所以这个 join 不会一对多。
FIRST_USER_MESSAGE_SQL = """
    SELECT m.session_id AS session_id, m.content AS content
    FROM session_messages m
    JOIN (
        SELECT sm.session_id AS sid, MIN(sm.seq) AS min_seq
        FROM session_messages sm
        JOIN sessions s ON s.session_id = sm.session_id
        WHERE sm.role = 'user' AND sm.seq > s.reset_at_seq
        GROUP BY sm.session_id
    ) t ON t.sid = m.session_id AND t.min_seq = m.seq
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建三张表 + 两个索引（幂等；不提交，事务由调用方管）。"""
    conn.execute(SCHEMA_SESSIONS)
    conn.execute(SCHEMA_MESSAGES)
    conn.execute(INDEX_SESS_MSG)
    conn.execute(SCHEMA_SUMMARIES)
    conn.execute(INDEX_SESS_SUMMARY)


# ---- 迁移辅助（DDL 兼容） ----

def table_columns(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def add_tool_tasks_column(conn: sqlite3.Connection) -> None:
    conn.execute(ADD_TOOL_TASKS_COLUMN)


def add_artifacts_column(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE session_messages ADD COLUMN artifacts_json TEXT NOT NULL DEFAULT ''")


def add_usage_column(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE session_messages ADD COLUMN usage_json TEXT NOT NULL DEFAULT ''")


def add_images_column(conn: sqlite3.Connection) -> None:
    conn.execute(ADD_IMAGES_COLUMN)


def drop_index(conn: sqlite3.Connection, name: str) -> None:
    conn.execute(f"DROP INDEX IF EXISTS {name}")


def drop_column(conn: sqlite3.Connection, table: str, column: str) -> None:
    conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


# ---- sessions 表 ----

def upsert_session(
    conn: sqlite3.Connection, session_id: str, created_at: str, updated_at: str
) -> None:
    conn.execute(
        """
        INSERT INTO sessions
            (session_id, message_count, created_at, updated_at)
        VALUES (?, 0, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET updated_at = excluded.updated_at
        """,
        (session_id, created_at, updated_at),
    )


def insert_session(
    conn: sqlite3.Connection, session_id: str, created_at: str, updated_at: str
) -> None:
    conn.execute(
        """
        INSERT INTO sessions
            (session_id, message_count, created_at, updated_at)
        VALUES (?, 0, ?, ?)
        """,
        (session_id, created_at, updated_at),
    )


def session_exists(conn: sqlite3.Connection, session_id: str) -> bool:
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    return row is not None


def select_sessions(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
    return conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC").fetchall()


def select_first_user_messages(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
    return conn.execute(FIRST_USER_MESSAGE_SQL).fetchall()


def ensure_unique_seq(conn: sqlite3.Connection) -> None:
    # 旧库可能已存在重复号，索引创建失败时不能擅自重排历史。
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_session_seq ON session_messages(session_id, seq)"
    )


def last_sequence(conn: sqlite3.Connection, session_id: str) -> int:
    """调用方已持有写锁。兼容旧库中低于实际序号的计数器。"""
    row = conn.execute(
        """SELECT MAX(message_count, reset_at_seq,
                   COALESCE((SELECT MAX(seq) FROM session_messages WHERE session_id = ?), 0))
           FROM sessions WHERE session_id = ?""", (session_id, session_id)
    ).fetchone()
    return int(row[0]) if row else 0


def select_message_count(
    conn: sqlite3.Connection, session_id: str
) -> Optional[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT message_count FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()


def update_reset_at_seq(
    conn: sqlite3.Connection, session_id: str, seq: int, updated_at: str
) -> None:
    conn.execute(
        "UPDATE sessions SET reset_at_seq = ?, updated_at = ? WHERE session_id = ?",
        (seq, updated_at, session_id),
    )


def select_reset_at_seq(
    conn: sqlite3.Connection, session_id: str
) -> Optional[Tuple[Any, ...]]:
    return conn.execute(
        "SELECT reset_at_seq FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()


def update_message_count(
    conn: sqlite3.Connection, session_id: str, count: int, updated_at: str
) -> None:
    conn.execute(
        "UPDATE sessions SET message_count = ?, updated_at = ? WHERE session_id = ?",
        (count, updated_at, session_id),
    )


def delete_session_row(conn: sqlite3.Connection, session_id: str) -> int:
    cur = conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
    return cur.rowcount or 0


def count_sessions(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()
    return int(row[0]) if row else 0


def delete_all_sessions(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM sessions")


# ---- session_messages 表 ----

def insert_message(conn: sqlite3.Connection, values: Sequence[Any]) -> None:
    conn.execute(
        """
        INSERT INTO session_messages
            (id, session_id, seq, turn_id,
             role, content, tool_tasks, images, created_at, usage_json, artifacts_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(values),
    )


def select_messages(
    conn: sqlite3.Connection,
    session_id: str,
    from_seq: int = 0,
    limit: int = 50,
) -> List[Tuple[Any, ...]]:
    """按 seq 升序取消息；`limit <= 0` 表示不限。"""
    sql = "SELECT * FROM session_messages WHERE session_id = ? AND seq > ?"
    params: List[Any] = [session_id, from_seq]
    sql += " ORDER BY seq ASC"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def select_recent_messages(
    conn: sqlite3.Connection, session_id: str, limit: int = 50,
    from_seq: int = 0, before_seq: int = 0,
) -> List[Tuple[Any, ...]]:
    """按 seq 降序取最近 N 条（`limit <= 0` 表示不限）。"""
    sql = "SELECT * FROM session_messages WHERE session_id = ? AND seq > ?"
    params: List[Any] = [session_id, from_seq]
    if before_seq > 0:
        sql += " AND seq < ?"
        params.append(before_seq)
    sql += " ORDER BY seq DESC"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def count_messages(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM session_messages WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def count_all_messages(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM session_messages").fetchone()
    return int(row[0]) if row else 0


def delete_messages_by_session(conn: sqlite3.Connection, session_id: str) -> int:
    cur = conn.execute(
        "DELETE FROM session_messages WHERE session_id = ?", (session_id,)
    )
    return cur.rowcount or 0


def delete_all_messages(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM session_messages")


# ---- session_summaries 表 ----

def insert_summary(conn: sqlite3.Connection, values: Sequence[Any]) -> None:
    conn.execute(
        """
        INSERT INTO session_summaries
            (id, session_id, cover_until_seq, summary, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        tuple(values),
    )


def select_latest_summary(
    conn: sqlite3.Connection, session_id: str
) -> Optional[Tuple[Any, ...]]:
    return conn.execute(
        """
        SELECT * FROM session_summaries WHERE session_id = ?
        ORDER BY cover_until_seq DESC LIMIT 1
        """,
        (session_id,),
    ).fetchone()


def count_all_summaries(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM session_summaries").fetchone()
    return int(row[0]) if row else 0


def delete_summaries_by_session(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute(
        "DELETE FROM session_summaries WHERE session_id = ?", (session_id,)
    )


def delete_all_summaries(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM session_summaries")
