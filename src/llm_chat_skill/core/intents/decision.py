"""结构化用户决策协议 —— 纯数据层（叶子模块）。

与 `clarifier.py`（L3 澄清：意图不明、缺槽位）不同，本模块表达的是：
**助手听懂了任务，但这条岔路不该由助手替用户拍板**。

设计约束（`docs/46-用户决策选择交互详细设计.md` §4）：
- 一轮最多一张卡，2~4 个互斥选项，恰好一个推荐项；
- 推荐 ≠ 默认执行，用户点选或自由表达意见后由状态机恢复原任务；
- 只依赖 stdlib，不 import `agents.*` / `tools.*` / `core.runtime.*` / `infra.config`。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

MIN_OPTIONS = 2
MAX_OPTIONS = 4

_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]{1,32}$")


def new_decision_id() -> str:
    """session 内唯一的决策 ID（不依赖时间戳精度）。"""
    return f"d-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class DecisionOption:
    """一个可点选的决策项。"""

    id: str
    label: str
    description: str = ""
    consequence: str = ""
    recommended: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "consequence": self.consequence,
            "recommended": self.recommended,
        }


@dataclass
class DecisionRequest:
    """一次阻塞式决策请求。"""

    decision_id: str
    question: str
    reason: str = ""
    risk: str = "normal"            # normal | major
    options: List[DecisionOption] = field(default_factory=list)
    recommended_id: str = ""
    source: str = "llm"             # llm | policy
    pending_action: Dict[str, Any] = field(default_factory=dict)
    allow_custom: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "question": self.question,
            "reason": self.reason,
            "risk": self.risk,
            "options": [o.to_dict() for o in self.options],
            "recommended_id": self.recommended_id,
            "source": self.source,
            "pending_action": dict(self.pending_action or {}),
            "allow_custom": bool(self.allow_custom),
        }

    def to_text(self) -> str:
        """助手气泡正文：问题 + 选项 + 推荐提示 + 自定义入口。

        即便前端未升级，这段文本也已完整给出选择与推荐，用户仍可打字回复。
        """
        lines = [self.question or "请选择一种做法："]
        for i, opt in enumerate(self.options, 1):
            head = f"{i}. {opt.label}"
            if opt.recommended:
                head += "（推荐）"
            lines.append(head)
            if opt.description:
                lines.append(f"   {opt.description}")
            if opt.consequence:
                lines.append(f"   影响：{opt.consequence}")
        if self.allow_custom:
            lines.append("也可以直接说出你自己的想法，我按你的意见继续。")
        return "\n".join(lines)

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["DecisionRequest"]:
        """从规划层输出归一化；不合法返回 None（由上层降级澄清，绝不静默替用户选）。"""
        if not isinstance(raw, dict):
            return None
        question = str(raw.get("question") or "").strip()
        if not question:
            return None
        raw_options = raw.get("options")
        if not isinstance(raw_options, list):
            return None

        options: List[DecisionOption] = []
        used_ids: set[str] = set()
        for idx, item in enumerate(raw_options[:MAX_OPTIONS]):
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or item.get("text") or "").strip()
            if not label:
                continue
            oid = str(item.get("id") or chr(ord("a") + idx)).strip()
            if not _ID_RE.match(oid) or oid in used_ids:
                oid = f"opt_{idx + 1}"
            used_ids.add(oid)
            options.append(DecisionOption(
                id=oid,
                label=label[:60],
                description=str(item.get("description") or "").strip()[:160],
                consequence=str(item.get("consequence") or "").strip()[:160],
                recommended=bool(item.get("recommended", False)),
            ))
        if len(options) < MIN_OPTIONS:
            return None

        # 推荐项必须唯一且合法：多推荐只留第一个；没有推荐则取第一项并标记。
        recommended = next((o for o in options if o.recommended), None)
        if recommended is None:
            recommended = options[0]
        options = [
            DecisionOption(
                id=o.id, label=o.label, description=o.description,
                consequence=o.consequence, recommended=(o.id == recommended.id),
            )
            for o in options
        ]

        risk = str(raw.get("risk") or "normal").strip().lower()
        if risk not in ("normal", "major"):
            risk = "normal"
        did = str(raw.get("decision_id") or "").strip()
        if not _ID_RE.match(did):
            did = new_decision_id()
        pending = raw.get("pending_action")
        if not isinstance(pending, dict):
            pending = {}

        return cls(
            decision_id=did,
            question=question[:300],
            reason=str(raw.get("reason") or "").strip()[:300],
            risk=risk,
            options=options,
            recommended_id=recommended.id,
            source=str(raw.get("source") or "llm").strip()[:32],
            pending_action=pending,
            allow_custom=True,   # 恒开：用户永远可以提出自己的意见
        )


@dataclass
class DecisionResolution:
    """用户对一张决策卡的回答。"""

    decision_id: str
    choice_id: str = ""
    choice_label: str = ""
    is_custom: bool = False
    raw_input: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "choice_id": self.choice_id,
            "choice_label": self.choice_label,
            "is_custom": self.is_custom,
            "raw_input": self.raw_input,
        }
