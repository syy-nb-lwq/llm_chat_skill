"""规划提示词的**分层**约束（性能相关，不是文案相关）。

背景：system prompt 里一旦混入逐轮变化的内容（工作区清单 / 工具健康度 /
按 query 召回的技能详情），服务端的上下文缓存就整段失效，每轮白付
3s 左右的 prefill（实测 7k 字符的规划提示词，plan 阶段 p50 7.6s）。

这几条测试守的是**结构**：
- system prompt 逐轮字节相同；
- 易变块在 user prompt 末尾，不在 system 里。
"""
import pytest

from llm_chat_skill.agents.manager import ManagerAgent
from llm_chat_skill.agents.manager_shared import _current_planning_input
from llm_chat_skill.agents.prompts import build_plan_tail


class _Skill:
    def __init__(self, name, capability="", method=""):
        self.name = name
        self.version = "1.0.0"
        self.capability = capability
        self.method = method
        self.steps = []


class _Store:
    def __init__(self, skills):
        self._skills = skills

    def list_all(self):
        return list(self._skills)

    def match(self, query, k):
        # 召回结果随 query 变 —— 正好用来验证"详情不进 system"
        return [s for s in self._skills if query and query in s.name][:k]


def _mgr(monkeypatch, skills):
    mgr = ManagerAgent.__new__(ManagerAgent)
    mgr.skill_store = _Store(skills)
    from llm_chat_skill.infra.logger import get_logger

    mgr.logger = get_logger()
    return mgr


def test_system_prompt_ignores_current_query(monkeypatch):
    """同一份工具/技能，换 query 也不能改变 system prompt 一个字节。"""
    mgr = _mgr(monkeypatch, [
        _Skill("daily_report", "整理日报", "按三段输出"),
        _Skill("video_script", "写视频脚本", "分镜+台词"),
    ])

    token = _current_planning_input.set("帮我写日报")
    try:
        first = mgr.system_prompt()
    finally:
        _current_planning_input.reset(token)

    token = _current_planning_input.set("写个视频脚本")
    try:
        second = mgr.system_prompt()
    finally:
        _current_planning_input.reset(token)

    assert first == second


def test_system_prompt_excludes_volatile_blocks(monkeypatch):
    """工作区清单 / 工具健康度 / 技能详情都不许进 system。"""
    mgr = _mgr(monkeypatch, [_Skill("daily_report", "整理日报", "按三段输出")])
    token = _current_planning_input.set("daily_report")
    try:
        system = mgr.system_prompt()
        tail = mgr._plan_tail()
    finally:
        _current_planning_input.reset(token)

    for volatile in ("你能访问的文件", "工具健康度", "与本次任务相关"):
        assert volatile not in system, f"易变块「{volatile}」不该出现在 system prompt"

    # 目录必须在 system（它是稳定的），详情在尾部
    assert "daily_report" in system
    assert "按三段输出" in tail


def test_tail_carries_workspace(monkeypatch):
    """工作区清单从 system 移到了尾部 —— 信息不能丢。"""
    mgr = _mgr(monkeypatch, [])
    monkeypatch.setattr(
        "llm_chat_skill.agents.manager_planning.workspace_block", lambda: "## 你能访问的文件\n- a.md"
    )
    monkeypatch.setattr(
        "llm_chat_skill.agents.manager_planning.health_block", lambda: "（工具健康度略）"
    )
    tail = mgr._plan_tail()
    assert "你能访问的文件" in tail
    assert "工具健康度略" in tail
    assert tail.startswith("【本轮参考 · 会随轮次变化】")


def test_build_plan_tail_empty_when_nothing():
    """三块都空时不要吐一个空标题。"""
    assert build_plan_tail() == ""


def test_tail_order_prefers_skill_detail():
    """方法详情排最前：它最影响"怎么做"，文件清单只是参考。"""
    tail = build_plan_tail(skill_detail="### s1\n方法: 一二三", workspace="W", health="H")
    assert tail.index("方法: 一二三") < tail.index("W") < tail.index("H")


def test_system_prompt_survives_workspace_failure(monkeypatch):
    """工作区扫描炸了也不能影响 system prompt（它压根不该被调用）。"""

    def boom():
        raise AssertionError("system prompt 不该去扫工作区")

    monkeypatch.setattr("llm_chat_skill.agents.manager_planning.workspace_block", boom)
    mgr = _mgr(monkeypatch, [])
    assert len(mgr.system_prompt()) > 0


@pytest.mark.parametrize("prompt_key", ["depends_on", "${t1.data.results[0].url}", "绝对不要写"])
def test_static_prompt_keeps_placeholder_lessons(monkeypatch, prompt_key):
    """瘦身不能把踩过坑的规则删掉。"""
    mgr = _mgr(monkeypatch, [])
    assert prompt_key in mgr.system_prompt()
