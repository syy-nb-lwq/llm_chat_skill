"""分阶段耗时观测端点。"""
from __future__ import annotations


from fastapi import APIRouter

from llm_chat_skill.infra.logger import get_logger

logger = get_logger()

router = APIRouter()

@router.get("/api/traces")
async def list_traces(limit: int = 50):
    """最近几轮的分阶段耗时(产品化观测接口)。

    没有它就只能靠猜"为什么慢";有了它就能定位到
    L1 多打了一次模型 / 工具超时 / 首 token 迟迟不来。
    """
    from llm_chat_skill.core.runtime.trace import get_trace_recorder

    rows = get_trace_recorder().read(limit=max(1, min(limit, 500)))
    return {"count": len(rows), "traces": rows}
