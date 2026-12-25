"""One ordered sender per turn. Synchronous listeners still run inline."""
import asyncio
import inspect
from collections import deque

from llm_chat_skill.core.runtime.events import EV_ERROR, EV_MESSAGE_FINAL
from llm_chat_skill.infra.errors import downgrade
from llm_chat_skill.infra.token_usage import usage_snapshot


class TurnEvents:
    def __init__(self, callback, execution_id, turn_id, *, unsaved=None):
        self.unsaved = unsaved
        self.callback = callback
        self.execution_id = execution_id
        self.turn_id = turn_id
        self._async = inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(
            getattr(callback, "__call__", None)
        )
        self._items = deque()
        self._sender = None
        self._closed = False

    def __call__(self, event, payload):
        if not self.callback or self._closed:
            return
        if event in (EV_MESSAGE_FINAL, EV_ERROR):
            self._closed = True
            usage = usage_snapshot()
            if usage is not None:
                payload = {**payload, "usage": usage}
            if self.unsaved and self.unsaved():
                payload = {**payload, "saved": False}
            if self.execution_id:
                payload = {**payload, "execution_id": self.execution_id, "turn_id": self.turn_id}
        if not self._async:
            try:
                self.callback(event, payload)
            except Exception as exc:
                downgrade(exc, where="turn_events.inline")
            return
        self._items.append((event, payload))
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._deliver(), name="turn-events")

    async def send(self, event, payload):
        # 流式增量、工具回调和委派进度在高水位等待发送。同步阶段只投递少量控制事件。
        self(event, payload)
        if len(self._items) >= 64:
            await self._sender

    async def _deliver(self):
        while self._items:
            event, payload = self._items.popleft()
            try:
                await self.callback(event, payload)
            except Exception as exc:
                downgrade(exc, where="turn_events.send")

    async def finish(self, *, cancelled=False):
        self._closed = True
        if self._sender is not None:
            if cancelled:
                self._items.clear()
                self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)


async def send_event(emit, event, payload):
    """兼容原有的同步回调及独立调用 goal_runner 的异步回调。"""
    if isinstance(emit, TurnEvents):
        await emit.send(event, payload)
    elif emit is not None:
        result = emit(event, payload)
        if inspect.isawaitable(result):
            await result
