"""Anthropic Provider (Claude)"""
from typing import List, Dict, Optional, AsyncIterator, Union
import anthropic

from llm_chat_skill.infra.token_usage import ModelCall
from llm_chat_skill.infra.providers.base import BaseProvider, ChatDelta


def _data_url_to_image_block(url: str) -> Optional[Dict]:
    """`data:image/png;base64,xxx` → Anthropic 的图片块。

    Anthropic 不认 OpenAI 的 `image_url` 段，它要的是
    `{"type":"image","source":{"type":"base64","media_type":...,"data":...}}`。
    两种 provider 的图片格式不通用 —— 不转换的话，OpenAI 兼容端点上好好的
    多模态请求，到 Anthropic 这里会直接 400。
    """
    if not url or not url.startswith("data:"):
        raise ValueError("Anthropic provider 只支持 base64 data URL 的图片")
    head, sep, payload = url.partition(",")
    if not sep or "base64" not in head:
        raise ValueError("Anthropic provider 只支持 base64 data URL 的图片")
    media_type = head[len("data:"):].split(";")[0] or "image/png"
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": payload},
    }


class AnthropicProvider(BaseProvider):
    """Anthropic Claude API Provider"""

    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        default_model: str = "claude-sonnet-4-20250514",
        max_tokens: int = 4096,
    ):
        self.client = anthropic.AsyncAnthropic(api_key=api_key)
        self.default_model = default_model
        self.max_tokens = max_tokens

    def _convert_content(self, content) -> Union[str, List[Dict]]:
        """OpenAI 的 content（字符串或 content 数组）→ Anthropic 的 content。

        字符串原样返回（绝大多数消息都是它）；content 数组则逐段翻译：
        text 段照搬，image_url 段换成 Anthropic 的 base64 图片块。
        """
        if isinstance(content, str):
            return content
        blocks: List[Dict] = []
        for part in content or []:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                blocks.append({"type": "text", "text": part.get("text", "")})
            elif ptype == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                block = _data_url_to_image_block(url)
                if block:
                    blocks.append(block)
        return blocks

    def _convert_messages(self, messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """OpenAI 格式转 Anthropic 格式"""
        converted = []
        for msg in messages:
            role = msg.get("role")
            if role == "system":
                # Anthropic 使用单独的 system 参数
                continue
            elif role == "user":
                converted.append({
                    "role": "user",
                    "content": self._convert_content(msg.get("content", "")),
                })
            elif role == "assistant":
                converted.append({
                    "role": "assistant",
                    "content": self._convert_content(msg.get("content", "")),
                })
        return converted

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
        max_tokens = max_tokens or self.max_tokens

        # 分离 system message
        system = ""
        converted_messages = []
        for msg in messages:
            if msg.get("role") == "system":
                system = msg.get("content", "")
            else:
                # 多模态消息（content 是数组）必须转成 Anthropic 的块格式
                converted_messages.append({
                    "role": msg.get("role", "user"),
                    "content": self._convert_content(msg.get("content", "")),
                })

        resp = await self.client.messages.create(
            model=model,
            system=system,
            messages=converted_messages,
            temperature=temperature,
            max_tokens=max_tokens,
            **kwargs,
        )
        return call.finish(resp.content[0].text if resp.content else "", getattr(resp, "usage", None))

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
        max_tokens = max_tokens or self.max_tokens

        # 分离 system message
        system = ""
        converted_messages = []
        for msg in messages:
            if msg.get("role") == "system":
                system = msg.get("content", "")
            else:
                # 多模态消息（content 是数组）必须转成 Anthropic 的块格式
                converted_messages.append({
                    "role": msg.get("role", "user"),
                    "content": self._convert_content(msg.get("content", "")),
                })

        async with self.client.messages.stream(
            model=model,
            system=system,
            messages=converted_messages,
            temperature=temperature,
            max_tokens=max_tokens,
            **kwargs,
        ) as stream:
            async for chunk in stream:
                if chunk.type == "message_start":
                    call.report(getattr(chunk.message, "usage", None))
                elif chunk.type == "message_delta":
                    call.report(getattr(chunk, "usage", None))
                elif chunk.type == "content_block_delta" and chunk.delta.type == "text_delta":
                    call.text(chunk.delta.text)
                    yield ChatDelta(content=chunk.delta.text)
                elif chunk.type == "message_stop":
                    call.finish(usage=getattr(getattr(chunk, "message", None), "usage", None))
                    yield ChatDelta(content="", finish_reason="stop")

    def supports_function_calling(self) -> bool:
        # Claude 3.5+ 支持 tool use
        return True
