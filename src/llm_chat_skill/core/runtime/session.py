"""Session management keyed by a server-issued client_id.

本地单用户：没有 user_id / 令牌 / 假用户服务。client_id 仍由服务端签发，
只作为一条 websocket 连接的会话键；session_id 从客户端恢复，用于跨重启
续聊。没有跨用户隔离问题。

## 为什么一个 Session 可能被多个 client_id 共用

重连是常态（刷新页面、切网络、心跳超时），每次重连都会拿到**新的**
client_id，但 session_id 不变。如果按 client_id 直接新建 Session + Agent，
同一个会话就会有两个 Agent 同时写 `sessions.db`、各自维护摘要基线 ——
trace 串台、纠正信号挂错轮次都从这里来。

所以：`session_id` 相同的连接共用**同一个 Session 对象**（也就同一个 Agent），
写入通过该 Session 的单条队列串行化。
"""
import asyncio
import inspect
import time
from typing import Callable, Dict, Optional

from llm_chat_skill.core.runtime.agent import Agent
from llm_chat_skill.core.runtime.connection_manager import ClientIdentity, ConnectionManager
from llm_chat_skill.core.runtime.session_runtime import Session
from llm_chat_skill.infra.logger import get_logger


class SessionClosing(RuntimeError):
    """会话正在退出，暂时不能重新打开。"""


class SessionManager:
    """In-memory session pool."""

    def __init__(self, ttl_s: int = 3600):
        self._sessions: Dict[str, Session] = {}
        # session_id → Session（重连时按它复用同一个 Agent）
        self._by_session: Dict[str, Session] = {}
        self.connections = ConnectionManager()
        self._retiring: set[str] = set()
        self._stopping = False
        self._lock = asyncio.Lock()
        self.ttl_s = ttl_s
        self.logger = get_logger()

    # ===== 身份（本地单用户，无令牌） =====

    async def issue_identity(
        self, conn_id: str, resume_session_id: str = ""
    ) -> ClientIdentity:
        """为一条连接签发服务端身份。

        client_id 由服务端生成，只用于 topic 路由；session_id 可由客户端
        带回以恢复历史（本地单用户，无需校验归属）。
        """
        async with self._lock:
            self._check_available(resume_session_id)
            return self.connections.issue(conn_id, resume_session_id)

    def _check_available(self, session_id: str):
        if self._stopping or session_id in self._retiring:
            raise SessionClosing("会话正在关闭，请稍后重试")

    def resolve_identity(self, conn_id: str) -> Optional[ClientIdentity]:
        return self.connections.resolve(conn_id)

    def get_identity(self, client_id: str) -> Optional[ClientIdentity]:
        return self.connections.identities.get(client_id)

    # ===== 会话 =====

    async def get_or_create(
        self,
        client_id: str,
        *,
        session_id: str = "",
    ) -> Session:
        """取这条连接对应的 Session；同 session_id 的连接复用同一个 Agent。

        **重连不能新建 Agent**：新 client_id + 旧 session_id 时，旧 Agent 可能
        还在跑上一轮，两个 Agent 会同时往 `sessions.db` 写、各自维护摘要基线。
        """
        async with self._lock:
            self._check_available(session_id or client_id)
            session = self._sessions.get(client_id)
            if session is not None:
                session.touch()
                return session

            target_session_id = session_id or client_id
            shared = self._by_session.get(target_session_id)
            if shared is not None and not shared.closed:
                self._sessions[client_id] = shared
                shared.touch()
                self.logger.info(
                    "Session",
                    f"reused: {target_session_id[:8]} by {client_id[:8]}",
                )
                return shared

            session = Session(
                client_id=client_id,
                session_id=target_session_id,
                agent=Agent(
                    session_id=target_session_id,
                    persist_session=True,
                ),
            )
            self._sessions[client_id] = session
            self._by_session[target_session_id] = session
            self.logger.info("Session", f"created: {client_id[:8]}")
            session.touch()
            return session

    def get(self, client_id: str) -> Optional[Session]:
        session = self._sessions.get(client_id)
        if session:
            session.touch()
        return session

    def busy(self, session_id: str) -> bool:
        session = self._by_session.get(session_id)
        return bool(session and session.busy)

    def _detach(self, client_id: str) -> Optional[Session]:
        """仅在持锁时调用。最后一个引用释放后保留关闭标志直到清理完成。"""
        self.connections.discard(client_id)
        session = self._sessions.pop(client_id, None)
        if not session or any(other is session for other in self._sessions.values()):
            return None
        self._by_session.pop(session.session_id, None)
        self._retiring.add(session.session_id)
        return session

    async def gc(self):
        now = time.time()
        async with self._lock:
            expired = [
                cid for cid, session in self._sessions.items()
                if not session.busy and now - session.last_active > self.ttl_s
            ]
            expired.extend(
                cid for cid, identity in self.connections.identities.items()
                if cid not in self._sessions and now - identity.last_active > self.ttl_s
            )
            retired = [runtime for cid in expired if (runtime := self._detach(cid))]
        await asyncio.gather(*(self._retire(runtime) for runtime in retired))

    async def destroy(self, client_id: str):
        async with self._lock:
            session = self._detach(client_id)
        if session:
            await self._retire(session)

    async def _retire(self, session: Session, *, graceful: bool = False):
        try:
            if graceful:
                try:
                    await asyncio.wait_for(session.drain(), timeout=10)
                except asyncio.TimeoutError:
                    self.logger.warning("Session", "关闭等待超时，将取消未完成的任务")
            await self._dispose_session(session, flush=True)
        finally:
            self._retiring.discard(session.session_id)

    async def remove(self, session_id: str, cleanup: Callable[[str], bool]) -> bool:
        """先撤销所有连接，再停止写入，最后同步清理持久化内容。"""
        async with self._lock:
            self._check_available(session_id)
            self._retiring.add(session_id)
            session = self._by_session.pop(session_id, None)
            clients = {cid for cid, ident in self.connections.identities.items()
                       if ident.session_id == session_id}
            clients.update(cid for cid, item in self._sessions.items() if item is session)
            for cid in clients:
                self.connections.discard(cid)
                self._sessions.pop(cid, None)
        try:
            if session:
                await self._dispose_session(session, flush=False)
            return cleanup(session_id)
        finally:
            self._retiring.discard(session_id)

    async def close_all(self):
        async with self._lock:
            self._stopping = True
            sessions = list(self._by_session.values())
            self._by_session.clear()
            self._sessions.clear()
            self.connections = ConnectionManager()
        try:
            await asyncio.gather(*(self._retire(item, graceful=True) for item in sessions))
        finally:
            # ASGI lifespan 可在同一个进程内多次进入。
            self._stopping = False

    async def _dispose_session(self, session: Session, *, flush: bool):
        await session.close()
        if flush:
            for name in ("flush_background", "flush_memory"):
                fn = getattr(session.agent, name, None)
                if fn:
                    await fn(timeout=5)
        try:
            await session.agent.cancel_background()
        except (AttributeError, RuntimeError) as exc:  # pragma: no cover - defensive cleanup
            self.logger.warning("Session", f"cancel background failed: {exc}")
        for callback in session.dispose_callbacks:
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # pragma: no cover - defensive cleanup
                self.logger.warning("Session", f"dispose callback failed: {exc}")


sessions = SessionManager()
