"""空补丁清理的判据与安全性。

这里测的重点不是"能删掉"，而是**不误删**：
判据一旦放宽，能用的补丁会被当成空壳清掉，而这个操作是不可逆的
（归档里有原文，但没人会去看）。
"""
from __future__ import annotations

import json

from llm_chat_skill.core.memory.memory import MemoryStore, SkillPatch
from llm_chat_skill.core.skills.patch_maintenance import prune, scan


def _patch(
    pid: str,
    *,
    target: str = "demo-skill",
    suggestion: dict | None = None,
    status: str = "pending",
) -> SkillPatch:
    return SkillPatch(
        id=pid,
        trace_id=f"exec-{pid}",
        timestamp="2026-12-02T21:00:00",
        target_skill=target,
        patch_type="improve_skill",
        diagnosis="d",
        suggestion=suggestion if suggestion is not None else {"method": "走这条路"},
        status=status,
    )


def _store(tmp_path) -> MemoryStore:
    store = MemoryStore(tmp_path)
    # 可落地：有目标 + 有 method
    store.add_pending_patch(_patch("patch_usable"))
    # 空壳 A：有目标但只有自然语言建议
    store.add_pending_patch(
        _patch("patch_no_fields", suggestion={"recommendations": ["加个超时"]})
    )
    # 空壳 B：有字段但没目标技能
    store.add_pending_patch(_patch("patch_no_target", target=""))
    return store


def test_scan_classifies_three_kinds(tmp_path):
    _store(tmp_path)
    items = {it["id"]: it for it in scan(tmp_path)}

    assert len(items) == 3
    assert items["patch_usable"]["reason"] == ""
    assert items["patch_no_fields"]["reason"] == "no_fields"
    assert items["patch_no_target"]["reason"] == "no_target"


def test_dry_run_changes_nothing(tmp_path):
    store = _store(tmp_path)
    before = len(store.get_pending_patches())

    report = prune(tmp_path, apply=False)

    assert report["applied"] is False
    assert report["empty"] == 2
    assert report["removed"] == 0
    assert len(store.get_pending_patches()) == before
    assert not (tmp_path / "skill_patches").exists() or not list(
        (tmp_path / "skill_patches").glob("_archive_empty_*")
    )


def test_apply_keeps_usable_and_archives(tmp_path):
    store = _store(tmp_path)
    # 造一个历史 JSON 文件，验证它是被"移动"而不是删除
    pending = tmp_path / "skill_patches" / "pending"
    pending.mkdir(parents=True)
    legacy = pending / "patch_no_target.json"
    legacy.write_text(
        json.dumps({"id": "patch_no_target", "target_skill": ""}), encoding="utf-8"
    )

    report = prune(tmp_path, apply=True)

    assert report["removed"] == 2
    assert report["files_moved"] == 1
    assert not legacy.exists(), "历史文件应被移走"

    from pathlib import Path

    archive = Path(report["archive"])
    assert archive.parent == tmp_path / "skill_patches"
    assert (archive / "patch_no_target.json").exists()
    lines = (archive / "empty_patches.jsonl").read_text(encoding="utf-8").splitlines()
    assert {json.loads(x)["id"] for x in lines} == {"patch_no_fields", "patch_no_target"}

    # 唯一留下的必须是能用的那条
    left = store.get_pending_patches()
    assert [p.id for p in left] == ["patch_usable"]


def test_prune_is_idempotent(tmp_path):
    _store(tmp_path)
    prune(tmp_path, apply=True)
    second = prune(tmp_path, apply=True)

    assert second["scanned"] == 1
    assert second["empty"] == 0
    assert second["removed"] == 0
