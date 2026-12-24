"""只发图片不发文字时不能被 L0「空输入」守卫拦成澄清（2026-12-24 实机）。"""
from __future__ import annotations

import asyncio
import io

from llm_chat_skill.core.runtime import image_payload
from llm_chat_skill.core.runtime.image_payload import (
    IMAGE_ONLY_PROMPT,
    resolve_input_text,
    usable_images,
)


def _png_bytes() -> bytes:
    from PIL import Image

    img = Image.new("RGB", (16, 16), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_resolve_input_text_fills_default_for_image_only(tmp_path):
    p = tmp_path / "shot.png"
    p.write_bytes(_png_bytes())
    images = [{"path": str(p), "name": "shot.png"}]

    assert resolve_input_text("", images) == IMAGE_ONLY_PROMPT
    assert resolve_input_text("   ", images) == IMAGE_ONLY_PROMPT
    # 有文字时原样保留
    assert resolve_input_text("图里写了什么", images) == "图里写了什么"
    # 没有可用图片时保持原样（继续走空输入澄清）
    assert resolve_input_text("", []) == ""
    assert resolve_input_text("", [{"path": str(tmp_path / "missing.png")}]) == ""


def test_usable_images_filters_missing_and_oversized(tmp_path, monkeypatch):
    good = tmp_path / "ok.png"
    good.write_bytes(_png_bytes())
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    big = tmp_path / "big.png"
    big.write_bytes(b"x" * 500)

    monkeypatch.setattr(image_payload, "MAX_IMAGE_BYTES", 200)
    images = [
        {"path": str(good)},
        {"path": str(empty)},
        {"path": str(big)},
        {"path": str(tmp_path / "nope.png")},
        {"path": ""},
    ]
    usable = usable_images(images)
    assert [i["path"] for i in usable] == [str(good)]


def test_begin_turn_rewrites_image_only_input(monkeypatch, tmp_path):
    """`_begin_turn` 把图片轮的 tc.user_input 从空串换成默认提问。"""
    from llm_chat_skill.core.runtime.agent import Agent
    from llm_chat_skill.core.runtime.turn_context import TurnContext

    p = tmp_path / "shot.png"
    p.write_bytes(_png_bytes())
    captured = {}

    class _Ctx:
        metadata = {}

        def add_user_message(self, content, images=None):
            captured["content"] = content
            captured["images"] = images

        def add_system_message(self, *a, **k):
            return None

    class _Logger:
        def info(self, *a, **k):
            return None

        def warning(self, *a, **k):
            return None

        def error(self, *a, **k):
            return None

    class _Mem:
        long_term = None

        def begin_turn(self, **k):
            return None

    agent = Agent.__new__(Agent)
    agent.session_id = "s1"
    agent.context = _Ctx()
    agent.logger = _Logger()
    agent.mem = _Mem()
    agent.persist_memory = False
    agent._profile_cache = None
    agent._capability_cache = None

    async def _noop(*a, **k):
        return None

    agent._maybe_rollup = _noop
    agent._new_trace = lambda: None
    agent._detect_correction = lambda *a, **k: None

    tc = TurnContext(
        user_input="",
        start=0.0,
        turn_start=0.0,
        images=[{"path": str(p), "name": "shot.png"}],
    )
    asyncio.run(agent._begin_turn(tc))
    assert tc.user_input == IMAGE_ONLY_PROMPT
    assert captured["content"] == IMAGE_ONLY_PROMPT
    assert captured["images"]
