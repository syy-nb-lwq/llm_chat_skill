"""规划改为流式 + 边生成边解析（`BaseAgent.think_json_stream`）。

守三件事：
1. 根对象一闭合就停读（不再等模型后面的废话）；
2. JSON 尾部截断时救回完整任务，不整段重试；
3. 流式出问题能退回普通调用，规划不会因此不可用。
"""
import json
from typing import Any, Dict, List

import pytest

from llm_chat_skill.core.runtime.agent_base import BaseAgent


class _FakeBase(BaseAgent):
    name = "Fake"

    def __init__(self, chunks: List[str]):
        self._chunks = chunks
        self.consumed = 0
        self.closed = False
        super().__init__()

    def system_prompt(self) -> str:
        return "system"

    async def _stream(self, messages):
        try:
            for c in self._chunks:
                self.consumed += 1
                yield c
        finally:
            self.closed = True


class _FakeLLM:
    def __init__(self, agent):
        self._agent = agent

    async def chat(self, messages, **kw):
        if kw.get("stream"):
            return self._agent._stream(messages)
        return "{}"

    async def chat_with_retry(self, messages, **kw):
        return "{}"


def _agent(chunks):
    agent = _FakeBase(chunks)
    agent.llm = _FakeLLM(agent)
    from llm_chat_skill.infra.logger import get_logger

    agent.logger = get_logger()
    return agent


SCHEMA = {"type": "object", "required": ["tool_tasks"], "properties": {}}


async def test_returns_parsed_object():
    payload = {"plan_detail": "查天气", "tool_tasks": [{"type": "t", "params": {}}]}
    text = json.dumps(payload, ensure_ascii=False)
    agent = _agent([text[i:i + 6] for i in range(0, len(text), 6)])
    assert await agent.think_json_stream("hi", SCHEMA) == payload


async def test_stops_reading_once_object_closes():
    """闭合之后别再读 —— 模型常在 JSON 后面再补一句解释。"""
    body = '{"tool_tasks": [{"type": "t", "params": {}}]}'
    tail = ["多余的话"] * 50
    agent = _agent([body] + tail)
    await agent.think_json_stream("hi", SCHEMA)
    assert agent.consumed == 1, f"闭合后还读了 {agent.consumed - 1} 片"
    assert agent.closed is True, "提前结束时必须把上游生成器关掉"


async def test_salvages_truncated_plan():
    chunks = [
        '{"plan_detail": "两步", "tool_tasks": [',
        '{"id": "t1", "type": "web_search", "params": {"query": "a"}},',
        '{"id": "t2", "type": "web_fetch", "params": {"url": "${t1.da',
    ]
    agent = _agent(chunks)
    got = await agent.think_json_stream("hi", SCHEMA)
    assert [t["id"] for t in got["tool_tasks"]] == ["t1"]


async def test_raises_when_nothing_usable():
    agent = _agent(['{"tool_tasks": [{"id": "t1", "ty'])
    with pytest.raises(ValueError):
        await agent.think_json_stream("hi", SCHEMA)


async def test_on_task_fires_per_completed_task():
    seen: List[Dict[str, Any]] = []
    chunks = [
        '{"tool_tasks": [{"type": "a", "params": {}},',
        '{"type": "b", "params": {}}]}',
    ]
    agent = _agent(chunks)
    await agent.think_json_stream("hi", SCHEMA, on_task=seen.append)
    assert [t["type"] for t in seen] == ["a", "b"]


async def test_manager_falls_back_to_non_stream(monkeypatch):
    """流式解析失败 → 退回普通调用，规划不能因此不可用。"""
    from llm_chat_skill.agents.manager import ManagerAgent

    mgr = ManagerAgent.__new__(ManagerAgent)
    from llm_chat_skill.infra.logger import get_logger

    mgr.logger = get_logger()

    async def boom(*a, **kw):
        raise ValueError("流式挂了")

    async def plain(prompt, schema, **kw):
        return {"tool_tasks": []}

    monkeypatch.setattr(mgr, "think_json_stream", boom)
    monkeypatch.setattr(mgr, "think_json", plain)
    from llm_chat_skill.infra.config import config

    monkeypatch.setattr(config, "planner_stream_enabled", True)

    assert await mgr._think_plan_json("p", SCHEMA) == {"tool_tasks": []}


async def test_manager_uses_stream_when_enabled(monkeypatch):
    from llm_chat_skill.agents.manager import ManagerAgent

    mgr = ManagerAgent.__new__(ManagerAgent)
    from llm_chat_skill.infra.logger import get_logger

    mgr.logger = get_logger()
    called = {}

    async def stream(prompt, schema, **kw):
        called["stream"] = True
        return {"tool_tasks": [{"type": "t", "params": {}}]}

    monkeypatch.setattr(mgr, "think_json_stream", stream)
    from llm_chat_skill.infra.config import config

    monkeypatch.setattr(config, "planner_stream_enabled", True)

    out = await mgr._think_plan_json("p", SCHEMA)
    assert called.get("stream") is True
    assert out["tool_tasks"][0]["type"] == "t"


async def test_metered_plan_reads_trailing_usage_after_json():
    from types import SimpleNamespace
    from llm_chat_skill.infra.token_usage import track_turn_usage, ModelCall, usage_snapshot

    agent = _agent([])

    async def source(messages):
        call = ModelCall(messages)
        yield '{"tool_tasks":[]}'
        call.finish(usage={"prompt_tokens": 9, "completion_tokens": 3})

    agent._stream = source

    @track_turn_usage
    async def run(host):
        assert await agent.think_json_stream("hi", SCHEMA) == {"tool_tasks": []}
        assert usage_snapshot()["source"] == "reported"
        assert usage_snapshot()["total_tokens"] == 12

    await run(SimpleNamespace())
