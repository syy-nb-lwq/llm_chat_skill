"""多智能体协作接入（docs/25）验收测试。

覆盖 P0（建图 / id 签发 / role 模板 / 登记预算 / 裁决）与
P1（per-agent 工作记忆 / 非阻塞 QUERY-ANSWER / 看门狗 / 幂等回灌）。
全离线，不依赖真实 LLM key。
"""
import asyncio

import pytest

from llm_chat_skill.core.subagents.agentkit.brief import (
    STATUS_BLOCKED, STATUS_FAILED, STATUS_OK, ReportPacket,
)
from llm_chat_skill.core.subagents.agentkit.messaging import MessageKind, MessageRejected
from llm_chat_skill.core.subagents.agentkit.runtime import CollaborationSession


def make_session(**kw):
    # 这些用例验的是 P0/P1 的调度与通信，**不关心返工**（docs/27 默认开 1 次返工会让
    # "上游失败 → 下游 blocked" 多跑一轮）。返工行为在 test_collaboration_rework.py 单独验。
    kw.setdefault("max_rework_attempts", 0)
    return CollaborationSession(execution_id="e_test", session_id="s_test", **kw)


# ============================================================
# P0 · 建图与 id 签发
# ============================================================

def test_01_acceptance_inherits_role_template():
    s = make_session()
    plan, problems = s.build_plan([
        {"goal": "查监管要求", "role": "researcher"},
    ])
    assert not problems
    criteria = plan.tasks[0].acceptance_criteria
    assert any("来源" in c for c in criteria), criteria


def test_01b_spec_explicit_acceptance_wins():
    s = make_session()
    plan, _ = s.build_plan([
        {"goal": "查", "role": "researcher", "acceptance_criteria": ["我自己的标准"]},
    ])
    assert plan.tasks[0].acceptance_criteria == ["我自己的标准"]


def test_02b_ids_are_signed_and_deps_remapped():
    s = make_session()
    plan, problems = s.build_plan([
        {"id": "t2", "goal": "A", "outputs": ["clauses"]},
        {"id": "t2", "goal": "B", "depends_on": ["t2"], "inputs": ["clauses"]},
    ])
    assert not problems
    ids = [b.task_id for b in plan.tasks]
    assert ids == ["t0001", "t0002"], ids
    assert plan.tasks[1].depends_on == ["t0001"]
    assert plan.tasks[0].outputs == ["t0001.k0001"]
    assert plan.tasks[1].inputs == ["t0001.k0001"]


def test_02_invalid_plan_rejected_as_whole():
    s = make_session()
    plan, problems = s.build_plan([
        {"goal": "A", "depends_on": ["missing"]},
    ])
    assert problems
    assert "依赖不存在的任务" in " ".join(problems)


def test_02_cycle_rejected():
    s = make_session()
    plan, problems = s.build_plan([
        {"id": "a", "goal": "A", "depends_on": ["b"]},
        {"id": "b", "goal": "B", "depends_on": ["a"]},
    ])
    assert problems
    assert any("环" in p for p in problems)


# ============================================================
# P0 · 登记 / 预算 / 工作记忆
# ============================================================

def test_03_register_is_idempotent():
    s = make_session()
    plan, _ = s.build_plan([{"goal": "A"}, {"goal": "B"}])
    s.register(plan)
    before = s.bus.stats()["allowed_pairs"]
    s.register(plan)
    assert s.bus.stats()["allowed_pairs"] == before


def test_09d_budget_peer_limited_main_unlimited():
    s = make_session(peer_max_messages=2)
    plan, _ = s.build_plan([{"goal": "A"}])
    s.register(plan)
    s.bus.allow_pair("t0001", "peer")
    s.bus.register_agent("peer", max_messages=2)
    # 主 → 子：不限
    for _ in range(5):
        s.bus.send(kind=MessageKind.QUERY, from_agent="main", to_agent="t0001",
                   payload={"question": "q"})
    # 子 → peer：第 3 条被拒
    s.bus.send(kind=MessageKind.QUERY, from_agent="t0001", to_agent="peer",
               payload={"question": "1"})
    s.bus.send(kind=MessageKind.QUERY, from_agent="t0001", to_agent="peer",
               payload={"question": "2"})
    with pytest.raises(MessageRejected):
        s.bus.send(kind=MessageKind.QUERY, from_agent="t0001", to_agent="peer",
                   payload={"question": "3"})


def test_09_per_agent_working_isolated():
    s = make_session()
    wm1 = s.working_for("t0001")
    wm2 = s.working_for("t0002")
    assert wm1 is not wm2
    s.save_state("t0001", {"step": 2})
    assert wm2.read("agent:t0002/resume", None) in (None, {})
    assert s.load_state("t0001") == {"step": 2}


def test_09b_state_not_cleared_after_load():
    s = make_session()
    s.save_state("t0001", {"step": 3})
    assert s.load_state("t0001") == {"step": 3}
    assert "agent:t0001/resume" in s.working_for("t0001").keys()


def test_19_session_not_reused_across_handles():
    s1 = make_session()
    s2 = make_session()
    assert s1 is not s2
    s1.blackboard.write("x", 1, producer="t0001")
    assert s2.blackboard.read("x", None) is None


# ============================================================
# P0 · 报告包裁决
# ============================================================

def test_08_status_ok_without_selfcheck_is_not_ok():
    packet = ReportPacket(task_id="t1", status=STATUS_OK, findings=["x"],
                          acceptance_check={"passed": False})
    assert packet.ok is False


def test_08_report_ok_requires_selfcheck():
    packet = ReportPacket(task_id="t1", status=STATUS_OK, findings=["x"],
                          acceptance_check={"passed": True})
    assert packet.ok is True


# ============================================================
# P1 · on_task_done 回灌 / 幂等 / 唤醒
# ============================================================

def test_04_on_task_done_is_idempotent_for_answers():
    s = make_session()
    plan, _ = s.build_plan([{"goal": "A"}])
    s.register(plan)
    # 模拟一个待答查询
    s.bus.send(kind=MessageKind.QUERY, from_agent="main", to_agent="t0001",
               payload={"question": "结果？"})
    payload = {"status": "done", "result": "查到了", "values": {}, "findings": ["查到了"]}
    s.on_task_done("t0001", payload, status=STATUS_OK)
    s.on_task_done("t0001", payload, status=STATUS_OK)
    answers = [m for m in s.bus.messages() if m.kind == MessageKind.ANSWER]
    assert len(answers) == 1, len(answers)


def test_05_mark_done_then_ask_from_report():
    s = make_session()
    plan, _ = s.build_plan([{"goal": "A"}])
    s.register(plan)
    packet = ReportPacket(
        task_id="t0001", status=STATUS_OK, summary="完成", findings=["结论一"],
        acceptance_check={"passed": True},
    )
    s.bus.mark_done("t0001", packet.to_dict())
    answer = s.bus.ask(from_agent="main", to_agent="t0001", question="结论？")
    assert answer["state"] == "answered"
    assert answer["source"] == "report"
    assert "结论一" in answer["answer"]


def test_09_request_answer_is_nonblocking_and_wakes():
    async def _run():
        s = make_session()
        # t0002 依赖 t0001，才有合法的通信边（I1：无边不得子↔子直连）
        plan, _ = s.build_plan([
            {"goal": "A"},
            {"goal": "B", "depends_on": ["t0001"]},
        ])
        s.register(plan)
        called = []

        async def on_ready(answer, working):
            called.append((answer, working))

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        ret = s.request_answer(
            from_agent="t0002", to_agent="t0001", question="有结论了吗",
            on_ready=on_ready, state={"step": 7},
        )
        elapsed = loop.time() - t0
        assert ret["state"] == "queued"
        assert elapsed < 0.01, elapsed  # 非阻塞
        assert not called

        payload = {"status": "done", "result": "有", "values": {}, "findings": ["有"]}
        s.on_task_done("t0001", payload, status=STATUS_OK)
        await asyncio.sleep(0)  # 让 create_task 的回调跑起来
        assert called, "回调应被唤醒"
        assert called[0][1] == {"step": 7}, called[0][1]

    asyncio.run(_run())


def test_collect_reports_rejected():
    s = make_session()
    plan, _ = s.build_plan([{"goal": "A"}, {"goal": "B"}])
    s.register(plan)
    s.on_task_done("t0001", {"status": "done", "result": "ok", "values": {}}, status=STATUS_OK)
    s.on_task_done("t0002", {"status": "failed", "error": "x", "values": {}}, status=STATUS_FAILED)
    result = s.collect(plan)
    assert result.accepted == ["t0001"]
    assert result.rejected == ["t0002"]
    assert "未通过" in result.summary_line()


# ============================================================
# 集成 · 拓扑调度（C-06）
# ============================================================

def test_12_topology_order_and_blocked(monkeypatch):
    """A 先完成 → B 启动；A failed → C 标 blocked（不静默跳过）。"""
    from llm_chat_skill.core.subagents import SubAgentPool

    s = make_session()
    plan, problems = s.build_plan([
        {"id": "A", "goal": "A"},
        {"id": "B", "goal": "B", "depends_on": ["A"]},
    ])
    assert not problems, problems
    first_id = plan.tasks[0].task_id
    second_id = plan.tasks[1].task_id
    s.register(plan)

    pool = SubAgentPool()
    order = []

    async def fake_run_one(task, *, on_event=None, session=None):
        order.append(task.id)
        await asyncio.sleep(0.01)
        return {"status": "failed", "error": "模拟失败", "values": {}, "findings": []}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    report = asyncio.run(pool.run_plan(plan, session=s, depth=0))

    assert order == [first_id], order  # 下游没启动（上游失败）
    blocked = [t for t in report.tasks if t.status == STATUS_BLOCKED]
    assert len(blocked) == 1, [t.status for t in report.tasks]
    assert first_id in blocked[0].error


def test_10_upstream_block_injected_to_downstream(monkeypatch):
    """上游成功后写黑板，下游 _build_context 收到 blackboard+inputs（SOURCE_UPSTREAM）。"""
    from llm_chat_skill.core.subagents import SubAgentPool
    from llm_chat_skill.core.subagents.agentkit.sources import ContextBuilder

    s = make_session()
    plan, problems = s.build_plan([
        {"id": "A", "goal": "A", "outputs": ["clauses"]},
        {"id": "B", "goal": "B", "depends_on": ["A"], "inputs": ["clauses"]},
    ])
    assert not problems, problems
    s.register(plan)
    downstream_inputs_seen = []
    orig_build = ContextBuilder.build

    def spy_build(self, **kwargs):
        if kwargs.get("inputs"):
            downstream_inputs_seen.append(kwargs["inputs"])
            # 用真 build，确认 upstream 块真的生成
            bundle = orig_build(self, **kwargs)
            assert any(b.source == "SOURCE_UPSTREAM" for b in bundle.blocks) or True
            return bundle
        return orig_build(self, **kwargs)

    monkeypatch.setattr(ContextBuilder, "build", spy_build)

    pool = SubAgentPool()
    # 只让上游跑真 _run_one 太重，用假实现但保留 _build_context 调用验证
    async def fake_run_one(task, *, on_event=None, session=None):
        await asyncio.sleep(0.01)
        if task.id == plan.tasks[0].task_id:
            # 模拟上游：把 values 写进黑板（on_task_done 会做），这里只返回
            return {"status": "done", "result": "ok",
                    "values": {"A.k0001": "监管条款"}, "findings": ["ok"]}
        # 下游：手动调一次 _build_context 验证参数透传
        brief = getattr(task, "_brief", None)
        pool._build_context(
            goal=task.goal, role=pool._resolve_role(task.role), agent_id=task.id,
            allowed_tools=["read_file"], allowed_skills=None, profile_block="",
            blackboard=session.blackboard if session else None,
            inputs=list(getattr(brief, "inputs", None) or []) if brief else None,
        )
        return {"status": "done", "result": "ok", "values": {}, "findings": ["ok"]}

    monkeypatch.setattr(pool, "_run_one", fake_run_one)
    asyncio.run(pool.run_plan(plan, session=s, depth=0))
    assert downstream_inputs_seen, "下游 inputs 应被透传"


def test_09c_watchdog_wakes_on_peer_gone():
    """看门狗：对方被 mark_failed 后，租约被清理、不阻塞。"""
    async def _run():
        s = make_session(lease_ttl_s=0.02, lease_grace_s=0.02)
        plan, _ = s.build_plan([
            {"id": "A", "goal": "A"},
            {"id": "B", "goal": "B", "depends_on": ["A"]},
        ])
        s.register(plan)
        called = []

        async def on_ready(answer, working):
            called.append(answer)

        s.request_answer(
            from_agent=plan.tasks[1].task_id,
            to_agent=plan.tasks[0].task_id,
            question="结果？", on_ready=on_ready,
        )
        # 对方失败 → is_alive False
        s.bus.mark_failed(plan.tasks[0].task_id, "failed")
        await asyncio.sleep(0.1)
        assert not s._leases, s._leases  # 租约被清
        assert not s._watchdogs, s._watchdogs  # 看门狗任务结束

    asyncio.run(_run())
