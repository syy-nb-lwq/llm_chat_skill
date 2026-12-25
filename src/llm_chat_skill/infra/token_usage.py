"""一轮前台对话的模型用量。只保留计数，不保存提示词或回答。"""
import asyncio
from contextvars import ContextVar
from functools import wraps
from typing import Optional


_calls: ContextVar[Optional[list]] = ContextVar("turn_model_calls", default=None)


def track_turn_usage(handle):
    """子任务继承本轮的计数列表，并发会话各自隔离。"""
    @wraps(handle)
    async def tracked(agent, *args, **kwargs):
        token = _calls.set([])
        agent.last_usage = None
        try:
            return await handle(agent, *args, **kwargs)
        finally:
            agent.last_usage = usage_snapshot()
            _calls.reset(token)
    return tracked


def background_task(coro, *, name=None):
    """后台画像、评价、提炼与修复不计入本轮前台用量。"""
    token = _calls.set(None)
    try:
        return asyncio.create_task(coro, name=name)
    finally:
        _calls.reset(token)


def _field(data, name):
    value = data.get(name) if isinstance(data, dict) else getattr(data, name, None)
    return value if type(value) is int and value >= 0 else None


def _units(text):
    """缺少厂商统计时粗估文本。ASCII 四字符约一个 token，其他字符约一个。"""
    if not isinstance(text, str):
        return 0
    if text.isascii():
        return len(text)
    return len(text) + 3 * sum(not c.isascii() for c in text)


class ModelCall:
    """每个请求独立更新累计值，流式响应的用量帧不会重复相加。"""

    def __init__(self, messages):
        calls = _calls.get()
        self.tracked = calls is not None
        self.input = self.output = self.total = None
        self.input_units = self.output_units = 0
        self.finished = False
        if self.tracked:
            calls.append(self)
            for msg in messages:
                content = msg.get("content")
                self.input_units += 16  # 角色和消息结构
                if isinstance(content, list):
                    # 不把图片的 base64 当作文本 token。
                    self.input_units += sum(_units(b.get("text")) for b in content if isinstance(b, dict))
                else:
                    self.input_units += _units(content)

    def text(self, fragment):
        if self.tracked and self.output is None:
            self.output_units += _units(fragment)

    def report(self, usage):
        if usage is None:
            return
        prompt = _field(usage, "prompt_tokens")
        completion = _field(usage, "completion_tokens")
        if _field(usage, "input_tokens") is not None:
            prompt = sum(_field(usage, key) or 0 for key in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
            ))
        if _field(usage, "output_tokens") is not None:
            completion = _field(usage, "output_tokens")
        if _field(usage, "prompt_eval_count") is not None:
            prompt = _field(usage, "prompt_eval_count")
        if _field(usage, "eval_count") is not None:
            completion = _field(usage, "eval_count")
        if prompt is not None:
            self.input = prompt
        if completion is not None:
            self.output = completion
        if _field(usage, "total_tokens") is not None:
            self.total = _field(usage, "total_tokens")

    def finish(self, text="", usage=None):
        self.report(usage)
        self.text(text)
        self.finished = True
        return text


def tracking_usage() -> bool:
    return _calls.get() is not None


def usage_snapshot():
    calls = _calls.get()
    if calls is None:
        return None
    inputs = outputs = total = estimated = incomplete = 0
    for call in calls:
        if not call.finished:
            incomplete += 1
            if not call.output_units and call.input is None and call.output is None:
                continue  # 请求未返回，不把网络错误当成已消耗的提示词
        prompt, completion = call.input, call.output
        if prompt is None or completion is None:
            estimated += 1
        if prompt is None:
            prompt = (call.input_units + 3) // 4
        if completion is None:
            completion = (call.output_units + 3) // 4
        inputs += prompt
        outputs += completion
        total += call.total if call.total is not None else prompt + completion
    source = "reported" if calls else "none"
    if incomplete:
        source = "partial"
    elif estimated:
        source = "estimated" if estimated == len(calls) else "mixed"
    return {
        "input_tokens": inputs, "output_tokens": outputs, "total_tokens": total,
        "calls": len(calls), "source": source, "estimated_calls": estimated,
        "incomplete_calls": incomplete,
    }
