"""会话应用服务。接入层只负责协议解析和上传目录清理。"""
from typing import Callable

from llm_chat_skill.core.memory.digest_window import discard_window
from llm_chat_skill.core.memory.memorykit import get_memory
from llm_chat_skill.core.runtime.session import SessionManager, sessions


class SessionService:
    def __init__(self, manager: SessionManager):
        self.manager = manager

    async def current(self, conn_id: str):
        identity = self.manager.resolve_identity(conn_id)
        if identity is None:
            raise ValueError("连接未初始化，请刷新页面重试")
        runtime = await self.manager.get_or_create(
            identity.client_id, session_id=identity.session_id,
        )
        return identity, runtime

    async def delete(self, session_id: str, purge_uploads: Callable[[str], None]) -> bool:
        def cleanup(sid: str) -> bool:
            removed = get_memory().short_term.delete_session(sid)
            # 只有上传、还没发送消息的会话也需要清理。
            discard_window(sid)
            purge_uploads(sid)
            return removed

        return await self.manager.remove(session_id, cleanup)


session_service = SessionService(sessions)
