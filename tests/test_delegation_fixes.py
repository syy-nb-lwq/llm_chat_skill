"""修复轮回归：权限 ≠ 事实、扇出闸门、预算树收尾、越权校验真的生效。

这一组测试全部对应**已经发生过的真实缺陷**，不是设计推演出来的：

1. `delegated` 被当成"有派活权"，导致有权但没拆的协调者被判 failed；
2. `children` 只在成功时抄写，导致"派了三个全失败"被洗成"没派过"；
3. `delegation_max_fanout` 读进了策略却没有任何代码执行它（死配置）；
4. `build_plan(parent_role=)` 在生产调用点没传，越权校验是死代码；
5. `close()` 不先收子 + 超额被 `max(0, ...)` 抹掉，父账看着平、实际透支；
6. 树把节点划到 0 步时仍按角色预算照跑，预算树形同虚设。
"""
import pytest

from llm_chat_skill.core.subagents.agentkit.roles import (
    Budget,
    RoleProfile,
    RoleRegistry,
    ToolGrant,
    default_roles,
)
from llm_chat_skill.core.subagents.agentkit.runtime import CollaborationSession
from llm_chat_skill.core.subagents import (
    SubAgentPool,
    SubAgentTask,
    push_role,
    reset_role,
)


@pytest.fixture()
def roles():
    return RoleRegistry(default_roles())


def _session():
    return CollaborationSession(owner="main")


def _role_map(roles):
    return {r.role_id: r for r in roles.all()}


# ============================================================
# 1. 权限 ≠ 事实（delegated 语义）
# ============================================================

def test_capable_but_idle_node_is_not_marked_failed():
    """**有派活权但没派** ≠ 假成功。

    曾经的 bug：`task.delegated = can_spawn`（权限）被 `_to_packet` 当成
    "声称已委派"（事实），于是一个完全正常的协调者 —— 拿到一块本来就不该拆的
    活、自己干完了 —— 会被判 failed/cannot。权限和事实必须是两个字段。
    """
    task = SubAgentTask(goal="算一下多少行", name="t1", role="coordinator")
    assert task.can_delegate is False and task.delegated is False
    task.can_delegate = True          # 它有权限……
    assert task.delegated is False    # ……但没派，就不算派过

    packet = _session()._to_packet(
        "t1",
        {"result": "一共 120 行", "can_delegate": True, "delegated": False},
        status="done",
    )
    assert packet.status == "ok"       # 没被判成 cannot，就是修好了
    assert packet.delegated is False


def test_failed_children_are_kept_visible():
    """子任务全挂了，children 也必须落到父节点上。

    曾经的 bug：`children` 只在 `ok=True` 时抄写。而"派了三个、全失败"时
    `run_subagents` 返回 `success=False` —— 于是父节点看到的是"没派过"，
    失败被洗掉，`self_patched` 也不会触发。失败信息比成功信息更需要保留。
    """
    packet = _session()._to_packet(
        "t1",
        {
            "result": "三个都没成",
            "delegated": True,
            "children": [
                {"node_id": "t2", "status": "failed", "steps": 3},
                {"node_id": "t3", "status": "timeout", "steps": 30},
            ],
        },
        status="failed",
    )
    assert [c["status"] for c in packet.children] == ["failed", "timeout"]
    assert packet.coverage["failed"] == 2
    assert packet.status == "failed"        # 不是因为"假成功"，而是本身失败


# ============================================================
# 2. 扇出闸门（docs/29 §5.2）
# ============================================================

def test_fanout_limit_only_applies_to_subagents(roles):
    """main 不按扇出卡（它的规划由树节点数 + 总预算兜住），子智能体才卡。"""
    pool = SubAgentPool(max_depth=3)

    token = push_role("")
    try:
        assert pool._fanout_limit() == 0            # main：不限
    finally:
        reset_role(token)

    token = push_role("coordinator")
    try:
        assert pool._fanout_limit() == min(4, roles.get("coordinator").max_children)
    finally:
        reset_role(token)

    token = push_role("generalist")
    try:
        assert pool._fanout_limit() == min(4, roles.get("generalist").max_children)
    finally:
        reset_role(token)


def test_build_plan_rejects_fanout_over_limit(roles):
    """整批拒绝，不截断 —— 截断会静默丢任务，父节点还以为全派了。"""
    session = _session()
    specs = [{"goal": f"t{i}", "role": "researcher"} for i in range(5)]

    _, problems = session.build_plan(specs, roles=_role_map(roles))
    assert not problems          # main：5 个并列检索是合理的，不该被打回

    _, problems = session.build_plan(
        specs, roles=_role_map(roles), parent_role=roles.get("coordinator"),
    )
    assert any("fanout 超限" in p for p in problems)


@pytest.mark.asyncio
async def test_run_many_rejects_over_fanout(monkeypatch):
    pool = SubAgentPool(max_depth=3)
    calls = []

    async def fake_execute(task, *, on_event=None, session=None):
        calls.append(task.id)

    monkeypatch.setattr(pool, "_execute", fake_execute)
    token = push_role("coordinator")
    try:
        report = await pool.run_many([{"goal": f"t{i}"} for i in range(6)], depth=1)
    finally:
        reset_role(token)

    assert calls == []                  # 一个都没跑
    assert report.failed == 6
    assert "扇出超限" in report.tasks[0].error


# ============================================================
# 3. 越权校验真的会触发（不是死代码）
# ============================================================

def test_parent_role_blocks_unauthorized_child(roles):
    session = _session()
    _, problems = session.build_plan(
        [{"goal": "x", "role": "generalist"}],
        roles=_role_map(roles),
        parent_role=roles.get("coordinator"),
    )
    assert any("无权派给" in p for p in problems)


@pytest.mark.asyncio
async def test_run_one_sets_current_role(monkeypatch):
    """`_run_one` 要把岗位推进上下文，否则工具层拿不到 parent_role。"""
    from llm_chat_skill.core.subagents import current_role

    pool = SubAgentPool(max_depth=3)
    seen = []

    async def fake_execute(task, *, on_event=None, session=None):
        seen.append(current_role())

    monkeypatch.setattr(pool, "_execute", fake_execute)
    await pool.run_many([{"goal": "a", "role": "reviewer"}], depth=1)

    assert seen == ["reviewer"]
    assert current_role() == ""     # 用完复位，不污染调用方


# ============================================================
# 4. 预算树收尾（docs/29 §6.3）
# ============================================================

def test_close_settles_live_children_first():
    """子还在跑就关父：子之后的消耗永远到不了根 —— 父账看着平，实际在透支。"""
    from llm_chat_skill.core.runtime.budget_tree import BudgetNode

    root = BudgetNode("root", quota=100)
    granted = root.reserve("a", 40, 1.0, min_child_steps=10)
    a = root.open_child("a", granted)
    b_grant = a.reserve("b", 20, 1.0, min_child_steps=10)
    b = a.open_child("b", b_grant)
    b.consume(7)

    a.close()                       # 不先收 b 的话，这 7 步会被漏掉
    assert b.parent is None         # 被一起收尾了
    assert root.used == 7
    assert root.remaining() == 93


def test_overdraft_is_recorded_not_swallowed():
    """子超额时如实记 `overdrawn`，不许用 max(0, ...) 把差额抹掉。"""
    from llm_chat_skill.core.runtime.budget_tree import BudgetNode

    root = BudgetNode("root", quota=50)
    granted = root.reserve("a", 10, 1.0, min_child_steps=5)
    a = root.open_child("a", granted)
    a.consume(16)                   # 超出 6 步
    a.close()

    assert root.used == 16          # 真实消耗必须记进父账
    assert root.settled[-1]["overdrawn"] == 6
    assert root.remaining() == 34


@pytest.mark.asyncio
async def test_zero_room_refuses_to_start():
    """树把它划到 0 步还照跑，等于预算树形同虚设 —— 必须拒绝启动。

    这里**不** monkeypatch `_execute`：守卫就在 `_execute` 里。
    守卫生效时它在建账本之后就返回，一次 LLM 都不会调。
    """
    from llm_chat_skill.core.runtime.budget_tree import make_root, push_budget_node, reset_budget_node

    pool = SubAgentPool(max_depth=3)
    root = make_root(0)
    node = root.open_child("n1", 0)             # 额度 0
    task = SubAgentTask(goal="x", name="n1", depth=1, role="implementer")
    task._budget_node = node
    token = push_budget_node(node)
    try:
        await pool._execute(task)
    finally:
        reset_budget_node(token)

    assert task.status == "failed"
    assert task.stop_reason == "budget_exhausted"
    assert "额度" in task.error


# ============================================================
# 5. 兼容与角色表
# ============================================================

def test_old_snapshot_without_delegation_fields_still_loads():
    """版本号**没有**升（docs/29 §9 I9 原写 +1）。

    只加了有默认值的字段，旧快照读进来语义就是"叶子节点"。升版本反而会触发
    docs/27 I15 的"版本不符即拒绝"，把本来能续跑的批次挡在门外。
    这条测试钉住"不升版本是安全的"这个判断。
    """
    session = _session()
    plan, _ = session.build_plan([{"goal": "做 A"}])
    snapshot = session.to_snapshot()
    for packet in snapshot["reports"].values():
        for key in ("delegated", "children", "subtree_steps", "coverage"):
            packet.pop(key, None)                   # 模拟旧版本写出来的快照
    snapshot["plan"] = plan.to_dict()

    back = CollaborationSession.from_snapshot(snapshot)
    assert back.plan_id == session.plan_id


def test_workers_declare_no_delegation_explicitly(roles):
    for worker in ("researcher", "implementer", "reviewer", "reporter"):
        role = roles.get(worker)
        assert role.child_roles == []
        assert role.subtree_ratio == 0.0
        assert role.can_delegate is False


def test_delegating_role_must_declare_max_children():
    """`max_children=0` 在本字段是"不限"，对能派的角色是危险默认值，要求显式。"""
    role = RoleProfile(
        role_id="t",
        capabilities=["delegate"],
        tools=ToolGrant(allow=["read_file"]),
        workspace="ws",
        budget=Budget(max_steps=30),
        child_roles=["researcher"],
        subtree_ratio=0.5,
    )
    assert any("max_children" in p for p in role.validate())


def test_all_optional_checks_are_not_vacuous_true():
    """全标成 `required=False` 的断言不能因为 `all([])` 恒真而自动通过。"""
    session = _session()
    packet = session._to_packet(
        "t1",
        {
            "result": "做完了",
            "checks": [
                {"kind": "file_exists", "passed": False, "required": False},
                {"kind": "text_match", "passed": False, "required": False},
            ],
        },
        status="ok",
    )
    assert packet.acceptance_check["passed"] is False


def test_required_checks_still_decide():
    """有必选项时只看必选项：可选失败不阻塞（原有语义不变）。"""
    session = _session()
    packet = session._to_packet(
        "t1",
        {
            "result": "做完了",
            "checks": [
                {"kind": "file_exists", "passed": True, "required": True},
                {"kind": "text_match", "passed": False, "required": False},
            ],
        },
        status="ok",
    )
    assert packet.acceptance_check["passed"] is True
