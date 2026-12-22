"""流式 JSON 增量解析 —— 让规划"边生成边解析"。

## 为什么需要

规划调用是非流式的：模型吐完 800~900 字符 JSON 才返回，实测 p50 7.6s、
p90 23.6s（`memory/audit/traces.jsonl`）。其中 p90 那部分大多不是"模型慢"，
而是**JSON 尾部坏掉**：被 max_tokens 截断、或模型多写了半句解释 ——
整段解析失败 → `think()` 重试 3 次 → 一次规划干掉 20s+。

流式之后有两件事变成可能：

1. **早停**：根对象一闭合就停止读取，不等后面的废话。
2. **抢救**：流结束时若 JSON 没闭合，但 `tool_tasks` 里已经有若干个
   **完整**的任务对象，就把它们捞出来照常执行 —— 这比整段重试划算得多。

## 边界

- 只认第一个 `{` 开始的根对象（模型常在前面加 ```json 或一句"好的"）。
- 字符串里的 `{` `}` 括号不参与计数（要正确跳过转义）。
- 不保证救回"半个任务"：参数不完整的任务救回来也执行不了，
  所以只收**闭合且能被 json.loads 解析**的元素。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional


def _find_root_start(text: str) -> int:
    """根对象的起始 `{`（跳过 markdown 围栏、寒暄）。"""
    return text.find("{")


def _balanced_end(text: str, start: int) -> Optional[int]:
    """从 `start` 处的 `{` 开始做括号平衡，返回闭合下标；未闭合返回 None。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return i
    return None


def _array_items(text: str, key: str = '"tool_tasks"') -> List[Dict[str, Any]]:
    """捞出 `key` 数组里**已经闭合**的元素（解析失败的直接跳过）。"""
    key_at = text.find(key)
    if key_at < 0:
        return []
    open_at = text.find("[", key_at)
    if open_at < 0:
        return []

    items: List[Dict[str, Any]] = []
    i = open_at + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            end = _balanced_end(text, i)
            if end is None:
                break                      # 这个元素还没吐完，后面的都不用看
            try:
                obj = json.loads(text[i:end + 1])
            except Exception:
                obj = None
            if isinstance(obj, dict):
                items.append(obj)
            i = end + 1
            continue
        if ch == "]":
            break                          # 数组结束
        i += 1
    return items


class JsonStreamParser:
    """累积流式片段，随时告诉我们"能用到什么程度了"。"""

    def __init__(self) -> None:
        self._buf = ""
        self._done = False
        self._seen = 0            # 已经交出去的任务数（避免重复回调）

    # ---- 输入 ----

    def feed(self, chunk: str) -> None:
        if not chunk or self._done:
            return
        self._buf += chunk
        if self.complete_object() is not None:
            self._done = True

    # ---- 状态 ----

    @property
    def text(self) -> str:
        return self._buf

    def complete_object(self) -> Optional[Dict[str, Any]]:
        """根对象已闭合且能解析 → 返回 dict，否则 None。"""
        start = _find_root_start(self._buf)
        if start < 0:
            return None
        end = _balanced_end(self._buf, start)
        if end is None:
            return None
        try:
            obj = json.loads(self._buf[start:end + 1])
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None

    @property
    def done(self) -> bool:
        return self._done

    def tasks(self) -> List[Dict[str, Any]]:
        """当前已闭合的全部 tool_task。"""
        return _array_items(self._buf)

    def new_tasks(self) -> List[Dict[str, Any]]:
        """自上次调用以来**新闭合**的 tool_task（给 on_task 回调用）。"""
        items = self.tasks()
        fresh = items[self._seen:]
        self._seen = len(items)
        return fresh

    # ---- 产出 ----

    def result(self) -> Optional[Dict[str, Any]]:
        """完整 JSON；没闭合返回 None。"""
        return self.complete_object()

    def salvage(self) -> Optional[Dict[str, Any]]:
        """流结束但 JSON 没闭合时的抢救。

        只交回**已经完整**的 tool_task；一个都救不回来就返回 None，
        交给上层重试 —— 救回半个计划比不救更危险。
        """
        items = self.tasks()
        if not items:
            return None
        obj: Dict[str, Any] = {"tool_tasks": items}
        # goal_done 若已经写出来就带上（空格多少都认），没写就让上层用默认值
        m = re.search(r'"goal_done"\s*:\s*(true|false)', self._buf)
        if m:
            obj["goal_done"] = m.group(1) == "true"
        return obj
