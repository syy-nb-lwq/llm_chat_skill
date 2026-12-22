"""编排持久化 —— 把协作批次落库，供跨轮续跑（docs/27 §3）。

## 边界（很窄，别往里塞业务）

本模块**只做持久化**：建表、读写快照、写节点投影、判活、过期清理。
它不知道 `TaskBrief` 长什么样、不判断验收是否通过、不决定谁能续跑 ——
那些都是 `core/agentkit/runtime.py` 的事。

## 为什么"快照是唯一真相，投影表是冗余"

续跑只需要整份快照：一次反序列化就恢复内存态。但人要回答"这批活哪几个节点卡住了"，
总不能让人去 `json.loads` 一个 200KB 的 text 字段。所以同事务内顺手写一张节点投影表，
它随时能由快照重算（`rebuild_projection`），出问题不用回滚数据。

## 写失败不抛（docs/27 I18）

落库是**旁路**：磁盘满、库被锁都不该让协作执行失败。
所有写方法返回 `bool`，失败记 debug（`downgrade`），由调用方决定怎么标注。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import sqlite_util
from core.exception_policy import downgrade
from infra.logger import get_logger
from infra.paths import MEMORY_DIR

#: 默认库路径：`<repo>/memory/orchestration.db`
DEFAULT_DB_PATH = MEMORY_DIR / "orchestration.db"

#: 快照结构版本。改结构必须 +1，且 `runtime.from_snapshot` 会拒绝旧版本（不做静默迁移）
SNAPSHOT_VERSION = 1

STATUS_RUNNING = "running"
STATUS_FINISHED = "finished"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"
STATUS_ABANDONED = "abandoned"

#: 未收尾状态（可续跑的候选）
UNFINISHED = (STATUS_RUNNING, STATUS_INTERRUPTED)

#: 存储相关的可预期异常（sqlite 错误 + 路径/权限问题）
_DB_ERRORS = (sqlite3.Error, OSError)

#: 单次清理上限（避免热路径长事务）
PURGE_BATCH = 50

_SCHEMA = (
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


def _pid_alive(pid: int) -> bool:
    """进程是否还活着。

    **不能直接用 `os.kill(pid, 0)`**：Windows 上 `os.kill` 只支持
    CTRL_C_EVENT / CTRL_BREAK_EVENT，其它值会调用 TerminateProcess ——
    用 0 去"探活"会真的把对方进程杀掉。所以这里分平台处理。
    """
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # Windows：无法安全探活，交给心跳判断（见 is_owner_alive）
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程存在但属于别的用户 —— 存在即"还活着"
        return True
    except OSError:
        return False


class OrchestrationStore:
    """编排批次的读写入口（每次调用新建连接，用完即关）。"""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.logger = get_logger()
        self._schema_ready = False

    # ===== 建表 =====

    def ensure_schema(self) -> bool:
        """建表（幂等）。单独暴露出来是为了让测试/运维能先建库。"""
        if self._schema_ready:
            return True
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                for stmt in _SCHEMA:
                    conn.execute(stmt)
                conn.commit()
            self._schema_ready = True
            return True
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::ensure_schema")
            return False

    # ===== 写 =====

    def save_run(
        self,
        session_id: str,
        plan_id: str,
        snapshot: Dict[str, Any],
        *,
        status: str = STATUS_RUNNING,
        owner_pid: Optional[int] = None,
    ) -> bool:
        """落库（run + 投影 + 心跳一次事务写完）。返回是否成功。"""
        session_id = str(session_id or "").strip()
        plan_id = str(plan_id or "").strip()
        if not session_id or not plan_id or not isinstance(snapshot, dict):
            return False
        if not self.ensure_schema():
            return False

        now = time.time()
        pid = int(owner_pid if owner_pid is not None else os.getpid())
        try:
            payload = json.dumps(snapshot, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as exc:
            downgrade(exc, where="core/agentkit/store.py::save_run.json")
            return False

        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                # created_at 只在首次插入时写入 —— 用 COALESCE 保留原值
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
                    (session_id, plan_id, status, pid, now, now, now, payload),
                )
                self._write_projection(conn, session_id, plan_id, snapshot, now)
                conn.commit()
            return True
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::save_run")
            return False

    def touch(self, session_id: str, plan_id: str) -> bool:
        """只更新心跳（长任务期间调用，避免被判过期）。"""
        now = time.time()
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                cur = conn.execute(
                    "UPDATE orchestration_run SET heartbeat_at=?, updated_at=? "
                    "WHERE session_id=? AND plan_id=?",
                    (now, now, str(session_id or ""), str(plan_id or "")),
                )
                conn.commit()
                return cur.rowcount > 0
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::touch")
            return False

    def close_run(self, session_id: str, plan_id: str, *, status: str) -> bool:
        """收尾：把批次标成 finished / failed / abandoned。"""
        now = time.time()
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                cur = conn.execute(
                    "UPDATE orchestration_run SET status=?, heartbeat_at=?, updated_at=? "
                    "WHERE session_id=? AND plan_id=?",
                    (str(status or STATUS_FINISHED), now, now,
                     str(session_id or ""), str(plan_id or "")),
                )
                conn.commit()
                return cur.rowcount > 0
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::close_run")
            return False

    def mark_interrupted(self, session_id: str, plan_id: str) -> bool:
        """显式标"被中断"（进程重启时若有启动钩子可调用；不调用也不影响续跑）。"""
        return self.close_run(session_id, plan_id, status=STATUS_INTERRUPTED)

    # ===== 读 =====

    def load_run(self, session_id: str, plan_id: str) -> Optional[Dict[str, Any]]:
        """读一个批次。返回 `{plan_id,status,owner_pid,heartbeat_at,created_at,
        updated_at,snapshot}`；不存在/损坏返回 None（不抛）。"""
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT * FROM orchestration_run WHERE session_id=? AND plan_id=?",
                    (str(session_id or ""), str(plan_id or "")),
                ).fetchone()
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::load_run")
            return None
        return self._row_to_dict(row)

    def latest_unfinished(self, session_id: str) -> Optional[Dict[str, Any]]:
        """该 session 最近一条未收尾批次（running / interrupted）。"""
        rows = self._select_unfinished(session_id, limit=1)
        return rows[0] if rows else None

    def list_unfinished(self, session_id: str, *, limit: int = 5) -> List[Dict[str, Any]]:
        """未收尾批次摘要（不含 snapshot 正文，给状态工具用）。"""
        return self._select_unfinished(session_id, limit=limit, with_snapshot=False)

    def purge_expired(self, *, days: int) -> int:
        """删除已收尾且过期超过 N 天的批次。返回删除行数。"""
        if days is None or days < 0:
            return 0
        cutoff = time.time() - float(days) * 86400
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                rows = conn.execute(
                    "SELECT session_id, plan_id FROM orchestration_run "
                    "WHERE status NOT IN (?, ?) AND updated_at < ? LIMIT ?",
                    (STATUS_RUNNING, STATUS_INTERRUPTED, cutoff, PURGE_BATCH),
                ).fetchall()
                if not rows:
                    return 0
                for session_id, plan_id in rows:
                    conn.execute(
                        "DELETE FROM orchestration_task WHERE session_id=? AND plan_id=?",
                        (session_id, plan_id),
                    )
                    conn.execute(
                        "DELETE FROM orchestration_run WHERE session_id=? AND plan_id=?",
                        (session_id, plan_id),
                    )
                conn.commit()
                return len(rows)
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::purge_expired")
            return 0

    # ===== 判活 =====

    def is_owner_alive(self, row: Optional[Dict[str, Any]], *, stale_s: float) -> bool:
        """批次的主人是否可能还在跑。

        判据：心跳未过期 **且**（pid 存在 or 就是本进程）。
        Windows 无法安全探活 pid（见 `_pid_alive`），只靠心跳 ——
        所以 `stale_s` 别设太小，否则长任务会被误判成"已死"而重复执行。
        """
        if not isinstance(row, dict):
            return False
        try:
            heartbeat = float(row.get("heartbeat_at") or 0)
        except (TypeError, ValueError):
            return False
        fresh = (time.time() - heartbeat) <= max(1.0, float(stale_s))
        if not fresh:
            return False
        try:
            pid = int(row.get("owner_pid") or 0)
        except (TypeError, ValueError):
            return False
        return _pid_alive(pid)

    # ===== 投影 =====

    def rebuild_projection(self, session_id: str, plan_id: str) -> int:
        """由快照重算节点投影（快照是唯一真相，投影只是索引）。返回写入行数。"""
        row = self.load_run(session_id, plan_id)
        if not row:
            return 0
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                n = self._write_projection(
                    conn, str(session_id), str(plan_id),
                    row.get("snapshot") or {}, time.time(),
                )
                conn.commit()
                return n
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::rebuild_projection")
            return 0

    # ===== 内部 =====

    def _select_unfinished(
        self, session_id: str, *, limit: int, with_snapshot: bool = True,
    ) -> List[Dict[str, Any]]:
        if not self.ensure_schema():
            return []
        try:
            with closing(sqlite_util.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM orchestration_run "
                    "WHERE session_id=? AND status IN (?, ?) "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (str(session_id or ""), STATUS_RUNNING, STATUS_INTERRUPTED,
                     max(1, int(limit))),
                ).fetchall()
        except _DB_ERRORS as exc:
            downgrade(exc, where="core/agentkit/store.py::_select_unfinished")
            return []

        out: List[Dict[str, Any]] = []
        for row in rows:
            item = self._row_to_dict(row)
            if item is None:
                continue
            if not with_snapshot:
                item.update(self._counts(item.get("snapshot") or {}))
                item.pop("snapshot", None)
            out.append(item)
        return out

    @staticmethod
    def _counts(snapshot: Dict[str, Any]) -> Dict[str, Any]:
        tasks = ((snapshot or {}).get("plan") or {}).get("tasks") or []
        reports = (snapshot or {}).get("reports") or {}
        done = failed = 0
        for brief in tasks:
            if not isinstance(brief, dict):
                continue
            report = reports.get(str(brief.get("task_id") or ""))
            status = str((report or {}).get("status") or "pending")
            if status in ("ok", "partial"):
                done += 1
            elif status in ("failed", "timeout"):
                failed += 1
        total = len(tasks)
        try:
            version = int((snapshot or {}).get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        return {
            "nodes": total,
            "done": done,
            "failed": failed,
            "pending": max(0, total - done - failed),
            # 摘要里带版本：续跑判定要看它，但不想让人再读一遍 200KB 快照
            "version": version,
        }

    def _row_to_dict(self, row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        data = dict(row)
        raw = data.get("snapshot") or "{}"
        snapshot: Dict[str, Any] = {}
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    snapshot = parsed
            except (TypeError, ValueError) as exc:
                # 坏快照按"没有"处理：宁可让用户重派，也不猜内容
                downgrade(exc, where="core/agentkit/store.py::_row_to_dict")
                return None
        data["snapshot"] = snapshot
        return data

    @staticmethod
    def _write_projection(conn, session_id: str, plan_id: str,
                          snapshot: Dict[str, Any], now: float) -> int:
        tasks = ((snapshot or {}).get("plan") or {}).get("tasks") or []
        reports = (snapshot or {}).get("reports") or {}
        attempts = (snapshot or {}).get("attempts") or {}
        attempt_ids = (snapshot or {}).get("attempt_ids") or {}
        reasons = (snapshot or {}).get("rework_reasons") or {}

        rows = 0
        for brief in tasks:
            if not isinstance(brief, dict):
                continue
            node_id = str(brief.get("task_id") or "").strip()
            if not node_id:
                continue
            report = reports.get(node_id) or {}
            attempt = int(attempts.get(node_id) or 1)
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
                (
                    session_id, plan_id, node_id,
                    str(attempt_ids.get(node_id) or node_id),
                    attempt,
                    str((report or {}).get("status") or "pending"),
                    str(reasons.get(node_id) or ""),
                    str(brief.get("goal") or "")[:500],
                    now,
                ),
            )
            rows += 1
        return rows
