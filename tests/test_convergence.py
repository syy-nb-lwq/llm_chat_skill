"""三层收敛判定（docs/28 §4 / §9）。

重点是这几条：
- T4/T17：**有产出 ≠ 完成** —— 断言没全绿就必须继续，不许 return；
- T6：连续无新证据才判 no_progress（有进展就要继续给机会）；
- T11：预算用尽不得表现为成功（I6）；
- T13：撞熔断要告警，不能静默。
"""
import sys

import pytest

from llm_chat_skill.core.subagents.agentkit.brief import AcceptanceCheck
from llm_chat_skill.core.runtime.convergence import (
    STOP_ACCEPTED,
    STOP_BUDGET_EXHAUSTED,
    STOP_CANNOT,
    STOP_FUSE_TRIPPED,
    STOP_NO_PROGRESS,
    STOP_STUCK,
    AcceptanceCheck as _AC,  # noqa: F401  (保持导入显式)
    AttemptPolicy,
    CheckResult,
    all_required_passed,
    apply_manual_verdicts,
    progress_snapshot,
    run_attempt,
    run_checks,
)
from llm_chat_skill.core.runtime.step_ledger import StepLedger


def _policy(**kw) -> AttemptPolicy:
    base = dict(no_progress_k=2, max_cycles_fuse=30, max_grants=1, grant_ratio=0.5)
    base.update(kw)
    return AttemptPolicy(**base)


def _file_check(tmp_path, name="out.txt", **spec):
    return AcceptanceCheck(
        id="ac_file", kind="file_exists",
        spec={"path": str(tmp_path / name), **spec},
    )


# ============================================================
# L1：断言判定
# ============================================================

def test_file_exists_three_states(tmp_path):
    check = _file_check(tmp_path)
    assert run_checks([check])[0].passed is False          # 不存在

    (tmp_path / "out.txt").write_text("", encoding="utf-8")
    res = run_checks([check])[0]
    assert res.passed is False and "太小" in res.detail     # 空文件

    (tmp_path / "out.txt").write_text("hello", encoding="utf-8")
    assert run_checks([check])[0].passed is True


def test_cmd_exit0_reports_failure_and_timeout(tmp_path):
    ok = AcceptanceCheck(id="c1", kind="cmd_exit0",
                         spec={"cmd": [sys.executable, "-c", "print(1)"]})
    assert run_checks([ok], workdir=tmp_path)[0].passed is True

    bad = AcceptanceCheck(id="c2", kind="cmd_exit0",
                          spec={"cmd": [sys.executable, "-c", "raise SystemExit(3)"]})
    res = run_checks([bad], workdir=tmp_path)[0]
    assert res.passed is False and "exit=3" in res.detail

    slow = AcceptanceCheck(id="c3", kind="cmd_exit0",
                           spec={"cmd": [sys.executable, "-c", "import time; time.sleep(5)"],
                                 "timeout_s": 0.3})
    assert "超时" in run_checks([slow], workdir=tmp_path)[0].detail


def test_text_match_and_field_present(tmp_path):
    f = tmp_path / "a.json"
    f.write_text('{"name": "x", "meta": {"ok": 1}}', encoding="utf-8")

    hit = AcceptanceCheck(id="m1", kind="text_match",
                          spec={"path": str(f), "pattern": r'"name"'})
    assert run_checks([hit])[0].passed is True

    field = AcceptanceCheck(id="f1", kind="field_present",
                            spec={"path": str(f), "json_key": "meta.ok"})
    assert run_checks([field])[0].passed is True

    missing = AcceptanceCheck(id="f2", kind="field_present",
                              spec={"path": str(f), "json_key": "nope"})
    assert run_checks([missing])[0].passed is False


def test_artifact_min(tmp_path):
    check = AcceptanceCheck(id="a1", kind="artifact_min", spec={"count": 2})
    assert run_checks([check], artifacts=["x"])[0].passed is False
    assert run_checks([check], artifacts=["x", "y"])[0].passed is True


def test_manual_never_passes_without_evidence():
    """I1：LLM 不得凭空把 fail 改成 pass —— 必须给证据引用。"""
    check = AcceptanceCheck(id="h1", kind="manual", spec={"rubric": "写得好"})
    res = run_checks([check])[0]
    assert res.passed is False

    # 无证据 → 仍不通过
    apply_manual_verdicts([res], {"h1": {"passed": True}})
    assert res.passed is False and "证据" in res.detail

    # 有证据 → 采纳
    apply_manual_verdicts([res], {"h1": {"passed": True, "evidence": ["t1.txt"]}})
    assert res.passed is True and res.evidence == ["t1.txt"]


def test_broken_checker_does_not_crash_batch(monkeypatch):
    bad = AcceptanceCheck(id="x", kind="file_exists", spec={"path": "/nope"})
    good = AcceptanceCheck(id="y", kind="artifact_min", spec={"count": 0})

    original = "llm_chat_skill.core.runtime.convergence._run_one"

    def boom(check, *a, **kw):
        if check.id == "x":
            raise RuntimeError("checker crashed")
        return CheckResult("y", True)

    monkeypatch.setattr(original, boom)
    results = run_checks([bad, good])
    assert len(results) == 2
    assert results[0].passed is False and "检查异常" in results[0].detail


# ============================================================
# L2：进展
# ============================================================

def test_progress_detects_new_evidence_and_regression(tmp_path):
    check = _file_check(tmp_path)
    none_yet = progress_snapshot(run_checks([check]), workdir=tmp_path)
    again = progress_snapshot(run_checks([check]), workdir=tmp_path)
    assert not again.advanced_over(none_yet)

    (tmp_path / "out.txt").write_text("abc", encoding="utf-8")
    done = progress_snapshot(run_checks([check]), workdir=tmp_path)
    assert done.advanced_over(again)
    assert done.checks_passed == 1

    # 产物被删 → 断言回退（I7）
    (tmp_path / "out.txt").unlink()
    gone = progress_snapshot(run_checks([check]), workdir=tmp_path)
    assert gone.regressed_from(done)


# ============================================================
# 执行器：成功路径
# ============================================================

@pytest.mark.asyncio
async def test_accepts_on_first_cycle_and_stops(tmp_path):
    check = _file_check(tmp_path)
    plans = []

    async def plan_fn(n, prev):
        plans.append(n)
        return {"n": n}

    async def execute(plan):
        (tmp_path / "out.txt").write_text("done", encoding="utf-8")
        return {"t1": None}

    res = await run_attempt(goal="写文件", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=StepLedger(max_steps=20),
                            policy=_policy())
    assert res.stop_reason == STOP_ACCEPTED
    assert res.cycles == 1
    assert res.status == "ok"
    assert len(plans) == 1


@pytest.mark.asyncio
async def test_keeps_working_while_making_progress(tmp_path):
    """T5：还没全绿但有进展 → 继续，而不是收工。"""
    checks = [
        _file_check(tmp_path, "a.txt"),
        _file_check(tmp_path, "b.txt"),
    ]

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        n = plan["n"]
        if n == 1:
            (tmp_path / "a.txt").write_text("1", encoding="utf-8")
        else:
            (tmp_path / "b.txt").write_text("2", encoding="utf-8")
        return {"t": None}

    res = await run_attempt(goal="两个文件", plan_fn=plan_fn, execute_fn=execute,
                            checks=checks, ledger=StepLedger(max_steps=50),
                            policy=_policy())
    assert res.stop_reason == STOP_ACCEPTED
    assert res.cycles == 2


@pytest.mark.asyncio
async def test_output_without_passing_checks_is_not_success(tmp_path):
    """T17（核心回归）：有产出但断言没过 → 绝不算 accepted。

    旧逻辑 `if findings: DONE` 就是在这里假装完成的。
    """
    check = _file_check(tmp_path)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {"t1": object()}      # 每轮都有"结果"，但没产出文件

    res = await run_attempt(goal="写文件", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=2))
    assert res.stop_reason != STOP_ACCEPTED
    assert res.stop_reason == STOP_NO_PROGRESS
    assert res.status == "failed"


@pytest.mark.asyncio
async def test_no_progress_needs_consecutive_cycles(tmp_path):
    check = _file_check(tmp_path)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=3))
    assert res.stop_reason == STOP_NO_PROGRESS
    assert res.cycles == 4          # 第 1 轮建立基线，之后连着 3 次无进展


@pytest.mark.asyncio
async def test_partial_status_when_some_required_passed(tmp_path):
    checks = [_file_check(tmp_path, "a.txt"), _file_check(tmp_path, "b.txt")]

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        (tmp_path / "a.txt").write_text("x", encoding="utf-8")
        return {}

    res = await run_attempt(goal="两个", plan_fn=plan_fn, execute_fn=execute,
                            checks=checks, ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=1))
    assert res.stop_reason == STOP_NO_PROGRESS
    assert res.status == "partial"       # 可用但不算成功（docs/25 决策 #3）
    assert res.failed_checks()


# ============================================================
# L3 / 熔断 / 续借
# ============================================================

@pytest.mark.asyncio
async def test_stuck_when_strategy_unchanged_and_repeated(tmp_path):
    check = _file_check(tmp_path)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {}

    async def judge(prompt):
        return {"strategy_change": False, "signature": "same-sig"}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=99), judge=judge)
    assert res.stop_reason == STOP_STUCK
    assert res.cycles == 2


@pytest.mark.asyncio
async def test_cannot_is_honest_give_up(tmp_path):
    check = _file_check(tmp_path)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {}

    async def judge(prompt):
        return {"strategy_change": True, "signature": "s", "give_up_reason": "没有写权限"}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=99), judge=judge)
    assert res.stop_reason == STOP_CANNOT
    assert "写权限" in res.why
    assert res.status == "failed"


@pytest.mark.asyncio
async def test_judge_failure_falls_back_to_cannot(tmp_path):
    """L3 挂了按"做不到"收尾，不假成功（docs/28 §8）。"""
    check = _file_check(tmp_path)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {}

    async def judge(prompt):
        raise RuntimeError("模型超时")

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=99), judge=judge)
    assert res.stop_reason == STOP_CANNOT


@pytest.mark.asyncio
async def test_budget_exhausted_when_grant_refused(tmp_path):
    """I6：预算用尽不得表现为成功。"""
    check = _file_check(tmp_path)
    ledger = StepLedger(max_steps=2)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        ledger.record_tool("x")
        ledger.record_tool("y")
        return {}

    async def judge(prompt):
        return {"strategy_change": True, "signature": "s", "budget_request": 10}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=ledger,
                            policy=_policy(no_progress_k=99), judge=judge,
                            grant_fn=lambda extra: False)
    assert res.stop_reason == STOP_BUDGET_EXHAUSTED
    assert res.status != "ok"
    assert ledger.grants == 0


@pytest.mark.asyncio
async def test_grant_extends_and_second_grant_refused(tmp_path):
    check = _file_check(tmp_path)
    ledger = StepLedger(max_steps=2)
    calls = {"n": 0}

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        ledger.record_tool("x")
        return {}

    async def judge(prompt):
        calls["n"] += 1
        return {"strategy_change": True, "signature": f"s{plan_counter[0]}",
                "budget_request": 100}

    plan_counter = [0]

    async def plan_fn2(n, prev):
        plan_counter[0] = n
        return {"n": n}

    res = await run_attempt(goal="x", plan_fn=plan_fn2, execute_fn=execute,
                            checks=[check], ledger=ledger,
                            policy=_policy(no_progress_k=99, max_grants=1),
                            judge=judge)
    # 只续借成功一次（I3），第二次被拒 → 最终预算用尽
    assert ledger.grants == 1
    assert res.stop_reason == STOP_BUDGET_EXHAUSTED


@pytest.mark.asyncio
async def test_fuse_trips_when_never_converging(tmp_path):
    check = _file_check(tmp_path)
    ledger = StepLedger(max_steps=10_000)

    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        ledger.record_tool("x")          # 每轮都有新步，但不是新证据

    async def judge(prompt):
        return {"strategy_change": True, "signature": "s", "budget_request": 0}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[check], ledger=ledger,
                            policy=_policy(no_progress_k=999, max_cycles_fuse=3),
                            judge=judge)
    assert res.stop_reason == STOP_FUSE_TRIPPED
    assert res.cycles == 3


# ============================================================
# 兼容：没有断言时保持旧语义
# ============================================================

@pytest.mark.asyncio
async def test_fallback_keeps_legacy_semantics():
    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {"t1": object()}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[], ledger=StepLedger(max_steps=50),
                            policy=_policy(),
                            fallback_accepted=lambda results, plan: bool(results))
    assert res.stop_reason == STOP_ACCEPTED
    assert res.cycles == 1


@pytest.mark.asyncio
async def test_no_checks_and_no_fallback_is_not_success():
    async def plan_fn(n, prev):
        return {"n": n}

    async def execute(plan):
        return {"t1": object()}

    res = await run_attempt(goal="x", plan_fn=plan_fn, execute_fn=execute,
                            checks=[], ledger=StepLedger(max_steps=50),
                            policy=_policy(no_progress_k=1))
    assert res.stop_reason != STOP_ACCEPTED


def test_all_required_passed_ignores_optional():
    results = [
        CheckResult("a", True, required=True),
        CheckResult("b", False, required=False),
    ]
    assert all_required_passed(results) is True
