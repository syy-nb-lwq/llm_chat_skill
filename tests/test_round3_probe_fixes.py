"""第三轮真实对话测试（docs/40）暴露问题的回归测试：T1~T4。"""
from __future__ import annotations

import asyncio

import pytest

from llm_chat_skill.agents.learning import LearningAgent, ToolTask
from llm_chat_skill.core.runtime.plan_deps import fill_script_dependencies
from llm_chat_skill.tools.base import ToolResult


# ===== T1: 写文件 → 运行同名脚本的依赖补全 =====

def test_fill_adds_dependency_for_write_then_run():
    tasks = [
        ToolTask(id="t1", type="write_file", params={"path": "bmi.py", "content": "x"}),
        ToolTask(id="t2", type="python_exec", params={"script_path": "bmi.py"}),
    ]
    added = fill_script_dependencies(tasks)
    assert added == [("t2", "t1")]
    assert tasks[1].depends_on == ["t1"]


def test_fill_handles_workspace_prefix_and_absolute_paths(tmp_path):
    ws = tmp_path / "memory" / "workspace"
    ws.mkdir(parents=True)
    tasks = [
        ToolTask(id="w", type="write_script", params={"name": "a.py"}),
        ToolTask(id="r", type="python_exec", params={"script_path": "workspace/a.py"}),
        ToolTask(id="w2", type="write_file", params={"path": str(ws / "b.py")}),
        ToolTask(id="r2", type="python_exec", params={"script_path": "b.py"}),
    ]
    added = fill_script_dependencies(tasks)
    assert ("r", "w") in added
    assert ("r2", "w2") in added
    assert "w" in tasks[1].depends_on
    assert "w2" in tasks[3].depends_on


def test_fill_skips_when_already_dependent_or_not_preceding():
    # 已显式依赖 → 不重复补
    tasks = [
        ToolTask(id="t1", type="write_file", params={"path": "bmi.py"}),
        ToolTask(id="t2", type="python_exec", params={"script_path": "bmi.py"}, depends_on=["t1"]),
    ]
    assert fill_script_dependencies(tasks) == []
    assert tasks[1].depends_on == ["t1"]

    # 间接依赖 → 不重复补
    tasks = [
        ToolTask(id="t1", type="write_file", params={"path": "bmi.py"}),
        ToolTask(id="t2", type="read_text_file", params={"path": "bmi.py"}, depends_on=["t1"]),
        ToolTask(id="t3", type="python_exec", params={"script_path": "bmi.py"}, depends_on=["t2"]),
    ]
    assert fill_script_dependencies(tasks) == []
    assert tasks[2].depends_on == ["t2"]

    # 写入任务排在运行之后 → 不补（不会引入环）
    tasks = [
        ToolTask(id="t1", type="python_exec", params={"script_path": "bmi.py"}),
        ToolTask(id="t2", type="write_file", params={"path": "bmi.py"}),
    ]
    assert fill_script_dependencies(tasks) == []
    assert tasks[0].depends_on == []


def test_fill_skips_placeholder_paths_and_unrelated_tools():
    tasks = [
        ToolTask(id="t1", type="write_file", params={"path": "${user_input.name}"}),
        ToolTask(id="t2", type="python_exec", params={"script_path": "bmi.py"}),
        ToolTask(id="t3", type="python_exec", params={"script_path": "${t1.data.path}"}),
    ]
    assert fill_script_dependencies(tasks) == []
    assert all(not t.depends_on for t in tasks)


@pytest.mark.asyncio
async def test_dag_runs_write_before_python_exec(monkeypatch):
    """补完依赖后，先写的任务结束前不会启动运行任务。"""
    la = LearningAgent()
    order = []

    async def fake_execute(tool_type, params, emit, **kwargs):
        if tool_type == "write_file":
            await asyncio.sleep(0.05)
            order.append("write")
            return ToolResult(success=True, data={"path": params.get("path")})
        order.append("run")
        return ToolResult(success=True, data={"stdout": "ok"})

    monkeypatch.setattr(la, "execute_tool", fake_execute)
    tasks = [
        ToolTask(id="t1", type="write_file", params={"path": "bmi.py"}),
        ToolTask(id="t2", type="python_exec", params={"script_path": "bmi.py"}),
    ]
    fill_script_dependencies(tasks)
    results = await la.execute_dag(tasks)
    assert order == ["write", "run"]
    assert results["t2"].success is True


# ===== T2: python_exec 注入 WORKSPACE_DIR =====

def test_build_env_exposes_workspace_dir_without_secrets(monkeypatch):
    from llm_chat_skill.tools.python_exec import _build_env, _workspace_dir

    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-should-not-leak")
    env = _build_env()
    assert env["WORKSPACE_DIR"] == str(_workspace_dir())
    assert "OPENAI_API_KEY" not in env
    assert "sk-fake-should-not-leak" not in str(env.values())


@pytest.mark.asyncio
async def test_python_exec_can_read_workspace_dir_from_env():
    from llm_chat_skill.tools.python_exec import PythonExecTool, _workspace_dir

    res = await PythonExecTool().execute(
        code="import os\nprint(os.environ.get('WORKSPACE_DIR', ''))"
    )
    assert res.success is True
    assert str(_workspace_dir()) in res.data["stdout"]


def test_prompt_tells_python_exec_to_use_workspace_dir():
    from llm_chat_skill.agents.prompts import PLAN_RULES

    assert "WORKSPACE_DIR" in PLAN_RULES
    assert "临时沙箱" in PLAN_RULES


# ===== T3: 带新参数的纠正不是 retry =====

def test_l1_retry_definition_excludes_new_parameter_corrections():
    from llm_chat_skill.core.intents.intent_labels import (
        build_definitions_block,
        build_system_prompt,
    )

    block = build_definitions_block()
    assert "1.8 米 80 公斤" in block
    assert "不是 retry" in block
    from llm_chat_skill.core.intents.intent_labels import INTENT_RULES, IntentLabel
    assert INTENT_RULES[IntentLabel.RETRY] in build_system_prompt()
    assert "1.8 米 80 公斤" not in build_system_prompt()


def test_plan_rules_replan_on_new_parameters():
    from llm_chat_skill.agents.prompts import PLAN_RULES

    assert "按新参数重新规划" in PLAN_RULES
    assert "这不是重试" in PLAN_RULES


def test_l1_prompt_distinguishes_verbatim_output_from_retry():
    """「请原样输出图片上的文字」是要求输出格式，不是 retry（图片复测回归）。"""
    from llm_chat_skill.core.intents.intent_labels import build_definitions_block

    block = build_definitions_block()
    assert "原样输出" in block
    assert "要求输出格式" in block


# ===== T4: 无图片附件时直接请用户上传 =====

def test_plan_rules_forbid_scanning_when_image_missing():
    from llm_chat_skill.agents.prompts import PLAN_RULES

    assert "没有附带图片" in PLAN_RULES
    assert "直接说明没收到图片并请用户上传" in PLAN_RULES
    assert "全盘搜图片文件" in PLAN_RULES


# ===== 复测新发现：交付物校验的两类误报 =====

def test_deliverable_check_ignores_deleted_file_report(tmp_path):
    """报告「已成功删除」的文件不存在是预期，不是漏生成（E4 复测）。"""
    from llm_chat_skill.core.runtime.deliverable_check import check_answer

    ans = (
        "已删除。\n"
        r"- 文件 `D:\pythonProject\llm_chat_skill\memory\workspace\probe_r3_del.txt` 已成功删除"
    )
    ck = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert ck.missing == []
    assert ck.stale == []


def test_deliverable_check_ignores_placeholder_examples(tmp_path):
    """举例里的占位路径（`D:\\...\\xxx.png`）不是交付物（F3 复测）。"""
    from llm_chat_skill.core.runtime.deliverable_check import check_answer

    ans = r"麻烦补充其中一种：2. **告诉我图片路径**，例如 `D:\...\xxx.png`"
    ck = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert ck.missing == []
    assert ck.stale == []


def test_deliverable_check_still_flags_real_missing_deliverable(tmp_path):
    """真实声称生成的缺失文件仍要被标出（守卫不能失效）。"""
    from llm_chat_skill.core.runtime.deliverable_check import check_answer

    ans = r"成片已生成：`D:\pythonProject\llm_chat_skill\memory\workspace\成片.mp4`"
    ck = check_answer(ans, workspace_root=tmp_path, session_artifacts=[])
    assert ck.missing


def test_plan_rules_warn_against_exec_compile_for_reuse():
    """复用已存脚本时提示别用 exec/compile/importlib（G3 复测）。"""
    from llm_chat_skill.agents.prompts import PLAN_RULES

    assert "read_file" in PLAN_RULES
    assert "把新参数写进代码重新计算" in PLAN_RULES
    assert "exec" in PLAN_RULES and "importlib" in PLAN_RULES
