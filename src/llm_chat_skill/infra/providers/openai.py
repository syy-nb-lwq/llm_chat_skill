"""OpenAI Provider"""
from typing import List, Dict, Optional, AsyncIterator
from openai import APIStatusError, AsyncOpenAI

from llm_chat_skill.infra.token_usage import ModelCall
from llm_chat_skill.infra.providers.base import BaseProvider, ChatDelta


class OpenAIProvider(BaseProvider):
    """OpenAI API Provider (兼容 OpenAI SDK 的 API)"""

    name = "openai"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        default_model: str = "gpt-4o-mini",
        timeout: int = 60,
    ):
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
        )
        self.default_model = default_model
        self._models_with_tool_support = {
            "gpt-4o", "gpt-4o-mini", "gpt-4-turbo", "gpt-4",
            "gpt-3.5-turbo", "gpt-3.5-turbo-16k",
        }

    async def chat(
        self,
        messages: List[Dict[str, str]],
        *,
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        **kwargs,
    ) -> str:
        model = model or self.default_model
        call = ModelCall(messages)
        resp = await self.client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            **kwargs,
        )
        return call.finish(resp.choices[0].message.content or "", getattr(resp, "usage", None))

    async def chat_stream(
        self,
        messages: List[Dict[str, str]],
        *,
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        **kwargs,
    ) -> AsyncIterator[ChatDelta]:
        model = model or self.default_model
        call = ModelCall(messages)
        request = dict(model=model, messages=messages, temperature=temperature,
                       max_tokens=max_tokens, stream=True, **kwargs)
        automatic = call.tracked and "stream_options" not in request
        if automatic:
            request["stream_options"] = {"include_usage": True}
        try:
            stream = await self.client.chat.completions.create(**request)
        except APIStatusError as exc:
            # 部分兼容服务拒绝 stream_options。只在明确拒绝该参数且尚未出流时重试。
            if not (automatic and exc.status_code in (400, 422)
                    and any(key in str(exc).lower() for key in ("stream_options", "include_usage"))):
                raise
            request.pop("stream_options")
            stream = await self.client.chat.completions.create(**request)
        async for chunk in stream:
            call.report(getattr(chunk, "usage", None))
            if chunk.choices and chunk.choices[0].delta.content:
                call.text(chunk.choices[0].delta.content)
                yield ChatDelta(
                    content=chunk.choices[0].delta.content,
                    finish_reason=chunk.choices[0].finish_reason,
                )

        call.finish()

    def supports_function_calling(self) -> bool:
        return True
