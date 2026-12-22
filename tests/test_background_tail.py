"""轮末"附加价值"任务必须真后台（不再 await）。

背景：critic / 技能收割 / 工具自修复曾挂在 `pending_async` 里由 `_end_turn`
统一 await。会话队列是串行的，于是用户发下一句时要等上一轮的后台任务跑完
（实测 13s，"回答完了却发不出下一句"就是这个）。

守三件事：
1. `handle` 不等 critic；
2. 后台任务不会因为没人等就丢异常 / 被 GC；
3. 需要顺序的地方（用户纠正重评）能显式等。
"""
import asyncio
import time

from llm_chat_skill.core.runtime.agent import Agent


class _FakeLLM:
    async def chat_with_retry(self, messages, **kw):
        return "好的"

    async def chat(self, messages, **kw):
        return "好的"

    async def stream(self, messages, **kw):
        yield "好的"


def _agent(monkeypatch):
    from llm_chat_skill.infra import llm as llm_mod

    fake = _FakeLLM()
    monkeypatch.setattr("llm_chat_skill.core.runtime.agent_base.get_llm_client", lambda: fake)
    monkeypatch.setattr("llm_chat_skill.infra.llm.get_llm_client", lambda: fake)
    llm_mod._llm_client = None
    return Agent(persist_session=False)


async def test_handle_does_not_wait_for_critic(monkeypatch):
    from llm_chat_skill.agents.manager import IntentType, PlanResult

    agent = _agent(monkeypatch)

    async def _plan(*a, **kw):
        return PlanResult(
            intent=IntentType.TASK, intent_detail="任务",
            selected_skill=None, tool_tasks=[],
        )

    monkeypatch.setattr(agent.manager, "plan", _plan)

    started = asyncio.Event()

    async def slow_critic(ctx):
        started.set()
        await asyncio.sleep(1.0)
        return None

    monkeypatch.setattr(agent, "_evaluate_with_skill_quality", slow_critic)

    t0 = time.perf_counter()
    await agent.handle("你好", on_event=None)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.6, f"handle 被后台任务拖住了 {elapsed:.2f}s"
    await asyncio.sleep(0)          # 让后台任务真正启动
    assert started.is_set(), "critic 没被调度"
    assert agent._bg_tasks, "后台任务应有引用，否则会被 GC"

    await agent.flush_background()
    assert not agent._bg_tasks


async def test_background_exception_is_logged_not_raised(monkeypatch):
    agent = _agent(monkeypatch)

    async def boom():
        raise RuntimeError("后台炸了")

    agent._spawn_background("boom", boom())
    await agent.flush_background()      # 不抛
    assert not agent._bg_tasks


async def test_flush_background_timeout_returns_fast(monkeypatch):
    agent = _agent(monkeypatch)

    async def slow():
        await asyncio.sleep(5)

    agent._spawn_background("slow", slow())
    t0 = time.perf_counter()
    await agent.flush_background(timeout=0.1)
    assert time.perf_counter() - t0 < 1.0


async def test_flush_background_does_not_spin_on_finished_tasks(monkeypatch):
    """已完成的 task 在被回调摘掉之前，flush 不能空转（曾把测试跑挂）。"""
    agent = _agent(monkeypatch)

    async def quick():
        return None

    task = asyncio.ensure_future(quick())
    await task                      # 已经完成
    agent._bg_tasks.add(task)       # 模拟"回调还没执行"

    await asyncio.wait_for(agent.flush_background(), timeout=1.0)
    assert not agent._bg_tasks


async def test_correction_waits_for_background_before_revoke(monkeypatch, tmp_path):
    """纠正重评要等上一轮 critic 落账，再撤销成功记录 —— 顺序反了就撤不掉。"""
    from llm_chat_skill.core.memory.memory import MemoryStore

    agent = _agent(monkeypatch)
    store = MemoryStore(base_path=tmp_path / "mem")
    agent.critic.memory = store
    agent.memory = store

    order = []

    async def prev_critic():
        await asyncio.sleep(0.1)
        order.append("critic_done")

    async def reeval_critic(ctx):
        order.append("reeval")

    from dataclasses import dataclass

    @dataclass
    class _Ctx:
        trace_id: str = "t1"
        execution_id: str = "e1"
        user_feedback: str = ""

    monkeypatch.setattr(agent, "_evaluate_with_skill_quality", reeval_critic)
    monkeypatch.setattr(
        store, "remove_success",
        lambda tid: order.append("remove_success") or True,
    )

    agent._spawn_background("critic", prev_critic())
    await agent._reevaluate(_Ctx(), "不对")

    assert order == ["critic_done", "remove_success", "reeval"], order


async def test_persist_turn_does_not_queue_heavy_work(monkeypatch):
    """_persist_turn 只往后台挂，不往 pending_async 里塞（那里会被 await）。"""
    from llm_chat_skill.agents.manager import IntentType, PlanResult
    from llm_chat_skill.core.runtime.turn_context import TurnContext

    agent = _agent(monkeypatch)
    monkeypatch.setattr(agent, "_repair_tools", _noop)
    monkeypatch.setattr(agent, "_harvest_skill", _noop_args)
    monkeypatch.setattr(agent, "_evaluate_with_skill_quality", _noop_args)
    monkeypatch.setattr(agent, "_schedule_memory_write", lambda *a, **kw: None)

    tc = TurnContext(user_input="在吗", start=time.time(), turn_start=time.perf_counter())
    tc.plan = PlanResult(
        intent=IntentType.TASK, intent_detail="", selected_skill=None, tool_tasks=[]
    )
    tc.answer = "在"
    agent._persist_turn(tc)

    assert tc.pending_async == [], "重活不该进会被 await 的队列"
    assert len(agent._bg_tasks) >= 1
    await agent.flush_background()


async def _noop():
    return None


async def _noop_args(*a, **kw):
    return None
