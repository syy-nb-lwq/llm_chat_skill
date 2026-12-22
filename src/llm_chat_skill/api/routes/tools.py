"""工具清单、工具提案、能力档案、自诊断/自修复与补丁审批端点。"""
from __future__ import annotations

import asyncio
from typing import Dict, Optional

from fastapi import APIRouter, HTTPException

from llm_chat_skill.infra.auth import require_auth
from llm_chat_skill.infra.config import config
from llm_chat_skill.infra.logger import get_logger

logger = get_logger()

router = APIRouter()

@router.get("/api/tools")
async def list_tools():
    from llm_chat_skill.agents.learning import LearningAgent

    # `learning.tools` 就是 ToolHub(唯一执行入口)；不再回退到旧的 ToolRegistry，
    # 避免 /api/tools 与真实可调用工具出现两个真相。
    learning = LearningAgent()
    tools = learning.tools.all()
    return {
        "tools": [{"name": tool.name, "description": tool.description} for tool in tools]
    }


@router.get("/api/tool-proposals")
async def list_tool_proposals(status: str = ""):
    """列出工具提案(可按 status 过滤: pending / published / rejected)。"""
    from llm_chat_skill.tools.proposal import get_proposal_store

    store = get_proposal_store()
    items = store.list(status or None)
    return {
        "count": len(items),
        "proposals": [
            {
                "id": p.id,
                "name": p.name,
                "description": p.description,
                "kind": p.kind,
                "method": p.method,
                "url_template": p.url_template,
                "status": p.status,
                "risk": p.risk,
                "rationale": p.rationale,
                "created_at": p.created_at,
                "reviewed_by": p.reviewed_by,
                "blocked_reason": p.blocked_reason,
                "implementation": (p.implementation or "")[:2000],
                "validation": p.validation,
            }
            for p in items
        ],
    }


@router.post("/api/tool-proposals/{proposal_id}/approve")
@require_auth
async def approve_tool_proposal(proposal_id: str):
    """人工批准一个待审工具（发布后 planner 立刻能看到）。"""
    from llm_chat_skill.tools.hub import get_tool_hub
    from llm_chat_skill.tools.proposal import approve

    ok, msg = approve(proposal_id, get_tool_hub(), reviewer="human")
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"approved": proposal_id, "message": msg}


@router.post("/api/tool-proposals/{proposal_id}/reject")
@require_auth
async def reject_tool_proposal(proposal_id: str, payload: Optional[dict] = None):
    """人工拒绝一个提案。"""
    from llm_chat_skill.tools.proposal import reject

    reason = str((payload or {}).get("reason") or "")
    if not reject(proposal_id, reviewer="human", reason=reason):
        raise HTTPException(status_code=404, detail=f"提案不存在: {proposal_id}")
    return {"rejected": proposal_id}


@router.delete("/api/tool-proposals/{proposal_id}")
@require_auth
async def delete_tool_proposal(proposal_id: str):
    """删除一个提案；如果它是已发布状态,同时把工具撤下来。"""
    from llm_chat_skill.tools.hub import get_tool_hub
    from llm_chat_skill.tools.proposal import get_proposal_store, unpublish

    store = get_proposal_store()
    proposal = store.get(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail=f"提案不存在: {proposal_id}")

    removed = False
    if proposal.status == "published":
        removed = unpublish(proposal, get_tool_hub())
    store.delete(proposal_id)
    return {"deleted": proposal_id, "tool_unregistered": removed}


@router.get("/api/competences")
async def list_competences():
    """能力档案 —— 技能晋升之前的观察记录。

    这里回答的是「为什么还没有技能」：某一类事做过几次、还差几次、
    有没有被纠正过。没有这一层，界面只会显示「暂无技能」，看起来像坏了。
    """
    from llm_chat_skill.core.skills.skill_ledger import PROMOTE_MIN_EVIDENCE, get_ledger

    ledger = get_ledger()
    items = []
    for comp in ledger.all():
        ready, why = ledger.readiness(comp)
        evidence = comp.get("evidence") or []
        items.append({
            "key": comp.get("key"),
            "title": comp.get("title") or comp.get("key"),
            "capability": comp.get("capability") or "",
            "tools": comp.get("tools") or [],
            "times": len(evidence),
            "corrected": sum(1 for e in evidence if e.get("corrected")),
            "has_skill": bool(comp.get("skill_id")),
            "skill_name": comp.get("skill_name") or "",
            "version": comp.get("version") or "",
            "revisions": comp.get("revisions") or 0,
            "ready": ready,
            "progress": f"{min(len(evidence), PROMOTE_MIN_EVIDENCE)}/{PROMOTE_MIN_EVIDENCE}",
            "reason": why,
            # "攒下来到底学到了什么" —— 价值的可读证据，界面展示给人复核
            "insights": comp.get("insights") or [],
            "last_seen": comp.get("updated_at") or "",
        })
    items.sort(key=lambda x: (-x["times"], x["last_seen"]))
    return {"count": len(items), "min_evidence": PROMOTE_MIN_EVIDENCE, "items": items}


@router.delete("/api/competences/{key}")
@require_auth
async def forget_competence(key: str):
    """忘掉一条能力档案 —— 如果一类事其实不值得沉淀，别让它一直数着。"""
    from llm_chat_skill.core.skills.skill_ledger import get_ledger

    if not get_ledger().forget(key):
        raise HTTPException(status_code=404, detail=f"档案不存在: {key}")
    return {"forgotten": key}


@router.get("/api/tool-health")
async def tool_health(only_unhealthy: bool = False):
    """工具健康度：真实调用记录算出来的成功率与最近错误。"""
    from llm_chat_skill.core.policy.tool_health import get_health_store

    store = get_health_store()
    items = store.unhealthy() if only_unhealthy else store.snapshot()
    return {
        "count": len(items),
        "unhealthy": len(store.unhealthy()),
        "tools": [h.to_dict() for h in items],
    }


@router.get("/api/capability-gaps")
async def capability_gaps(limit: int = 50):
    """能力缺口清单：agent 自己申报的"我缺什么"。"""
    from llm_chat_skill.core.policy.tool_health import get_health_store

    gaps = get_health_store().list_gaps(limit=limit)
    return {"count": len(gaps), "gaps": gaps}


@router.post("/api/tool-repair/{tool_name}")
@require_auth
async def trigger_tool_repair(tool_name: str):
    """手动触发一次工具自修复（只对 agent 造的工具有效）。"""
    from llm_chat_skill.core.policy.tool_repair import repair_tool

    result = await repair_tool(tool_name)
    if not result.attempted:
        return {"tool": tool_name, "attempted": False, "reason": result.reason}
    return result.to_dict()


@router.get("/api/patches")
async def list_patches():
    from llm_chat_skill.core.memory.memory import get_memory_store

    store = get_memory_store()
    patches = store.get_pending_patches()
    return {
        "patches": [
            {
                "id": patch.id,
                "trace_id": patch.trace_id,
                "timestamp": patch.timestamp,
                "target_skill": patch.target_skill,
                "patch_type": patch.patch_type,
                "diagnosis": patch.diagnosis,
                "suggestion": patch.suggestion,
                "confidence": patch.confidence,
                "status": patch.status,
                # M3-05:风险等级与校验结果
                "risk_level": patch.risk_level,
                "validation": patch.validation,
                "blocked_reason": patch.blocked_reason,
            }
            for patch in patches
        ]
    }


_patch_approve_lock = asyncio.Lock()


@router.post("/api/patches/{patch_id}/approve")
@require_auth
async def approve_patch(patch_id: str):
    """人工审批补丁：串行 + 幂等（已决定的补丁返回 409）。"""
    async with _patch_approve_lock:
        return await _approve_patch_impl(patch_id)


async def _approve_patch_impl(patch_id: str):
    """人工审批补丁(M3-04:审批前跑新旧样例校验,不再盲目写盘)。"""
    from llm_chat_skill.core.memory.memory import get_memory_store
    from llm_chat_skill.core.runtime.result_validator import ResultValidator
    from llm_chat_skill.skills.manager import get_skill_store
    from llm_chat_skill.skills.validator import new_issues, split_issues, validate_skill
    from llm_chat_skill.tools.hub import get_tool_hub

    if not config.self_evolution_enabled:
        raise HTTPException(status_code=403, detail="self evolution disabled")

    store = get_memory_store()
    patch = store.get_patch(patch_id)
    if patch is None:
        raise HTTPException(status_code=404, detail=f"patch not found: {patch_id}")

    if getattr(patch, "status", "") in ("approved", "rejected"):
        raise HTTPException(
            status_code=409, detail=f"patch already {patch.status}: {patch_id}"
        )

    suggestion = patch.suggestion or {}
    target_skill = suggestion.get("target_skill") or patch.target_skill
    updates = {}
    # 支持多种字段更新,不只限于 method
    for field in ("method", "capability", "patterns"):
        if field in suggestion:
            updates[field] = suggestion[field]

    skill_store = get_skill_store()

    # ---- 发布前校验(M3-03/M4)----
    validation: Dict = {}
    risk_level = "unknown"
    if target_skill and updates:
        candidate = skill_store.preview_update(target_skill, updates)
        if candidate is None:
            raise HTTPException(
                status_code=400, detail=f"找不到目标技能: {target_skill}"
            )
        try:
            tool_names = list(get_tool_hub().names() or [])
        except Exception:
            tool_names = []

        # 基线(当前线上版本)已有的问题不阻断补丁,只拦新引入的问题
        baseline = skill_store.get_by_name(target_skill)
        baseline_errors, _ = (
            split_issues(validate_skill(baseline, tool_names)) if baseline else ([], [])
        )
        candidate_errors, warnings = split_issues(validate_skill(candidate, tool_names))
        errors = new_issues(baseline_errors, candidate_errors)

        report = await ResultValidator().validate(
            candidate, static_issues=errors, warnings=warnings
        )
        # 记进技能质量账本 —— 验收样例的历史通过率(docs/14 §2.4)
        try:
            from llm_chat_skill.core.skills.skill_quality import get_skill_quality_store

            get_skill_quality_store().record_sample_run(
                target_skill,
                version=candidate.version,
                total=report.total,
                passed=report.passed,
                failed_cases=[c.name for c in report.cases if not c.passed],
            )
        except Exception as exc:  # 质量记账失败不该阻断发布
            logger.warning("skill_quality", f"记录样例结果失败: {exc}")
        validation = report.to_dict()
        risk_level = report.risk_level
        # 新引入的静态错误 → 硬拦;回归样例失败 → 仅提示(人工已明确批准)
        if errors:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "静态校验未通过,拒绝发布",
                    "issues": errors,
                    "validation": validation,
                },
            )

    # 记录审批动作(即便落盘失败也要留痕)
    if not store.approve_patch(patch_id, "human"):
        raise HTTPException(status_code=404, detail=f"patch not found: {patch_id}")

    applied_files = []
    if target_skill and updates:
        applied_files = skill_store.update_skill(target_skill, updates)

    if applied_files:
        store.write_audit(
            "manual_publish",
            {
                "patch_id": patch_id,
                "target_skill": target_skill,
                "diagnosis": patch.diagnosis,
                "updates": updates,
                "files": applied_files,
                "validation": validation,
                "reviewer": "human",
            },
        )

    return {
        "approved": patch_id,
        "applied": bool(applied_files),
        "files": applied_files,
        "validation": validation,
        "risk_level": risk_level,
    }


@router.post("/api/patches/{patch_id}/reject")
@require_auth
async def reject_patch(patch_id: str):
    from llm_chat_skill.core.memory.memory import get_memory_store

    if not config.self_evolution_enabled:
        raise HTTPException(status_code=403, detail="self evolution disabled")

    store = get_memory_store()
    if not store.reject_patch(patch_id, "human"):
        raise HTTPException(status_code=404, detail=f"patch not found: {patch_id}")
    return {"rejected": patch_id}
