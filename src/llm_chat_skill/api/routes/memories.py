"""记忆相关端点：画像条目、记忆统计与全景、画像面板。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from llm_chat_skill.infra.auth import require_auth
from llm_chat_skill.infra.logger import get_logger

logger = get_logger()

from llm_chat_skill.api.deps import _session_id_from_request

router = APIRouter()

_PROFILE_LABELS = {
    "preference": "偏好",
    "habit": "习惯",
    "method": "方法",
    "constraint": "雷区",
    "fact": "事实",
}

def _recent_brief(msgs: Any, limit: int = 6) -> "list[dict]":
    """把"最近几条消息"压成面板要的 `{role, content}`。

    `ShortTermMemory.get_recent_messages()` 返的是 `SessionMessage` **对象**，
    而这里原来写的是 `m.get("role")` —— 于是 `/api/memory/overview` 的短期段
    永远报 `'SessionMessage' object has no attribute 'get'`，面板上那一块一直空着。
    两种形态都接：底层哪天换回 dict 也不会再炸。
    """
    out: "list[dict]" = []
    for m in list(msgs or [])[-limit:]:
        if isinstance(m, dict):
            role = m.get("role", "")
            content = m.get("content") or ""
        else:
            role = getattr(m, "role", "")
            content = getattr(m, "content", "") or ""
        out.append({"role": str(role), "content": str(content)[:180]})
    return out

@router.get("/api/memories")
@require_auth
async def list_memories(limit: int = 50):
    """「你记住了我什么」：列出画像条目（本地单用户）。"""

    from llm_chat_skill.core.memory.memorykit import get_memory

    entries = get_memory().long_term.profile_entries(limit=limit)
    return {
        "count": len(entries),
        "memories": [
            {
                "id": e.id,
                "type": e.type,
                "content": e.content,
                "confidence": e.confidence,
                "importance": e.importance,
                "scope": e.scope,
                "status": e.status,
                "source_session_id": e.source_session_id,
                "source_turn_id": e.source_turn_id,
                "created_at": e.created_at,
            }
            for e in entries
        ],
    }

@router.delete("/api/memories/{memory_id}")
@require_auth
async def forget_memory(memory_id: str):
    """「忘掉这件事」:软删除 + 同步清索引(删完不再被召回)。"""
    from llm_chat_skill.core.memory.memorykit import get_memory

    long_term = get_memory().long_term
    entry = long_term.get_profile_entry(memory_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"memory not found: {memory_id}")
    ok = long_term.forget(memory_id)
    if not ok:
        raise HTTPException(status_code=500, detail="forget failed")
    return {"forgotten": memory_id, "type": entry.type}

@router.get("/api/memory/stats")
async def memory_stats():
    from llm_chat_skill.core.memory.memory import get_memory_store

    return get_memory_store().get_stats()

@router.get("/api/memory/overview")
async def memory_overview(request: Request):
    """记忆全景 —— 让用户看到"系统到底记得什么"。

    ## 为什么需要这个接口

    面板原来只展示"用户画像"（长期记忆）。而画像是**纯规则抽取**的
    （只认"我习惯…/我喜欢…"这类句式，这是刻意的：不用 LLM 抽取，
    避免幻觉污染记忆），日常下任务的对话几乎不会命中。

    于是用户看到的是"一条记忆都没有"，但系统里其实还有：
    会话内容、失败教训、待批方法论、待批补丁 —— 只是没暴露出来。

    **记忆不是一样东西，是分层的**（docs/13）：
    短期 = 会话内容；长期 = 用户画像；此外还有经验层（教训 / 方法论）。
    """
    session_id = _session_id_from_request(request)

    out: Dict[str, Any] = {"session_id": session_id}

    # ---------- 短期记忆：本会话最近的消息 ----------
    short: Dict[str, Any] = {"count": 0, "recent": []}
    try:
        from llm_chat_skill.core.memory.session_memory import get_session_memory_store

        recent = get_session_memory_store().get_recent_messages(
            session_id, limit=40
        ) or []
        short["count"] = len(recent)
        short["recent"] = _recent_brief(recent)
    except Exception as exc:
        short["error"] = str(exc)
    out["short_term"] = short

    # ---------- 长期记忆：用户画像 ----------
    profile: Dict[str, Any] = {"count": 0, "entries": [], "injected_chars": 0}
    try:
        from llm_chat_skill.core.memory.semantic_memory import get_semantic_memory

        smem = get_semantic_memory()
        entries = smem.get_profile(limit=100) or []
        block = smem.build_profile_block() or ""
        profile["count"] = len(entries)
        profile["injected_chars"] = len(block)
        profile["entries"] = [
            {
                "id": e.id,
                "type": _PROFILE_LABELS.get(e.type, e.type),
                "content": e.content,
                "confidence": round(float(e.confidence), 3),
            }
            for e in entries
        ]
    except Exception as exc:
        profile["error"] = str(exc)
    out["profile"] = profile

    # ---------- 经验：失败教训 ----------
    # 必须走 `get_memory_store()`，不能直接扫 `memory/failures/*.json`：
    # 经验已经搬到 SQLite（`experience` 表），JSON 目录只剩历史存量。
    # 直读目录的症状是"面板数字还停在迁移那一刻"—— 新教训一条都看不到，
    # 而且不报错。这是 docs/19 §07 验收条件里点名的一条。
    lessons: Dict[str, Any] = {"count": 0, "recent": []}
    try:
        from llm_chat_skill.core.memory.memory import get_memory_store

        items = get_memory_store().get_recent_failures(top_k=200)
        lessons["count"] = len(items)
        lessons["recent"] = [
            {
                "at": str(f.timestamp or "")[:19],
                "diagnosis": str(f.diagnosis or "")[:200],
            }
            for f in items[:3]
        ]
    except Exception as exc:
        lessons["error"] = str(exc)
    out["lessons"] = lessons

    # ---------- 经验：待批方法论草稿 ----------
    drafts: Dict[str, Any] = {"count": 0, "recent": []}
    try:
        from llm_chat_skill.core.skills.skill_harvest import get_draft_store

        items = get_draft_store().list()
        drafts["count"] = len(items)
        drafts["recent"] = [
            {"name": d.get("name"), "capability": d.get("capability")}
            for d in items[:3]
        ]
    except Exception as exc:
        drafts["error"] = str(exc)
    out["skill_drafts"] = drafts

    # ---------- 经验：待批补丁 ----------
    patches: Dict[str, Any] = {"count": 0, "recent": []}
    try:
        from llm_chat_skill.core.memory.memory import get_memory_store

        items = get_memory_store().get_pending_patches()
        patches["count"] = len(items)
        patches["recent"] = [
            {"type": p.patch_type, "diagnosis": str(p.diagnosis or "")[:160]}
            for p in items[:3]
        ]
    except Exception as exc:
        patches["error"] = str(exc)
    out["patches"] = patches

    # ---------- 工具经验：健康度 ----------
    try:
        from llm_chat_skill.core.policy.tool_health import get_health_store

        store = get_health_store()
        snap = store.snapshot()
        out["tool_health"] = {
            "count": len(snap),
            "unhealthy": len([h for h in snap if not h.healthy]),
            "gaps": len(store.list_gaps(limit=200)),
        }
    except Exception as exc:
        out["tool_health"] = {"error": str(exc)}

    out["total"] = (
        profile.get("count", 0)
        + short.get("count", 0)
        + lessons.get("count", 0)
        + drafts.get("count", 0)
        + patches.get("count", 0)
    )
    return out

@router.get("/api/memory/profile")
async def get_profile(request: Request):
    """列出当前用户的画像(长期记忆)条目。

    同时返回**此刻正在注入**的那段文本 —— 让用户看清楚
    "现在到底哪些东西在影响我的回答"。
    """
    from llm_chat_skill.core.memory.semantic_memory import get_semantic_memory

    store = get_semantic_memory()

    entries = store.get_profile(limit=100)
    block = store.build_profile_block()

    items = []
    for e in entries:
        meta = e.metadata or {}
        items.append({
            "id": e.id,
            "type": e.type,
            "label": _PROFILE_LABELS.get(e.type, e.type),
            "content": e.content,
            "confidence": round(float(e.confidence), 3),
            "importance": round(float(e.importance), 3),
            "created_at": e.created_at,
            "source_session_id": e.source_session_id or "",
            # 这条结论是综合哪几轮对话得出来的（会话归纳才有值）。
            # 面板上直接显示出来 —— 用户能自己判断"它是不是从一句话推的"。
            "evidence_turns": meta.get("evidence_turns", []),
            # 只适用于某个平台/项目时，面板上标一句，避免被当成全局结论
            "applies_to": meta.get("applies_to", ""),
        })

    return {
        "entries": items,
        "count": len(items),
        # 正在注入的画像块(用户能直观看到"生效中的"内容)
        "injected_block": block,
        "injected_chars": len(block),
    }

@router.delete("/api/memory/profile/{entry_id}")
async def forget_profile_entry(entry_id: str, request: Request):
    """「忘掉这一条」:软删除某条画像。

    用软删除而不是硬删 —— 删完立刻就不再被召回,
    但保留了"曾经记过"的事实,便于排查误删。
    """
    from llm_chat_skill.core.memory.semantic_memory import get_semantic_memory

    store = get_semantic_memory()

    # **先确认这条属于该用户** —— 不然可以拿别的用户的 entry_id 来删
    owned = [
        e for e in store.get_profile(limit=1000)
        if e.id == entry_id
    ]
    if not owned:
        # 也可能是已被删过/不在画像类型里 —— 一律 404,不泄露存在性
        raise HTTPException(status_code=404, detail="画像条目不存在")

    ok = store.forget(entry_id)
    if not ok:
        raise HTTPException(status_code=404, detail="画像条目不存在")
    return {"forgotten": entry_id}

@router.delete("/api/memory/profile")
async def forget_all_profile(request: Request):
    """「忘掉关于我的一切」:清空当前用户的全部画像。"""
    from llm_chat_skill.core.memory.semantic_memory import get_semantic_memory

    store = get_semantic_memory()

    entries = store.get_profile(limit=1000)
    forgotten, failed = [], []
    for e in entries:
        if store.forget(e.id):
            forgotten.append(e.id)
        else:
            failed.append(e.id)

    return {
        "forgotten": len(forgotten),
        "failed": len(failed),
    }
