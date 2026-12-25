"""模型用量计量，不访问外部网络。"""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace as Box
from unittest.mock import AsyncMock, Mock

import pytest

from llm_chat_skill.infra.token_usage import ModelCall, background_task, track_turn_usage, usage_snapshot


@pytest.mark.asyncio
async def test_usage_isolated_across_turns_and_parallel_calls():
    @track_turn_usage
    async def run(agent, prompt):
        async def child():
            await asyncio.sleep(0)
            ModelCall([]).finish(usage={"prompt_tokens": prompt, "completion_tokens": 5})

        await asyncio.gather(child(), child(), background_task(child()))
        return usage_snapshot()

    small, large = await asyncio.gather(run(Box(), 1), run(Box(), 8))
    assert (small["total_tokens"], large["total_tokens"]) == (12, 26)
    assert small["source"] == "reported" and large["calls"] == 2
    assert usage_snapshot() is None


@pytest.mark.asyncio
async def test_openai_stream_usage_only_chunk_and_non_stream_added_once():
    from llm_chat_skill.infra.providers.openai import OpenAIProvider

    async def chunks():
        yield Box(choices=[Box(delta=Box(content="答"), finish_reason=None)], usage=None)
        yield Box(usage=Box(prompt_tokens=11, completion_tokens=5, total_tokens=16), choices=[])

    create = AsyncMock(side_effect=[
        Box(choices=[Box(message=Box(content="plan"))], usage=Box(prompt_tokens=13, completion_tokens=7)),
        chunks(),
    ])
    provider = OpenAIProvider.__new__(OpenAIProvider)
    provider.default_model = "test"
    provider.client = Box(chat=Box(completions=Box(create=create)))

    @track_turn_usage
    async def run(agent):
        assert await provider.chat([]) == "plan"
        assert [c.content async for c in provider.chat_stream([])] == ["答"]
        return usage_snapshot()

    usage = await run(Box())
    assert create.await_args.kwargs["stream_options"]["include_usage"]
    assert usage["input_tokens"] == 24 and usage["output_tokens"] == 12
    assert usage["total_tokens"] == 36 and usage["source"] == "reported"


@pytest.mark.asyncio
async def test_anthropic_stream_cache_and_cumulative_output():
    from llm_chat_skill.infra.providers.anthropic import AnthropicProvider

    async def chunks():
        yield Box(type="message_start", message=Box(usage=Box(
            input_tokens=7, cache_read_input_tokens=12, cache_creation_input_tokens=4, output_tokens=1,
        )))
        yield Box(type="content_block_delta", delta=Box(type="text_delta", text="hello"))
        yield Box(type="message_delta", usage=Box(output_tokens=2))
        yield Box(type="message_delta", usage=Box(output_tokens=6))
        yield Box(type="message_stop")

    @asynccontextmanager
    async def stream(**kwargs):
        yield chunks()

    provider = AnthropicProvider.__new__(AnthropicProvider)
    provider.default_model = "test"
    provider.max_tokens = 100
    provider.client = Box(messages=Box(stream=stream))

    @track_turn_usage
    async def run(agent):
        assert "".join([c.content async for c in provider.chat_stream([])]) == "hello"
        return usage_snapshot()

    usage = await run(Box())
    assert usage["input_tokens"] == 23 and usage["output_tokens"] == 6
    assert usage["total_tokens"] == 29 and usage["source"] == "reported"


@pytest.mark.asyncio
async def test_ollama_estimate_and_interrupted_request_are_distinct():
    @track_turn_usage
    async def run(agent):
        assert usage_snapshot()["source"] == "none"
        ModelCall([]).finish(usage={"prompt_eval_count": 17, "eval_count": 3})
        assert usage_snapshot()["total_tokens"] == 20
        ModelCall([{"content": [{"type": "image_url", "image_url": "x" * 2048}]}]).finish("你好")
        assert usage_snapshot()["source"] == "mixed"
        assert usage_snapshot()["total_tokens"] == 26
        ModelCall([{"content": "failed"}])
        assert usage_snapshot()["source"] == "partial"
        assert usage_snapshot()["incomplete_calls"] == 1

    await run(Box())


@pytest.mark.asyncio
async def test_usage_final_event_matches_reloaded_message(monkeypatch, session_db_store):
    from llm_chat_skill.agents.manager_types import IntentType, PlanResult
    from llm_chat_skill.api.routes.sessions import _message_payload
    from llm_chat_skill.core.runtime.agent import Agent

    agent = Agent(session_id="s-meter", persist_session=True)

    async def plan(*args, **kwargs):
        ModelCall([]).finish(usage={"prompt_tokens": 10, "completion_tokens": 2})
        return PlanResult(intent=IntentType.TASK)

    async def answer(*args, **kwargs):
        ModelCall([]).finish(usage={"prompt_tokens": 20, "completion_tokens": 4})
        return "答复"

    monkeypatch.setattr(agent.manager, "plan", plan)
    monkeypatch.setattr(agent, "_stream_answer", answer)
    monkeypatch.setattr(agent, "_persist_turn", Mock())
    events = []
    assert await agent.handle("问题", lambda k, p: events.append((k, p))) == "答复"
    assert events[-1][0] == "message_final"
    usage = events[-1][1]["usage"]
    assert usage["total_tokens"] == 36 and usage["calls"] == 2
    session_db_store.close()
    user, reply = session_db_store.get_messages("s-meter")
    assert user.usage is None
    assert usage == _message_payload(reply)["usage"] == agent.last_usage
    assert usage == session_db_store.get_recent_messages("s-meter")[-1].usage


@pytest.mark.asyncio
async def test_incompatible_stream_option_retries_only_before_first_chunk():
    import httpx
    from openai import BadRequestError
    from llm_chat_skill.infra.providers.openai import OpenAIProvider

    async def chunks():
        yield Box(choices=[Box(delta=Box(content="回答"), finish_reason=None)], usage=None)

    request = httpx.Request("POST", "http://localhost/test")
    error = BadRequestError(
        "unknown stream_options", response=httpx.Response(400, request=request), body=None,
    )
    create = AsyncMock(side_effect=[error, chunks()])
    provider = OpenAIProvider.__new__(OpenAIProvider)
    provider.default_model = "test"
    provider.client = Box(chat=Box(completions=Box(create=create)))

    @track_turn_usage
    async def run(agent):
        assert [c.content async for c in provider.chat_stream([{"content": "测试"}])] == ["回答"]
        return usage_snapshot()

    usage = await run(Box())
    assert create.await_count == 2
    assert "stream_options" not in create.await_args.kwargs
    assert usage["source"] == "estimated" and usage["estimated_calls"] == 1
    assert usage["output_tokens"] == 2


@pytest.mark.asyncio
async def test_save_failure_is_visible_on_terminal_event(monkeypatch):
    from llm_chat_skill.agents.manager_types import IntentType, PlanResult
    from llm_chat_skill.core.runtime.agent import Agent

    agent = Agent(session_id="s-unsaved", persist_session=True)
    monkeypatch.setattr(agent.manager, "plan", AsyncMock(return_value=PlanResult(intent=IntentType.TASK)))
    monkeypatch.setattr(agent, "_stream_answer", AsyncMock(return_value="完成"))
    monkeypatch.setattr(agent, "_persist_turn", Mock())
    monkeypatch.setattr(agent._session_store, "append_message", Mock(side_effect=OSError("full")))
    events = []
    await agent.handle("问题", lambda k, p: events.append((k, p)))
    assert events[-1][0] == "message_final"
    assert events[-1][1]["saved"] is False
    assert events[-1][1]["usage"]["source"] == "none"


def test_download_links_survive_history_restore(session_db_store):
    from llm_chat_skill.api.routes.sessions import _message_payload

    items = [{"name": "销售额.csv", "path": "output/销售额.csv", "size": 55}]
    session_db_store.append_message("report", "assistant", "已生成", artifacts=items)
    session_db_store.close()
    row = session_db_store.get_recent_messages("report")[-1]
    assert _message_payload(row)["artifacts"] == items
    assert session_db_store.get_messages("report")[-1].to_dict()["artifacts"] == items
