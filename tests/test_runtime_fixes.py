"""2026-12-02 实机运行暴露的六类问题的回归测试。

每一条都对应日志里真实出现过的一行，不是假想场景：

| 编号 | 日志证据 | 修复点 |
|---|---|---|
| P0-1 | `L1 置信不足(0.70,判为 chitchat)` → 0 工具 → "代码已全部完成" | `manager._ensure_verified` |
| P0-3 | `文件不存在:D:\\pythonProject\\llm_chat_skill\\llm_chat_workspace\\...` | `core/path_resolver.py` |
| P1-5 | 三轮勘察，换工具读同一个文件 | `goal_runner.action_signature` |
| P1-6 | "继续" 被规划成只读 | `READ_ONLY_NOTE` + 规划提示词 |
| P2-7 | `补丁没有可应用的字段` 却照样落库 | `critic` 生成前先判可落地 |
| P2-8 | `rate=0.93` 记 failure | `FAILURE_RATE_THRESHOLD` |
| P3-9 | `'SessionMessage' object has no attribute 'get'` | `_recent_brief` |
| P3-10 | `选中的技能未进入召回 top-5` 却仍选中 | `_resolve_skill` 丢弃空壳 |
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

import pytest


# ============================================================
# P0-3 路径解析
# ============================================================

@pytest.fixture
def auth_roots(tmp_path, monkeypatch):
    """造一个"授权根"，形如 `D:\\llm_chat_workspace`。"""
    root = tmp_path / "llm_chat_workspace"
    (root / "workspace" / "agent_engineering" / "docs").mkdir(parents=True)
    (root / "workspace" / "agent_engineering" / "docs" / "PLAN.md").write_text(
        "# 计划\n正文", encoding="utf-8"
    )

    import llm_chat_skill.core.policy.path_resolver as pr

    monkeypatch.setattr(pr, "authorized_roots", lambda: [root])
    return root


def test_resolve_prefixed_path_is_root_relative(auth_roots):
    """`llm_chat_workspace/workspace/x` 的第一段是根目录名 → 挂到根下。

    这就是实机那一行的原样输入：模型以为相对的是"上一级"，其实根就在那。
    """
    from llm_chat_skill.core.policy.path_resolver import resolve_input

    res = resolve_input("llm_chat_workspace/workspace/agent_engineering/docs/PLAN.md")
    assert res.ok, res.tried
    assert res.path == auth_roots / "workspace" / "agent_engineering" / "docs" / "PLAN.md"


def test_resolve_absolute_untouched(auth_roots):
    from llm_chat_skill.core.policy.path_resolver import resolve_input

    target = auth_roots / "workspace" / "agent_engineering" / "docs" / "PLAN.md"
    assert resolve_input(str(target)).path == target


def test_explain_lists_every_tried_location(auth_roots):
    """找不到时必须说"我试过哪些位置"，否则模型只能猜。"""
    from llm_chat_skill.core.policy.path_resolver import resolve_input

    res = resolve_input("llm_chat_workspace/workspace/nope.md")
    assert not res.ok
    text = res.explain("llm_chat_workspace/workspace/nope.md")
    assert "试过" in text
    assert "llm_chat_workspace" in text
    assert text.count("\n  - ") >= 2


def test_resolve_target_picks_root_for_missing_file(auth_roots):
    """写一个**还不存在**的文件时，也要落到授权根里，不能落进仓库根。"""
    from llm_chat_skill.core.policy.path_resolver import resolve_target

    target = resolve_target("llm_chat_workspace/workspace/agent_engineering/new.md")
    assert target == auth_roots / "workspace" / "agent_engineering" / "new.md"
    assert not target.exists()          # 只是算路径，不建文件


def test_prepare_path_params_rewrites_and_notes(auth_roots):
    """MCP 服务器按自己的 cwd 解释相对路径 —— 我们必须先换成绝对路径。"""
    from llm_chat_skill.tools.sources.mcp_source import prepare_path_params

    params, notes = prepare_path_params(
        "read_text_file",
        {"path": "llm_chat_workspace/workspace/agent_engineering/docs/PLAN.md"},
    )
    assert params["path"].endswith("PLAN.md")
    assert Path(params["path"]).is_absolute()
    assert notes == []


def test_prepare_path_params_keeps_unknown_and_explains(auth_roots):
    from llm_chat_skill.tools.sources.mcp_source import prepare_path_params

    params, notes = prepare_path_params("read_text_file", {"path": "a/b/c.md"})
    assert params["path"] == "a/b/c.md"        # 没命中就原样交给服务器
    assert notes and "试过" in notes[0]


def test_prepare_path_params_leaves_non_path_args():
    from llm_chat_skill.tools.sources.mcp_source import prepare_path_params

    params, notes = prepare_path_params("read_text_file", {"path": "x", "head": 10})
    assert params["head"] == 10
    assert notes


@pytest.mark.asyncio
async def test_read_document_relative_under_authorized_root(auth_roots):
    """实机失败的那一行，现在要能读出来。"""
    from llm_chat_skill.tools.document import ReadDocumentTool

    r = await ReadDocumentTool().execute(
        path="llm_chat_workspace/workspace/agent_engineering/docs/PLAN.md"
    )
    assert r.success, r.error
    assert "计划" in r.data["markdown"]


@pytest.mark.asyncio
async def test_read_document_missing_reports_tried(auth_roots):
    from llm_chat_skill.tools.document import ReadDocumentTool

    r = await ReadDocumentTool().execute(path="docs/没有这个.md")
    assert not r.success
    assert "试过" in r.error


# ============================================================
# P0-1 状态断言必须核实
# ============================================================

@pytest.mark.parametrize("text", [
    "所有的代码都完成了   先不用加入场景",
    "都已经做好了",
    "core/ 还是空的",
    "the code is done",
    "这些文件删掉了",
])
def test_state_claim_detected(text):
    from llm_chat_skill.agents.intents import looks_like_state_claim

    assert looks_like_state_claim(text) is True


@pytest.mark.parametrize("text", [
    "继续",
    "帮我完成这个任务",
    "请你把代码写完",
    "你好",
    "",
])
def test_state_claim_not_fooled_by_imperatives(text):
    """「帮我完成」是派活，不是断言 —— 不能因此多跑一轮核实。"""
    from llm_chat_skill.agents.intents import looks_like_state_claim

    assert looks_like_state_claim(text) is False


def _bare_manager():
    """只装 `_ensure_verified` 需要的东西，不构造 5 个 store。"""
    from llm_chat_skill.agents.manager import ManagerAgent
    from llm_chat_skill.infra.logger import get_logger

    mgr = object.__new__(ManagerAgent)
    mgr.logger = get_logger()
    return mgr


def _plan(tasks=None):
    from llm_chat_skill.agents.manager_types import IntentType, PlanResult

    return PlanResult(
        intent=IntentType.TASK,
        intent_detail="x",
        selected_skill=None,
        tool_tasks=tasks if tasks is not None else [],
        intent_layer="L2",
    )


@pytest.mark.asyncio
async def test_ensure_verified_replans_with_constraint(auth_roots):
    """断言型输入 + 0 工具 → 带硬约束再规划一次。"""
    mgr = _bare_manager()
    seen: List[str] = []

    async def fake_llm_plan(*args, **kwargs):
        seen.append(kwargs.get("constraint_block", ""))
        return _plan([{"id": "t1", "type": "list_directory",
                       "params": {"path": str(auth_roots)}}])

    mgr._llm_plan = fake_llm_plan
    out = await mgr._ensure_verified(_plan(), "所有的代码都完成了", None)

    assert seen and "硬约束" in seen[0]
    assert out.tool_tasks and out.tool_tasks[0]["type"] == "list_directory"


@pytest.mark.asyncio
async def test_ensure_verified_injects_fallback_when_model_still_empty(auth_roots):
    """再规划还是 0 工具 → 直接塞一个只读任务，保证至少取一次证。"""
    mgr = _bare_manager()

    async def fake_llm_plan(*args, **kwargs):
        return _plan()

    mgr._llm_plan = fake_llm_plan
    out = await mgr._ensure_verified(
        _plan(),
        "core/ 还是空的",
        None,
        prior_findings=f"读到了 {auth_roots / 'workspace'}",
    )
    assert len(out.tool_tasks) == 1
    assert out.tool_tasks[0]["params"]["path"].startswith(str(auth_roots))


@pytest.mark.asyncio
async def test_ensure_verified_noop_without_claim():
    mgr = _bare_manager()

    async def fake_llm_plan(*args, **kwargs):   # 不该被调用
        raise AssertionError("没有断言时不该二次规划")

    mgr._llm_plan = fake_llm_plan
    out = await mgr._ensure_verified(_plan(), "继续", None)
    assert out.tool_tasks == []


@pytest.mark.asyncio
async def test_ensure_verified_noop_when_plan_has_tools():
    """计划本身就有动作 → 证据自然会产生，不用再规划。"""
    mgr = _bare_manager()

    async def fake_llm_plan(*args, **kwargs):
        raise AssertionError("已有工具时不该二次规划")

    mgr._llm_plan = fake_llm_plan
    plan = _plan([{"id": "t1", "type": "read_file", "params": {"path": "a"}}])
    out = await mgr._ensure_verified(plan, "都做完了", None)
    assert out is plan


def test_fallback_verify_task_prefers_path_from_recent_messages(auth_roots):
    """第一轮就断言时 `prior_findings` 是空的 —— 得从最近对话里找工程路径。"""
    mgr = _bare_manager()
    project = auth_roots / "workspace" / "agent_engineering"
    task = mgr._fallback_verify_task(
        "", None,
        extra_text=f"上一轮我说：{project}\\docs\\PLAN.md 还没写",
    )
    assert task is not None
    assert Path(task["params"]["path"]) == project


@pytest.mark.asyncio
async def test_chitchat_with_verify_task_is_not_short_circuited():
    """闲聊直答会**跳过整个工具阶段** —— 核查任务就白补了。

    这条是 P0-1 的最后一环：意图层说 chitchat，编排层补了取证任务，
    如果 `_handle_plan` 照样走"闲聊直接回答"，那个任务永远不会执行。
    """
    import inspect

    from llm_chat_skill.core.runtime import agent_intents

    src = inspect.getsource(agent_intents)
    assert "IntentType.CHITCHAT and not plan.tool_tasks" in src


# ============================================================
# P1-5 无进展检测
# ============================================================

def test_signature_same_file_across_tools():
    """`read_file` 和 `read_text_file` 读同一个文件是**同一件事**。"""
    from llm_chat_skill.core.runtime.goal_runner import action_signature

    a = action_signature([{"type": "read_file", "params": {"path": "D:/p/a.md"}}])
    b = action_signature([{"type": "read_text_file", "params": {"path": "d:\\p\\a.md"}}])
    assert a == b


def test_signature_different_files_differ():
    from llm_chat_skill.core.runtime.goal_runner import action_signature

    a = action_signature([{"type": "read_file", "params": {"path": "a.md"}}])
    b = action_signature([{"type": "read_file", "params": {"path": "b.md"}}])
    assert a != b


def test_signature_write_tools_keep_identity():
    """写脚本和写文件不是一回事，不能被归到同一族。"""
    from llm_chat_skill.core.runtime.goal_runner import action_signature

    a = action_signature([{"type": "write_script", "params": {"name": "x.py"}}])
    b = action_signature([{"type": "write_file", "params": {"path": "x.py"}}])
    assert a != b


@dataclass
class _Plan:
    tool_tasks: List[Dict[str, Any]] = field(default_factory=list)
    goal_done: bool = True
    remaining_note: str = ""
    intent_detail: str = "plan"
    intent: Any = None


@dataclass
class _Res:
    success: bool = True
    data: Any = None
    error: str = ""


@pytest.mark.asyncio
async def test_same_action_same_result_stops_early():
    """动作一样、拿到的东西也一样 → 再跑也不会更接近目标。"""
    from llm_chat_skill.core.runtime.goal_runner import STOP_NO_PROGRESS, run_goal_loop

    async def execute(plan):
        return {"t1": _Res(data={"same": 1})}

    async def replan(prior):
        return _Plan(tool_tasks=[{"type": "read_file", "params": {"path": "a.md"}}],
                     goal_done=False)

    result = await run_goal_loop(
        first_plan=_Plan(tool_tasks=[{"type": "read_file", "params": {"path": "a.md"}}],
                         goal_done=False),
        plan_fn=replan,
        execute_fn=execute,
        max_rounds=6,
    )
    assert result.stop_reason == STOP_NO_PROGRESS
    assert result.rounds <= 2


@pytest.mark.asyncio
async def test_same_action_new_result_continues():
    """同样的动作拿到**新东西**是合法多轮进展，不能提前停。"""
    from llm_chat_skill.core.runtime.goal_runner import run_goal_loop

    seq = {"n": 0}

    async def execute(plan):
        seq["n"] += 1
        return {"t1": _Res(data={"n": seq["n"]})}

    async def replan(prior):
        return _Plan(tool_tasks=[{"type": "read_file", "params": {"path": "a.md"}}],
                     goal_done=seq["n"] >= 2)

    result = await run_goal_loop(
        first_plan=_Plan(tool_tasks=[{"type": "read_file", "params": {"path": "a.md"}}],
                         goal_done=False),
        plan_fn=replan,
        execute_fn=execute,
        max_rounds=6,
    )
    assert result.completed is True
    assert result.rounds == 3


# ============================================================
# P1-6 只读连续 → 强制落盘
# ============================================================

@pytest.mark.asyncio
async def test_read_only_streak_note_reaches_replan():
    """连续只读时，重规划必须收到"这一轮必须写点什么"的约束。"""
    from llm_chat_skill.core.runtime.goal_runner import run_goal_loop

    priors: List[str] = []

    async def execute(plan):
        return {"t1": _Res(data={"read": "ok"})}

    async def replan(prior):
        priors.append(prior)
        if len(priors) >= 2:
            # 用 `write_file` 而不是 `write_script`：后者属于"准备型动作"，
            # 会被 `is_only_preparatory` 兜底成"还没做完"，测不到收敛。
            return _Plan(tool_tasks=[{"type": "write_file", "params": {"path": "x.py"}}],
                         goal_done=True)
        return _Plan(tool_tasks=[{"type": "read_file", "params": {"path": f"a{len(priors)}.md"}}],
                     goal_done=False)

    result = await run_goal_loop(
        first_plan=_Plan(tool_tasks=[{"type": "read_file", "params": {"path": "a0.md"}}],
                         goal_done=False),
        plan_fn=replan,
        execute_fn=execute,
        max_rounds=6,
    )
    assert priors, "重规划没被调用"
    assert "必须落一个产物" in priors[0]
    assert result.completed is True


@pytest.mark.asyncio
async def test_write_round_does_not_trigger_stall_note():
    from llm_chat_skill.core.runtime.goal_runner import run_goal_loop

    priors: List[str] = []

    async def execute(plan):
        return {"t1": _Res(data={"ok": 1})}

    async def replan(prior):
        priors.append(prior)
        return _Plan(tool_tasks=[{"type": "write_script", "params": {"name": "x.py"}}],
                     goal_done=False)

    await run_goal_loop(
        first_plan=_Plan(tool_tasks=[{"type": "write_script", "params": {"name": "a.py"}}],
                         goal_done=False),
        plan_fn=replan,
        execute_fn=execute,
        max_rounds=2,
    )
    assert priors
    assert "必须落一个产物" not in priors[0]


# ============================================================
# P2-7 / P2-8 失败闭环与记账
# ============================================================

def _critic_context(successes: List[bool], skill: str = ""):
    from llm_chat_skill.core.runtime.critic import ExecutionContext, TaskExecutionSummary

    tasks = [
        TaskExecutionSummary(task_id=f"t{i}", tool="read_file", success=ok,
                             error="" if ok else "文件不存在")
        for i, ok in enumerate(successes)
    ]
    return ExecutionContext(
        trace_id="trace-x",
        execution_id="exec-x",
        session_id="s-x",
        turn_id="turn-x",
        scenario="test",
        intent="task",
        tasks=tasks,
        latency_ms=1.0,
        selected_skill=skill,
    )


def test_extract_updates_rejects_advice_only_suggestion():
    """`recommendations` 是自然语言建议，不是可应用字段。"""
    from llm_chat_skill.core.runtime.critic import ExecutionCritic

    assert ExecutionCritic._extract_updates(
        {"type": "improve_skill", "target_skill": "", "recommendations": ["检查参数"]}
    ) == {}
    assert ExecutionCritic._extract_updates({"patterns": ["p"]}) == {"patterns": ["p"]}


@pytest.mark.asyncio
async def test_advice_only_suggestion_creates_no_patch(tmp_path, monkeypatch):
    """实机那 9 条空补丁：只有建议、没有可应用字段 → 不该落库。"""
    from llm_chat_skill.core.runtime.critic import ExecutionCritic

    critic = ExecutionCritic()
    added: List[Any] = []
    monkeypatch.setattr(critic.memory, "add_pending_patch", lambda p: added.append(p))
    monkeypatch.setattr(critic.memory, "record_failure", lambda **kw: None)
    monkeypatch.setattr(critic.memory, "record_success", lambda **kw: None)

    ctx = _critic_context([True] * 13 + [False])      # rate = 0.93
    result = await critic.evaluate(ctx)

    assert "patch_skipped_no_fields" in result.records_generated
    assert added == [], f"不该落补丁，实际落了 {len(added)} 条"


@pytest.mark.asyncio
async def test_applicable_suggestion_but_no_skill_creates_no_patch(monkeypatch):
    from llm_chat_skill.core.runtime.critic import ExecutionCritic

    critic = ExecutionCritic()
    added: List[Any] = []
    monkeypatch.setattr(critic.memory, "add_pending_patch", lambda p: added.append(p))
    monkeypatch.setattr(critic.memory, "record_failure", lambda **kw: None)

    async def fake_analyze(context, success_rate, fallback_count):
        return ("部分失败", {"patterns": ["先校验路径"]}, 0.95)

    monkeypatch.setattr(critic, "_analyze", fake_analyze)
    ctx = _critic_context([True] * 3 + [False], skill="")
    result = await critic.evaluate(ctx)

    assert "patch_skipped_no_target" in result.records_generated
    assert added == []


@pytest.mark.asyncio
async def test_partial_failure_does_not_pollute_failure_ledger(monkeypatch):
    """rate=0.93（14 个工具错 1 个）不该记成整轮失败。"""
    from llm_chat_skill.core.runtime.critic import ExecutionCritic

    critic = ExecutionCritic()
    recorded: List[dict] = []
    monkeypatch.setattr(critic.memory, "record_failure", lambda **kw: recorded.append(kw))
    monkeypatch.setattr(critic.memory, "add_pending_patch", lambda p: None)
    monkeypatch.setattr(critic.memory, "record_success", lambda **kw: None)

    result = await critic.evaluate(_critic_context([True] * 13 + [False]))
    assert recorded == []
    assert "failure_record" not in result.records_generated


@pytest.mark.asyncio
async def test_half_failure_still_recorded(monkeypatch):
    from llm_chat_skill.core.runtime.critic import ExecutionCritic

    critic = ExecutionCritic()
    recorded: List[dict] = []
    monkeypatch.setattr(critic.memory, "record_failure", lambda **kw: recorded.append(kw))
    monkeypatch.setattr(critic.memory, "add_pending_patch", lambda p: None)

    result = await critic.evaluate(_critic_context([True, False]))
    assert recorded, "过半工具失败必须进失败账本"
    assert "failure_record" in result.records_generated


def test_profile_block_is_framed_as_history_not_current_task():
    """画像必须标成"关于这个人的长期事实"，否则会污染当前项目。

    实机：画像里有"横屏短剧 / 90 秒单集"，用户在代码工程里说了一句"场景"，
    agent 立刻接到"剧本 / 分镜"。
    """
    from llm_chat_skill.core.memory.memory_db import PROFILE_MEMORY_TYPES, MemoryEntry
    from llm_chat_skill.core.memory.semantic_memory import SemanticMemoryStore

    entry = MemoryEntry(
        id="m1", type="fact", content="用户是做横屏短剧的，单集约 90 秒",
        metadata={}, confidence=0.9, importance=0.8,
    )
    store = object.__new__(SemanticMemoryStore)
    store.get_profile = lambda limit=20, types=None: [entry]

    # 显式传全类型：本用例验的是**标题怎么框定**，与"哪些类型该常驻"正交
    # （后者见 tests/test_profile_recall.py）
    block = store.build_profile_block(types=PROFILE_MEMORY_TYPES)
    assert "不是本轮任务" in block
    assert "短剧" in block
    assert block.rstrip().endswith("。）") or "不要据此替换" in block


# ============================================================
# P3-9 短期记忆段
# ============================================================

def test_recent_brief_accepts_objects_and_dicts():
    """实机这里报 `'SessionMessage' object has no attribute 'get'`。"""
    from llm_chat_skill.api.routes.memories import _recent_brief

    @dataclass
    class Msg:
        role: str
        content: str

    out = _recent_brief([Msg("user", "你好"), {"role": "assistant", "content": "在"}])
    assert out == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "在"},
    ]


def test_recent_brief_truncates_and_skips_none():
    from llm_chat_skill.api.routes.memories import _recent_brief

    @dataclass
    class Msg:
        role: str
        content: Any

    out = _recent_brief([Msg("user", None), Msg("user", "x" * 500)])
    assert out[0]["content"] == ""
    assert len(out[1]["content"]) == 180


# ============================================================
# P3-10 技能召回空壳
# ============================================================

class _FakeSkill:
    def __init__(self, name: str, structured: bool = False):
        self.name = name
        self._structured = structured

    def has_structured_steps(self) -> bool:
        return self._structured


class _FakeStore:
    def __init__(self, skills, recalled):
        self._skills = skills
        self._recalled = recalled

    def list_all(self):
        return self._skills

    def match(self, query, k):
        return [s for s in self._skills if s.name in self._recalled]


def _planner(store):
    from llm_chat_skill.agents.manager_planning import ManagerPlanningMixin
    from llm_chat_skill.infra.logger import get_logger

    obj = object.__new__(ManagerPlanningMixin)
    obj.skill_store = store
    obj.SKILL_DETAIL_TOP_K = 5
    obj.logger = get_logger()
    return obj


def test_catalog_only_skill_is_dropped():
    """选中了但没召回方法细节 → 不带入本轮（否则白占提示词）。"""
    store = _FakeStore([_FakeSkill("对话式工具搭建")], recalled=set())
    assert _planner(store)._resolve_skill("对话式工具搭建", "写代码") is None


def test_structured_skill_kept_even_without_recall():
    """自带 steps 的技能能直接被 DAG 执行，是真能用的，不能丢。"""
    store = _FakeStore([_FakeSkill("流程型", structured=True)], recalled=set())
    got = _planner(store)._resolve_skill("流程型", "跑一下")
    assert got is not None and got.name == "流程型"


def test_recalled_skill_kept():
    store = _FakeStore([_FakeSkill("召回了的")], recalled={"召回了的"})
    assert _planner(store)._resolve_skill("召回了的", "q") is not None
