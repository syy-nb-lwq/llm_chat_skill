"""会话（短期记忆）相关端点：列表、消息、删除。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from llm_chat_skill.infra.auth import require_auth
from llm_chat_skill.infra.logger import get_logger

logger = get_logger()

from llm_chat_skill.api.deps import _session_id_from_request
from llm_chat_skill.api.routes.artifacts import _purge_upload_dir

router = APIRouter()


def _message_payload(m) -> dict:
    """历史消息 → 前端恢复对话用的结构。

    只发图片、没写字时，库里存的是系统补的默认提问（否则 L0「空输入」守卫
    会判成澄清）；展示时还原成空正文 —— 与发送时用户看到的气泡一致。
    """
    from llm_chat_skill.core.runtime.image_payload import IMAGE_ONLY_PROMPT

    images = list(getattr(m, "images", None) or [])
    content = m.content or ""
    if images and content == IMAGE_ONLY_PROMPT:
        content = ""
    return {
        "role": m.role,
        "content": content,
        "created_at": m.created_at,
        "images": images,
        **({"usage": m.usage} if getattr(m, "usage", None) else {}),
        **({"artifacts": m.artifacts} if getattr(m, "artifacts", None) else {}),
    }


@router.get("/api/sessions")
@require_auth
async def list_sessions():
    """列出全部会话（本地单用户），新→旧。

    `title` 由后端从首条用户消息现算（见 `SessionMemoryStore.list_sessions`）：
    列表要让人认出"这条聊的是什么"，只给一个 `s-1795083884893-4fb3c78e`
    等于没给。
    """
    from llm_chat_skill.core.memory.memorykit import get_memory

    rows = get_memory().short_term.list_sessions()
    return {
        "sessions": [
            {
                "session_id": r["session_id"],
                "title": r.get("title", ""),
                "message_count": r["message_count"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    }

@router.get("/api/session/messages")
async def get_my_session_messages(request: Request, limit: int = 200, before_seq: int = 0):
    """恢复最近一页消息，只包含最后一次 reset 之后的内容，按时间正序返回。"""
    from llm_chat_skill.core.memory.memorykit import get_memory

    session_id = _session_id_from_request(request)
    if not session_id:
        # 还没拿到 session_id（首轮连接）—— 空历史比 400 更合适
        return {"session_id": "", "messages": [], "count": 0}

    short_term = get_memory().short_term
    if not short_term.session_exists(session_id):
        # 会话还没落盘(全新会话)—— 空历史比 404 更合适,前端不用特殊处理
        return {"session_id": session_id, "messages": [], "count": 0}

    from llm_chat_skill.core.runtime.session import sessions

    page_size = max(0, min(limit, 1000))
    msgs = short_term.recent_messages(
        session_id,
        limit=page_size + 1 if page_size else 0,
        before_seq=before_seq,
        from_seq=short_term.reset_at_seq(session_id),
    )
    has_more = bool(page_size and len(msgs) > page_size)
    if has_more:
        msgs = msgs[1:]
    return {
        "session_id": session_id,
        "next_before_seq": msgs[0].seq if has_more else None,
        "busy": sessions.busy(session_id),
        "count": len(msgs),
        "messages": [_message_payload(m) for m in msgs],
    }

@router.get("/api/sessions/{session_id}/messages")
@require_auth
async def get_session_messages(session_id: str, limit: int = 100):
    """取某个会话的消息(短期记忆内容全量保留)。

    **这是"看档案"的口径：不按 `reset_at_seq` 过滤**，`reset` 之前的也返回 ——
    存档本来就该完整，审计/导出要的就是全量。
    前端恢复对话用的是 `/api/session/messages`（那条按 reset 点过滤，
    因为界面要跟 Agent 记得的东西一致）。
    """
    from llm_chat_skill.core.memory.memorykit import get_memory

    short_term = get_memory().short_term
    if not short_term.session_exists(session_id):
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")
    msgs = short_term.messages(session_id, limit=limit or 0)
    return {
        "session_id": session_id,
        "messages": [m.to_dict() for m in msgs],
    }

@router.delete("/api/sessions/{session_id}")
@require_auth
async def delete_session(session_id: str):
    """删除会话及其全部内容(用户主动要求清除时使用)。

    上传的原始文件一并删掉 —— 它们在 `memory/uploads/<session>/` 下，
    只属于这条会话；会话没了，这些文件不会再被任何路径引用到。
    """
    from llm_chat_skill.core.runtime.session import SessionClosing
    from llm_chat_skill.core.runtime.session_service import session_service

    try:
        ok = await session_service.delete(session_id, _purge_upload_dir)
    except SessionClosing as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")
    return {"deleted": session_id}
