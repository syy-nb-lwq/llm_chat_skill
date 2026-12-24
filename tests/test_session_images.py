"""会话历史里的图片：落库、迁移、接口返回与缩略图地址还原。"""
from __future__ import annotations

import sqlite3

from llm_chat_skill.core.memory.session_memory import SessionMemoryStore
from llm_chat_skill.core.runtime.image_payload import normalize_image_meta


IMG = {
    "name": "shot.png",
    "path": r"D:\x\memory\uploads\s-1\ab12_shot.png",
    "mime": "image/png",
    "url": "/api/uploads/s-1/ab12_shot.png",
}


def test_images_roundtrip_through_store(tmp_path):
    store = SessionMemoryStore(db_path=tmp_path / "sessions.db")
    store.append_message("s-img", "user", "看看这张图", images=[IMG])
    store.append_message("s-img", "assistant", "看到了")

    msgs = store.get_messages("s-img")
    assert len(msgs) == 2
    assert msgs[0].images == [IMG]
    assert msgs[1].images == []
    assert msgs[0].to_dict()["images"] == [IMG]

    recent = store.get_recent_messages("s-img")
    assert recent[0].images == [IMG]


def test_old_db_without_images_column_is_migrated(tmp_path):
    """旧库没有 images 列 → 自动补列，老消息读出空列表，新消息能存图。"""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, "
        "message_count INTEGER NOT NULL DEFAULT 0, reset_at_seq INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE session_messages (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
        "seq INTEGER NOT NULL, turn_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL, "
        "content TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE session_summaries (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
        "cover_until_seq INTEGER NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO sessions (session_id, message_count, created_at, updated_at) "
        "VALUES ('s-old', 1, '2026-01-01', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO session_messages (id, session_id, seq, role, content, created_at) "
        "VALUES ('m1', 's-old', 1, 'user', '旧消息', '2026-01-01')"
    )
    conn.commit()
    conn.close()

    store = SessionMemoryStore(db_path=db)
    assert store.get_messages("s-old")[0].images == []
    store.append_message("s-old", "user", "新图", images=[IMG])
    assert store.get_messages("s-old")[-1].images == [IMG]


def test_session_messages_api_returns_images(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from llm_chat_skill.api.app import app
    from llm_chat_skill.core.memory import session_memory as sm

    store = SessionMemoryStore(db_path=tmp_path / "sessions.db")
    monkeypatch.setattr(sm, "get_session_memory_store", lambda: store)
    store.append_message("s-api", "user", "看图", images=[IMG])

    with TestClient(app) as client:
        resp = client.get("/api/session/messages?session_id=s-api")
    assert resp.status_code == 200
    messages = resp.json()["messages"]
    assert messages[0]["images"] == [IMG]


def test_image_only_prompt_is_hidden_in_history(tmp_path, monkeypatch):
    """只发图片轮：库里存了系统默认提问，历史接口展示成空正文（同发送时气泡）。"""
    from fastapi.testclient import TestClient

    from llm_chat_skill.api.app import app
    from llm_chat_skill.core.memory import session_memory as sm
    from llm_chat_skill.core.runtime.image_payload import IMAGE_ONLY_PROMPT

    store = SessionMemoryStore(db_path=tmp_path / "sessions.db")
    monkeypatch.setattr(sm, "get_session_memory_store", lambda: store)
    store.append_message("s-prompt", "user", IMAGE_ONLY_PROMPT, images=[IMG])

    with TestClient(app) as client:
        resp = client.get("/api/session/messages?session_id=s-prompt")
    msg = resp.json()["messages"][0]
    assert msg["content"] == ""
    assert msg["images"] == [IMG]


def test_normalize_image_meta_derives_url_from_upload_path():
    from llm_chat_skill.infra.paths import MEMORY_DIR

    path = MEMORY_DIR / "uploads" / "s-9" / "abc_shot.png"
    out = normalize_image_meta([{"path": str(path)}])
    assert out == [{
        "name": "abc_shot.png",
        "path": str(path),
        "mime": "image/png",
        "url": "/api/uploads/s-9/abc_shot.png",
    }]
    # 已有 url 时保留，不在上传区的路径不硬编 url
    assert normalize_image_meta([{"path": r"D:\other\a.jpg", "url": "/x"}])[0]["url"] == "/x"
    assert normalize_image_meta([{"path": r"D:\other\a.jpg"}])[0]["url"] == ""
