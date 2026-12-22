"""画像候选模型 `MemoryCandidate`（叶子模块）。

三个模块都要用它：写入器（`memory_writer`）、LLM 抽取（`profile_llm`）、
会话归纳（`profile_digest`）。放在这里避免它们互相 import 成环。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass
class MemoryCandidate:
    """一条待写入的画像候选"""
    type: str
    content: str
    confidence: float
    importance: float = 0.5
    scope: str = "user"
    normalized_key: str = ""
    rule: str = ""
    #: 用户原话里逐字出现的那一段（LLM 抽取时必须提供）
    #:
    #: 这是**反幻觉的结构性保证**：模型说不出证据、或证据在原话里找不到，
    #: 整条候选直接丢弃（见 `core.memory.profile_llm.validate_facts`）。
    evidence: str = ""
    #: 这条结论是由哪几轮对话支撑的（会话归纳时才有值）。
    #:
    #: 它不只是审计信息：`applies_to` 之外，这是**第二条可追溯链** ——
    #: 将来觉得某条画像莫名其妙，能直接回到那几轮去看用户到底说了什么。
    evidence_turns: List[int] = field(default_factory=list)
    #: 这条只适用于哪个具体对象（产品/平台/项目/场景名），全局则为空串。
    #:
    #: 为什么必须有这个字段：用户说「minimax 我以后都用国内站」，
    #: 抽成「用户不要使用国际站」就变成了**关于这个人的普遍结论**，
    #: 之后聊电商也会被这条约束挡住。存下限定名之后，注入侧才能做到
    #: "话题不相关就干脆不出现"（见 `semantic_memory.build_profile_block`）。
    applies_to: str = ""
    #: **检索别名** —— 用户可能会用什么说法问起这件事。
    #:
    #: 一条画像只有一个 `content`，但用户问法有无数种：
    #: 存的是「用户是做横屏短剧的」，用户说的是「帮我写个分镜脚本」——
    #: 字面上一个字都不重合，关键词检索必然召不回，于是只能常驻注入，
    #: 代价是任何话题都带着它。
    #:
    #: 存下 3~5 个常见说法（含中文/英文/口语），检索侧就能命中；
    #: 命中不了就干脆不出现 —— 这才是"按需召回"能成立的前提。
    #: 只用于检索，**不进提示词**（模型读的仍是 `content`）。
    recall_keys: List[str] = field(default_factory=list)
