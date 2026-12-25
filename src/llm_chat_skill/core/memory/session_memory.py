"""SessionMemoryStore —— 会话内容持久化(短期记忆)。

设计原则(见 `docs/13-记忆分层与RAG方案.md` §2.7):
  - **会话内容全部保留**:不设过期、不删除,用户随时可以回来接着问答
  - **存储 ≠ 注入**:存储全留;注入 LLM 时才按 token 预算裁剪成
    「滚动摘要 + 最近 N 轮」

与长期记忆(`core/memory_db.py`)物理隔离,各自一个 SQLite 文件:
  - `memory/sessions.db` —— 会话内容(短期记忆)
  - `memory/semantic_memory.db` —— 长期记忆 / 用户画像

检索说明:
  SQLite FTS5 的 unicode61 分词器把整句中文当作一个 token,
  trigram 又要求查询串 ≥3 字符 —— 都不适合中文短词检索("北京"、"天气")。
  因此会话内检索走 **CJK 二元组打分**:把查询切成 ASCII 词 + CJK 二元组,
  按命中比例打分排序。规模到十万级再换 sqlite-vec / 专用分词器。
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from llm_chat_skill.infra.logger import get_logger

from llm_chat_skill.infra.db import pool as sqlite_util
from llm_chat_skill.core.memory.text_match import query_fragments as _query_fragments
from llm_chat_skill.core.memory.text_match import score_fragments as _score_fragments
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.infra.db.repos import sessions as sess_repo
from llm_chat_skill.infra.paths import MEMORY_DIR


DEFAULT_TENANT = "default"

# 中文检索片段:CJK 连续段切二元组
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[a-zA-Z0-9_]+")


@dataclass
class SessionMessage:
    """一条会话消息(已落库)。"""

    id: str
    session_id: str
    seq: int
    turn_id: str
    role: str
    content: str
    created_at: str = ""
    #: 本轮执行的工具计划。``None`` = 不知道,``[]`` = 那一轮不需要工具。
    tool_tasks: Optional[List[Dict]] = None
    #: 用户这一轮附带的图片（name/path/mime/url）。恢复对话时要还原缩略图。
    images: List[Dict] = field(default_factory=list)
    usage: Optional[Dict] = None
    artifacts: List[Dict] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "seq": self.seq,
            "turn_id": self.turn_id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
            "tool_tasks": self.tool_tasks,
            "images": list(self.images or []),
            **({"usage": self.usage} if self.usage else {}),
            **({"artifacts": self.artifacts} if self.artifacts else {}),
        }


@dataclass
class SessionSummary:
    """一条滚动摘要(覆盖 session 的前 cover_until_seq 条消息)。"""

    session_id: str
    cover_until_seq: int
    summary: str
    created_at: str = ""
    id: str = field(default="")

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "cover_until_seq": self.cover_until_seq,
            "summary": self.summary,
            "created_at": self.created_at,
        }


def _now() -> str:
    return datetime.now().isoformat()


#: 会话列表标题的来源 SQL 在 infra/db/repos/sessions.py::FIRST_USER_MESSAGE_SQL。

#: 标题最多显示的字数。侧栏一行放不下更多，超出部分要能看出被截断了。
_TITLE_MAX_CHARS = 36


#: 带附件的消息里，正文尾部的路径清单分节标记（与前端 ChatPanel 一致）
_ATTACH_HEADER = "【已上传文件】"

#: 清单条目形如 `- 报告.docx → D:\...\uploads\s-x\ab12_报告.docx`
_ATTACH_LINE_RE = re.compile(r"^-\s+(.+?)\s*→", re.MULTILINE)


def _make_title(text: str) -> str:
    """把首条用户消息压成一行标题。

    用户输入里常有换行（贴进来的日志、代码），列表里必须压平 —— 否则一条
    消息就把整个侧栏撑开。截断用省略号结尾，让人知道后面还有内容。

    带附件的消息要先把 `【已上传文件】` 那段路径清单切掉：不清掉的话，
    标题会变成「【已上传文件】 - 报告.pdf → D:\\pythonProject\\...」，
    在侧栏里又长又认不出是什么。
    """
    raw = text or ""
    idx = raw.rfind(_ATTACH_HEADER)
    if idx >= 0:
        head = raw[:idx].strip()
        if head:
            raw = head
        else:
            # 只传了文件、一个字没打 —— 用文件名当标题，比「已上传文件」有信息量
            match = _ATTACH_LINE_RE.search(raw[idx:])
            raw = match.group(1) if match else "（上传了文件）"

    flat = re.sub(r"\s+", " ", raw.strip())
    if not flat:
        return ""
    if len(flat) <= _TITLE_MAX_CHARS:
        return flat
    return flat[: _TITLE_MAX_CHARS - 1] + "…"


def _new_id() -> str:
    return uuid.uuid4().hex


def _dump_tool_tasks(tasks: Optional[List[Dict]]) -> str:
    """工具计划 → JSON 字符串。

    ``None`` 和 ``[]`` 必须能区分:前者是"不知道",后者是"那一轮不需要工具"。
    """
    if tasks is None:
        return ""
    try:
        return json.dumps(tasks, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def _load_tool_tasks(raw: Any) -> Optional[List[Dict]]:
    """落库的 JSON → 工具计划(坏数据当没有)。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _dump_images(images: Any) -> str:
    """用户消息附图 → JSON（只保留展示需要的字段，坏数据丢弃）。"""
    if not images:
        return ""
    clean: List[Dict] = []
    for img in images:
        if not isinstance(img, dict):
            continue
        item = {
            "name": str(img.get("name") or ""),
            "path": str(img.get("path") or ""),
            "mime": str(img.get("mime") or ""),
            "url": str(img.get("url") or ""),
        }
        if item["name"] or item["path"] or item["url"]:
            clean.append(item)
    if not clean:
        return ""
    try:
        return json.dumps(clean, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def _load_usage(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _load_images(raw: Any) -> List[Dict]:
    """落库的 JSON → 附图列表（坏数据当空）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _col(row: Any, name: str, default: Any = "") -> Any:
    """读一列(列不存在时返回默认值 —— 老库可能还没迁移过)。"""
    try:
        return row[name]
    except (IndexError, KeyError):
        return default


class _PooledConn:
    """连接代理 —— ``close()`` 只是"我用完了",不真的关连接。

    连接是**进程级复用**的。以前每写一条消息都新建 + 关闭一个 SQLite
    连接,实测单次 90ms+(比 INSERT 本身贵三个数量级),而且全发生在
    事件循环里。现在整个 store 共用一个连接,``close()`` 退化成 no-op,
    调用点一行都不用改。
    """

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def close(self) -> None:
        """归还连接(不真的关闭)。"""

    def __enter__(self) -> "_PooledConn":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


def query_fragments(query: str) -> List[str]:
    """把查询切成检索片段(实现见 `core.text_match`)。"""
    return _query_fragments(query)


def score_fragments(content: str, fragments: List[str]) -> float:
    """命中比例(0~1)(实现见 `core.text_match`)。"""
    return _score_fragments(content, fragments)


class SessionMemoryStore:
    """会话内容存储(SQLite)。"""

    def __init__(self, db_path: Optional[Path] = None):
        if db_path is None:
            db_path = MEMORY_DIR / "sessions.db"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.logger = get_logger()
        # 每个线程一个连接(threading.local):进程内复用,但不跨线程共享 ——
        # 共享连接会让两个线程的语句落在同一个事务里,谁先 commit 谁倒霉。
        self._local = threading.local()
        self._conn_lock = threading.RLock()
        self._init_db()

    # ===== schema =====

    def _connect(self) -> _PooledConn:
        """取一个可用连接(**每个线程一个**,进程内复用,不会真的关掉)。

        **不再每条消息开关一次连接** —— 以前一次 append 要新建 + 关闭一个
        SQLite 连接,实测 90ms+,比 INSERT 本身贵三个数量级,而且全发生在
        事件循环里(一轮对话两条消息 ≈ 190ms 卡顿)。现在一个线程一条连接,
        复用到底。

        自愈:目录 / 文件被外部删掉时(日志清理 / 部署脚本 / 手动清理),
        重新建连接并补建表 —— 实机踩过:删了 memory/ 之后刷新页面,
        ``GET /api/session/messages`` 就是 500(而不是"没有历史")。
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            if self.db_path.exists():
                try:
                    conn.execute("SELECT 1").fetchone()
                    return _PooledConn(conn)
                except sqlite3.Error:
                    self._close_raw()
            else:
                # 文件被删了 —— 旧连接指向的是已被删除的 inode,必须重建
                self._close_raw()

        with self._conn_lock:
            try:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                self.logger.warning(
                    "SessionMemory", f"建目录失败 {self.db_path.parent}: {exc}"
                )

            conn = sqlite_util.connect(self.db_path, row_factory=sqlite3.Row)
            try:
                # 幂等:表可能刚被删掉,这里补建
                self._init_db(conn)
            except Exception as exc:
                self.logger.warning("SessionMemory", f"建表失败: {exc}")
            self._local.conn = conn
            return _PooledConn(conn)

    def _close_raw(self) -> None:
        """真正关掉本线程的底层连接(只在校验失败 / 重建时调用)。"""
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """关闭本线程的底层连接(进程退出 / 测试清理时调用)。"""
        with self._conn_lock:
            self._close_raw()

    def _init_db(self, conn: Optional[sqlite3.Connection] = None) -> None:
        """建表 + 索引(幂等)。不传 conn 时自己拿一个。"""
        if conn is None:
            self._connect()  # 内部会带 conn 递归回来建表
            return
        # 三张表 + 两个索引（DDL 见 infra/db/repos/sessions.py）
        sess_repo.ensure_schema(conn)
        try:
            sess_repo.ensure_unique_seq(conn)
        except sqlite3.IntegrityError:
            self.logger.warning("SessionMemory", "历史消息存在重复序号，请备份并检查；已保留原始记录")
        # 迁移:老库没有 tool_tasks 列 → 补上(老数据留空)
        cols = sess_repo.table_columns(conn, "session_messages")
        if "artifacts_json" not in cols:
            try:
                sess_repo.add_artifacts_column(conn)
            except sqlite3.OperationalError:
                if "artifacts_json" not in sess_repo.table_columns(conn, "session_messages"):
                    raise
        if "usage_json" not in cols:
            try:
                sess_repo.add_usage_column(conn)
            except sqlite3.OperationalError:
                # 另一连接可能已抢先完成迁移。
                if "usage_json" not in sess_repo.table_columns(conn, "session_messages"):
                    raise
        if "tool_tasks" not in cols:
            try:
                sess_repo.add_tool_tasks_column(conn)
            except sqlite3.Error as exc:
                self.logger.warning(
                    "SessionMemory", f"迁移 tool_tasks 列失败: {exc}"
                )
        if "images" not in cols:
            try:
                sess_repo.add_images_column(conn)
            except sqlite3.Error as exc:
                self.logger.warning(
                    "SessionMemory", f"迁移 images 列失败: {exc}"
                )
        # 迁移：本地单用户化，从历史库移除 user_id / tenant_id 列
        self._migrate_drop_user_columns(conn)
        conn.commit()

    @staticmethod
    def _migrate_drop_user_columns(conn) -> None:
        """从三张历史表移除 user_id / tenant_id 列（先删依赖索引）。"""
        for table in ("sessions", "session_messages", "session_summaries"):
            try:
                cols = sess_repo.table_columns(conn, table)
            except Exception:
                continue
            if "user_id" not in cols and "tenant_id" not in cols:
                continue
            if table == "session_messages":
                try:
                    sess_repo.drop_index(conn, "idx_sess_msg_user")
                except Exception as exc:
                    downgrade(exc, where='core/session_memory.py')
            for col in ("user_id", "tenant_id"):
                if col in cols:
                    try:
                        sess_repo.drop_column(conn, table, col)
                    except Exception as exc:
                        # 老 SQLite 不支持 DROP COLUMN 时保留，读写仍正常
                        downgrade(exc, where="core/session_memory.py::DROP COLUMN")

    # ===== 会话 =====

    @contextmanager
    def _write(self):
        """读计数前取得写锁，异常和提交失败都由 SQLite 上下文回滚。"""
        conn = self._connect()
        with conn._conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def ensure_session(self, session_id: str) -> None:
        """登记会话(幂等)。"""
        with self._write() as conn:
            sess_repo.upsert_session(conn, session_id, _now(), _now())

    def session_exists(self, session_id: str) -> bool:
        """会话是否存在（本地单用户，无归属校验）。"""
        if not session_id:
            return False
        conn = self._connect()
        try:
            return sess_repo.session_exists(conn, session_id)
        finally:
            conn.close()

    def list_sessions(self) -> List[Dict]:
        """会话列表（新→旧），每条带上 `title`。

        **title 是现算的，不是列**：建表时会话里还没有内容，加一列就得
        写迁移 + 在每次 append 时回填；而标题只是"给列表认人用"，取首条
        用户消息足够。真要改名，那时候再落列也不迟。

        标题的起点是 `reset_at_seq` 之后：reset 的语义是"这会话从这儿重新
        开始"，标题若还挂着 reset 之前那句，列表里就会指着一段用户已经
        忘掉的内容。
        """
        conn = self._connect()
        try:
            rows = [dict(r) for r in sess_repo.select_sessions(conn)]
            titles = {
                r["session_id"]: r["content"]
                for r in sess_repo.select_first_user_messages(conn)
            }
        finally:
            conn.close()
        for row in rows:
            # 空会话（建了没说话）title 为空串，由前端显示成「新对话」
            row["title"] = _make_title(titles.get(row["session_id"], ""))
        return rows

    def mark_reset(self, session_id: str) -> int:
        """标记"工作上下文已清空"。

        **不删除任何消息** —— 会话内容始终保留、可检索。
        只是让恢复会话时不把 reset 之前的内容重新装回工作上下文。
        """
        with self._write() as conn:
            row = sess_repo.select_message_count(conn, session_id)
            if row is None:
                return 0
            seq = sess_repo.last_sequence(conn, session_id)
            sess_repo.update_reset_at_seq(conn, session_id, seq, _now())
            return seq

    def get_reset_at_seq(self, session_id: str) -> int:
        conn = self._connect()
        try:
            row = sess_repo.select_reset_at_seq(conn, session_id)
            return int(row["reset_at_seq"]) if row else 0
        finally:
            conn.close()

    def delete_session(self, session_id: str) -> bool:
        with self._write() as conn:
            removed = sess_repo.delete_messages_by_session(conn, session_id)
            sess_repo.delete_summaries_by_session(conn, session_id)
            sess_repo.delete_session_row(conn, session_id)
            return removed > 0

    # ===== 消息 =====

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        turn_id: str = "",
        tool_tasks: Optional[List[Dict]] = None,
        images: Optional[List[Dict]] = None,
        usage: Optional[Dict] = None,
        artifacts: Optional[List[Dict]] = None,
    ) -> int:
        """追加一条消息,返回分配的 ``seq``(会话内绝对序号)。

        ``seq`` 是会话内单调递增序号,用于摘要覆盖范围与稳定排序。

        ``tool_tasks`` 是本轮执行的工具计划,随消息一起落库 —— 会话恢复后
        才能知道"上一轮调了哪些工具"(重试要用)。
        ``images`` 是用户这一轮附带的图片元数据 —— 恢复历史对话时要还原缩略图。
        """
        with self._write() as conn:
            sess_repo.upsert_session(conn, session_id, _now(), _now())
            seq = sess_repo.last_sequence(conn, session_id) + 1
            msg_id = _new_id()
            sess_repo.insert_message(conn, (
                msg_id, session_id, seq, turn_id,
                role, content or "", _dump_tool_tasks(tool_tasks),
                _dump_images(images), _now(), json.dumps(usage) if usage else "",
                json.dumps(artifacts) if artifacts else "",
            ))
            sess_repo.update_message_count(conn, session_id, seq, _now())
            return seq

    def get_messages(
        self,
        session_id: str,
        limit: int = 50,
        from_seq: int = 0,
    ) -> List[SessionMessage]:
        """取消息(按 seq 升序)。

        - ``limit`` <= 0 表示不限
        - ``from_seq``: 只取 seq > from_seq 的(用于跳过已被摘要覆盖的部分)
        """
        conn = self._connect()
        try:
            rows = sess_repo.select_messages(conn, session_id, from_seq, limit)
            return [
                SessionMessage(
                    id=r["id"],
                    session_id=r["session_id"],
                    seq=r["seq"],
                    turn_id=r["turn_id"],
                    role=r["role"],
                    content=r["content"],
                    created_at=r["created_at"],
                    tool_tasks=_load_tool_tasks(_col(r, "tool_tasks")),
                    images=_load_images(_col(r, "images")),
                    usage=_load_usage(_col(r, "usage_json")),
                    artifacts=_load_tool_tasks(_col(r, "artifacts_json")) or [],
                )
                for r in rows
            ]
        finally:
            conn.close()

    def get_recent_messages(
        self,
        session_id: str,
        limit: int = 50,
        from_seq: int = 0,
        before_seq: int = 0,
    ) -> List[SessionMessage]:
        """取最近 N 条(按 seq 升序返回)。"""
        conn = self._connect()
        try:
            rows = sess_repo.select_recent_messages(conn, session_id, limit, from_seq, before_seq)
            out = [
                SessionMessage(
                    id=r["id"],
                    session_id=r["session_id"],
                    seq=r["seq"],
                    turn_id=r["turn_id"],
                    role=r["role"],
                    content=r["content"],
                    created_at=r["created_at"],
                    tool_tasks=_load_tool_tasks(_col(r, "tool_tasks")),
                    images=_load_images(_col(r, "images")),
                    usage=_load_usage(_col(r, "usage_json")),
                    artifacts=_load_tool_tasks(_col(r, "artifacts_json")) or [],
                )
                for r in reversed(rows)
            ]
            return out
        finally:
            conn.close()

    def count_messages(self, session_id: str) -> int:
        conn = self._connect()
        try:
            return sess_repo.count_messages(conn, session_id)
        finally:
            conn.close()

    # ===== 摘要 =====

    def save_summary(
        self,
        session_id: str,
        cover_until_seq: int,
        summary: str,
    ) -> str:
        """保存一条滚动摘要(覆盖前 cover_until_seq 条消息)。"""
        sid = _new_id()
        with self._write() as conn:
            sess_repo.insert_summary(
                conn, (sid, session_id, cover_until_seq, summary or "", _now())
            )
            return sid

    def get_latest_summary(self, session_id: str) -> Optional[SessionSummary]:
        conn = self._connect()
        try:
            row = sess_repo.select_latest_summary(conn, session_id)
            if row is None:
                return None
            return SessionSummary(
                id=row["id"],
                session_id=row["session_id"],
                cover_until_seq=row["cover_until_seq"],
                summary=row["summary"],
                created_at=row["created_at"],
            )
        finally:
            conn.close()

    # ===== 检索 =====

    def search(
        self,
        session_id: str,
        query: str,
        limit: int = 5,
        min_score: float = 0.3,
    ) -> List[SessionMessage]:
        """会话内检索(按 CJK 二元组命中比例排序)。

        只在本会话内检索 —— 会话内容是短期记忆，不跨会话。
        """
        fragments = query_fragments(query)
        if not fragments:
            return []
        candidates = self.get_recent_messages(session_id, limit=0)
        scored = []
        for msg in candidates:
            s = score_fragments(msg.content, fragments)
            if s >= min_score:
                scored.append((s, msg))
        scored.sort(key=lambda pair: (pair[0], pair[1].seq), reverse=True)
        return [msg for _, msg in scored[:limit]]

    def get_stats(self) -> Dict[str, Any]:
        conn = self._connect()
        try:
            sessions = sess_repo.count_sessions(conn)
            msgs = sess_repo.count_all_messages(conn)
            summaries = sess_repo.count_all_summaries(conn)
            return {
                "sessions": sessions,
                "messages": msgs,
                "summaries": summaries,
                "db_path": str(self.db_path),
            }
        finally:
            conn.close()

    def clear_all(self) -> None:
        """清空所有会话数据(测试隔离用)。"""
        with self._write() as conn:
            sess_repo.delete_all_messages(conn)
            sess_repo.delete_all_summaries(conn)
            sess_repo.delete_all_sessions(conn)


# ===== 单例 =====

_session_store: Optional[SessionMemoryStore] = None
#: 保护懒初始化。asyncio 单线程下几乎不会争，但一旦有人用线程池 /
#: `run_in_executor`，无锁的 `if x is None` 会造出两个实例（两个 SQLite 连接）。
_getter_lock = threading.Lock()


def get_session_memory_store() -> SessionMemoryStore:
    global _session_store
    if _session_store is None:
        with _getter_lock:
            if _session_store is None:
                _session_store = SessionMemoryStore()
    return _session_store


def reset_session_memory_store() -> None:
    global _session_store
    _session_store = None
