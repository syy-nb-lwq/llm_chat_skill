"""FastAPI integration tests."""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@pytest.fixture
def client():
    from llm_chat_skill.api.app import app

    with TestClient(app) as test_client:
        yield test_client


def test_root(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert "self_evolution_enabled" in response.json()


def test_list_tools(client):
    response = client.get("/api/tools")
    assert response.status_code == 200
    names = [tool["name"] for tool in response.json()["tools"]]
    assert "weather_query" in names
    assert "web_search" in names


def test_list_skills(client):
    response = client.get("/api/skills")
    assert response.status_code == 200
    skills = response.json()["skills"]
    assert isinstance(skills, list)
    for skill in skills:
        assert "name" in skill
        assert "version" in skill
        assert "steps" in skill


def test_delete_skill_not_found(client):
    response = client.delete("/api/skills/__nonexistent_skill__")
    assert response.status_code == 404


def test_delete_and_reload_skill(client, tmp_path):
    import llm_chat_skill.skills.manager as mgr

    original = mgr._store
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "tmp_test_skill@1.0.0.yaml").write_text(
        "\n".join(
            [
                "name: tmp_test_skill",
                "version: 1.0.0",
                "capability: tmp",
                "method: tmp",
                "patterns: [tmp]",
                "steps: []",
            ]
        ),
        encoding="utf-8",
    )

    mgr.reset_skill_store()
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        response = client.get("/api/skills")
        names = [skill["name"] for skill in response.json()["skills"]]
        assert "tmp_test_skill" in names

        response = client.delete("/api/skills/tmp_test_skill")
        assert response.status_code == 200
        assert response.json()["deleted"] == "tmp_test_skill"

        response = client.get("/api/skills")
        names = [skill["name"] for skill in response.json()["skills"]]
        assert "tmp_test_skill" not in names
    finally:
        mgr._store = original


def test_delete_specific_skill_version(client, tmp_path):
    import llm_chat_skill.skills.manager as mgr

    original = mgr._store
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\nmethod: old\npatterns: [demo]\nsteps: []\n",
        encoding="utf-8",
    )
    (skills_dir / "demo@1.0.1.yaml").write_text(
        "name: demo\nversion: 1.0.1\ncapability: a\nmethod: new\npatterns: [demo]\nsteps: []\n",
        encoding="utf-8",
    )

    mgr.reset_skill_store()
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        response = client.delete("/api/skills/demo/1.0.0")
        assert response.status_code == 200
        assert response.json()["version"] == "1.0.0"
        assert not (skills_dir / "demo@1.0.0.yaml").exists()
        assert (skills_dir / "demo@1.0.1.yaml").exists()
    finally:
        mgr._store = original


def test_feature_toggle_round_trip(client, monkeypatch):
    from llm_chat_skill.api import lifecycle as lifecycle_mod

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(lifecycle_mod, "start_reflect_loop", noop)
    monkeypatch.setattr(lifecycle_mod, "stop_reflect_loop", noop)

    response = client.get("/api/features")
    assert response.status_code == 200
    assert "self_evolution_enabled" in response.json()

    response = client.post(
        "/api/features/self-evolution",
        json={"enabled": True, "persist": False},
    )
    assert response.status_code == 200
    assert response.json()["self_evolution_enabled"] is True

    response = client.post(
        "/api/features/self-evolution",
        json={"enabled": False, "persist": False},
    )
    assert response.status_code == 200
    assert response.json()["self_evolution_enabled"] is False


def test_approve_patch_persists_skill_method(client, tmp_path, monkeypatch):
    import llm_chat_skill.core.memory.memory as memory_mod
    import llm_chat_skill.skills.manager as mgr
    from llm_chat_skill.core.memory.memory import MemoryStore

    original_store = mgr._store
    original_memory_store = memory_mod._memory_store

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    skill_path = skills_dir / "demo@1.0.0.yaml"
    skill_path.write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\nmethod: old method\npatterns: [demo]\nsteps: []\n",
        encoding="utf-8",
    )

    memory_store = MemoryStore(base_path=tmp_path / "memory")
    from llm_chat_skill.core.memory.memory import SkillPatch

    memory_store.add_pending_patch(
        SkillPatch(
            id="patch_demo",
            trace_id="trace_1",
            timestamp="2026-07-16T12:00:00",
            target_skill="demo",
            patch_type="improve_skill",
            diagnosis="needs update",
            suggestion={
                "type": "improve_skill",
                "target_skill": "demo",
                "method": "new method",
            },
            confidence=0.9,
            status="pending",
        )
    )

    mgr.reset_skill_store()
    mgr._store = mgr.SkillStore(str(skills_dir))
    monkeypatch.setattr(memory_mod, "_memory_store", memory_store)
    from llm_chat_skill.infra.config import config as cfg_obj
    monkeypatch.setattr(cfg_obj, "self_evolution_enabled", True)
    try:
        response = client.post("/api/patches/patch_demo/approve")
        assert response.status_code == 200
        payload = response.json()
        assert payload["applied"] is True

        # M3-04:审批后不原地改 YAML —— 生成新版本并切 active,旧版本保留
        new_path = skills_dir / "demo@1.0.1.yaml"
        assert new_path.exists()
        assert "new method" in new_path.read_text(encoding="utf-8")

        # 旧版本文件仍在,且内容没有被覆盖
        assert skill_path.exists()
        assert "old method" in skill_path.read_text(encoding="utf-8")

        # active 指针已切到新版本
        assert mgr._store.get_by_name("demo").version == "1.0.1"
    finally:
        mgr._store = original_store
        memory_mod._memory_store = original_memory_store


def test_approve_patch_twice_returns_conflict(client, tmp_path, monkeypatch):
    """同一个补丁批准两次：第二次必须 409，不能再产一个技能版本。"""
    import llm_chat_skill.core.memory.memory as memory_mod
    import llm_chat_skill.skills.manager as mgr
    from llm_chat_skill.core.memory.memory import MemoryStore, SkillPatch

    original_store = mgr._store
    original_memory_store = memory_mod._memory_store

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\n"
        "method: old\npatterns: [demo]\nsteps: []\n",
        encoding="utf-8",
    )
    memory_store = MemoryStore(base_path=tmp_path / "memory")
    memory_store.add_pending_patch(
        SkillPatch(
            id="patch_twice",
            trace_id="t1",
            timestamp="2026-12-04T10:00:00",
            target_skill="demo",
            patch_type="improve_skill",
            diagnosis="d",
            suggestion={
                "type": "improve_skill",
                "target_skill": "demo",
                "method": "new",
            },
            confidence=0.9,
            status="pending",
        )
    )

    mgr.reset_skill_store()
    mgr._store = mgr.SkillStore(str(skills_dir))
    monkeypatch.setattr(memory_mod, "_memory_store", memory_store)
    from llm_chat_skill.infra.config import config as cfg_obj
    monkeypatch.setattr(cfg_obj, "self_evolution_enabled", True)
    try:
        first = client.post("/api/patches/patch_twice/approve")
        assert first.status_code == 200
        second = client.post("/api/patches/patch_twice/approve")
        assert second.status_code == 409
        versions = sorted(p.name for p in skills_dir.glob("demo@*.yaml"))
        assert versions == ["demo@1.0.0.yaml", "demo@1.0.1.yaml"], versions
    finally:
        mgr._store = original_store
        memory_mod._memory_store = original_memory_store


def test_startup_fails_fast_on_invalid_config(monkeypatch):
    from llm_chat_skill.api.app import app
    from llm_chat_skill.infra.config import ConfigError
    from llm_chat_skill.infra.config import config as config_obj

    def boom(self):
        raise ConfigError("boom")

    monkeypatch.setattr(type(config_obj), "validate", boom)
    with pytest.raises(ConfigError):
        with TestClient(app):
            pass


def test_websocket_init_and_ping_via_client():
    """WebSocket 端到端:init / ping / reset 全链路。

    TestClient 的 WebSocket 与服务端 event loop 在 subscribe 阶段
    会产生死锁(subscribe 需 await 服务端 ack,而 TestClient 的 ws
    是同步接口)。改为直接构造 Subscription 对象喂给 dispatcher,
    验证 init/ping/reset 路径都返回正确事件。

    C-01:init 时由服务端签发身份,后续请求必须带令牌。
    """
    import asyncio
    import time
    from unittest.mock import MagicMock
    from llm_chat_skill.api.websocket import dispatcher
    from llm_chat_skill.core.runtime.session import sessions

    conn_id = f"test-cid-{int(time.time()*1000)}"

    async def _drive():
        # 1) 替换 push_event 为本地 mock
        from llm_chat_skill.api import websocket as wsh

        captured: list = []
        original_push = wsh.push_event

        async def fake_push(cid, event, payload):
            captured.append({"client_id": cid, "event": event, "payload": payload})

        wsh.push_event = fake_push
        issued_client_id = None
        try:
            # 2) 模拟订阅: 构造 Subscription
            sub = MagicMock()
            sub.topic = f"init/{conn_id}"

            await dispatcher(sub, {"client_id": conn_id})
            # init 应推送 connected
            connected = [e for e in captured if e["event"] == "connected"]
            assert connected, captured
            assert connected[0]["client_id"] == conn_id

            # C-01:身份由服务端签发,不是客户端自带的 conn_id
            payload = connected[0]["payload"]
            issued_client_id = payload["client_id"]
            assert issued_client_id != conn_id
            assert payload["session_id"]

            # 3) ping(心跳不要求令牌)
            sub.topic = f"ping/{conn_id}"
            await dispatcher(sub, {})
            assert any(
                e["event"] == "pong" and e["client_id"] == conn_id
                for e in captured
            ), captured

            # 4) reset —— 本地单用户，无需令牌
            sub.topic = f"reset/{conn_id}"
            await dispatcher(sub, {})
            # reset 现在排进会话队列（不能插进正在跑的一轮），等它跑完
            _ident = sessions.resolve_identity(conn_id)
            _session = sessions.get(_ident.client_id)
            assert _session is not None
            await _session.drain()
            assert any(
                e["event"] == "reset_ack" and e["client_id"] == conn_id
                for e in captured
            ), captured

            # 5) chat: 把 agent 的 handle 替换为 stub
            from llm_chat_skill.core.runtime.agent import Agent
            # 让 LLM 完全 stub,避免 chat 路径真正发请求
            from llm_chat_skill.infra.llm import LLMClient
            from llm_chat_skill.core.runtime.agent_base import get_llm_client as gab_g

            class StubLLM(LLMClient):
                def __init__(self):
                    self.model = "fake"
                    self.default_temperature = 0.0
                async def chat_with_retry(self, messages, **kw):
                    return "ok"
                async def _complete(self, messages, temperature=None):
                    return "ok"
                async def _stream(self, messages, temperature=None):
                    for ch in "ok":
                        yield ch
                async def stream(self, messages, **kw):
                    async for c in self._stream(messages):
                        yield c

            import llm_chat_skill.infra.llm as _l_mod
            _l_mod._llm_client = None
            llm_client_orig = _l_mod.get_llm_client
            _l_mod.get_llm_client = lambda: StubLLM()
            gab_g_orig = gab_g
            import llm_chat_skill.core.runtime.agent_base as cab
            cab.get_llm_client = lambda: StubLLM()

            original_handle = Agent.handle

            async def stub_handle(self, user_input, on_event=None, images=None):
                if on_event is not None:
                    res = on_event("message_final", {"content": "echo"})
                    if asyncio.iscoroutine(res):
                        await res
                return "echo"

            Agent.handle = stub_handle
            try:
                # 本地单用户：chat 无需令牌，直接放行
                captured.clear()
                sub.topic = f"chat/{conn_id}"
                await dispatcher(sub, {"content": "hello"})
                # dispatcher 只投递，整轮在 Session 队列里跑 —— 等它跑空
                session = sessions.get(issued_client_id)
                assert session is not None
                await session.drain()
                assert any(
                    e["event"] == "message_final"
                    for e in captured
                ), captured
            finally:
                Agent.handle = original_handle
                cab.get_llm_client = gab_g_orig
                # 这两处必须还原 —— 否则 `infra.llm.get_llm_client` 会**永久**变成
                # 上面那个 stub,后面所有测试拿到的都是假 LLM。
                # 症状很隐蔽:测试全绿,但真 LLM 通道其实从没被执行过。
                _l_mod.get_llm_client = llm_client_orig
                _l_mod._llm_client = None
        finally:
            wsh.push_event = original_push
            # 清理 session(用服务端签发的 client_id)
            if issued_client_id:
                await sessions.destroy(issued_client_id)

    asyncio.run(_drive())


@pytest.mark.asyncio
async def test_push_event_times_out_instead_of_hanging(monkeypatch):
    """客户端不回 ACK 时,推送要有超时上限,不能把这一轮永久卡死。

    fastapi-websocket-rpc 的 publish() 会等客户端回 ACK,
    而库默认**没有超时** —— 不兜底的话,客户端一挂,整轮事件投递就卡住。
    """
    from llm_chat_skill.api import websocket as wsh

    async def hanging_publish(*args, **kwargs):
        await asyncio.sleep(3600)  # 永远不返回

    monkeypatch.setattr(wsh.endpoint, "publish", hanging_publish)
    monkeypatch.setattr(wsh, "PUSH_TIMEOUT", 0.05)

    # 不抛异常就算过:超时后放弃这条事件,流程继续
    await asyncio.wait_for(wsh.push_event("cid", "thinking", {"stage": "x"}), 2)


def test_overview_lessons_come_from_store_not_json_dir(client):
    """`/api/memory/overview` 的教训必须读 `MemoryStore`，不能扫 JSON 目录。

    迁移把经验搬到了 SQLite（`experience` 表），JSON 目录只剩历史存量。
    这个端点原先还在 `rglob("memory/failures/*.json")` —— 症状是面板数字
    永远停在迁移那一刻，**新产生的失败教训一条都不显示，而且不报错**。

    测试靠 `reset_singletons` 把单例指到临时目录来区分两条路径：
    临时目录下既没有 `failures/` 也没有 JSON，所以能从 `recent` 读到刚写入
    的诊断，只可能是走了库。
    """
    from llm_chat_skill.core.memory.memory import get_memory_store

    store = get_memory_store()
    store.record_failure(
        "trace-overview-1",
        "场景A",
        "task",
        "",
        0.2,
        1,
        5.0,
        "迁移之后应该从库里读到这条",
        None,
        False,
        execution_id="trace-overview-1",
    )

    resp = client.get("/api/memory/overview")
    assert resp.status_code == 200
    lessons = resp.json()["lessons"]
    assert "error" not in lessons
    assert lessons["count"] >= 1
    assert any(
        "迁移之后应该从库里读到这条" in (item.get("diagnosis") or "")
        for item in lessons["recent"]
    ), f"教训没从 MemoryStore 读出来: {lessons['recent']}"




def test_session_messages_hides_pre_reset_history(client):
    """reset 之后，前端恢复对话只能拿到重置点之后的内容。

    原先前端用的 `/api/session/messages` 不过滤 `reset_at_seq`：
    点「新对话」界面清空，**一刷新旧对话全回来**，而 Agent 那边其实已经忘了
    （它恢复时按 `skip_before = max(cover, reset_at)` 跳过）。界面与上下文
    不一致是最难解释的一类 bug —— 用户接着问"刚才那个"，模型答不上来。

    这里同时钉住一个容易写错的实现细节：过滤必须发生在 SQL 里。
    先 `LIMIT` 再在 Python 里筛的话，reset 前消息一多，新消息会被挤出窗口，
    表现成"重置后新说的话也看不见了"。
    """
    from llm_chat_skill.core.memory.memorykit import get_memory

    sid = "s-test-reset-visible"
    st = get_memory().short_term
    st.append_message(sid, "user", "重置前的问题")
    st.append_message(sid, "assistant", "重置前的回答")

    resp = client.get(f"/api/session/messages?session_id={sid}")
    assert resp.json()["count"] == 2

    st.reset(sid)

    resp = client.get(f"/api/session/messages?session_id={sid}")
    assert resp.json()["count"] == 0, "重置前的对话不该再出现在界面上"

    # 重置后新说的话必须能看见 —— 且 limit=1 专门用来抓"先 LIMIT 后过滤"的写法
    st.append_message(sid, "user", "重置后的问题")
    resp = client.get(f"/api/session/messages?session_id={sid}&limit=1")
    body = resp.json()
    assert body["count"] == 1
    assert body["messages"][0]["content"] == "重置后的问题"

    # 但历史一条没删：存档仍然完整（管理员接口 / 导出用它）
    assert len(st.messages(sid, limit=0)) == 3
