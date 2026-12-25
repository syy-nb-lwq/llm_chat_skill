"""同一事件循环内的连接索引。所有变更均同步完成。"""
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

from llm_chat_skill.infra.auth import gen_client_id, gen_session_id


@dataclass
class ClientIdentity:
    """服务端签发的连接身份（本地单用户，无令牌、无 user_id）。

    - ``client_id``: 服务端签发的会话键，只用于 topic 路由与会话复用
    - ``conn_id``: 客户端自带的 topic 句柄
    - ``session_id``: 会话 id，客户端可带回以恢复历史
    """

    session_id: str
    client_id: str
    conn_id: str
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)

    def touch(self):
        self.last_active = time.time()

    def to_payload(self) -> Dict:
        return {
            "client_id": self.client_id,
            "session_id": self.session_id,
        }


class ConnectionManager:
    def __init__(self):
        self.identities: Dict[str, ClientIdentity] = {}
        self.by_conn: Dict[str, str] = {}

    def issue(self, conn_id: str, session_id: str) -> ClientIdentity:
        identity = ClientIdentity(session_id or gen_session_id(), gen_client_id(), conn_id)
        self.identities[identity.client_id] = identity
        self.by_conn[conn_id] = identity.client_id
        return identity

    def resolve(self, conn_id: str) -> Optional[ClientIdentity]:
        identity = self.identities.get(self.by_conn.get(conn_id, ""))
        if identity:
            identity.touch()
        return identity

    def discard(self, client_id: str) -> None:
        identity = self.identities.pop(client_id, None)
        # 同一连接可能已经切换到了另一条会话。
        if identity and self.by_conn.get(identity.conn_id) == client_id:
            del self.by_conn[identity.conn_id]
