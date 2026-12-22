"""技能、教学会话（teachings）、方法论草稿（skill-drafts）相关端点。"""
from __future__ import annotations


from fastapi import APIRouter, HTTPException

from llm_chat_skill.infra.auth import require_auth
from llm_chat_skill.infra.logger import get_logger

logger = get_logger()

router = APIRouter()

@router.get("/api/skills")
async def list_skills():
    from llm_chat_skill.skills.manager import get_skill_store

    store = get_skill_store()
    # 管理界面要能看到被降级的技能(带状态),所以这里不过滤
    skills = store.list_all_skills(include_demoted=True)
    qualities = {}
    try:
        from llm_chat_skill.core.skills.skill_quality import get_skill_quality_store

        qualities = {
            name: q.to_dict() for name, q in get_skill_quality_store().all().items()
        }
    except Exception as exc:
        logger.warning("skill_quality", f"读取质量账本失败: {exc}")

    return {
        "skills": [
            {
                "id": getattr(skill, "id", None),
                "name": skill.name,
                "version": getattr(skill, "version", "1.0.0"),
                "capability": skill.capability,
                "patterns": skill.patterns,
                "tags": skill.tags,
                "method": skill.method,
                "source": getattr(skill, "source", "builtin"),
                "author": getattr(skill, "author", None),
                "created_at": getattr(skill, "created_at", None),
                "updated_at": getattr(skill, "updated_at", None),
                "steps": [step.to_dict() for step in skill.steps],
                # 技能需要的工具清单 —— 界面可见，也是子智能体按需裁剪的依据
                "required_tools": skill.tools_needed() if hasattr(skill, "tools_needed") else [],
                "quality": qualities.get(skill.name),
            }
            for skill in skills
        ]
    }


@router.get("/api/skills/quality")
async def list_skill_quality():
    """技能质量台账 —— 每个技能的通过率与降级状态(docs/14 §2.4)。"""
    from llm_chat_skill.core.skills.skill_quality import get_skill_quality_store

    store = get_skill_quality_store()
    qualities = store.all()
    return {
        "skills": {name: q.to_dict() for name, q in qualities.items()},
        "demoted": sorted(store.demoted_skills()),
    }


@router.delete("/api/skills/{name}")
@require_auth
async def delete_skill(name: str):
    from llm_chat_skill.skills.manager import get_skill_store

    store = get_skill_store()
    removed = store.delete_by_name(name)
    if not removed:
        raise HTTPException(status_code=404, detail=f"skill not found: {name}")
    return {"deleted": name, "files": removed}


@router.delete("/api/skills/{name}/{version}")
@require_auth
async def delete_skill_version(name: str, version: str):
    from llm_chat_skill.skills.manager import get_skill_store

    store = get_skill_store()
    removed = store.delete_version(name, version)
    if not removed:
        raise HTTPException(status_code=404, detail=f"skill version not found: {name}@{version}")
    return {"deleted": name, "version": version, "files": removed}


@router.post("/api/skills/reload")
@require_auth
async def reload_skills():
    from llm_chat_skill.skills.manager import get_skill_store

    store = get_skill_store()
    store.reload()
    return {"reloaded": True, "count": len(store.list_all())}


@router.get("/api/teachings")
async def list_teachings(session_id: str = "default"):
    """列出当前 session 上的活跃教学会话(用于重复技能决策 UI)。"""
    from llm_chat_skill.agents.teaching_session import get_teaching_store
    store = get_teaching_store()
    ts = store.find_active_for(session_id)
    if not ts:
        return {"active": None}
    return {
        "active": {
            "teaching_session_id": ts.teaching_session_id,
            "status": ts.status,
            "missing_fields": ts.missing_fields,
            "current_question": ts.current_question,
            "duplicate_of": ts.duplicate_of,
            "user_choice": ts.user_choice,
            "draft": ts.draft_skill,
        }
    }


@router.post("/api/teachings/cancel")
@require_auth
async def cancel_teaching(session_id: str = "default"):
    from llm_chat_skill.agents.skill_trainer import SkillTrainer
    t = SkillTrainer()
    ok = t.cancel(session_id)
    return {"cancelled": ok}


@router.post("/api/teachings/choose")
@require_auth
async def choose_teaching_decision(
    choice: str,
    session_id: str = "default",
):
    """处理用户在重复技能上的决策:reuse / update_new / cancel。"""
    from llm_chat_skill.agents.teaching_session import get_teaching_store, TeachingStatus
    store = get_teaching_store()
    ts = store.find_active_for(session_id)
    if not ts:
        return {"ok": False, "error": "no active teaching"}
    ts.user_choice = choice
    if choice == "cancel":
        ts.status = TeachingStatus.CANCELLED
    elif choice == "reuse":
        ts.status = TeachingStatus.ACTIVE
    elif choice == "update_new":
        # 标记后续 start_or_continue 走新版本流程
        ts.status = TeachingStatus.COLLECTING
    store.save(ts)
    return {"ok": True, "status": ts.status, "user_choice": ts.user_choice}


@router.post("/api/teachings/confirm")
@require_auth
async def confirm_teaching(session_id: str = "default"):
    """用户在草稿 UI 上点确认发布时调用。"""
    from llm_chat_skill.agents.skill_trainer import SkillTrainer
    t = SkillTrainer()
    ok, msg, skill = t.confirm_and_publish(session_id)
    if not ok:
        return {"ok": False, "error": msg}
    return {
        "ok": True,
        "message": msg,
        "skill": {
            "name": skill.name,
            "version": skill.version,
            "capability": skill.capability,
        } if skill else None,
    }


@router.get("/api/skill-drafts")
async def list_skill_drafts():
    """列出待批准的方法论草稿。"""
    from llm_chat_skill.core.skills.skill_harvest import get_draft_store

    drafts = get_draft_store().list()
    return {"count": len(drafts), "drafts": drafts}


@router.post("/api/skill-drafts/{draft_id}/approve")
@require_auth
async def approve_skill_draft(draft_id: str):
    """批准一个方法论草稿 → 进技能库并激活（planner 立刻能看到）。"""
    from llm_chat_skill.core.skills.skill_harvest import approve_draft

    ok, msg = approve_draft(draft_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"approved": draft_id, "message": msg}


@router.delete("/api/skill-drafts/{draft_id}")
@require_auth
async def delete_skill_draft(draft_id: str):
    """丢弃一个方法论草稿。"""
    from llm_chat_skill.core.skills.skill_harvest import get_draft_store

    if not get_draft_store().delete(draft_id):
        raise HTTPException(status_code=404, detail=f"草稿不存在: {draft_id}")
    return {"deleted": draft_id}
