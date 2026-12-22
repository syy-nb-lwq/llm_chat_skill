"""Session manager cleanup tests."""
import pytest

from llm_chat_skill.core.runtime.session import Session, SessionManager


@pytest.mark.asyncio
async def test_session_gc_awaits_async_dispose_callbacks():
    manager = SessionManager(ttl_s=0)
    session = Session(client_id="cid", agent=None)  # type: ignore[arg-type]
    called = {"value": False}

    async def dispose():
        called["value"] = True

    session.dispose_callbacks.append(dispose)
    manager._sessions["cid"] = session
    session.last_active = 0

    await manager.gc()
    assert called["value"] is True
    assert "cid" not in manager._sessions


@pytest.mark.asyncio
async def test_close_then_drain_does_not_hang():
    """close() 之后 drain() 必须能返回（改前未开始的 job 永远不会 task_done）。"""
    import asyncio

    from llm_chat_skill.core.runtime.session import Session

    session = Session(client_id="cid", agent=None)  # type: ignore[arg-type]

    async def slow_job():
        await asyncio.sleep(10)

    session.submit(slow_job)   # 第一个：被 worker 取走并开始跑
    session.submit(slow_job)   # 第二个：还在队列里
    await asyncio.sleep(0.05)

    await session.close()
    await asyncio.wait_for(session.drain(), timeout=2)


@pytest.mark.asyncio
async def test_gc_reclaims_identity_without_session():
    """只 init 从不说话的身份也要被回收（改前 gc 只遍历 _sessions）。"""
    import asyncio

    from llm_chat_skill.core.runtime.session import SessionManager

    mgr = SessionManager(ttl_s=0)
    identity = await mgr.issue_identity("conn-1", resume_session_id="s-1")
    await asyncio.sleep(0.01)

    await mgr.gc()

    assert mgr.get_identity(identity.client_id) is None
    assert mgr.resolve_identity("conn-1") is None
