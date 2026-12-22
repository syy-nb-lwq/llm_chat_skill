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

from llm_chat_skill.core.memory.session_facts import (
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
    monkeypatch.setattr("llm_chat_skill.core.memory.session_facts.fact_dir", lambda sid: tmp_path / sid)
    save_facts("s-1", {"base_url": "http://x:9000", "model": "m"})
    assert load_facts("s-1")["base_url"] == "http://x:9000"


def test_record_from_code_merges_and_keeps_old_values(tmp_path, monkeypatch):
    """后一轮只捕获到模型名，也不能把已有的 base_url 弄丢。"""
    monkeypatch.setattr("llm_chat_skill.core.memory.session_facts.fact_dir", lambda sid: tmp_path / sid)
    record_from_code('requests.post("http://a.b:9000/v1/x", json={"model": "m1"})', "s-1")
    record_from_code('requests.post("http://a.b:9000/v1/y", json={"model": "m2"})', "s-1")
    facts = load_facts("s-1")
    assert facts["base_url"] == "http://a.b:9000"
    assert facts["model"] == "m2"


def test_facts_block_points_to_secret_file(tmp_path, monkeypatch):
    """注入的块只给路径 —— 不给明文。"""
    monkeypatch.setattr("llm_chat_skill.core.memory.session_facts.fact_dir", lambda sid: tmp_path / sid)
    save_facts("s-1", {"base_url": "http://x:9000", "model": "m"})
    block = build_facts_block("s-1")
    assert "http://x:9000" in block
    assert "m" in block
    assert "secrets.env" in block
    assert "sk-" not in block


def test_facts_block_empty_without_facts(tmp_path, monkeypatch):
    monkeypatch.setattr("llm_chat_skill.core.memory.session_facts.fact_dir", lambda sid: tmp_path / sid)
    assert build_facts_block("s-1") == ""


def test_secret_path_is_under_session_state(tmp_path, monkeypatch):
    monkeypatch.setattr("llm_chat_skill.core.memory.session_facts.fact_dir", lambda sid: tmp_path / sid)
    p = secret_path("s-1")
    assert p.name == "secrets.env"
    assert p.parent == tmp_path / "s-1"


# ===== 接线：事实块进规划层提示词 =====


def test_plan_tail_contains_facts_block():
    """规划层必须能看到"本会话已配置的接口"，否则账本白记。"""
    from llm_chat_skill.agents.prompts import build_plan_tail

    tail = build_plan_tail(facts="【本会话已配置的外部接口】\n- 接口地址: http://x:9000")
    assert "http://x:9000" in tail
    assert "本会话已配置的外部接口" in tail


def test_facts_block_uses_current_session_context(monkeypatch):
    """没有会话上下文时不注入噪音。"""
    from llm_chat_skill.agents.prompts import facts_block

    monkeypatch.setattr("llm_chat_skill.core.runtime.exec_context.get_exec_context", lambda: type(
        "C", (), {"session_id": ""}
    )())
    assert facts_block() == ""


# ===== 从持久化的会话消息里把事实捞回来 =====


def test_facts_recovered_from_persisted_user_messages():
    """上下文被裁剪了，但库里还留着用户给过的地址 —— 事实要从那儿捞回来。"""
    from llm_chat_skill.core.memory.session_facts import facts_from_messages

    msgs = [
        type("M", (), {"role": "user", "content": (
            "http://152.53.208.62:9000/ sk-xxxx 模型 Minimax-H3-768p-933-10s"
        )})(),
    ]
    facts = facts_from_messages(msgs)
    assert facts["base_url"] == "http://152.53.208.62:9000"
    assert facts["model"] == "Minimax-H3-768p-933-10s"


def test_recovered_facts_never_include_the_key():
    """从消息里捞事实，也不能把密钥明文写进账本。"""
    from llm_chat_skill.core.memory.session_facts import facts_from_messages

    msgs = [
        type("M", (), {"role": "user", "content": (
            "http://1.2.3.4:9000/ sk-EXAMPLEKEY0123456789"
        )})(),
    ]
    facts = facts_from_messages(msgs)
    assert "sk-EXAMPLEKEY" not in json.dumps(facts, ensure_ascii=False)


def test_ledger_facts_win_over_message_facts():
    """账本里的是"真实调用过的"，比消息里提到的更可信。"""
    from llm_chat_skill.core.memory.session_facts import merge_facts

    merged = merge_facts(
        {"base_url": "http://real:9000"},
        {"base_url": "http://mentioned:9000", "model": "m"},
    )
    assert merged["base_url"] == "http://real:9000"
    assert merged["model"] == "m"


# ===== 回放回归：2026-12-04 那场会话 =====


def test_replay_of_real_session_recovers_endpoint(tmp_path, monkeypatch):
    """回归 2026-12-04 16:00 那轮：上下文裁剪把凭据扔了，事实块要能救回来。

    真实场景：用户第 1 条消息里给了 base_url + key + 模型名，
    到第 7 轮时上下文预算把早期消息整条丢弃 → agent 说"需要你提供
    base_url 和 api_key"。现在事实从**持久化的会话消息**里捞，不随窗口缩水。
    """
    from llm_chat_skill.core.memory.session_memory import SessionMemoryStore
    from llm_chat_skill.core.memory.session_facts import build_facts_block, facts_from_session

    store = SessionMemoryStore(db_path=tmp_path / "sessions.db")
    sid = "s-replay"
    store.append_message(
        session_id=sid,
        role="user",
        content="http://152.53.208.62:9000/ sk-xxxx 模型 Minimax-H3-768p-933-10s",
    )
    monkeypatch.setattr(
        "llm_chat_skill.core.memory.session_memory.get_session_memory_store", lambda: store
    )

    facts = facts_from_session(sid)
    assert facts["base_url"] == "http://152.53.208.62:9000"
    assert facts["model"] == "Minimax-H3-768p-933-10s"
    # 密钥明文不进账本
    assert "sk-xxxx" not in json.dumps(facts, ensure_ascii=False)

    block = build_facts_block(sid)
    assert "http://152.53.208.62:9000" in block
    assert "secrets.env" in block


def test_replay_context_window_drops_early_message_but_facts_survive(tmp_path, monkeypatch):
    """核心断言：上下文裁剪掉早期消息后，事实依然拿得回来。"""
    from llm_chat_skill.core.runtime.context import Context
    from llm_chat_skill.core.memory.session_memory import SessionMemoryStore
    from llm_chat_skill.core.memory.session_facts import facts_from_session

    store = SessionMemoryStore(db_path=tmp_path / "sessions.db")
    sid = "s-replay2"
    store.append_message(
        session_id=sid, role="user",
        content="http://152.53.208.62:9000/ sk-xxxx",
    )
    monkeypatch.setattr(
        "llm_chat_skill.core.memory.session_memory.get_session_memory_store", lambda: store
    )

    # 造一个"窗口里只剩最近两轮"的上下文
    ctx = Context()
    ctx.add_message("user", "http://152.53.208.62:9000/ sk-xxxx")
    ctx.add_message("assistant", "x" * 5000)
    ctx.add_message("user", "继续")
    visible = ctx.to_llm_messages(max_tokens=100)
    visible_text = " ".join(m.get("content", "") for m in visible)
    assert "152.53.208.62" not in visible_text, "上下文确实把早期消息裁掉了"

    # 但事实还在
    assert facts_from_session(sid)["base_url"] == "http://152.53.208.62:9000"
