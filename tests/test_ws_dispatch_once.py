"""WebSocket 订阅只能注册一次 —— 重复注册会让同一轮对话被处理两遍。

2026-12-22 实机 bug：api/lifecycle.startup() 与 api/app.py 的 lifespan 各调了一次
register_handlers()，ALL_TOPICS 下因此有两条 dispatcher 订阅。用户问一句，
dispatcher 被触发两次，会话里落了两条用户消息、两份不同的回答。
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _all_topics_subscriptions(endpoint):
    from fastapi_websocket_pubsub import ALL_TOPICS

    subs = endpoint.notifier._topics.get(ALL_TOPICS, {})
    return {sid: list(v) for sid, v in subs.items()}


def test_register_handlers_is_idempotent():
    """重复调用只生效一次：一次 publish 只能换来一次 dispatcher 执行。"""
    from llm_chat_skill.api import websocket as wsh

    async def _drive():
        await wsh.register_handlers()
        await wsh.register_handlers()

        for subscriber_id, subscriptions in _all_topics_subscriptions(wsh.endpoint).items():
            assert len(subscriptions) == 1, (subscriber_id, len(subscriptions))

        calls = []
        original_push = wsh.push_event

        async def fake_push(client_id, event, payload):
            calls.append(event)

        wsh.push_event = fake_push
        try:
            await wsh.endpoint.publish(["ping/demo-once"], {})
        finally:
            wsh.push_event = original_push
        # 订阅只有一条 → ping 只该回一个 pong（重复订阅时这里是 2 个）
        assert calls == ["pong"], calls

    asyncio.run(_drive())


def test_app_lifespan_registers_single_subscription():
    """走一遍 app 的 lifespan，ALL_TOPICS 下仍然只有一条订阅。"""
    from fastapi.testclient import TestClient

    from llm_chat_skill.api import websocket as wsh
    from llm_chat_skill.api.app import app

    with TestClient(app):
        counts = {
            sid: len(subs)
            for sid, subs in _all_topics_subscriptions(wsh.endpoint).items()
        }
    assert list(counts.values()) == [1], counts
