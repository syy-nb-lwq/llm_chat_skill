"""确认即执行 —— 用户说"好的/按你说的来"时，agent 要动手，不要再问。

实机事故（2026-12-04 15:54 / 15:56）：
- 用户说"好的"（确认剧本）→ L1 判 chitchat，0 个工具，agent 又问了 3 个问题；
- 用户说"按你说的来"→ 同样 0 个工具，agent 反而说"提交没有拿到返回数据"
  （那一轮其实**一次工具都没调**）。

这套东西要满足三条，缺一条就等于没做：
1. 认得出确认短语（且只认短促的确认句，别把"好的我去查别的东西"也当确认）；
2. 知道上一轮确实留了个"待确认的方案"（没有就别接管）；
3. 上一轮方案在**回答结尾** —— 上下文裁剪只留头部 400 字会把结尾裁掉，
   所以裁剪要改成"头 + 尾"。
"""
import pytest

from llm_chat_skill.agents.confirm import (
    clip_head_tail,
    confirm_resumes_pending,
    looks_like_confirm,
    pending_action_from_context,
)


# ===== 1. 确认短语识别 =====


def test_common_confirm_phrases_are_recognized():
    for text in ["好的", "行", "可以", "没问题", "按你说的来", "开始吧", "继续", "确认", "通过"]:
        assert looks_like_confirm(text), text


def test_normal_questions_are_not_confirm():
    for text in ["我有个新问题", "这段代码为什么报错", "帮我看下这个报错"]:
        assert not looks_like_confirm(text), text


def test_long_sentence_is_not_confirm():
    """带具体内容的长句不是确认 —— 它是新的指令。"""
    assert not looks_like_confirm("好的，我另外还想让你帮我查一下监管要求")


def test_punctuation_and_particles_are_tolerated():
    assert looks_like_confirm("好的。")
    assert looks_like_confirm("行吧")
    assert looks_like_confirm("可以啦")


def test_empty_is_not_confirm():
    assert not looks_like_confirm("")
    assert not looks_like_confirm("   ")


# ===== 2. 上一轮有没有"待确认方案" =====


class _Msg:
    def __init__(self, role, content):
        self.role = role
        self.content = content


class _Ctx:
    def __init__(self, messages):
        self.messages = messages


def test_pending_action_detected_from_previous_answer():
    """上一轮结尾说了"你回我就开工" → 这是待确认方案。"""
    ctx = _Ctx([
        _Msg("user", "给我写个分镜剧本"),
        _Msg("assistant", "剧本写好了。你回复\"通过\"，我就按 01→09 逐段生成视频。"),
    ])
    pending = pending_action_from_context(ctx)
    assert pending is not None
    assert "逐段生成视频" in pending["summary"]


def test_no_pending_action_when_previous_answer_is_plain():
    """普通闲聊不该被当成待确认方案。"""
    ctx = _Ctx([
        _Msg("user", "你好"),
        _Msg("assistant", "你好，有什么可以帮你的？"),
    ])
    assert pending_action_from_context(ctx) is None


def test_pending_action_none_without_context():
    assert pending_action_from_context(None) is None


def test_confirm_resumes_pending_requires_pending_action():
    """没有待确认方案时，"好的"不能被劫持成执行指令。"""
    assert not confirm_resumes_pending("好的", pending_action=None)
    pending = {"summary": "生成第 01 段", "tool_tasks": []}
    assert confirm_resumes_pending("按你说的来", pending_action=pending)


def test_confirm_resumes_pending_needs_confirm_phrase():
    pending = {"summary": "生成第 01 段", "tool_tasks": []}
    assert not confirm_resumes_pending("我有个新问题", pending_action=pending)


# ===== 3. 上下文裁剪要留结尾 =====


def test_clip_keeps_tail_of_long_message():
    """方案在结尾 —— 裁掉结尾就等于把方案丢了。"""
    text = "前面是铺垫。" * 200 + "结尾是：请回复通过，我就开始生成。"
    clipped = clip_head_tail(text, 200)
    assert len(clipped) <= 200 + 20
    assert "开始生成" in clipped
    assert "前面是铺垫" in clipped


def test_clip_short_message_unchanged():
    assert clip_head_tail("短消息", 200) == "短消息"


@pytest.mark.parametrize("size", [100, 400, 1000])
def test_clip_never_exceeds_limit(size):
    text = "x" * 10000
    assert len(clip_head_tail(text, size)) <= size + 20


# ===== 4. Manager 路由：确认短语要走到 L2，而不是 chitchat 直答 =====


@pytest.mark.asyncio
async def test_manager_routes_confirm_to_planning(monkeypatch):
    """"按你说的来"不能被 L1 判成闲聊 → 0 工具 → 又问一遍。"""
    from llm_chat_skill.agents.manager import ManagerAgent

    calls = {"l1": 0, "llm_plan": 0}

    async def _fake_l1(self, user_input, context=None):
        calls["l1"] += 1
        return None, None

    async def _fake_plan(self, user_input, context=None, **kwargs):
        calls["llm_plan"] += 1
        assert "确认" in (kwargs.get("constraint_block") or "")
        from llm_chat_skill.agents.manager_types import IntentType, PlanResult

        return PlanResult(
            intent=IntentType.TASK,
            intent_detail="按上一轮方案执行",
            selected_skill=None,
            tool_tasks=[{"type": "python_exec", "params": {"code": "print(1)"}}],
            intent_layer="L2",
        )

    monkeypatch.setattr("llm_chat_skill.agents.manager.ManagerAgent._l1_plan", _fake_l1)
    monkeypatch.setattr("llm_chat_skill.agents.manager.ManagerAgent._llm_plan", _fake_plan)

    ctx = _Ctx([
        _Msg("user", "先写剧本再生成视频"),
        _Msg("assistant", "剧本已写好。你回复\"通过\"，我就按 01→09 逐段生成视频。"),
    ])
    plan = await ManagerAgent().plan("按你说的来", ctx)
    assert calls["llm_plan"] == 1
    assert calls["l1"] == 0, "确认轮不该再走 L1 闲聊判定"
    assert len(plan.tool_tasks) == 1


@pytest.mark.asyncio
async def test_manager_does_not_hijack_plain_chitchat(monkeypatch):
    """没有待确认方案时，"好的"仍然走原路径（不能劫持闲聊）。"""
    from llm_chat_skill.agents.manager import ManagerAgent

    async def _fake_l1(self, user_input, context=None):
        from llm_chat_skill.core.intents.llm_judge import IntentDecision
        from llm_chat_skill.core.intents.intent_labels import IntentLabel
        from llm_chat_skill.agents.manager_types import IntentType, PlanResult

        return (
            IntentDecision(IntentLabel.CHITCHAT, 0.95, "闲聊"),
            PlanResult(
                intent=IntentType.CHITCHAT,
                intent_detail="闲聊",
                selected_skill=None,
                tool_tasks=[],
                intent_layer="L1",
            ),
        )

    monkeypatch.setattr("llm_chat_skill.agents.manager.ManagerAgent._l1_plan", _fake_l1)
    ctx = _Ctx([
        _Msg("user", "你好"),
        _Msg("assistant", "你好，有什么可以帮你的？"),
    ])
    plan = await ManagerAgent().plan("好的", ctx)
    assert plan.tool_tasks == []
