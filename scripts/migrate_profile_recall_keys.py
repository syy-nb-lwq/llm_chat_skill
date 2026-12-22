"""为存量画像补 `recall_keys`（检索别名）。

## 为什么需要这个脚本

画像原来只有一个 `content` 字段，**检索和阅读共用**：
存的是「用户是做横屏短剧的」，用户说的是「帮我写个分镜脚本」——
字面零重合，关键词通道必然召不回。召不回就只能靠常驻注入保证"被看到"，
而常驻注入正是"问股票也带着短剧"的来源。

写入侧（`core/profile_llm.py` / `core/profile_digest.py`）现在会生成别名，
但**存量条目没有**，需要一次性补上。

## 用法

    python scripts/migrate_profile_recall_keys.py            # 只看（默认 dry-run）
    python scripts/migrate_profile_recall_keys.py --apply    # 写库

清洗口径与写入侧共用 `core.profile_llm.clean_recall_keys`，
不会写出两种形状的别名。LLM 调用失败时**只跳过、不猜**——写一条错的别名
比不写更糟：它会让检索在无关话题上命中。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from llm_chat_skill.core.memory.profile_llm import (  # noqa: E402  (要先补 sys.path)
    _extract_json,
    clean_recall_keys,
)

PROMPT = """下面是一个用户的画像条目（长期记忆）。请为**每一条**生成 5~6 个
「用户可能会怎么问起这件事」的说法，用于关键词检索。

## 两类都要有

1. **这件事本身的名字** —— 用户怎么称呼这个话题
   例：「短剧」「微短剧」「横屏剧」

2. **用户会拿它来做什么** —— 用户怎么把这个话题变成一句请求
   例：「分镜」「脚本」「写台词」「剪辑」

第 2 类最容易漏，但它才是实际检索时命中的那一类：
用户不会说"我是做短剧的"，他会说"帮我写个**分镜**"。

## 其它要求

- 每个不超过 12 字
- **不要复述原文**（原文本身就在检索文本里，复述没有增益）
- 写用户会直接说出口的具体名词，不要写"影视创作""内容生产"这种概括
- 只要词，不要造句

示例：

    content: 用户是做横屏短剧的
    → ["短剧", "微短剧", "横屏剧", "分镜", "脚本", "写台词"]

    content: 在 minimax 上优先使用国内站
    → ["minimax", "MiniMax", "国内站", "海外站", "平台选哪个"]

## 条目

{items}

## 输出

只输出 JSON，不要解释：

{{"items": [{{"id": 1, "recall_keys": ["...", "..."]}}]}}
"""


def _render_items(entries: List[Any]) -> str:
    lines = []
    for idx, entry in enumerate(entries, start=1):
        meta = getattr(entry, "metadata", None) or {}
        applies_to = ""
        if isinstance(meta, dict):
            applies_to = str(meta.get("applies_to") or "")
        lines.append(
            f"[{idx}] type={getattr(entry, 'type', '')}, "
            f"content={getattr(entry, 'content', '')}"
            + (f", applies_to={applies_to}" if applies_to else "")
        )
    return "\n".join(lines)


async def _generate_once(entries: List[Any], llm) -> Dict[int, List[str]]:
    """单轮生成。返回 `{序号: [别名]}`，失败返回空。"""
    try:
        raw = await llm.chat_with_retry(
            [{"role": "user", "content": PROMPT.format(items=_render_items(entries))}],
            temperature=0.0,
            max_retries=2,
        )
    except Exception as exc:
        print(f"  LLM 调用失败：{exc}")
        return {}

    payload = _extract_json(raw or "")
    if not isinstance(payload, dict):
        return {}
    items = payload.get("items")
    if not isinstance(items, list):
        return {}

    out: Dict[int, List[str]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if not (1 <= idx <= len(entries)):
            continue
        content = str(getattr(entries[idx - 1], "content", "") or "")
        cleaned = clean_recall_keys(item.get("recall_keys"), content=content)
        if cleaned:
            out[idx] = cleaned
    return out


async def _generate(
    entries: List[Any], llm=None, rounds: int = 2
) -> Dict[int, List[str]]:
    """多轮生成**取并集**。

    单轮一定会漏词：实测同一批画像两次生成，第一次有「分镜脚本」，
    第二次只有「短剧制作 / 横屏剧 / 拍短剧」，而用户恰恰说的是"分镜"。
    漏掉关键别名 = 这个场景永远召不回，所以宁可多跑一轮取并集。
    """
    if not entries:
        return {}
    if llm is None:
        from llm_chat_skill.infra.llm import get_llm_client

        llm = get_llm_client()

    merged: Dict[int, List[str]] = {}
    for _ in range(max(1, rounds)):
        for idx, keys in (await _generate_once(entries, llm)).items():
            bucket = merged.setdefault(idx, [])
            for key in keys:
                if key not in bucket:
                    bucket.append(key)
    # 与写入侧同一个上限，避免这里写出超宽的别名集
    return {idx: keys[:6] for idx, keys in merged.items()}


async def main_async(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="为存量画像补检索别名")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只看）")
    parser.add_argument(
        "--force", action="store_true", help="已有别名的也重新生成（默认跳过）"
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=2,
        help="生成几轮取并集（默认 2；单轮必漏词，见 _generate 的注释）",
    )
    parser.add_argument(
        "--limit", type=int, default=200, help="最多扫描多少条（默认 200）"
    )
    args = parser.parse_args(argv)

    from llm_chat_skill.core.memory.semantic_memory import SemanticMemoryStore
    from llm_chat_skill.core.memory.memory_db import PROFILE_MEMORY_TYPES

    store = SemanticMemoryStore()
    db = store.memory_db
    entries = db.get_recent(types=list(PROFILE_MEMORY_TYPES), limit=args.limit)

    pending = []
    for entry in entries:
        meta = getattr(entry, "metadata", None) or {}
        existing = meta.get("recall_keys") if isinstance(meta, dict) else None
        if not args.force and isinstance(existing, list) and existing:
            continue
        pending.append(entry)

    print(f"画像共 {len(entries)} 条，待处理 {len(pending)} 条")
    if not pending:
        print("无需处理。")
        return 0

    generated = await _generate(pending, rounds=args.rounds)
    if not generated:
        print("没有生成任何别名（LLM 不可用或输出不合法），未改动。")
        return 1

    written = 0
    for idx, entry in enumerate(pending, start=1):
        keys = generated.get(idx)
        if not keys:
            print(f"  [跳过] {entry.content[:36]}（未生成）")
            continue
        print(f"  [{entry.type}] {entry.content}")
        print(f"      → {keys}")
        if not args.apply:
            continue
        meta = dict(getattr(entry, "metadata", None) or {})
        meta["recall_keys"] = keys
        try:
            db.update(entry.id, metadata=meta)
            written += 1
        except Exception as exc:
            print(f"      写库失败：{exc}")

    if args.apply:
        print(f"\n已写入 {written} 条。")
    else:
        print("\n（dry-run）加 --apply 才会写库。")
    return 0


def main(argv: List[str] | None = None) -> int:
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    raise SystemExit(main())
