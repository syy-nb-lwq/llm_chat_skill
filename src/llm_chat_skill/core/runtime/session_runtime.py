"""单会话串行执行与取消。"""
import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, List, Optional

from llm_chat_skill.core.runtime.agent import Agent
from llm_chat_skill.infra.logger import get_logger


DisposeCallback = Callable[[], Optional[Awaitable[None]]]
#: 投进会话队列的工作单元（必须是"自己做完全部事情"的协程函数）
Job = Callable[[], Awaitable[None]]

logger = get_logger()


@dataclass
class Session:
    """Per-session state（可能被多条连接共享，见模块 docstring）。"""

    client_id: str
    agent: Agent
    session_id: str = ""
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    dispose_callbacks: List[DisposeCallback] = field(default_factory=list)
    #: 会话级串行闸门。队列之外的外部入口（脚本、测试）也可以用它。
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    # --- 单条工作队列 ---
    #
    # 一轮对话必须整段独占 Agent：`handle()` 依赖 identity / execution_id /
    # context / 画像缓存等一堆可变实例状态。两轮交叉 = trace 串台。
    #
    # 放在 Session 上而不是 dispatcher 里，是因为 dispatcher 是所有连接
    # 共用的**一条**订阅回调：在它里面 await 一整轮，会把其他人的
    # ping/init 一起卡住（60s 的回答期间谁都动不了）。
    _queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=8), repr=False)
    _worker: Optional[asyncio.Task] = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    _active: Optional[asyncio.Task] = field(default=None, repr=False)
    _owner: str = ""
    _on_stopped: Optional[Job] = field(default=None, repr=False)
    _active_ticket: Optional[object] = field(default=None, repr=False)
    _tickets: dict = field(default_factory=dict, repr=False)

    def touch(self):
        self.last_active = time.time()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def busy(self) -> bool:
        return self._active is not None or not self._queue.empty()

    def owns_turn(self, owner: str) -> bool:
        return not self.closed and self._owner == owner and self._active_ticket is self._tickets.get(owner)

    def cancel_turn(self, owner: str, *, on_stopped: Optional[Job] = None) -> Optional[asyncio.Task]:
        """仅停止该连接的聊天，不取消其他连接的任务、重置或反馈。"""
        if not owner:
            return None
        ticket = self._tickets.pop(owner, None)
        if self._active and self._owner == owner:
            if self._active_ticket is ticket:
                self._on_stopped = on_stopped
                self._active.cancel()
            # 重复请求不重复取消，避免打断正在进行的清理。
            return self._active
        return None

    def submit(self, job: Job, *, owner: str = "") -> bool:
        """把一轮工作排进队列，立即返回（不阻塞调用方）。

        队列已满或会话关闭时返回 False。
        """
        if self._closed or self._queue.full():
            return False
        ticket = self._tickets.setdefault(owner, object())
        self._queue.put_nowait((job, owner, ticket, time.monotonic()))
        self._ensure_worker()
        return True

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._drain(),
                name=f"session-worker:{self.session_id or self.client_id}",
            )

    async def _drain(self) -> None:
        while not self.closed:
            job, owner, ticket, queued = await self._queue.get()
            started = time.monotonic()
            try:
                if owner and self._tickets.get(owner) is not ticket:
                    continue
                self._active_ticket = ticket
                self._owner = owner
                self._active = asyncio.ensure_future(job())
                try:
                    await self._active
                except asyncio.CancelledError:
                    if self.closed or self._tickets.get(owner) is ticket:
                        raise
                finally:
                    callback, self._on_stopped = self._on_stopped, None
                    if callback is not None and not self.closed:
                        await callback()
            except Exception as exc:
                # 单个 job 失败不能让整条队列停摆：后面的用户消息还要处理
                logger.error("Session", f"job failed in {self.session_id}: {exc}")
            finally:
                self._active = None
                self._active_ticket = None
                self._owner = ""
                if self._queue.empty():
                    self._tickets.clear()
                self.touch()
                self._queue.task_done()
                logger.debug("Session", f"wait={started-queued:.3f}s run={time.monotonic()-started:.3f}s")

    async def drain(self) -> None:
        """等队列跑空（测试与优雅关闭用）。"""
        await self._queue.join()

    def pending(self) -> int:
        return self._queue.qsize()

    async def close(self) -> None:
        """停掉 worker。未开始的任务直接丢弃（会话已过期）。"""
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        # worker 被取消后，队列里没开始的 job 永远不会走到 task_done()，
        # `_queue.join()` 会永久挂起（drain() 用它）。这里补齐计数。
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._queue.task_done()
