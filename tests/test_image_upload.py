"""图片上传 —— 让用户能直接粘图进来。

实机需求（2026-12-07）：聊天框直接粘贴图片，agent 能看懂图里是什么。

分两段：
1. **能存** —— `/api/upload` 现在对图片直接 415（"图片、音视频暂支持"）；
2. **能看** —— 见 `tests/test_image_payload.py`（多模态消息组装）。

已实测：当前主模型（deepseek-flash，走 OpenAI 兼容端点）**支持图片输入**，
能正确描述图片内容，所以不需要额外的视觉服务。
"""
import io

import pytest
from fastapi.testclient import TestClient

from llm_chat_skill.api.app import app


def _png_bytes(color=(255, 0, 0), size=(32, 32)) -> bytes:
    from PIL import Image

    img = Image.new("RGB", size, (255, 255, 255))
    for x in range(8, 24):
        for y in range(8, 24):
            img.putpixel((x, y), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_png_upload_is_accepted(client):
    """图片不该再被 415 挡掉。"""
    resp = client.post(
        "/api/upload",
        files={"file": ("shot.png", _png_bytes(), "image/png")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "image"
    assert body["suffix"] == ".png"
    assert body["mime"] == "image/png"
    assert body["path"].endswith(".png")


def test_jpeg_upload_is_accepted(client):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 128, 255)).save(buf, format="JPEG")
    resp = client.post(
        "/api/upload",
        files={"file": ("a.jpg", buf.getvalue(), "image/jpeg")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["kind"] == "image"


def test_document_upload_still_works(client):
    """放开图片不能把文档通道弄坏。"""
    resp = client.post(
        "/api/upload",
        files={"file": ("note.md", b"# hi\n", "text/markdown")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "document"
    assert body["readable"] is True


def test_executable_is_still_rejected(client):
    resp = client.post(
        "/api/upload",
        files={"file": ("x.exe", b"MZ\x90\x00", "application/octet-stream")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 415


def test_oversized_image_is_rejected(client):
    """图片有独立的大小上限 —— 一张图 base64 后是 1.3 倍，不能无限收。"""
    from llm_chat_skill.api.routes.artifacts import MAX_IMAGE_BYTES

    big = b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_IMAGE_BYTES + 10)
    resp = client.post(
        "/api/upload",
        files={"file": ("big.png", big, "image/png")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 413, resp.text


def test_empty_file_is_rejected(client):
    resp = client.post(
        "/api/upload",
        files={"file": ("e.png", b"", "image/png")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 400


def test_upload_returns_preview_url(client):
    """上传后要给前端一个能直接 <img src> 的地址（气泡里的缩略图）。"""
    resp = client.post(
        "/api/upload",
        files={"file": ("shot.png", _png_bytes(), "image/png")},
        data={"session_id": "s-img"},
    )
    assert resp.status_code == 200, resp.text
    url = resp.json()["url"]
    assert url.startswith("/api/uploads/s-img/")
    assert url.endswith(".png")


def test_preview_endpoint_serves_the_image(client):
    """预览口要把图片原样吐回来。"""
    resp = client.post(
        "/api/upload",
        files={"file": ("shot.png", _png_bytes(), "image/png")},
        data={"session_id": "s-img"},
    )
    url = resp.json()["url"]
    got = client.get(url)
    assert got.status_code == 200, got.text
    assert got.headers["content-type"].startswith("image/png")
    assert got.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_preview_endpoint_rejects_path_traversal(client):
    """路径穿越必须挡住 —— 这是个能读本地文件的 GET 口。"""
    resp = client.get("/api/uploads/s-img/..%2F..%2F.env")
    assert resp.status_code in (400, 404), resp.text


def test_preview_endpoint_rejects_non_image(client):
    """文档不该被当成图片回显。"""
    resp = client.post(
        "/api/upload",
        files={"file": ("note.md", b"# hi\n", "text/markdown")},
        data={"session_id": "s-img"},
    )
    assert resp.json()["url"] == ""
    got = client.get("/api/uploads/s-img/note.md")
    assert got.status_code == 415, got.text
