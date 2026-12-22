"""自演化反思报告端点。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request

from llm_chat_skill.infra.auth import require_auth
from llm_chat_skill.infra.config import config
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.infra.paths import MEMORY_DIR

logger = get_logger()

router = APIRouter()

@router.get("/api/reflections")
async def list_reflections():
    if not config.self_evolution_enabled:
        raise HTTPException(status_code=403, detail="self evolution disabled")

    base = MEMORY_DIR / "reflections"
    if not base.exists():
        return {"reflections": []}

    reports = []
    for month_dir in sorted(base.iterdir(), reverse=True):
        if not month_dir.is_dir():
            continue
        for path in sorted(month_dir.glob("*.json"), reverse=True):
            try:
                reports.append(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                continue
            if len(reports) >= 20:
                break
        if len(reports) >= 20:
            break
    return {"reflections": reports}


@router.post("/api/reflections/request")
@require_auth
async def request_reflection(request: Request):
    from llm_chat_skill.core.runtime.reflect import SelfReflectLoop

    if not config.self_evolution_enabled:
        raise HTTPException(status_code=403, detail="self evolution disabled")

    # 复用 app.state 上的实例,保留每日合并计数等状态
    reflect_loop = getattr(request.app.state, "reflect_loop", None)
    if reflect_loop is None:
        reflect_loop = SelfReflectLoop()
        request.app.state.reflect_loop = reflect_loop

    report = await reflect_loop.request_reflection()
    if report:
        return {"success": True, "report_id": report.id}
    return {"success": False, "message": "no reflection generated"}
