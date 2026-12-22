"""浏览器来源闸门：CORS 与 WebSocket 握手共用一份判据。

本地单用户没有令牌，所以能挡住的只有"用户开着后端时，浏览器里陌生网页
fetch / WebSocket 驱动 agent"这一类。非浏览器客户端不带 Origin，一律放行。
"""
import sys
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from llm_chat_skill.api.app import app

    with TestClient(app) as c:
        yield c


def test_origin_allowed_unit(monkeypatch):
    from llm_chat_skill.api.middleware import origin_guard
    from llm_chat_skill.infra.config import config

    monkeypatch.setattr(
        config, "cors_allowed_origins", "http://a.test,http://b.test", raising=False
    )
    assert origin_guard.origin_allowed(None) is True
    assert origin_guard.origin_allowed("") is True
    assert origin_guard.origin_allowed("http://a.test") is True
    assert origin_guard.origin_allowed("http://a.test/") is True
    assert origin_guard.origin_allowed("http://evil.test") is False


def test_origin_allowed_wildcard(monkeypatch):
    from llm_chat_skill.api.middleware import origin_guard
    from llm_chat_skill.infra.config import config

    monkeypatch.setattr(config, "cors_allowed_origins", "*", raising=False)
    assert origin_guard.origin_allowed("http://evil.test") is True


def test_cors_header_absent_for_unknown_origin(client):
    r = client.get("/api/health", headers={"Origin": "http://evil.test"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_cors_header_present_for_allowed_origin(client):
    r = client.get("/api/health", headers={"Origin": "http://localhost:3000"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_websocket_rejects_unknown_origin(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/pubsub", headers={"origin": "http://evil.test"}):
            pass


def test_default_whitelist_covers_frontend_port():
    """默认白名单必须包含前端实际端口。

    实机（2026-12-04）：默认只有 3000 / 5173（脚手架默认值），而
    `frontend/vite.config.js` 是 8888 → 浏览器发起的 /pubsub 握手被判成
    陌生来源 close(1008)，前端"连不上"但 HTTP 一切正常，极易误判。

    这个断言不是"防手滑"，是把两端配置钉在一起：改端口必须同步这里。
    """
    from llm_chat_skill.api.middleware.origin_guard import allowed_origins
    from llm_chat_skill.infra.config import config

    # 不 monkeypatch —— 断言的就是**默认值**本身
    assert "http://localhost:8888" in allowed_origins()
    assert "http://127.0.0.1:8888" in allowed_origins()
    assert "http://localhost:8888" in str(config.cors_allowed_origins)


def test_websocket_accepts_frontend_origin(client):
    """前端 8888 的握手要能进得去（不是 403/1008）。"""
    with client.websocket_connect(
        "/pubsub", headers={"origin": "http://localhost:8888"}
    ) as ws:
        ws.close()
