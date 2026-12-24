"""忘掉长期记忆的工具 —— 让「忘掉我关于 X 的偏好」这类请求有正规入口。

## 为什么需要

2026-12-24 实测：用户说「忘掉我关于 f-string 的偏好」，agent 没有可用工具，
就用 `python_exec` 去执行目录里找 `agent_preferences.md`（找不到），回答
「长期记忆里没有这条记录」—— 而 `semantic_memory.db` 里明明有两条。
用户画像只能经 `core/memory/memorykit/long_term.py` 读写，工具层不该再
自己造一套文件存储。
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List

from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.tools.base import Tool, ToolParam, ToolResult, ToolSchema


#: 关键词里的虚词/动作词 —— 去掉后剩下的才是"要忘掉的对象"
_KW_STOPWORDS = (
    "不要用", "不用", "不喜欢", "以后", "回答", "中", "出现", "那条",
    "偏好", "记住", "忘掉", "删除", "的", "我", "请", "所有", "全部",
)


def _keyword_tokens(kw: str) -> List[str]:
    """把口语化的关键词拆成可匹配的 token。

    实机（2026-12-24 M3）：用户说「忘掉『不要用 emoji』那条偏好」，
    模型传进来 `keyword="不要用 emoji"`，而记忆里存的是
    「用户不希望回答中出现 emoji」—— 整串子串匹配失败。
    这里拆出 ASCII 词（emoji / f-string）与去掉虚词后的中文片段再匹配。
    """
    ascii_tokens = re.findall(r"[a-z0-9][a-z0-9_\-]{1,}", kw)
    stripped = kw
    for word in _KW_STOPWORDS:
        stripped = stripped.replace(word, " ")
    zh_parts = [part for part in stripped.split() if len(part) >= 2]
    out: List[str] = []
    for token in ascii_tokens + zh_parts:
        if token not in out:
            out.append(token)
    return out


def _matches(content: str, kw: str, tokens: List[str]) -> bool:
    low = (content or "").lower()
    if kw and kw in low:
        return True
    return any(token in low for token in tokens)


class ForgetMemoryTool(Tool):
    """按关键词或 id 忘掉长期记忆（画像）里的条目。"""

    name = "forget_memory"
    description = (
        "忘掉/删除长期记忆（用户画像）里的某条或某几条。\n"
        "当用户明确说「忘掉/别记着/删除你记住的 XX」时**必须**用它：\n"
        "- 按 keyword 匹配内容（不区分大小写，包含即命中），或按 memory_id 精确删除；\n"
        "- 删除后该条不再被注入和召回；**不会**删除会话聊天记录；\n"
        "- 没找到匹配项时如实说明「长期记忆里没有这条」，不要让用户去找文件。"
    )

    def __init__(self):
        self.logger = get_logger()

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            params=[
                ToolParam(
                    name="keyword",
                    type="string",
                    required=False,
                    description="要忘掉的内容关键词（例如 f-string、中文注释）",
                ),
                ToolParam(
                    name="memory_id",
                    type="string",
                    required=False,
                    description="精确的记忆 id（知道的话优先用这个）",
                ),
                ToolParam(
                    name="dry_run",
                    type="boolean",
                    required=False,
                    default=False,
                    description="只列出匹配项，不真的删除",
                ),
            ],
            returns={
                "deleted": "实际删除的条数",
                "matched": "[{id, type, content}]",
            },
        )

    async def execute(
        self,
        keyword: str = "",
        memory_id: str = "",
        dry_run: bool = False,
    ) -> ToolResult:
        from llm_chat_skill.core.memory.memorykit import get_memory

        kw = (keyword or "").strip().lower()
        mid = (memory_id or "").strip()
        if not kw and not mid:
            return ToolResult(
                success=False,
                error="keyword 或 memory_id 至少给一个（说明要忘掉什么）",
            )

        mem = get_memory().long_term
        try:
            entries = mem.profile_entries(limit=200) or []
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            self.logger.warning("ForgetMemory", f"读取长期记忆失败: {exc}")
            return ToolResult(success=False, error=f"读取长期记忆失败: {exc}")

        matches: List[Any] = []
        if mid:
            matches = [e for e in entries if getattr(e, "id", "") == mid]
            if not matches and not kw:
                # 不在最近 200 条里也允许按 id 直接删
                ok = mem.forget(mid)
                return ToolResult(
                    success=ok,
                    data={"deleted": 1 if ok else 0, "matched": [{"id": mid}]},
                    error="" if ok else f"没有找到 id 为 {mid} 的长期记忆",
                )
        if not matches and kw:
            tokens = _keyword_tokens(kw)
            matches = [
                e for e in entries
                if _matches(getattr(e, "content", "") or "", kw, tokens)
            ]

        if not matches:
            return ToolResult(
                success=True,
                data={
                    "deleted": 0,
                    "matched": [],
                    "message": "长期记忆里没有匹配的内容，无需删除",
                },
            )

        matched_dicts: List[Dict[str, Any]] = [
            {
                "id": getattr(e, "id", ""),
                "type": getattr(e, "type", ""),
                "content": getattr(e, "content", ""),
            }
            for e in matches
        ]
        if dry_run:
            return ToolResult(
                success=True,
                data={"deleted": 0, "dry_run": True, "matched": matched_dicts},
            )

        deleted: List[Dict[str, Any]] = []
        for item in matched_dicts:
            try:
                if mem.forget(item["id"]):
                    deleted.append({"id": item["id"], "content": item["content"]})
            except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                self.logger.warning(
                    "ForgetMemory", f"删除记忆 {item.get('id')} 失败: {exc}"
                )
        self.logger.info("ForgetMemory", f"忘掉长期记忆: 删除 {len(deleted)} 条")
        return ToolResult(
            success=bool(deleted),
            data={
                "deleted": len(deleted),
                "items": deleted,
                "matched": matched_dicts,
            },
            error="" if deleted else "匹配到记忆但删除失败",
        )
