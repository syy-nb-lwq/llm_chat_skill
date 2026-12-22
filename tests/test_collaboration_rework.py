"""自动返工闭环测试（docs/27 §10 R-1～R-10）。

不跑真模型：monkeypatch `SubAgentPool._run_one`，按"第几次尝试"返回不同结果。
"""
from __future__ import annotations

import asyncio

import pytest

from llm_chat_skill.core.subagents.agentkit.brief import ReportPacket
from llm_chat_skill.core.subagents.agentkit.runtime import CollaborationSession
from llm_chat_skill.core.subagents import SubAgentPool


def make_session(**kw):
    kw.setdefault("max_rework_attempts", 1)
    return CollaborationSession(execution_id="e_test", session_id="s_test", **kw)


def run(pool, plan, session, **kw):
    return asyncio.run(pool.run_plan(plan, session=session, depth=0, **kw))


# ============================================================
# R-1 报告包新字段（只增不改）
# ============================================================

def test_r1_report_packet_attempt_defaults_keep_old_behavior():
    packet = ReportPacket(task_id="t1", status="ok", acceptance_check={"passed": True})
    assert packet.attempt == 1 and packet.attempt_id == "" and packet.rework_of == ""
    assert packet.ok is True

    data = packet.to_dict()
    assert data["attempt"] == 1
    # 旧字段一个都不能少
    for key in ("task_id", "status", "summary", "findings", "acceptance_check", "open_questions"):
        assert key in data

    # 往返后验收结论不变（不许"恢复"成通过）
    failed = ReportPacket(task_id="t1", status="ok", acceptance_check={"passed": False})
    restored = ReportPacket.from_dict(failed.to_dict())
    assert restored.ok is False and restored.acceptance_check == {"passed": False}


# ============================================================
# R-2 失败 → 换身份重派一次
# ============================================================

def test_r2_failed_node_is_reworked_with_new_attempt(monkeypatch):
    session = make_session()
    plan, problems = session.build_plan([{"id": "A", "goal": "做 A"}])
    assert not problems, problems
    node = plan.tasks[0].task_id
    session.register(plan)

    pool = SubAgentPool()
    seen = []

    async def fake_run_one(task, *, on_event=None, session=None):
        seen.append((task.id, task.attempt, task._brief.goal))
        if task.attempt == 1:
            return {"status": "failed", "error": "第一次没做成", "findings": []}
        return {"status": "done", "result": "成了", "findings": ["成了"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)

    assert [x[0] for x in seen] == [node, f"{node}@r2"]
    assert [x[1] for x in seen] == [1, 2]

    packet = session.last_report(node)
    assert packet.ok is True
    assert packet.attempt == 2
    assert packet.attempt_id == f"{node}@r2"
    assert packet.rework_of == node


# ============================================================
# R-3 返工简报：说清上次为什么没过，但不放松标准
# ============================================================

def test_r3_rework_brief_states_reason_and_keeps_criteria(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([{
        "id": "A", "goal": "查监管条款",
        "acceptance_criteria": ["列出条款编号", "附来源链接"],
    }])
    node = plan.tasks[0].task_id
    session.register(plan)

    pool = SubAgentPool()
    goals = []
    briefs = []

    async def fake_run_one(task, *, on_event=None, session=None):
        goals.append(task._brief.goal)
        briefs.append(task._brief)
        if task.attempt == 1:
            return {"status": "failed", "error": "只查到两条，缺编号", "findings": []}
        return {"status": "done", "result": "补齐", "findings": ["补齐"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)

    rework_goal = goals[1]
    assert "返工" in rework_goal and "第 2 次尝试" in rework_goal
    assert "未达成验收标准" in rework_goal
    assert "只查到两条，缺编号" in rework_goal
    # 关键：验收标准一个字都不能变（否则就是"降标准过关"）
    assert briefs[1].acceptance_criteria == briefs[0].acceptance_criteria
    assert briefs[1].task_id == briefs[0].task_id


# ============================================================
# R-4 返工也有界：两次都失败 → 终结为未通过
# ============================================================

def test_r4_rework_exhausted_reports_failure(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([{"id": "A", "goal": "做 A"}])
    node = plan.tasks[0].task_id
    session.register(plan)

    pool = SubAgentPool()

    async def fake_run_one(task, *, on_event=None, session=None):
        return {"status": "failed", "error": "始终失败", "findings": []}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    report = run(pool, plan, session)
    result = session.collect(plan)

    assert len(report.tasks) == 2, [t.id for t in report.tasks]
    assert node in result.rejected
    assert "未通过验收" in result.as_text()
    assert session.last_report(node).attempt == 2
    assert session.last_report(node).ok is False


# ============================================================
# R-5 上游返工成功 → 下游照常启动（不许被提前标 blocked）
# ============================================================

def test_r5_upstream_rework_success_unlocks_downstream(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([
        {"id": "A", "goal": "A"},
        {"id": "B", "goal": "B", "depends_on": ["A"]},
    ])
    a, b = (t.task_id for t in plan.tasks)
    session.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.node_id)
        if task.node_id == a and task.attempt == 1:
            return {"status": "failed", "error": "A 第一次失败", "findings": []}
        return {"status": "done", "result": "完成", "findings": ["完成"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    report = run(pool, plan, session)

    assert order == [a, a, b], order                 # A 跑了两次，B 正常启动
    assert not [t for t in report.tasks if t.status == "blocked"]
    assert session.collect(plan).rejected == []


# ============================================================
# R-6 上游返工也失败 → 下游才 blocked
# ============================================================

def test_r6_downstream_blocked_only_after_rework_fails(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([
        {"id": "A", "goal": "A"},
        {"id": "B", "goal": "B", "depends_on": ["A"]},
    ])
    a, b = (t.task_id for t in plan.tasks)
    session.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.node_id)
        if task.node_id == a:
            return {"status": "failed", "error": "A 始终失败", "findings": []}
        return {"status": "done", "result": "完成", "findings": ["完成"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    report = run(pool, plan, session)

    assert order == [a, a], order                    # B 一次都没跑
    blocked = [t for t in report.tasks if t.status == "blocked"]
    assert len(blocked) == 1 and a in blocked[0].error
    assert b not in session.collect(plan).accepted


# ============================================================
# R-7 关闭返工 = 旧行为
# ============================================================

def test_r7_zero_attempts_disables_rework(monkeypatch):
    session = make_session(max_rework_attempts=0)
    plan, _ = session.build_plan([{"id": "A", "goal": "A"}])
    session.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.id)
        return {"status": "failed", "error": "失败", "findings": []}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)
    assert order == [plan.tasks[0].task_id]


# ============================================================
# R-8 整批总量闸门
# ============================================================

def test_r8_total_rework_budget_caps_whole_batch(monkeypatch):
    session = make_session(rework_total_budget=1)
    plan, _ = session.build_plan([{"id": x, "goal": x} for x in "ABC"])
    session.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.id)
        return {"status": "failed", "error": "失败", "findings": []}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)

    # 3 个节点各跑 1 次 + 只允许 1 次返工 = 4 次执行
    assert len(order) == 4, order
    assert len([x for x in order if "@r" in x]) == 1


# ============================================================
# R-9 partial 不返工（决策 #3 不变）
# ============================================================

def test_r9_partial_is_not_reworked(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([{"id": "A", "goal": "A"}])
    session.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.id)
        return {"status": "partial", "result": "做了一半", "findings": ["一半"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)
    assert order == [plan.tasks[0].task_id]


# ============================================================
# R-10 返工重写同一黑板键（下游 inputs 不用改）
# ============================================================

def test_r10_rework_overwrites_same_blackboard_key(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([{"id": "A", "goal": "A", "outputs": ["结论"]}])
    node = plan.tasks[0].task_id
    key = plan.tasks[0].outputs[0]
    session.register(plan)

    pool = SubAgentPool()

    async def fake_run_one(task, *, on_event=None, session=None):
        if task.attempt == 1:
            return {"status": "failed", "error": "第一次结论不对", "findings": []}
        return {"status": "done", "result": "修正后的结论", "findings": ["修正后的结论"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)

    assert session.blackboard.read(key) == "修正后的结论"
    assert key.startswith(node)          # 键名不变（由节点 id 派生）
    assert session.blackboard.keys() == [key]


# ============================================================
# 额外：ok 但自检没过 → 也返工（"假成功"必须被抓住）
# ============================================================

def test_r11_ok_without_findings_is_reworked(monkeypatch):
    session = make_session()
    plan, _ = session.build_plan([{"id": "A", "goal": "A"}])
    session.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.attempt)
        if task.attempt == 1:
            # 状态说"做完了"，但没有任何结论 → 自检不过，必须返工
            return {"status": "done", "result": "", "findings": []}
        return {"status": "done", "result": "真做完了", "findings": ["真做完了"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    run(pool, plan, session)
    assert order == [1, 2]


def test_r12_rework_keeps_graph_immutable():
    """返工不改图：plan.tasks 的 depends_on/inputs/outputs 一个字都不变（I16）。"""
    session = make_session()
    specs = [
        {"id": "A", "goal": "A", "outputs": ["x"]},
        {"id": "B", "goal": "B", "depends_on": ["A"], "inputs": ["x"]},
    ]
    plan, _ = session.build_plan(specs)
    before = plan.to_dict()
    session.register(plan)

    node = plan.tasks[0].task_id
    packet = session.on_task_done(
        node, {"status": "failed", "error": "x", "findings": []}, status="failed",
    )
    assert session.can_rework(node, packet) is True
    prepared = session.prepare_attempt(plan.tasks[0])
    assert prepared is not None

    assert plan.to_dict() == before


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
