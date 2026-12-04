"""会话事实账本 —— 让"已经知道的事实"不只活在对话历史里。

实机事故（2026-12-04 16:00）：用户 15:52 给了 base_url + key + 模型名，
16:00 那一轮 agent 却说"需要你提供 base_url 和 api_key"。

根因：对话历史有硬预算（`core/context.py`），老消息整条丢弃，**凭据跟着
最早那条消息一起消失**。事实只存在对话里 = 必然会失忆重问。

所以事实要落到会话级的小文件里，随规划层提示词注入：

- base_url / 模型：从**真实调用过的代码**里捕获（用过的才算）；
- 密钥：**只记文件路径** —— 系统不碰明文，用户自己把 key 放进
  `secrets.env`，agent 用 `open()` 读。

目录：`memory/workspace/_state/<session_id>/`（`/memory/` 已被 .gitignore 忽略）。
"""
import json

from core.session_facts import (
    build_facts_block,
    capture_from_code,
    load_facts,
    record_from_code,
    save_facts,
    secret_path,
)


def test_base_url_and_model_are_captured_from_code():
    """从真实调用里抓 —— 用过的才算数，不靠正则猜用户文本。"""
    code = (
        'resp = requests.post("http://152.53.208.62:9000/v1/video/generations",\n'
        '    json={"model": "Minimax-H3-768p-933-10s", "prompt": "x"})'
    )
    facts = capture_from_code(code)
    assert facts["base_url"] == "http://152.53.208.62:9000"
    assert facts["model"] == "Minimax-H3-768p-933-10s"


def test_secret_plaintext_is_never_captured():
    """系统不碰密钥明文 —— 账本里只允许出现路径。"""
    code = (
        'headers = {"Authorization": "Bearer sk-abcdef1234567890"}\n'
        'requests.post("http://1.2.3.4:9000/v1/models", headers=headers)'
    )
    facts = capture_from_code(code)
    assert "sk-abcdef1234567890" not in json.dumps(facts, ensure_ascii=False)
    assert facts["base_url"] == "http://1.2.3.4:9000"


def test_capture_ignores_code_without_endpoints():
    assert capture_from_code("x = 1 + 1") == {}


def test_save_and_load_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr("core.session_facts.fact_dir", lambda sid: tmp_path / sid)
    save_facts("s-1", {"base_url": "http://x:9000", "model": "m"})
    assert load_facts("s-1")["base_url"] == "http://x:9000"


def test_record_from_code_merges_and_keeps_old_values(tmp_path, monkeypatch):
    """后一轮只捕获到模型名，也不能把已有的 base_url 弄丢。"""
    monkeypatch.setattr("core.session_facts.fact_dir", lambda sid: tmp_path / sid)
    record_from_code('requests.post("http://a.b:9000/v1/x", json={"model": "m1"})', "s-1")
    record_from_code('requests.post("http://a.b:9000/v1/y", json={"model": "m2"})', "s-1")
    facts = load_facts("s-1")
    assert facts["base_url"] == "http://a.b:9000"
    assert facts["model"] == "m2"


def test_facts_block_points_to_secret_file(tmp_path, monkeypatch):
    """注入的块只给路径 —— 不给明文。"""
    monkeypatch.setattr("core.session_facts.fact_dir", lambda sid: tmp_path / sid)
    save_facts("s-1", {"base_url": "http://x:9000", "model": "m"})
    block = build_facts_block("s-1")
    assert "http://x:9000" in block
    assert "m" in block
    assert "secrets.env" in block
    assert "sk-" not in block


def test_facts_block_empty_without_facts(tmp_path, monkeypatch):
    monkeypatch.setattr("core.session_facts.fact_dir", lambda sid: tmp_path / sid)
    assert build_facts_block("s-1") == ""


def test_secret_path_is_under_session_state(tmp_path, monkeypatch):
    monkeypatch.setattr("core.session_facts.fact_dir", lambda sid: tmp_path / sid)
    p = secret_path("s-1")
    assert p.name == "secrets.env"
    assert p.parent == tmp_path / "s-1"


# ===== 接线：事实块进规划层提示词 =====


def test_plan_tail_contains_facts_block():
    """规划层必须能看到"本会话已配置的接口"，否则账本白记。"""
    from agents.prompts import build_plan_tail

    tail = build_plan_tail(facts="【本会话已配置的外部接口】\n- 接口地址: http://x:9000")
    assert "http://x:9000" in tail
    assert "本会话已配置的外部接口" in tail


def test_facts_block_uses_current_session_context(monkeypatch):
    """没有会话上下文时不注入噪音。"""
    from agents.prompts import facts_block

    monkeypatch.setattr("core.exec_context.get_exec_context", lambda: type(
        "C", (), {"session_id": ""}
    )())
    assert facts_block() == ""
