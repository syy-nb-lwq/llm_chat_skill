"""2026-12-23 真实用户交互探查暴露问题的回归测试（T1~T10）。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from llm_chat_skill.agents.intents import needs_referent_clarification
from llm_chat_skill.agents.manager import IntentType, ManagerAgent
from llm_chat_skill.agents.manager_types import PlanResult
from llm_chat_skill.core.runtime.deliverable_check import check_answer
from llm_chat_skill.core.runtime.goal_runner import run_goal_loop
from llm_chat_skill.tools.file_read import resolve_path
from llm_chat_skill.tools.sources.mcp_source import guard_mcp_write_params
from llm_chat_skill.tools.weather import WeatherTool


# ===== T1: MCP 写路径守卫 =====

def test_mcp_write_guard_blocks_reserved_dirs(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    for bad in ("_run/forbidden.txt", "agents/generalist/x.py", "tools/x.py"):
        params = {"path": str(root / bad)}
        err = guard_mcp_write_params("write_file", params, workspace_root=root)
        assert err and "写路径被拒绝[reserved]" in err

    assert guard_mcp_write_params("write_file", {"path": str(root / "output/ok.txt")}, workspace_root=root) is None
    # 只读工具不受影响
    assert guard_mcp_write_params("read_text_file", {"path": str(root / "_run/a.txt")}, workspace_root=root) is None
    # 授权根外的绝对路径由 MCP 服务器自身约束
    assert guard_mcp_write_params("write_file", {"path": str(tmp_path / "outside.txt")}, workspace_root=root) is None


def test_mcp_write_guard_blocks_symlink_escape(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    err = guard_mcp_write_params("write_file", {"path": str(root / "link/secret.txt")}, workspace_root=root)
    assert err and "写路径被拒绝[escape]" in err


# ===== T2: 指代不明 + 写操作 → L3 澄清 =====

def _uncertain_plan(tasks):
    return PlanResult(
        intent=IntentType.TASK,
        intent_detail="猜测",
        tool_tasks=tasks,
        intent_uncertain=True,
    )


def test_vague_referent_with_write_tool_goes_to_clarify():
    plan = _uncertain_plan([{"type": "write_script", "params": {"content": "x"}}])
    assert needs_referent_clarification("帮我处理一下那个", plan) is True
    m = ManagerAgent.__new__(ManagerAgent)
    m.logger = SimpleNamespace(info=lambda *a, **k: None)
    guarded = ManagerAgent._guard_ambiguous_writes(m, plan, "帮我处理一下那个")
    assert guarded.intent == IntentType.CLARIFY
    assert guarded.intent_slots == {"referent": ""}
    assert guarded.tool_tasks == []


def test_vague_referent_with_concrete_object_does_not_clarify():
    write = _uncertain_plan([{"type": "write_script", "params": {}}])
    assert needs_referent_clarification("帮我处理一下那个 CSV 文件", write) is False
    assert needs_referent_clarification("帮我查厦门天气", write) is False
    # 高置信（非兜底）不受影响
    confident = _uncertain_plan([{"type": "write_script", "params": {}}])
    confident.intent_uncertain = False
    assert needs_referent_clarification("帮我处理一下那个", confident) is False


def test_vague_referent_with_read_only_tool_also_clarifies():
    """2026-12-24：只读路径同样不该凭猜测先跑工具（读错文件也是猜）。"""
    read = _uncertain_plan([{"type": "read_text_file", "params": {}}])
    assert needs_referent_clarification("帮我处理一下那个", read) is True
    # 没有任何工具计划时不由该函数拦（由下游 clarify 分支处理）
    none_plan = _uncertain_plan([])
    assert needs_referent_clarification("帮我处理一下那个", none_plan) is False


# ===== T3: 路径基准 + 失败自动重规划 =====

def test_python_exec_resolves_workspace_prefixed_script(tmp_path, monkeypatch):
    import llm_chat_skill.tools.python_exec as pe

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "probe_sum.py").write_text("print(5050)\n", encoding="utf-8")
    monkeypatch.setattr(pe, "_workspace_dir", lambda: ws)
    assert pe._resolve_workspace_script("workspace/probe_sum.py") == (ws / "probe_sum.py").resolve()
    assert pe._resolve_workspace_script("probe_sum.py") == (ws / "probe_sum.py").resolve()
    assert pe._resolve_workspace_script("../outside.py") is None


@pytest.mark.asyncio
async def test_goal_loop_replans_once_after_tool_failure():
    plans = [
        SimpleNamespace(goal_done=True, tool_tasks=[{"type": "write_file", "params": {"path": "a"}}], intent_detail=""),
        SimpleNamespace(goal_done=True, tool_tasks=[{"type": "python_exec", "params": {"code": "x"}}], intent_detail=""),
    ]
    calls = {"plan": 0, "exec": 0}

    async def plan_fn(_findings):
        calls["plan"] += 1
        return plans[min(calls["plan"], len(plans) - 1)]

    async def execute_fn(_plan):
        calls["exec"] += 1
        name = f"tool{calls['exec']}"
        return {name: SimpleNamespace(success=calls["exec"] > 1)}

    result = await run_goal_loop(
        first_plan=plans[0], plan_fn=plan_fn, execute_fn=execute_fn,
        enabled=True, max_rounds=6, budget_s=30,
    )
    assert calls["exec"] == 2
    assert result.completed is True
    assert "失败的工具" in result.findings


# ===== T5: deliverable_check 误判 =====

def test_deliverable_check_ignores_mention_context(tmp_path):
    ans = "也可以看 `package.json`、`vite.config.js`，或者把 `README.txt` 传上来。"
    ck = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert ck.missing == []


def test_deliverable_check_resolves_workspace_prefixed_artifact(tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    (out / "csv_summary.md").write_text("ok", encoding="utf-8")
    ans = "汇总结果已写入 `workspace/output/csv_summary.md`。"
    ck = check_answer(ans, workspace_root=tmp_path, session_artifacts=["output/csv_summary.md"])
    assert ck.missing == []
    assert ck.stale == []


# ===== T7: weather 异常语义与重试 =====

@pytest.mark.asyncio
async def test_weather_error_never_empty_and_retries_transport_error(monkeypatch):
    tool = WeatherTool()
    calls = {"n": 0}

    async def fake_get(*args, **kwargs):
        calls["n"] += 1
        raise httpx.RemoteProtocolError("")

    client = SimpleNamespace(get=fake_get, is_closed=False)
    monkeypatch.setattr(tool, "_get_client", lambda: asyncio.sleep(0, result=client))
    # _get_client 是 async，返回协程即可
    res = await tool.execute("上海")
    assert res.success is False
    assert res.error and "RemoteProtocolError" in res.error
    assert calls["n"] == 2


# ===== T8: 纠正按内容定位目标轮 =====

def test_locate_correction_ctx_by_content():
    from llm_chat_skill.core.runtime.agent import Agent

    a = Agent.__new__(Agent)
    c1 = SimpleNamespace(execution_id="exec-1", tool_results={"t1": object()})
    c2 = SimpleNamespace(execution_id="exec-2", tool_results={"t2": object()})
    a._exec_ctxs = {"exec-1": c1, "exec-2": c2}
    a._exec_answer_texts = {
        "exec-1": "脚本已经写好，print(f\"1 到 100 的和是: {total}\")",
        "exec-2": "北京 -3℃，上海查询失败",
    }
    ctx, excerpt = a._locate_correction_ctx(
        SimpleNamespace(text="不对，我说的偏好是不用 f-string，你刚才是不是用了？")
    )
    assert ctx is c1
    assert "print(f" in excerpt


# ===== T9/T10: 仓库根读取与后台任务清理 =====

def test_file_read_resolves_repo_root_readme():
    from llm_chat_skill.infra.paths import REPO_ROOT

    path, _ = resolve_path("README.md")
    assert path == REPO_ROOT / "README.md"


@pytest.mark.asyncio
async def test_cancel_background_clears_pending_tasks():
    from llm_chat_skill.core.runtime.agent import Agent

    a = Agent.__new__(Agent)
    gate = asyncio.Event()
    t = asyncio.create_task(gate.wait())
    a._bg_tasks = {t}
    a._memory_tasks = set()
    a._feedback_tasks = set()
    await a.cancel_background()
    assert t.cancelled()


# ===== 2026-12-24 第二轮测试修复：T11~T16 =====

def test_resolve_target_bare_filename_goes_to_workspace(tmp_path, monkeypatch):
    """裸文件名写目标默认落 workspace，而不是仓库根（P1-1）。"""
    from llm_chat_skill.core.policy import path_resolver
    import llm_chat_skill.tools.script_writer as sw

    ws = tmp_path / "memory" / "workspace"
    ws.mkdir(parents=True)
    monkeypatch.setattr(sw, "workspace_dir", lambda: ws)
    out = path_resolver.resolve_target("hangzhou_trip.md")
    assert out == ws / "hangzhou_trip.md"


def test_weather_empty_city_rejected():
    """空城市不再发请求（P1-6）。"""
    import asyncio

    tool = WeatherTool()
    res = asyncio.run(tool.execute(""))
    assert res.success is False
    assert "city" in (res.error or "")


def test_weather_schema_says_current_only():
    tool = WeatherTool()
    schema = tool.schema()
    assert "CURRENT" in schema.description
    date_param = next(p for p in schema.params if p.name == "date")
    assert "CURRENT" in (date_param.description or "")


def test_forget_memory_tool_by_keyword_and_dry_run(monkeypatch):
    """忘掉记忆有正规工具，按 keyword 删且支持 dry_run（P1-4）。"""
    import asyncio

    from llm_chat_skill.tools.memory_forget import ForgetMemoryTool

    entries = [
        SimpleNamespace(id="m1", type="preference", content="用户写 Python 时不喜欢用 f-string"),
        SimpleNamespace(id="m2", type="preference", content="用户写 Python 时习惯用中文注释"),
    ]
    forgotten = []

    class FakeLongTerm:
        def profile_entries(self, limit=50):
            return list(entries)

        def forget(self, mid):
            forgotten.append(mid)
            return True

    class FakeMemory:
        long_term = FakeLongTerm()

    monkeypatch.setattr(
        "llm_chat_skill.core.memory.memorykit.get_memory", lambda: FakeMemory()
    )
    tool = ForgetMemoryTool()

    dry = asyncio.run(tool.execute(keyword="f-string", dry_run=True))
    assert dry.success and dry.data["deleted"] == 0
    assert [m["id"] for m in dry.data["matched"]] == ["m1"]
    assert forgotten == []

    res = asyncio.run(tool.execute(keyword="f-string"))
    assert res.success and res.data["deleted"] == 1
    assert forgotten == ["m1"]

    miss = asyncio.run(tool.execute(keyword="不存在的偏好"))
    assert miss.success and miss.data["deleted"] == 0
    assert "没有匹配" in miss.data["message"]


def test_json_schema_enum_is_validated():
    """MCP 的 JSON Schema enum 要前置校验，不能等服务器报错（P2-9）。"""
    from llm_chat_skill.tools.validation import validate_params

    schema = {
        "properties": {
            "path": {"type": "string"},
            "sortBy": {"type": "string", "enum": ["name", "size"]},
        },
        "required": ["path"],
    }
    ok, _out, err = validate_params(schema, {"path": "workspace", "sortBy": "modified"})
    assert ok is False and "取值非法" in err
    ok2, _out2, err2 = validate_params(schema, {"path": "workspace", "sortBy": "size"})
    assert ok2 is True and err2 == ""


def test_deliverable_check_workspace_inventory_is_not_stale(tmp_path):
    """说明工作区里有哪些文件，不算声称交付（P2-8）。"""
    ans = "另外，我的工作区里还有两个文件：`h3_new_task.json`、`h3_task.json`。"
    ck = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert ck.stale == []
    assert ck.missing == []


def test_mcp_workspace_prefix_maps_to_workspace_root(tmp_path, monkeypatch):
    """`path="workspace"` 不能被同名子目录 `workspace/workspace` 抢走（2026-12-24 R5）。"""
    from llm_chat_skill.tools.sources.mcp_source import prepare_path_params
    import llm_chat_skill.tools.script_writer as sw

    ws = tmp_path / "memory" / "workspace"
    (ws / "workspace").mkdir(parents=True)  # 诱饵：同名的嵌套子目录
    (ws / "workspace" / "trap.json").write_text("{}", encoding="utf-8")
    (ws / "real.txt").write_text("ok", encoding="utf-8")
    monkeypatch.setattr(sw, "workspace_dir", lambda: ws)

    params, _notes = prepare_path_params("list_directory", {"path": "workspace"})
    assert Path(params["path"]).resolve() == ws.resolve()

    params2, _ = prepare_path_params("list_directory", {"path": "workspace/workspace"})
    # 显式写两层时仍按相对 workspace 根解析（不会命中 memory/workspace/workspace 的"前缀即根名"歧义）
    assert Path(params2["path"]).resolve() == (ws / "workspace").resolve()


def test_l1_prompt_knows_forget_memory_is_task():
    """L1 提示词明确：忘掉偏好是 task，不是 chitchat（2026-12-24 R6）。"""
    from llm_chat_skill.core.intents.intent_labels import build_definitions_block

    block = build_definitions_block()
    assert "忘掉我关于 f-string 的偏好" in block
    assert "忘掉 / 删除你记住的某条偏好或记忆" in block


def test_weather_data_note_flags_non_current_date(monkeypatch):
    """date 不是当前日期时，返回里明确标注不是那天的预报（P1-2 加强）。"""
    import asyncio

    tool = WeatherTool()

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "current_condition": [{
                    "weatherDesc": [{"value": "晴"}],
                    "temp_C": "20",
                    "humidity": "50",
                    "windspeedKmph": "5",
                }]
            }

    async def fake_get(*args, **kwargs):
        return FakeResp()

    async def fake_client():
        return SimpleNamespace(get=fake_get, is_closed=False)

    monkeypatch.setattr(tool, "_get_client", fake_client)
    res = asyncio.run(tool.execute("杭州", "下周三"))
    assert res.success is True
    assert "不是 下周三 的预报" in res.data["data_note"]
    assert "不是 下周三 的预报" in res.meta["summary"]
