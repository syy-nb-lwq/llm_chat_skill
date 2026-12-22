"""请求侧身份解析（本地单用户：无令牌、无用户切换）。"""
from __future__ import annotations

from fastapi import Request


def _session_id_from_request(request: Request) -> str:
    """从 query 参数取 session_id（本地单用户，无令牌、无租户）。"""
    return (request.query_params.get("session_id") or "").strip()
