"""工具提示、长历史和委派预算回归。"""
from types import SimpleNamespace

import pytest

from llm_chat_skill.agents.history_excerpt import history_lines
from llm_chat_skill.agents.manager import ManagerAgent
from llm_chat_skill.core.intents.intent_labels import IntentLabel
from llm_chat_skill.core.intents.llm_judge import IntentDecision
from llm_chat_skill.core.subagents.agentkit.sources import ContextBuilder
from llm_chat_skill.agents.manager_shared import _plan_allowed_tools
from llm_chat_skill.core.runtime.budget_tree import BudgetNode
from llm_chat_skill.core.subagents import SubAgentPool


def test_tool_details_keep_schema_and_respect_scope(monkeypatch):
    param = SimpleNamespace(name="path", required=True, type="string")
    schemas = [SimpleNamespace(name=n, params=[param], description=d) for n, d in (
        ("read_file", "读取内容"), ("video_probe", "视频检测"), ("custom", "自定义用途")
    )]
    hub = SimpleNamespace(schemas=lambda: schemas)
    monkeypatch.setattr("llm_chat_skill.tools.hub.get_tool_hub", lambda: hub)
    manager = ManagerAgent()
    stable = manager._tool_signatures()
    assert "video_probe(path:str)" in stable and "自定义用途" in stable
    assert "视频检测" not in stable
    details = manager._tool_signatures(descriptions_for="读取文件")
    assert "读取内容" in details and "视频检测" not in details
    assert "视频检测" in manager._tool_signatures(descriptions_for="继续")
    scope = _plan_allowed_tools.set(("read_file",))
    try:
        assert "video_probe" not in manager._tool_signatures()
        assert not manager._tool_signatures(descriptions_for="视频")
    finally:
        _plan_allowed_tools.reset(scope)


def test_history_size_and_recall():
    window = [{"role": "user" if i % 2 == 0 else "assistant",
               "content": "前" * 140 + f"代号青柠{i}" + "末" * 140} for i in range(20)]
    short = list(history_lines(window, "算一算成本", 400))
    full = list(history_lines(window, "最初说过什么", 400))
    assert sum(map(len, short)) < 0.6 * sum(map(len, full))
    assert short[-4:] == full[-4:]
    assert "代号青柠0" in full[0] and short[0].endswith("末")
    assert list(history_lines(window, "代号青柠的安排", 400)) == full
    assert list(history_lines(window, "梳理", 400, summary=True)) == full


@pytest.mark.parametrize("quota,expected", [(100, [49, 49]), (32, [15, 15]),
                                             (31, [15, 15]), (30, [15, 15]), (14, [0, 0])])
def test_delegation_keeps_parent_steps_without_starving_children(monkeypatch, quota, expected):
    pool = SubAgentPool.__new__(SubAgentPool)
    pool.max_steps = 120
    monkeypatch.setattr(pool, "_min_child_steps", lambda: 15)
    node = BudgetNode(quota=quota)
    grants = [pool._reserve_child_steps(node, str(i), 2-i) for i in range(2)]
    assert grants == expected
    assert node.remaining() == quota - sum(grants)
    for i, grant in enumerate(grants):
        if grant:
            node.open_child(str(i), grant).close()
    assert node.remaining() == quota


def test_negative_tool_constraints_do_not_trigger_extra_plan():
    manager = ManagerAgent()
    decision = IntentDecision(label=IntentLabel.TASK, confidence=0.95, slots={"mode": "text"})
    text = "核算18人每人35元，不要联网，不要生成或写入任何文件，直接返回金额。"
    assert manager._direct_text_plan(text, decision)
    assert manager._direct_text_plan("计算金额，不要联网或生成文件。", decision)
    for action in ("读取附件", "生成文件", "导出表格", "保存文件", "调用工具"):
        assert manager._direct_text_plan(text + action, decision) is None


def test_child_does_not_load_catalog_twice(monkeypatch):
    builder = ContextBuilder()
    def unexpected(*args):
        pytest.fail("planner already supplies these blocks")
    monkeypatch.setattr(builder, "_tool_block", unexpected)
    monkeypatch.setattr(builder, "_workspace_block", unexpected)
    bundle = builder.build(goal="计算", planner_supplies_catalog=True)
    assert not {"tool", "workspace"}.intersection(b.source for b in bundle.blocks)
