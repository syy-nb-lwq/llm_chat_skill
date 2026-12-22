"""图片消息链路 —— 上下文能存图片、协议能带图片、模型能看见图片。

覆盖三段：

1. `core/image_payload.py`：路径 → data URL → OpenAI 兼容 content 数组；
2. `core/context.py`：消息能带 `images`（**只存路径**，绝不存 base64），
   落库时也要能存回来；
3. `api/websocket.py`：`chat/<conn>` 的 payload 能带 `images`。
"""
import base64
import io

import pytest

from llm_chat_skill.core.runtime.image_payload import (
    build_content_parts,
    images_placeholder,
    load_image_data_url,
    mime_for,
)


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


def test_data_url_is_built(png_path):
    url = load_image_data_url(png_path)
    assert url is not None
    assert url.startswith("data:image/png;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    assert raw == _png_bytes()


def test_missing_file_returns_none():
    """坏图不能让整轮对话失败 —— 退化成"没有图"。"""
    assert load_image_data_url("D:/definitely/not/here.png") is None


def test_empty_path_returns_none():
    assert load_image_data_url("") is None


def test_oversized_image_returns_none(tmp_path):
    p = tmp_path / "big.png"
    p.write_bytes(b"x" * 100)
    assert load_image_data_url(str(p), max_bytes=10) is None


def test_content_parts_shape(png_path):
    parts = build_content_parts("这张图里是什么？", [{"path": png_path, "name": "shot.png"}])
    assert parts[0] == {"type": "text", "text": "这张图里是什么？"}
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_content_parts_without_images_is_text_only():
    parts = build_content_parts("只有文字", [])
    assert parts == [{"type": "text", "text": "只有文字"}]


def test_content_parts_caps_image_count(png_path):
    images = [{"path": png_path, "name": f"a{i}.png"} for i in range(10)]
    parts = build_content_parts("看", images, max_images=3)
    assert len([p for p in parts if p["type"] == "image_url"]) == 3


def test_broken_image_is_skipped_not_fatal(tmp_path):
    good = tmp_path / "g.png"
    good.write_bytes(_png_bytes())
    parts = build_content_parts(
        "看", [{"path": str(tmp_path / "missing.png")}, {"path": str(good)}]
    )
    assert len([p for p in parts if p["type"] == "image_url"]) == 1


def test_mime_guess():
    assert mime_for("a.PNG") == "image/png"
    assert mime_for("a.jpeg") == "image/jpeg"
    assert mime_for("a.unknown") == "image/png"


def test_placeholder_text():
    text = images_placeholder([{"name": "a.png"}, {"path": "D:/x/b.jpg"}])
    assert "a.png" in text and "b.jpg" in text


# ===== 上下文能带图片 =====


def test_context_message_keeps_images():
    from llm_chat_skill.core.runtime.context import Context

    ctx = Context()
    ctx.add_message("user", "这张图里是什么？", images=[{"path": "D:/x/a.png", "name": "a.png"}])
    msg = ctx.messages[0]
    assert msg.images and msg.images[0]["name"] == "a.png"


def test_context_does_not_put_base64_into_content():
    """图片只能以路径形式留在正文里 —— base64 会撑爆会话库和提示词。"""
    from llm_chat_skill.core.runtime.context import Context

    ctx = Context()
    ctx.add_message("user", "看图", images=[{"path": "D:/x/a.png", "name": "a.png"}])
    assert "base64" not in ctx.messages[0].content


def test_context_images_survive_llm_format_as_text():
    """历史轮次进 LLM 时图片变成文字占位，不带 base64。"""
    from llm_chat_skill.core.runtime.context import Context

    ctx = Context()
    ctx.add_message("user", "看图", images=[{"path": "D:/x/a.png", "name": "a.png"}])
    out = ctx.to_llm_format()
    assert "base64" not in out[0]["content"]
    assert "a.png" in out[0]["content"]


# ===== Anthropic provider 的图片格式转换 =====


def test_anthropic_converts_image_url_to_base64_block():
    """Anthropic 不认 OpenAI 的 image_url 段 —— 不转换就是 400。"""
    from llm_chat_skill.infra.providers.anthropic import AnthropicProvider

    provider = AnthropicProvider(api_key="test-key")
    converted = provider._convert_messages([
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,QUJD"},
                },
            ],
        }
    ])
    assert len(converted) == 1
    blocks = converted[0]["content"]
    assert blocks[0] == {"type": "text", "text": "看图"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": "QUJD",
    }


def test_anthropic_rejects_non_data_url_image():
    """不能悄悄把图丢了 —— 明确报错比"模型看不见图"好。"""
    from llm_chat_skill.infra.providers.anthropic import AnthropicProvider

    provider = AnthropicProvider(api_key="test-key")
    with pytest.raises(ValueError):
        provider._convert_messages([
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "https://x/a.png"}}
                ],
            }
        ])


def test_anthropic_keeps_plain_string_content():
    """没有图时行为不能变。"""
    from llm_chat_skill.infra.providers.anthropic import AnthropicProvider

    provider = AnthropicProvider(api_key="test-key")
    converted = provider._convert_messages([{"role": "user", "content": "Hello"}])
    assert converted[0]["content"] == "Hello"
