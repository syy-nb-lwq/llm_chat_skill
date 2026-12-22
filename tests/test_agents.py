"""Agent 单元测试 - mock LLM,不依赖真实 API"""
import asyncio
import json

import pytest

from llm_chat_skill.infra.llm import LLMClient


# ===== Mock LLM =====

class FakeLLM(LLMClient):
    """替换真正的 LLM,返回预设响应"""
    def __init__(self, scripted: list):
        # 不调父类 __init__(避免 OpenAI client 实例化)
        self.model = "fake"
        self.default_temperature = 0.0
        self._scripted = list(scripted)

    async def chat_with_retry(self, messages, **kw):
        if not self._scripted:
            return "{}"
        item = self._scripted.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def _complete(self, messages, temperature=None):
        return await self.chat_with_retry(messages)

    async def _stream(self, messages, temperature=None):
        for ch in "streamed":
            yield ch

    async def stream(self, messages, **kw):
        async for c in self._stream(messages):
            yield c


def _patch_llm(monkeypatch, scripted):
    fake = FakeLLM(scripted)
    # BaseAgent.__init__ 里 `from infra.llm import get_llm_client`,
    # 该名字绑定在 core.agent_base 模块里。要同时 patch 两边。
    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: fake)
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: fake)
    # 清掉可能已经缓存的实例
    from llm_chat_skill.infra import llm as _llm_mod
    _llm_mod._llm_client = None
    return fake


# ===== Manager =====

def _l1_response(label="task", confidence=0.9, reason="测试用"):
    """L1 闭集分类器的响应(架构:plan() 会先做一次 L1 判别)。"""
    return json.dumps(
        {"label": label, "confidence": confidence, "reason": reason},
        ensure_ascii=False,
    )


@pytest.mark.asyncio
async def test_manager_plan_parses_valid_json(monkeypatch):
    valid = json.dumps({
        "selected_skill": "",
        "tool_tasks": [{"type": "weather_query", "params": {"city": "厦门"}}],
    }, ensure_ascii=False)
    # L1 判别 → L2 规划(两次 LLM 调用)
    _patch_llm(monkeypatch, [_l1_response("task", 0.95), valid])

    from llm_chat_skill.agents.manager import ManagerAgent, IntentType
    m = ManagerAgent()
    # 使用更长的输入避免被闲聊检测拦截
    plan = await m.plan("帮我查一下厦门今天的天气")
    assert plan.intent == IntentType.TASK
    assert len(plan.tool_tasks) == 1
    assert plan.tool_tasks[0]["type"] == "weather_query"
    # 意图由 L1 定案,不是 L2
    assert plan.intent_layer == "L1"
    assert plan.intent_confidence == pytest.approx(0.95)


@pytest.mark.asyncio
async def test_manager_chitchat_has_no_tool_tasks(stub_intent):
    """L1 判闲聊 → 不要工具。

    (以前这里靠 L0 关键词拦截 "hi";规则已删,
    现在意图由 L1 判——测试就 stub L1。)
    """
    from llm_chat_skill.agents.manager import ManagerAgent, IntentType

    stub_intent("chitchat")
    plan = await ManagerAgent().plan("hi")
    assert plan.intent == IntentType.CHITCHAT
    assert plan.tool_tasks == []


@pytest.mark.asyncio
async def test_manager_l1_unavailable_degrades_without_tools(monkeypatch):
    """L1 叫不通 → 不能崩,也不能瞎填工具。"""
    from llm_chat_skill.agents import manager as mgr_mod
    from llm_chat_skill.agents.manager import ManagerAgent

    async def _none(self, user_input, context=None):
        return None

    monkeypatch.setattr(mgr_mod.ManagerAgent, "_l1_classify", _none)
    plan = await ManagerAgent().plan("hi")
    # 没有任何意图证据时,不应该凭空规划出工具任务
    assert plan.tool_tasks == []


# ===== Orchestrator =====

@pytest.mark.asyncio
async def test_orchestrator_stream(monkeypatch):
    _patch_llm(monkeypatch, ["ok"])
    from llm_chat_skill.agents.orchestrator import OrchestratorAgent
    o = OrchestratorAgent()
    chunks = []
    async for c in o.stream("hello", {}, None):
        chunks.append(c)
    assert chunks == ["s", "t", "r", "e", "a", "m", "e", "d"]


# ===== SkillTrainer =====

@pytest.mark.asyncio
async def test_trainer_heuristic_no_trigger():
    from llm_chat_skill.agents.skill_trainer import SkillTrainer
    t = SkillTrainer()
    ok, conf, reason = await t.detect("查厦门天气")
    assert ok is False


@pytest.mark.asyncio
async def test_trainer_extract_returns_skill(monkeypatch, tmp_path):
    from llm_chat_skill.skills.manager import reset_skill_store
    reset_skill_store()

    extract = json.dumps({
        "name": "demo",
        "method": "do it",
        "capability": "can do",
        "patterns": ["demo"],
        "tags": ["t"],
        "steps": [{"id": "s1", "name": "do", "description": "do"}],
    }, ensure_ascii=False)
    _patch_llm(monkeypatch, [
        json.dumps({"is_teaching": True, "confidence": 0.9, "reason": "ok"}),
        extract,
    ])

    # 把 user 目录指到 tmp_path
    import llm_chat_skill.skills.manager as mgr
    mgr._store = mgr.SkillStore(str(tmp_path / "skills"))

    from llm_chat_skill.agents.skill_trainer import SkillTrainer
    t = SkillTrainer()
    t.skill_store = mgr.get_skill_store(str(tmp_path / "skills"))

    ok, msg, skill = await t.teach("以后做 demo,应该这样")
    assert ok is True
    assert skill.name == "demo"
    assert skill.source == "taught"
    # 写入文件
    files = list((tmp_path / "skills" / "user").glob("demo@*.yaml"))
    assert len(files) == 1


# ===== 多轮对话 Context =====

@pytest.mark.asyncio
async def test_manager_plan_passes_context_to_llm(monkeypatch):
    """传入 context 时,LLM 收到的 messages 应包含历史 user/assistant。"""
    captured = {}

    class CapturingLLM(LLMClient):
        def __init__(self):
            self.model = "fake"
            self.default_temperature = 0.0

        async def chat_with_retry(self, messages, **kw):
            captured["messages"] = messages
            return json.dumps({"intent": "x", "tool_tasks": []}, ensure_ascii=False)

        async def _complete(self, messages, temperature=None):
            return await self.chat_with_retry(messages)

        async def _stream(self, messages, temperature=None):
            yield "ok"

        async def stream(self, messages, **kw):
            async for c in self._stream(messages):
                yield c

    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: CapturingLLM())
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: CapturingLLM())
    from llm_chat_skill.infra import llm as _l
    _l._llm_client = None

    from llm_chat_skill.agents.manager import ManagerAgent
    from llm_chat_skill.core.runtime.context import Context

    ctx = Context()
    ctx.add_user_message("第一句:我打算明天去厦门玩")
    ctx.add_assistant_message("好的,请问具体哪天走?")
    ctx.add_user_message("查一下厦门明天的天气")

    m = ManagerAgent()
    await m.plan("查一下厦门明天的天气", context=ctx)

    msgs = captured["messages"]
    assert msgs, "应捕获到 LLM messages"
    user_msgs = [x for x in msgs if x.get("role") == "user"]
    # user prompt 应包含历史对话块
    assert any("对话历史" in (m.get("content") or "") or "第一句" in (m.get("content") or "")
               for m in user_msgs), "user prompt 应拼接历史对话"


@pytest.mark.asyncio
async def test_manager_plan_without_context_keeps_old_behavior(monkeypatch):
    """不传 context 时,user prompt 以原 user_input 开头，参考块附在**末尾**。

    「原样保留输入」这条契约仍然成立；变的是易变块（工作区/技能详情/工具健康度）
    现在跟在输入后面 —— 放前面会让 system + 历史的公共前缀每轮都失效。
    """
    captured = {}

    class CapturingLLM(LLMClient):
        def __init__(self):
            self.model = "fake"
            self.default_temperature = 0.0

        async def chat_with_retry(self, messages, **kw):
            captured["messages"] = messages
            return json.dumps({"intent": "x", "tool_tasks": []}, ensure_ascii=False)

        async def _complete(self, messages, temperature=None, model=None):
            return await self.chat_with_retry(messages)

        async def _stream(self, messages, temperature=None, model=None):
            # 规划改走流式后，这里也要捕获 —— 否则 captured 里只剩 L1 的 prompt
            captured["messages"] = messages
            yield json.dumps({"intent": "x", "tool_tasks": []}, ensure_ascii=False)

        async def stream(self, messages, **kw):
            async for c in self._stream(messages):
                yield c

    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: CapturingLLM())
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: CapturingLLM())
    from llm_chat_skill.infra import llm as _l
    _l._llm_client = None

    from llm_chat_skill.agents.manager import ManagerAgent

    m = ManagerAgent()
    await m.plan("查一下厦门明天的天气")

    user_msgs = [x for x in captured["messages"] if x.get("role") == "user"]
    assert len(user_msgs) == 1
    content = user_msgs[0]["content"]
    assert content.startswith("查一下厦门明天的天气"), content[:80]
    # 易变块只能出现在末尾
    if "【本轮参考" in content:
        assert content.index("【本轮参考") > content.index("厦门")


# ===== emit 顺序(B3 修复) =====

@pytest.mark.asyncio
async def test_agent_handle_async_on_event_preserves_order(monkeypatch, stub_intent):
    """异步 on_event 时,事件必须按 emit 顺序完成(不依赖 create_task 调度顺序)。"""
    import asyncio
    from llm_chat_skill.core.runtime.agent import Agent

    # 准备 LLM 剧本
    plan_json = json.dumps({"intent": "hi", "selected_skill": "", "tool_tasks": []}, ensure_ascii=False)
    _patch_llm(monkeypatch, [plan_json])

    # 让 manager.should_answer_directly 为 True,走直答分支(最快路径,无工具)
    stub_intent("chitchat")   # 意图由 L1 判;走直答就 stub L1

    a = Agent(session_id="t")
    received: list = []

    async def slow_on_event(event, payload):
        # 模拟一个不确定完成的 async 回调
        await asyncio.sleep(0.01)
        received.append(event)

    # 至少要触发:thinking/message_delta(s) / message_final
    ans = await a.handle("hi", on_event=slow_on_event)
    assert ans  # 有返回

    # 关键断言:收到的所有 event 都在 handle() 完成前全部完成(否则 received 不应只到这里就完)
    assert "message_final" in received
    # 顺序检查:第一次出现的 event 应该是 thinking,最后一次是 message_final
    assert received[0] == "thinking"
    assert received[-1] == "message_final"


@pytest.mark.asyncio
async def test_agent_handle_drains_pending_async_on_exception(monkeypatch, stub_intent):
    """handle 异常时,pending 的异步 emit 也要被 drain(不能泄漏)"""
    from llm_chat_skill.core.runtime.agent import Agent
    from llm_chat_skill.infra.llm import LLMClient

    # 走直答路径
    stub_intent("chitchat")   # 意图由 L1 判;走直答就 stub L1

    # 写一个会在 stream 时抛错的 LLM
    class BoomLLM(LLMClient):
        def __init__(self):
            self.model = "fake"
            self.default_temperature = 0.0
        async def chat_with_retry(self, messages, **kw):
            return "ok"
        async def _complete(self, messages, temperature=None):
            return "ok"
        async def _stream(self, messages, temperature=None):
            raise RuntimeError("boom")
            yield  # 让它成 generator(实际不会跑到)
        async def stream(self, messages, **kw):
            async for c in self._stream(messages):
                yield c

    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: BoomLLM())
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: BoomLLM())
    from llm_chat_skill.infra import llm as _l
    _l._llm_client = None

    a = Agent(session_id="t")
    received: list = []

    async def on_event(event, payload):
        await asyncio.sleep(0.001)
        received.append(event)

    with pytest.raises(RuntimeError):
        await a.handle("hi", on_event=on_event)

    # 异常分支也 emit 了 error,必须被 drain
    assert "error" in received


def test_agent_chat_sync_wrapper(monkeypatch):
    from llm_chat_skill.core.runtime.agent import Agent

    async def fake_handle(self, user_input, on_event=None):
        return f"echo:{user_input}"

    monkeypatch.setattr(Agent, "handle", fake_handle)
    agent = Agent(session_id="sync")
    assert agent.chat("hello") == "echo:hello"


def test_agent_chat_sync_runs_real_handle(monkeypatch):
    """chat() 必须真正驱动异步主链路(CLI / Streamlit 入口可用)。"""
    from llm_chat_skill.core.runtime.agent import Agent

    _patch_llm(monkeypatch, ["你好呀"])  # 闲聊路径:orchestrator 直接流式输出

    agent = Agent(session_id="sync-real")
    answer = agent.chat("你好")

    assert isinstance(answer, str) and answer
    # M0-01:同步入口同样要生成四级标识
    assert agent.execution_id
    assert agent.turn_id


def test_agent_chat_sync_reuses_event_loop(monkeypatch):
    """多次同步调用必须复用同一个 event loop(否则 httpx 客户端会失效)。"""
    from llm_chat_skill.core.runtime.agent import Agent

    _patch_llm(monkeypatch, ["a", "b", "c"])

    agent = Agent(session_id="sync-loop")
    agent.chat("你好")
    agent.chat("你好")

    from llm_chat_skill.core.runtime.agent import _get_sync_loop

    assert not _get_sync_loop().is_closed()
