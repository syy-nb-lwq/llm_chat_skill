"""空补丁清理：把永远无法套用的 SkillPatch 从经验库和历史目录里清掉。

## 为什么需要

2026-11-18 ～ 12-02 期间，`ExecutionCritic` 每轮失败都生成一条补丁：
`target_skill=""`、`suggestion` 里只有自然语言 `recommendations`。
`_extract_updates` 只认 method / capability / patterns，所以这些记录
**永远套用不了任何技能**，却仍以 `approved` / `pending` 落进
`experience` 表和历史 JSON 目录：

- 面板 `/api/patches` 把它们当"待审"列出来，点批准什么也不会发生；
- 真实故障被这些记录稀释，看不出哪条值得看。

生成侧已经修了（`critic.patch_is_actionable` 在落库前就判）。本模块清存量。

## 安全设计

1. **默认 dry-run**：只报告会删什么，不动物件。
2. **先归档再删**：原文写进 `skill_patches/_archive_empty_<时间戳>/empty_patches.jsonl`，
   同名历史 JSON 文件**移动**过去（不是删除），然后才删库里的行。
3. **逐条按 id 删**：`DELETE ... WHERE kind='patch' AND id=?`，
   绝不出现无 `WHERE` 的全表删除。
4. **判据与生成侧共用** `core.critic.patch_is_actionable`。

## 用法

```python
from llm_chat_skill.core.skills.patch_maintenance import prune

report = prune("memory")              # 只看
report = prune("memory", apply=True)  # 真删（先归档）
```
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Union

from llm_chat_skill.core.runtime.critic import patch_is_actionable
from llm_chat_skill.infra.db.pool import connect

#: 归档目录名前缀（放在 `skill_patches/` 下，`import_legacy` 不会扫到）
ARCHIVE_PREFIX = "_archive_empty_"

#: 清理判定的原因码，报告里用得上
REASON_NO_TARGET = "no_target"
REASON_NO_FIELDS = "no_fields"


def _classify(payload: Dict[str, Any]) -> str:
    """空壳原因；可落地时返回空字符串。"""
    suggestion = payload.get("suggestion") or {}
    target = payload.get("target_skill") or ""
    if not str(target).strip():
        return REASON_NO_TARGET
    if not patch_is_actionable(suggestion, target):
        return REASON_NO_FIELDS
    return ""


def scan(memory_dir: Union[str, Path]) -> List[Dict[str, Any]]:
    """列出库里所有补丁（任意状态）及其可落地性。

    返回每项：`id` / `status` / `confidence` / `created_at` / `reason` / `payload`。
    `reason` 为空表示这条补丁是**能用**的，清理时一律保留。
    """
    memory_dir = Path(memory_dir)
    db_path = memory_dir / "semantic_memory.db"
    if not db_path.exists():
        return []

    conn = connect(db_path, row_factory=sqlite3.Row)
    try:
        rows = conn.execute(
            "SELECT id, status, confidence, created_at, payload "
            "FROM experience WHERE kind = 'patch' ORDER BY created_at"
        ).fetchall()
    finally:
        conn.close()

    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        out.append({
            "id": row["id"],
            "status": row["status"],
            "confidence": row["confidence"],
            "created_at": row["created_at"],
            "reason": _classify(payload),
            "payload": payload,
        })
    return out


def prune(
    memory_dir: Union[str, Path],
    *,
    apply: bool = False,
) -> Dict[str, Any]:
    """清理不可落地的补丁。默认 dry-run。

    Args:
        memory_dir: 记忆根目录（含 `semantic_memory.db` 与 `skill_patches/`）
        apply: True 才真正归档并删除

    Returns:
        报告：`scanned` / `actionable` / `empty` / `removed` / `files_moved` /
        `archive` / `ids` / `applied`
    """
    memory_dir = Path(memory_dir)
    items = scan(memory_dir)
    victims = [it for it in items if it["reason"]]

    report: Dict[str, Any] = {
        "scanned": len(items),
        "actionable": len(items) - len(victims),
        "empty": len(victims),
        "removed": 0,
        "files_moved": 0,
        "archive": "",
        "ids": [it["id"] for it in victims],
        "applied": bool(apply),
    }
    if not apply or not victims:
        return report

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = memory_dir / "skill_patches" / f"{ARCHIVE_PREFIX}{stamp}"
    archive.mkdir(parents=True, exist_ok=True)
    report["archive"] = str(archive)

    # 1) 原文归档：即使库被删坏、文件被移走，还能从这里还原
    with (archive / "empty_patches.jsonl").open("w", encoding="utf-8") as fh:
        for it in victims:
            fh.write(json.dumps(it["payload"], ensure_ascii=False) + "\n")

    # 2) 历史 JSON 文件：移动，不删除
    patch_root = memory_dir / "skill_patches"
    if patch_root.exists():
        for it in victims:
            for path in patch_root.rglob(f"{it['id']}.json"):
                if archive in path.parents:
                    continue
                dest = archive / path.name
                if dest.exists():
                    dest = archive / f"{path.parent.name}_{path.name}"
                try:
                    shutil.move(str(path), str(dest))
                except OSError:
                    continue
                report["files_moved"] += 1

    # 3) 逐条按 id 删库记录
    conn = connect(memory_dir / "semantic_memory.db")
    try:
        for it in victims:
            cur = conn.execute(
                "DELETE FROM experience WHERE kind = 'patch' AND id = ?",
                (it["id"],),
            )
            report["removed"] += max(cur.rowcount, 0)
        conn.commit()
    finally:
        conn.close()

    return report
