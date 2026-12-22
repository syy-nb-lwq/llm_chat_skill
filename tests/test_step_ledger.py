"""步数账本（docs/28 §3.4）—— 预算单位是 step，不是「轮」。"""
import pytest

from llm_chat_skill.core.subagents.agentkit.roles import Budget, default_roles
from llm_chat_skill.core.runtime.step_ledger import (
    KIND_TOOL,
    StepLedger,
    StepRecord,
    current_ledger,
    record_llm,
    record_tool,
    use_ledger,
)


# ============================================================
# 计量（T14：1 次规划 + 3 个工具 = 4 步）
# ============================================================

def test_counts_llm_and_tool_as_one_step_each():
    ledger = StepLedger(max_steps=10)
    ledger.record_llm("planner")
    for name in ("web_search", "read_file", "python_exec"):
        ledger.record_tool(name)

    assert ledger.steps_used == 4
    assert ledger.llm_steps == 1
    assert ledger.tool_steps == 3
    assert ledger.steps_remaining() == 6


def test_cycles_are_not_budget():
    """cycle 只计数，不进预算 —— 一个 cycle 跑 20 个工具就该花 20 步。"""
    ledger = StepLedger(max_steps=100, max_cycles_fuse=3)
    for _ in range(2):
        for i in range(20):
            ledger.record_tool(f"t{i}")
        ledger.cycle_done()

    assert ledger.cycles == 2
    assert ledger.steps_used == 40
    assert ledger.usage_ratio() == pytest.approx(0.4)


# ============================================================
# 用尽判定
# ============================================================

def test_exhausted_by_steps():
    ledger = StepLedger(max_steps=2)
    ledger.record_tool("a")
    assert not ledger.exhausted
    ledger.record_tool("b")
    assert ledger.exhausted


def test_exhausted_by_tool_steps_dimension():
    ledger = StepLedger(max_steps=100, max_tool_steps=1)
    ledger.record_llm("plan")
    assert not ledger.exhausted
    ledger.record_tool("a")
    assert ledger.exhausted


def test_zero_means_unlimited():
    ledger = StepLedger(max_steps=0, max_seconds=0)
    for _ in range(500):
        ledger.record_tool("x")
    assert not ledger.exhausted


def test_near_limit_threshold():
    ledger = StepLedger(max_steps=10)
    for _ in range(7):
        ledger.record_tool("x")
    assert not ledger.near_limit(0.8)
    ledger.record_tool("x")
    assert ledger.near_limit(0.8)


# ============================================================
# 续借
# ============================================================

def test_grant_extends_budget_and_counts():
    ledger = StepLedger(max_steps=10)
    for _ in range(10):
        ledger.record_tool("x")
    assert ledger.exhausted

    assert ledger.grant(5) is True
    assert ledger.max_steps == 15
    assert ledger.grants == 1
    assert not ledger.exhausted


def test_grant_rejects_non_positive():
    ledger = StepLedger(max_steps=10)
    assert ledger.grant(0) is False
    assert ledger.grant(-3) is False
    assert ledger.grants == 0


# ============================================================
# 快照
# ============================================================

def test_snapshot_roundtrip_keeps_usage_and_grants():
    ledger = StepLedger(max_steps=10, max_seconds=60)
    ledger.record_llm("plan")
    ledger.record_tool("a")
    ledger.grant(5)

    restored = StepLedger.restore(ledger.snapshot())
    assert restored.steps_used == 2
    assert restored.max_steps == 15
    assert restored.grants == 1


def test_restore_tolerates_empty():
    ledger = StepLedger.restore(None)
    assert ledger.max_steps == 30
    assert ledger.steps_used == 0


# ============================================================
# 与角色预算对接（T16：不再被 min(2, ·) 压扁）
# ============================================================

def test_from_budget_uses_role_steps():
    roles = {r.role_id: r for r in default_roles()}
    assert roles["implementer"].budget.max_steps == 60
    ledger = StepLedger.from_budget(roles["implementer"].budget)
    assert ledger.max_steps == 60
    assert ledger.max_seconds == 600


def test_old_budget_key_still_works():
    """老快照里是 max_rounds，恢复后不能静默变成默认 30 步。"""
    ledger = StepLedger.from_budget(Budget.from_dict({"max_rounds": 7}))
    assert ledger.max_steps == 7


# ============================================================
# 记账失败不中断（I2）+ contextvar
# ============================================================

def test_record_never_raises(monkeypatch):
    """记账失败不能中断任务（I2）：吞掉异常，返回 None。"""
    class BadList(list):
        def append(self, item):
            raise RuntimeError("disk full")

    ledger = StepLedger(max_steps=10)
    monkeypatch.setattr(ledger, "_records", BadList())
    assert ledger.record(StepRecord(kind=KIND_TOOL, name="x")) is None
    # 不抛异常就是本用例的全部要求


def test_contextvar_helpers_noop_without_ledger():
    assert current_ledger() is None
    record_llm("plan")      # 不该炸
    record_tool("x")

    ledger = StepLedger(max_steps=10)
    with use_ledger(ledger):
        record_llm("plan")
        record_tool("x")
    assert ledger.steps_used == 2
    assert current_ledger() is None
