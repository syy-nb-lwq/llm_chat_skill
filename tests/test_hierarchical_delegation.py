"""分层委派的结构面（docs/29 §3 / §5 / §7 / §12 测试点 1~9、20~22）。

这里钉的是"树"本身：谁能派、深度怎么传、子树的账怎么回到父节点、
声称派了但没派怎么处理。判据（§4）在 `test_delegation.py`，
预算树（§6）在 `test_budget_tree.py`。
"""
import pytest

from llm_chat_skill.core.subagents.agentkit.brief import ReportPacket
from llm_chat_skill.core.subagents.agentkit.roles import (
    KIND_HYBRID,
    KIND_PLANNER,
    KIND_WORKER,
    Budget,
    RoleProfile,
    RoleRegistry,
    ToolGrant,
    default_roles,
)
from llm_chat_skill.core.subagents.agentkit.runtime import CollaborationSession
from llm_chat_skill.core.runtime.step_ledger import StepLedger
from llm_chat_skill.core.subagents import (
    SubAgentPool,
    SubAgentTask,
    TreeState,
    current_depth,
    default_tree_state,
    push_depth,
    push_tree,
)


@pytest.fixture()
def roles():
    return RoleRegistry(default_roles())


# ============================================================
# 1. 角色三分类与授权字段（D-01 / D-02）
# ============================================================

def test_role_kinds(roles):
    assert roles.get("coordinator").kind == KIND_PLANNER     # 只拆不干
    assert roles.get("generalist").kind == KIND_HYBRID      # 能拆能干
    for worker in ("researcher", "implementer", "reviewer", "reporter"):
        assert roles.get(worker).kind == KIND_WORKER
        assert roles.get(worker).can_delegate is False


def test_coordinator_has_no_execution_tools(roles):
    """协调者"不干活"不是靠提示词，是它的工具表里就没有这些工具。"""
    coord = roles.get("coordinator")
    assert coord.tools.allows("run_subagents") is True
    assert coord.tools.allows("python_exec") is False
    assert coord.tools.allows("write_script") is False


def test_delegate_capability_requires_all_three():
    """能力项、子角色白名单、子树额度，缺一不可。"""
    base = dict(
        role_id="t", capabilities=["delegate", "communicate"],
        tools=ToolGrant(allow=["x"]), workspace="ws",
    )
    assert RoleProfile(**base).can_delegate is False                      # 缺 child_roles
    assert RoleProfile(**base, child_roles=["a"]).can_delegate is False   # 缺 ratio
    assert RoleProfile(**base, child_roles=["a"], subtree_ratio=0.5).can_delegate is True


def test_validate_rejects_bad_subtree_ratio():
    role = RoleProfile(
        role_id="t", capabilities=["delegate"],
        tools=ToolGrant(allow=["x"]), workspace="ws",
        child_roles=["a"], subtree_ratio=0.95, budget=Budget(max_steps=30),
    )
    problems = role.validate()
    assert any("subtree_ratio" in p for p in problems)


def test_validate_rejects_self_reference():
    role = RoleProfile(
        role_id="t", capabilities=["delegate"],
        tools=ToolGrant(allow=["x"]), workspace="ws",
        child_roles=["t"], subtree_ratio=0.5,
    )
    assert any("自己" in p for p in role.validate())


def test_registry_validate_all_checks_references():
    """`child_roles` 的存在性只能由注册表判 —— 单角色看不到别人。"""
    reg = RoleRegistry([
        RoleProfile(
            role_id="boss", capabilities=["delegate"],
            tools=ToolGrant(allow=["x"]), workspace="ws",
            child_roles=["ghost"], subtree_ratio=0.5,
        ),
    ])
    problems = reg.validate_all()
    assert any("ghost" in p for p in problems)


def test_default_roles_are_valid():
    assert RoleRegistry(default_roles()).validate_all() == []


# ============================================================
# 2. 委派的物理约束（D-03 / D-05）
# ============================================================

def _task(depth=1):
    return SubAgentTask(goal="做点事", depth=depth)


def test_worker_never_spawns(roles, monkeypatch):
    monkeypatch.setattr("llm_chat_skill.core.subagents._delegate_enabled", lambda: True)
    pool = SubAgentPool(max_depth=3)
    assert pool._spawn_allowed(_task(0), roles.get("implementer")) is False


def test_coordinator_spawns_when_allowed(roles, monkeypatch):
    monkeypatch.setattr("llm_chat_skill.core.subagents._delegate_enabled", lambda: True)
    pool = SubAgentPool(max_depth=3)
    assert pool._spawn_allowed(_task(1), roles.get("coordinator")) is True


def test_depth_cap_blocks_spawn(roles, monkeypatch):
    monkeypatch.setattr("llm_chat_skill.core.subagents._delegate_enabled", lambda: True)
    pool = SubAgentPool(max_depth=3)
    assert pool._spawn_allowed(_task(3), roles.get("coordinator")) is False


def test_switch_off_disables_everyone(roles, monkeypatch):
    """一行回退：关掉开关就回到两层结构，不需要回滚代码。"""
    monkeypatch.setattr("llm_chat_skill.core.subagents._delegate_enabled", lambda: False)
    pool = SubAgentPool(max_depth=3)
    assert pool._spawn_allowed(_task(0), roles.get("coordinator")) is False


def test_full_tree_blocks_spawn(roles, monkeypatch):
    monkeypatch.setattr("llm_chat_skill.core.subagents._delegate_enabled", lambda: True)
    pool = SubAgentPool(max_depth=3)
    state = TreeState(max_nodes=2)
    state.register("a")
    state.register("b")
    token = push_tree(state)
    try:
        assert pool._spawn_allowed(_task(1), roles.get("coordinator")) is False
    finally:
        from llm_chat_skill.core.subagents import _tree_state
        _tree_state.reset(token)


# ============================================================
# 3. 深度真实传递（D-06 / D-07）
# ============================================================

def test_depth_contextvar_roundtrip():
    assert current_depth() == 0
    token = push_depth(2)
    try:
        assert current_depth() == 2
    finally:
        from llm_chat_skill.core.subagents import _current_depth
        _current_depth.reset(token)
    assert current_depth() == 0


def test_tree_state_capacity():
    state = TreeState(max_nodes=2)
    assert state.register("a") is True
    assert state.register("b") is True
    assert state.register("c") is False
    assert state.size() == 2
    # 重复登记不占新名额
    assert state.register("a") is True


def test_default_tree_state_reads_config():
    state = default_tree_state()
    assert state is not None and state.max_nodes >= 1


# ============================================================
# 4. 汇聚契约（D-17 / D-18）
# ============================================================

def _session():
    return CollaborationSession(owner="main")


def test_packet_roundtrip_keeps_subtree_fields():
    packet = ReportPacket(
        task_id="t1", status="ok", delegated=True,
        children=[{"node_id": "t2", "role": "researcher", "status": "ok", "steps": 3}],
        subtree_steps=3, coverage={"planned": 1, "accepted": 1, "failed": 0},
    )
    back = ReportPacket.from_dict(packet.to_dict())
    assert back.delegated is True
    assert back.children[0]["node_id"] == "t2"
    assert back.coverage["planned"] == 1


def test_packet_tolerates_old_dict():
    """旧快照/旧报告没有这四个键，读进来要当成"叶子节点"。"""
    back = ReportPacket.from_dict({"task_id": "t1", "status": "ok", "summary": "x"})
    assert back.delegated is False
    assert back.children == []
    assert back.coverage == {}


def test_claimed_delegation_without_children_is_failed():
    """声称派了活但账上没有 —— 三层结构下最难查的假成功，直接判失败。"""
    session = _session()
    packet = session._to_packet(
        "t1", {"result": "已派三个子智能体，都说做完了", "delegated": True},
        status="done",
    )
    assert packet.status == "failed"
    assert packet.stop_reason == "cannot"
    assert any("没有子任务记录" in f for f in packet.findings)


def test_coverage_is_computed_from_children_not_payload():
    """payload 自报的覆盖度不采信 —— 那是最好"写得好看"的地方。"""
    session = _session()
    packet = session._to_packet(
        "t1",
        {
            "result": "x",
            "delegated": True,
            "children": [
                {"node_id": "t2", "status": "ok", "steps": 5},
                {"node_id": "t3", "status": "failed", "steps": 2},
                {"node_id": "t4", "status": "partial", "steps": 4},
            ],
            "coverage": {"planned": 99, "accepted": 99, "failed": 0},
        },
        status="done",
    )
    assert packet.coverage == {"planned": 3, "accepted": 2, "failed": 1}
    assert packet.subtree_steps == 11


def test_as_text_renders_tree_and_failures():
    session = _session()
    plan, _ = session.build_plan([{"goal": "总任务", "role": "coordinator"}])
    session.register(plan)
    node_id = plan.tasks[0].task_id
    session.on_task_done(
        node_id,
        {
            "result": "汇总完毕",
            "delegated": True,
            "children": [
                {"node_id": "t2", "role": "researcher", "status": "ok", "goal": "查资料"},
                {"node_id": "t3", "role": "implementer", "status": "failed", "goal": "写代码"},
            ],
        },
        status="done",
    )
    text = session.collect(plan).as_text()
    assert "已委派" in text
    assert "t2" in text and "t3" in text
    assert "未通过" in text
    assert "覆盖度" in text


# ============================================================
# 5. 建图期的越权校验（D-04）
# ============================================================

def test_build_plan_rejects_unauthorized_child_role(roles):
    session = _session()
    _plan, problems = session.build_plan(
        [{"goal": "x", "role": "main"}],
        roles={r.role_id: r for r in roles.all()},
        parent_role=roles.get("coordinator"),
    )
    assert problems and any("无权派给" in p for p in problems)


def test_build_plan_allows_authorized_child_role(roles):
    session = _session()
    _plan, problems = session.build_plan(
        [{"goal": "查点东西", "role": "researcher"}],
        roles={r.role_id: r for r in roles.all()},
        parent_role=roles.get("coordinator"),
    )
    assert not [p for p in problems if "无权派给" in p]


def test_build_plan_without_parent_role_skips_check(roles):
    """main 与老调用方不传 parent_role —— 零改动、不校验。"""
    session = _session()
    _plan, problems = session.build_plan(
        [{"goal": "x", "role": "main"}],
        roles={r.role_id: r for r in roles.all()},
    )
    assert not [p for p in problems if "无权派给" in p]


# ============================================================
# 6. 账本联动（D-14）
# ============================================================

def test_ledger_on_step_hook():
    seen = []
    ledger = StepLedger(max_steps=10, on_step=lambda n: seen.append(n))
    ledger.record_llm("planner")
    ledger.record_tool("read_file")
    assert seen == [1, 1]
    assert ledger.steps_used == 2


def test_ledger_without_hook_keeps_old_behavior():
    ledger = StepLedger(max_steps=10)
    assert ledger.on_step is None
    ledger.record_tool("x")
    assert ledger.steps_used == 1


# ============================================================
# 7. 端到端：depth 真的传到了子任务上（D-06 / D-07）
# ============================================================

@pytest.mark.asyncio
async def test_run_many_propagates_depth(monkeypatch):
    """工具层算出 `current_depth()+1`，池子真的把它写进 task.depth。

    这条是分层能不能成立的地基：旧代码在工具层写死 `depth=1`，
    第三层调工具时算出来还是 1，"到顶"判断整体失效。
    """
    from llm_chat_skill.core import subagents as mod

    pool = SubAgentPool(max_depth=3)
    seen = []

    async def fake_execute(task, *, on_event=None, session=None):
        seen.append(task.depth)

    monkeypatch.setattr(pool, "_execute", fake_execute)

    from llm_chat_skill.core.subagents import _current_depth
    token = push_depth(1)          # 假装自己在第 1 层（协调者）
    try:
        await pool.run_many([{"goal": "a"}, {"goal": "b"}], depth=current_depth() + 1)
    finally:
        _current_depth.reset(token)

    assert seen == [2, 2]
    assert mod.current_depth() == 0     # 用完复位


@pytest.mark.asyncio
async def test_run_many_refuses_when_tree_full(monkeypatch):
    """树满时新任务直接标失败，不占并发、不执行。"""
    pool = SubAgentPool(max_depth=3)
    calls = []

    async def fake_execute(task, *, on_event=None, session=None):
        calls.append(task.id)

    monkeypatch.setattr(pool, "_execute", fake_execute)
    state = TreeState(max_nodes=1)
    token = push_tree(state)
    try:
        report = await pool.run_many([{"goal": "a"}, {"goal": "b"}], depth=1)
    finally:
        from llm_chat_skill.core.subagents import _tree_state
        _tree_state.reset(token)

    assert len(calls) == 1                      # 只跑了一个
    assert report.failed == 1
    assert "委派树已满" in report.tasks[1].error


@pytest.mark.asyncio
async def test_run_many_charges_budget_tree(monkeypatch):
    """子任务花的步数真的记到父的预算节点上（docs/29 §6.4）。

    没有这条，递归委派后"总消耗"就是一笔糊涂账 —— 每个节点各记各的，
    10 个节点各烧 120 步而 turn 级完全不知情。
    """
    from llm_chat_skill.core.runtime.budget_tree import current_budget_node, make_root, push_budget_node, reset_budget_node

    pool = SubAgentPool(max_depth=3)

    async def fake_execute(task, *, on_event=None, session=None):
        node = current_budget_node()
        assert node is not None
        node.consume(4)

    monkeypatch.setattr(pool, "_execute", fake_execute)
    root = make_root(40)
    token = push_budget_node(root)
    try:
        await pool.run_many([{"goal": "a"}, {"goal": "b"}], depth=1)
    finally:
        reset_budget_node(token)

    assert root.subtree_used() == 8
    assert root.used == 8          # 结算后进父的实付
    assert root.remaining() == 32


# ============================================================
# 8. children 回填（D-19）
# ============================================================

def test_children_of_maps_status_and_trims_goal():
    from llm_chat_skill.tools.subagent_tool import _children_of

    class FakeReport:
        tasks = [
            SubAgentTask(goal="查" * 200, name="t1", role="researcher"),
            SubAgentTask(goal="写", name="t2", role="implementer"),
        ]

    FakeReport.tasks[0].status = "done"
    FakeReport.tasks[0].steps = 12
    FakeReport.tasks[1].status = "failed"
    FakeReport.tasks[1].stop_reason = "budget_exhausted"

    kids = _children_of(FakeReport)
    assert kids[0]["status"] == "ok"            # done → ok（coverage 用 ok 判可用）
    assert len(kids[0]["goal"]) == 80           # 只留摘要
    assert kids[1]["status"] == "failed"
    assert kids[1]["stop_reason"] == "budget_exhausted"
    assert set(kids[0]) == {
        "node_id", "role", "goal", "status", "stop_reason", "steps", "attempt",
    }
