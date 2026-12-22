"""系统级端点：根路径、健康检查、功能开关、自演化开关。"""
from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from llm_chat_skill.infra.auth import require_auth
from llm_chat_skill.infra.config import config
from llm_chat_skill.infra.logger import get_logger

logger = get_logger()

from llm_chat_skill.api import lifecycle as lifecycle_mod

router = APIRouter()

class FeatureFlagUpdate(BaseModel):
    enabled: bool
    persist: bool = True

@router.get("/")
async def root():
    return {"status": "ok", "service": "Skill Agent", "version": "1.0"}

@router.get("/api/health")
async def health():
    """健康检查端点(M0-06:暴露工具源状态)。

    字段:
      - status: 顶层健康状态("ok" / "degraded")
      - self_evolution_enabled: 是否开启自演化
      - tool_sources: 工具源汇总(total_sources / connected / failed / disconnected / has_failures)
      - sources: 每个源的详细状态(name / type / enabled / connected / state / error / tool_count)
    """
    from llm_chat_skill.tools.hub import get_tool_hub

    try:
        tool_health = get_tool_hub().health_summary()
    except Exception as exc:
        # hub 自身异常不应让健康检查失败,降级返回
        logger.warning("health", f"tool hub health failed: {exc}")
        tool_health = {
            "total_sources": 0,
            "connected": 0,
            "failed": 0,
            "disconnected": 0,
            "sources": {},
            "has_failures": False,
            "error": f"{type(exc).__name__}: {exc}",
        }

    overall = "degraded" if tool_health.get("has_failures") else "ok"

    return {
        "status": overall,
        "self_evolution_enabled": bool(config.self_evolution_enabled),
        "tool_sources": {
            "total_sources": tool_health["total_sources"],
            "connected": tool_health["connected"],
            "failed": tool_health["failed"],
            "disconnected": tool_health["disconnected"],
            "has_failures": tool_health["has_failures"],
        },
        "sources": tool_health["sources"],
    }

@router.get("/api/features")
async def get_features():
    return {
        "self_evolution_enabled": bool(config.self_evolution_enabled),
        "skill_dag_enabled": bool(config.skill_dag_enabled),
        "semantic_memory_enabled": bool(config.semantic_memory_enabled),
    }

@router.post("/api/features/self-evolution")
@require_auth
async def set_self_evolution(payload: FeatureFlagUpdate, request: Request):
    enabled = config.set_feature_flag(
        "self_evolution_enabled",
        payload.enabled,
        persist=payload.persist,
    )
    if enabled:
        await lifecycle_mod.start_reflect_loop(request.app)
    else:
        await lifecycle_mod.stop_reflect_loop(request.app)
    return {"self_evolution_enabled": enabled, "persisted": payload.persist}
