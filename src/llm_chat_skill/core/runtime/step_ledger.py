"""步数账本 —— 预算计量单位从「轮」改成「步」（docs/28 §2 / §3.4）。

## 为什么要这个模块

改造前按「轮」计费：一个 cycle 里既可能只调 1 次模型，也可能跑 20 个工具，
两者都算"一轮"。于是"再确认一次"和"干一件大事"成本相同，
模型学到的最优策略是**每轮把活干完**（哪怕信息不足）—— 系统性鼓励冒进。

改成按 **step** 计费后：

- `step` = 1 次 LLM 调用 **或** 1 次工具执行，成本如实反映；
- "多查一个文件"只值 1 步，便宜了，不必冒进；
- 预算可以跨 cycle 累计，所以"预算不够"的语义从"次数不够"变成"工作量不够"，
  才可能被合理续借（`grant`）。

## 边界

- **只记账，不做判定**。该不该停由 `core/convergence.py` 决定。
- 记账失败**绝不能中断任务**（I2）：`record_*` 内部吞异常，只记日志。
- 本模块不 import `core.agentkit.*`，保持可独立测试。
"""
from __future__ import annotations

import contextlib
import contextvars
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional

from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.infra.logger import get_logger

#: 记账可能踩到的错（列表不支持 append、计数器只读、磁盘问题…）
_RECORD_ERRORS = (AttributeError, TypeError, ValueError, OSError, RuntimeError)

#: 步的类型
KIND_LLM = "llm"
KIND_TOOL = "tool"

#: 明细只留最近这么多条（账本自己不能吃内存）
_MAX_KEPT = 200


@dataclass
class StepRecord:
    """一步的账目。"""

    seq: int = 0
    kind: str = KIND_TOOL
    name: str = ""
    ok: bool = True
    ms: int = 0
    tokens: int = 0
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "name": self.name,
            "ok": self.ok,
            "ms": self.ms,
            "tokens": self.tokens,
            "detail": self.detail,
        }


class StepLedger:
    """一次 attempt 的步数账本。

    六个维度里只有声明了的才参与判定（0 = 不限）：
    `max_steps` / `max_seconds` / `max_tokens` / `max_tool_steps` / `max_llm_steps`，
    外加 `max_cycles_fuse` —— 熔断不是预算（docs/28 §3.1）。
    """

    def __init__(
        self,
        *,
        max_steps: int = 30,
        max_seconds: float = 300.0,
        max_tokens: int = 0,
        max_tool_steps: int = 0,
        max_llm_steps: int = 0,
        max_cycles_fuse: int = 30,
        on_step: Optional[Callable[[int], None]] = None,
    ) -> None:
        self.max_steps = max(0, int(max_steps))
        self.max_seconds = float(max_seconds) if max_seconds else 0.0
        self.max_tokens = max(0, int(max_tokens or 0))
        self.max_tool_steps = max(0, int(max_tool_steps or 0))
        self.max_llm_steps = max(0, int(max_llm_steps or 0))
        self.max_cycles_fuse = max(1, int(max_cycles_fuse))
        #: 每记一步的回调（接 `core/budget_tree.py` 的 `BudgetNode.consume`）。
        #: 可选：没有预算树时为 None，行为与改造前完全一致。
        self.on_step = on_step

        self.steps_used = 0
        self.llm_steps = 0
        self.tool_steps = 0
        self.tokens_used = 0
        self.cycles = 0
        self.grants = 0
        self.tree_node = None
        self._seq = 0
        self._records: List[StepRecord] = []
        self._started = time.perf_counter()
        self._frozen_seconds = 0.0
        self.logger = get_logger()

    # ===== 构造 =====

    @classmethod
    def from_budget(cls, budget: Any) -> "StepLedger":
        """从 `core.agentkit.roles.Budget` 造账本（duck typing，避免硬依赖）。"""
        get = lambda name, default: getattr(budget, name, default)  # noqa: E731
        return cls(
            max_steps=int(get("max_steps", 30) or 0),
            max_seconds=float(get("max_seconds", 300) or 0),
            max_tokens=int(get("max_tokens", 0) or 0),
            max_tool_steps=int(get("max_tool_steps", 0) or 0),
            max_llm_steps=int(get("max_llm_steps", 0) or 0),
            max_cycles_fuse=int(get("max_cycles_fuse", 30) or 30),
        )

    # ===== 记账 =====

    def record(self, rec: StepRecord) -> Optional[StepRecord]:
        """记一步。**永不抛异常**（I2）。

        记账成功后会调 `on_step(1)`（若接了预算树）—— 放在同一个 try 里，
        因为回调是外部代码，它抛异常同样不能中断任务。
        """
        try:
            self._seq += 1
            rec.seq = self._seq
            if rec.kind == KIND_LLM:
                self.llm_steps += 1
            else:
                self.tool_steps += 1
            self.steps_used += 1
            self.tokens_used += max(0, int(rec.tokens or 0))
            self._records.append(rec)
            if len(self._records) > _MAX_KEPT:
                del self._records[: len(self._records) - _MAX_KEPT]
            if self.on_step is not None:
                self.on_step(1)
            return rec
        except _RECORD_ERRORS as exc:  # 记账失败不能中断任务
            downgrade(exc, where="core/step_ledger.py::record")
            return None

    def record_llm(
        self, name: str = "llm", *, ok: bool = True, ms: int = 0,
        tokens: int = 0, detail: str = "",
    ) -> Optional[StepRecord]:
        return self.record(StepRecord(
            kind=KIND_LLM, name=name, ok=ok, ms=ms, tokens=tokens, detail=detail,
        ))

    def record_tool(
        self, name: str, *, ok: bool = True, ms: int = 0, detail: str = "",
    ) -> Optional[StepRecord]:
        return self.record(StepRecord(
            kind=KIND_TOOL, name=name, ok=ok, ms=ms, detail=detail,
        ))

    def cycle_done(self) -> int:
        self.cycles += 1
        return self.cycles

    # ===== 读数 =====

    @property
    def seconds_used(self) -> float:
        return self._frozen_seconds + (time.perf_counter() - self._started)

    def steps_remaining(self) -> int:
        return -1 if self.max_steps <= 0 else max(0, self.max_steps - self.steps_used)

    def bind_tree(self, node) -> None:
        self.tree_node = node
        self.on_step = node.consume

    @property
    def total_steps(self) -> int:
        return self.tree_node.subtree_used() if self.tree_node is not None else self.steps_used

    def can_start(self, count: int = 1, *, tools: bool = True) -> bool:
        """在调用之前检查本地余量和已分给子任务的额度。"""
        if self.exhausted:
            return False
        if self.max_steps > 0 and self.steps_remaining() < count:
            return False
        if tools and self.max_tool_steps > 0 and self.tool_steps + count > self.max_tool_steps:
            return False
        return self.tree_node is None or self.tree_node.remaining() >= count

    def _ratio(self, used: float, cap: float) -> float:
        if cap <= 0:
            return 0.0
        return used / cap

    def usage_ratio(self) -> float:
        """各维用量的最大值，用来决定"是否该预警/续借"。"""
        return max(
            self._ratio(self.steps_used, self.max_steps),
            self._ratio(self.seconds_used, self.max_seconds),
            self._ratio(self.tokens_used, self.max_tokens),
            self._ratio(self.tool_steps, self.max_tool_steps),
            self._ratio(self.llm_steps, self.max_llm_steps),
        )

    @property
    def exhausted(self) -> bool:
        """任一维用尽。注意：**这不是"该停了"**，还要看能否续借（docs/28 §3.3）。"""
        if self.tree_node is not None and self.tree_node.remaining() <= 0:
            return True
        if self.max_steps > 0 and self.steps_used >= self.max_steps:
            return True
        if self.max_seconds > 0 and self.seconds_used >= self.max_seconds:
            return True
        if self.max_tokens > 0 and self.tokens_used >= self.max_tokens:
            return True
        if self.max_tool_steps > 0 and self.tool_steps >= self.max_tool_steps:
            return True
        if self.max_llm_steps > 0 and self.llm_steps >= self.max_llm_steps:
            return True
        return False

    def near_limit(self, threshold: float = 0.8) -> bool:
        """是否已到预警线（撞墙之前就要申请，而不是撞上再说）。"""
        return self.usage_ratio() >= max(0.0, float(threshold))

    # ===== 续借 =====

    def grant(self, extra_steps: int) -> bool:
        """追加步数预算。返回是否批了。"""
        extra = int(extra_steps or 0)
        if extra <= 0:
            return False
        self.max_steps = (self.max_steps or 0) + extra
        self.grants += 1
        self.logger.info(
            "StepLedger",
            f"预算续借 +{extra} 步（现 {self.max_steps}，第 {self.grants} 次）",
        )
        return True

    # ===== 快照 =====

    def snapshot(self) -> Dict[str, Any]:
        return {
            "max_steps": self.max_steps,
            "max_seconds": self.max_seconds,
            "max_tokens": self.max_tokens,
            "max_tool_steps": self.max_tool_steps,
            "max_llm_steps": self.max_llm_steps,
            "max_cycles_fuse": self.max_cycles_fuse,
            "steps_used": self.steps_used,
            "llm_steps": self.llm_steps,
            "tool_steps": self.tool_steps,
            "tokens_used": self.tokens_used,
            "cycles": self.cycles,
            "grants": self.grants,
            "elapsed_s": round(self.seconds_used, 3),
        }

    @classmethod
    def restore(cls, data: Optional[Dict[str, Any]]) -> "StepLedger":
        """从快照恢复。用量照搬，时钟**重新起算**（跨进程不能续计墙钟）。"""
        data = data if isinstance(data, dict) else {}
        ledger = cls(
            max_steps=int(data.get("max_steps") or 30),
            max_seconds=float(data.get("max_seconds") or 300),
            max_tokens=int(data.get("max_tokens") or 0),
            max_tool_steps=int(data.get("max_tool_steps") or 0),
            max_llm_steps=int(data.get("max_llm_steps") or 0),
            max_cycles_fuse=int(data.get("max_cycles_fuse") or 30),
        )
        ledger.steps_used = int(data.get("steps_used") or 0)
        ledger.llm_steps = int(data.get("llm_steps") or 0)
        ledger.tool_steps = int(data.get("tool_steps") or 0)
        ledger.tokens_used = int(data.get("tokens_used") or 0)
        ledger.cycles = int(data.get("cycles") or 0)
        ledger.grants = int(data.get("grants") or 0)
        return ledger

    def summary(self) -> Dict[str, Any]:
        return {
            "steps": self.steps_used,
            "llm_steps": self.llm_steps,
            "tool_steps": self.tool_steps,
            "cycles": self.cycles,
            "grants": self.grants,
            "max_steps": self.max_steps,
            "seconds": round(self.seconds_used, 1),
            "tokens": self.tokens_used,
        }


# ===== 当前账本（contextvar，风格对齐 core/exec_context.py） =====

_ledger_var: contextvars.ContextVar[Optional[StepLedger]] = contextvars.ContextVar(
    "step_ledger", default=None
)


def current_ledger() -> Optional[StepLedger]:
    return _ledger_var.get()


@contextlib.contextmanager
def use_ledger(ledger: Optional[StepLedger]) -> Iterator[Optional[StepLedger]]:
    token = _ledger_var.set(ledger)
    try:
        yield ledger
    finally:
        _ledger_var.reset(token)


def record_llm(name: str = "llm", **kw) -> None:
    """给调用点用的薄封装：没有账本就什么也不做（不影响老代码）。"""
    ledger = current_ledger()
    if ledger is not None:
        ledger.record_llm(name, **kw)


def record_tool(name: str, **kw) -> None:
    ledger = current_ledger()
    if ledger is not None:
        ledger.record_tool(name, **kw)
