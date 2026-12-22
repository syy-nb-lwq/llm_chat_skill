"""图片接线的端到端测试 —— 证明带图的消息**真的**进了 LLM 请求。

前面的用例都是单点验证（能存、能组装、上下文能带）。这里用替身 LLM
把整条链走一遍：

    前端 payload.images → WS → agent.handle(images=…) →
      ├─ 规划层（manager.plan → think_json → messages）
      └─ 回答层（orchestrator.stream → messages）

两层都必须拿到 `image_url` 段 —— 少一层，agent 就"看不见图"。
"""
import io

import pytest


def _png_bytes(color=(255, 0, 0)) -> bytes:
    from PIL import Image

    img = Image.new("RGB", (16, 16), (255, 255, 255))
    for x in range(4, 12):
        for y in range(4, 12):
            img.putpixel((x, y), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def png_path(tmp_path):
    p = tmp_path / "shot.png"
    p.write_bytes(_png_bytes())
    return str(p)


class _StubLLM:
    """记录收到的 messages。"""

    def __init__(self):
        self.calls = []

    async def chat(self, messages, **kw):
        self.calls.append({"messages": messages, "kw": kw})
        return "好的"

    async def chat_with_retry(self, messages, **kw):
        self.calls.append({"messages": messages, "kw": kw})
        return "{}"

    def stream(self, messages, **kw):
        """流式接口：返回异步迭代器（不是协程）。"""
        self.calls.append({"messages": messages, "kw": kw})

        async def _gen():
            yield "{}"

        return _gen()


def _has_image_part(messages) -> bool:
    for msg in messages or []:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def test_build_messages_makes_multimodal_content(png_path):
    """BaseAgent 的消息构建：带图 → content 变数组。"""
    from llm_chat_skill.agents.orchestrator import OrchestratorAgent

    orch = OrchestratorAgent.__new__(OrchestratorAgent)
    orch.system_prompt = lambda *a, **k: "系统"
    orch.get_soul_prompt = lambda: ""
    messages = orch._build_messages(
        "这图里是什么？", images=[{"path": png_path, "name": "shot.png"}]
    )
    assert _has_image_part(messages)
    user = [m for m in messages if m["role"] == "user"][0]
    assert user["content"][0]["type"] == "text"
    assert user["content"][0]["text"] == "这图里是什么？"


def test_build_messages_without_images_stays_plain_string():
    """没有图时行为必须和以前一模一样（content 是字符串，不是数组）。"""
    from llm_chat_skill.agents.orchestrator import OrchestratorAgent

    orch = OrchestratorAgent.__new__(OrchestratorAgent)
    orch.system_prompt = lambda *a, **k: "系统"
    orch.get_soul_prompt = lambda: ""
    messages = orch._build_messages("只有文字")
    user = [m for m in messages if m["role"] == "user"][0]
    assert isinstance(user["content"], str)


@pytest.mark.asyncio
async def test_answer_layer_passes_images(monkeypatch, png_path):
    """回答层必须带图 —— 否则用户粘的图，模型压根没看见。"""
    from llm_chat_skill.agents.orchestrator import OrchestratorAgent

    stub = _StubLLM()
    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: stub)
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: stub)
    from llm_chat_skill.infra import llm as _llm_mod

    _llm_mod._llm_client = None

    orch = OrchestratorAgent()
    stream = orch.stream(
        "这图里是什么？",
        {},
        None,
        None,
        images=[{"path": png_path, "name": "shot.png"}],
    )
    async for _ in stream:
        pass
    assert stub.calls, "回答层没有发起 LLM 调用"
    assert _has_image_part(stub.calls[0]["messages"])


@pytest.mark.asyncio
async def test_planning_layer_passes_images(monkeypatch, png_path):
    """规划层也要带图 —— 规划器要"看得见图"才知道该干什么。"""
    from llm_chat_skill.agents.manager import ManagerAgent

    stub = _StubLLM()
    # 规划层要 JSON：先给 L1 一个 task，再给 L2 一份合法计划
    responses = [
        '{"label": "task", "confidence": 0.95, "reason": "看图"}',
        '{"selected_skill": "", "tool_tasks": []}',
    ]

    async def _chat_with_retry(messages, **kw):
        stub.calls.append({"messages": messages, "kw": kw})
        return responses.pop(0) if responses else "{}"

    stub.chat_with_retry = _chat_with_retry
    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: stub)
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: stub)
    from llm_chat_skill.infra import llm as _llm_mod

    _llm_mod._llm_client = None

    await ManagerAgent().plan(
        "这图里是什么？", images=[{"path": png_path, "name": "shot.png"}]
    )
    assert stub.calls, "规划层没有发起 LLM 调用"
    assert _has_image_part(stub.calls[-1]["messages"]), "规划请求里没有图片段"


@pytest.mark.asyncio
async def test_agent_handle_forwards_images_to_context(monkeypatch, tmp_path, png_path):
    """handle(images=…) → 上下文里那条用户消息要带上图。"""
    from llm_chat_skill.core.runtime.agent import Agent

    agent = Agent.__new__(Agent)
    captured = {}

    class _Ctx:
        def __init__(self):
            self.messages = []

        def add_user_message(self, content, images=None):
            captured["content"] = content
            captured["images"] = images

        def add_system_message(self, *a, **k):
            return None

    agent.context = _Ctx()
    agent.working = None
    agent._profile_cache = None
    agent._capability_cache = None
    agent.logger = type(
        "L",
        (),
        {
            "info": lambda *a, **k: None,
            "warning": lambda *a, **k: None,
            "error": lambda *a, **k: None,
        },
    )()

    async def _begin_turn(tc):
        agent.context.add_user_message(tc.user_input, images=tc.images)

    async def _plan_turn(tc):
        from llm_chat_skill.agents.manager_types import IntentType, PlanResult

        tc.plan = PlanResult(
            intent=IntentType.TASK,
            intent_detail="看图",
            selected_skill=None,
            tool_tasks=[],
        )

    async def _noop(tc):
        return None

    agent._begin_turn = _begin_turn
    agent._make_emitter = lambda *a, **k: (lambda *a, **k: None)
    agent._install_global_emitter = lambda tc: None
    agent._plan_turn = _plan_turn
    agent._handle_quick_intents = _noop
    agent._execute_goal_loop = _noop
    agent._end_turn = _noop

    async def _synthesize(tc):
        return "好的"

    def _persist_turn(tc):
        return None

    agent._synthesize = _synthesize
    agent._persist_turn = _persist_turn
    agent._reset_clarify_state = lambda: None

    await agent.handle("看图", None, images=[{"path": png_path, "name": "shot.png"}])
    assert captured["images"], "图片没有进上下文"
    assert captured["images"][0]["path"] == png_path
