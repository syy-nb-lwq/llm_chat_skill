"""浏览器来源闸门：CORS 与 WebSocket 握手共用一份判据。

本地单用户没有令牌，所以能挡住的只有"用户开着后端时，浏览器里的陌生网页
fetch / WebSocket 驱动 agent"这一类（实测：allow_origins=["*"] + WS 无 Origin
校验时，任意网页都能读走全部会话并让 agent 执行代码）。

非浏览器客户端（curl / CLI / Streamlit / 第三方 WS 客户端）不带 Origin，
一律放行 —— 没有鉴权的前提下，伪造 Origin 本来也不难，Origin 只用来挡
"浏览器自动带上的"那种来源。
"""
from typing import List, Optional

from llm_chat_skill.infra.config import config


def allowed_origins() -> List[str]:
    """把配置里的逗号分隔串拆成 origin 列表。"""
    raw = str(getattr(config, "cors_allowed_origins", "") or "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def origin_allowed(origin: Optional[str]) -> bool:
    """这个 Origin 能不能访问后端。None / 空串（非浏览器客户端）→ 放行。"""
    if not origin:
        return True
    allowed = allowed_origins()
    if "*" in allowed:
        return True
    return origin.rstrip("/") in {item.rstrip("/") for item in allowed}
