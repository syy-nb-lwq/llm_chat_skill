"""CI 闸门：.env.example 里的键必须在 infra/config.py 里存在，且不重复。

为什么要这道闸：pydantic-settings 的 `extra="ignore"` 会**静默忽略**不认识的键。
模板里写一个不存在的开关，用户照着配了、以为生效，其实什么都没发生
（2026-12-04 审阅发现 TOOL_CACHE_ENABLED 就是这种）。

反方向（config 有、模板没写）只提示、不失败 —— 模板不必列全。

用法：python scripts/check_env_example.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


def template_keys(path: Path) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        match = KEY_RE.match(line)
        if match:
            out.append((lineno, match.group(1).upper()))
    return out


def config_keys() -> set[str]:
    from llm_chat_skill.infra.config import Config

    keys: set[str] = set()
    for name, field in Config.model_fields.items():
        keys.add(name.upper())
        alias = field.validation_alias
        for choice in getattr(alias, "choices", []) or []:
            keys.add(str(choice).upper())
    return keys


def main() -> int:
    tpl = ROOT / ".env.example"
    entries = template_keys(tpl)
    known = config_keys()

    unknown = [(ln, key) for ln, key in entries if key not in known]

    seen: dict[str, int] = {}
    dupes: list[tuple[int, str, int]] = []
    for ln, key in entries:
        if key in seen:
            dupes.append((ln, key, seen[key]))
        else:
            seen[key] = ln

    failed = False
    if unknown:
        failed = True
        print(".env.example 里这些键在 infra/config.py 中不存在（会被静默忽略）:")
        for ln, key in unknown:
            print(f"  {tpl.name}:{ln}: {key}")
    if dupes:
        failed = True
        print(".env.example 里有重复的键（后者覆盖前者）:")
        for ln, key, first in dupes:
            print(f"  {tpl.name}:{ln}: {key}（首次出现在第 {first} 行）")
    if failed:
        return 1

    print(f"OK: {len(entries)} 个键全部能在 config 里找到，无重复。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
