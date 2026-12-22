"""清理空补丁：`target_skill` 为空或没有可应用字段的 SkillPatch。

判据与生成侧共用 `core.critic.patch_is_actionable`，所以这里判为"空"的记录，
就是 critic 现在不会再生成的那种。逻辑在 `core/patch_maintenance.py`，
本文件只是 CLI。

用法：
    python scripts/clean_empty_patches.py            # 只看（默认 dry-run）
    python scripts/clean_empty_patches.py --apply    # 归档 + 删除

`--apply` 会先把原文写进 `memory/skill_patches/_archive_empty_<时间戳>/`，
历史 JSON 也是移动过去而不是删除。想还原就照那份 JSONL 重新入库。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from llm_chat_skill.core.skills.patch_maintenance import prune  # noqa: E402  (要先补 sys.path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理不可落地的 SkillPatch")
    parser.add_argument("--apply", action="store_true", help="真正执行（默认只看）")
    parser.add_argument(
        "--memory-dir",
        default=str(ROOT / "memory"),
        help="记忆根目录，默认仓库下的 memory/",
    )
    args = parser.parse_args(argv)

    report = prune(args.memory_dir, apply=args.apply)

    print(f"扫描补丁 {report['scanned']} 条：可用 {report['actionable']}，"
          f"空壳 {report['empty']}")
    for pid in report["ids"]:
        print(f"  - {pid}")

    if not report["empty"]:
        print("没有需要清理的记录。")
        return 0
    if not report["applied"]:
        print("\n[dry-run] 未做任何改动。确认后加 --apply 执行。")
        return 0

    print(f"\n已删除库记录 {report['removed']} 条，移动历史文件 "
          f"{report['files_moved']} 个")
    print(f"归档目录：{report['archive']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
