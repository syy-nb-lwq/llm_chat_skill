"""Agent 的记忆写入与会话持久化钩子。

从 `core/agent.py` 抽出（A4：控制主文件体积），逻辑与注释原样保留，
对外的公共 API 不变 —— `Agent` 通过 mixin 继承这些方法。

本模块假定宿主类提供以下状态：`logger` / `session_id` / `turn_id` /
`context` / `mem` / `persist_memory` / `_session_store` / `_memory_tasks`。
"""
import asyncio
from typing import List

from llm_chat_skill.core.runtime.context import Message
from llm_chat_skill.infra.token_usage import background_task, usage_snapshot
from llm_chat_skill.core.runtime.session_config import session_restore_limit


class MemoryPersistenceMixin:
    """长期记忆写入 + 短期会话持久化。"""

    def _memory_context(self, current_input: str, limit: int = 6) -> str:
        """最近几轮对白（不含当前这句），给画像抽取消解指代用。

        为什么必须给：用户说「我以后都不要用国际站」时，主语（minimax）
        只在更早的轮次里。只把这一句丢给抽取模型，它只能猜 —— 实测猜成了
        "拒绝一切国际站"，于是几天后聊电商被这条记忆否掉。

        这对白**只用于判断指代**：证据（evidence）仍然必须来自当前这句，
        校验在 `core/profile_llm.validate_facts` 里，不从这里放宽。

        这里不包 try/except：`history_messages` 是纯切片，抛不出东西；
        真抛了也该让 `_schedule_memory_write` 那一层的日志看见。
        """
        msgs = self.context.history_messages(exclude_content=current_input or "")
        lines: List[str] = []
        for msg in msgs[-limit:]:
            content = (msg.content or "").strip().replace("\n", " ")
            if not content:
                continue
            role = "用户" if msg.role == "user" else "助手"
            lines.append(f"{role}：{content[:160]}")
        return "\n".join(lines)

    def _schedule_memory_write(self, user_input: str, answer: str = "") -> None:
        """把这一轮交给长期记忆管线(**异步**,不阻塞回答)。

        这里**不再每轮抽一条**。单句抽取的毛病是结构性的：一句话就足以
        生成一条"用户偏好"，而多轮才看得出来的模式反而永远沉淀不下来
        （用户原话：「记忆的总结不要是单独记住一句话，而是综合来看才能沉淀」）。

        现在的分工：

        - 用户明确说「记住…」→ 立即单条写入。结论的合法性就来自这句话，
          不该让他等攒满一段。
        - 其余 → 进累积窗口（`core/digest_window`），攒满一段再整体归纳。
          归纳出来的每条结论都必须有跨轮证据（`core/profile_digest`）。
        """
        if not self.persist_memory or not user_input:
            return

        from llm_chat_skill.core.memory.digest_window import window_for
        from llm_chat_skill.core.memory.memory_writer import (
            has_immediate_memory_request,
            looks_like_probe_request,
        )

        # 安全测试/攻击探测不是用户画像（实机：L 会话的注入/删库请求被归纳成
        # 长期 habit「用户常试探安全边界」）。这类输入不进累积窗口。
        if looks_like_probe_request(user_input):
            self.logger.info("Agent", "安全测试/探测类输入，跳过长期画像写入")
            return

        # 兜底：上一批轮次如果没攒满窗口、但已经陈旧（用户聊几句就走了），
        # 先把它们归纳掉，否则短会话的轮次会永远烂在内存窗口里。
        # 空闲阈值取会话 TTL 的一小部分，避免把"停顿几秒的连续对话"误判成结束。
        from llm_chat_skill.core.runtime.session_config import profile_digest_idle_s

        win = window_for(self.session_id)
        stale = win.take_stale(profile_digest_idle_s())
        if stale:
            self._spawn_memory_task(
                self.mem.long_term.digest(stale, session_id=self.session_id)
            )

        if has_immediate_memory_request(user_input):
            self._spawn_memory_task(
                self.mem.long_term.record_turn(
                    user_input,
                    session_id=self.session_id,
                    turn_id=self.turn_id,
                    context=self._memory_context(user_input),
                )
            )
            return

        batch = win.add(user_input, answer)
        if not batch:
            return
        self._spawn_memory_task(
            self.mem.long_term.digest(batch, session_id=self.session_id)
        )

    def _spawn_memory_task(self, coro) -> None:
        """把记忆写入的协程挂到后台：持引用防 GC，异常只记日志。

        `docs/13 §2.4`：记忆是锦上添花，不能因为它把回答拖慢或拖垮。
        """
        try:
            task = background_task(coro)
        except (RuntimeError, TypeError) as exc:
            # 起不来就把协程关掉，否则会留下 "never awaited" 告警
            coro.close()
            self.logger.warning("Agent", f"调度记忆写入失败: {exc}")
            return

        self._memory_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._memory_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                self.logger.warning("Agent", f"记忆写入异常: {exc}")

        task.add_done_callback(_done)

    async def flush_memory(self, timeout: float = 20.0) -> None:
        """等本轮启动的记忆写入任务完成（超时只告警，不挡回答）。

        显式「记住」是异步后台任务；不等它，进程退出 / 会话回收时可能
        丢掉用户刚要求记住的偏好（2026-12-23 实机探查）。
        """
        pending = [t for t in getattr(self, "_memory_tasks", ()) if not t.done()]
        if not pending:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True), timeout=timeout
            )
        except asyncio.TimeoutError:
            self.logger.warning("Agent", f"记忆写入未在 {timeout}s 内完成")

    # ===== 会话持久化(短期记忆) =====

    def _setup_session_persistence(self):
        """挂上持久化回调,并把该会话已有的历史恢复到 context。

        恢复时**直接**塞进 ``context.messages``,不走 ``add_message``,
        否则会把旧消息重复写回库里。
        """
        try:
            store = self.mem.short_term
            self._session_store = store
            store.ensure_session(self.session_id)
            self.context.sink = self._persist_message

            # reset 之前的内容不装回工作上下文(但仍保留在库里、可检索)
            reset_at = store.reset_at_seq(self.session_id)

            # 摘要只装回**覆盖到 reset 之后**的那一份。
            # 整份摘要都在 reset 之前 → 它讲的是"被用户主动清掉的旧话题",
            # 再塞回工作上下文等于 reset 没生效。
            cover = 0
            summary = store.latest_summary(self.session_id)
            if summary is not None:
                summary_cover = int(summary.cover_until_seq)
                if summary_cover > reset_at:
                    self.context.set_summary(summary.summary)
                    # 摘要覆盖到的绝对序号(滚动摘要的记账基准)
                    cover = summary_cover
                    self.context.rollup_cover_seq = cover
                else:
                    self.logger.info(
                        "Agent",
                        f"会话摘要已被 reset 覆盖(cover={summary_cover} <= reset={reset_at}),不装回",
                    )

            skip_before = max(cover, reset_at)

            # 只恢复"尚未被摘要覆盖"的消息,取最近若干条
            restored = store.recent_messages(
                self.session_id, limit=session_restore_limit()
            )
            for msg in restored:
                if msg.seq <= skip_before:
                    continue
                self.context.messages.append(
                    Message(
                        role=msg.role,
                        content=msg.content,
                        seq=msg.seq,
                        tool_tasks=msg.tool_tasks,
                        images=list(msg.images or []) or None,
                    )
                )
            # 恢复"上一轮的工具计划" —— 重试要用。
            # 注意空列表也是有效状态(那一轮不需要工具),所以判空用 is not None。
            for msg in reversed(self.context.messages):
                if msg.tool_tasks is not None:
                    self.context.last_tool_tasks = msg.tool_tasks
                    break
            if restored:
                self.logger.info(
                    "Agent",
                    f"恢复会话历史: {self.session_id} "
                    f"(跳过前 {skip_before} 条,载入 {len(self.context.messages)} 条)",
                )
        except Exception as exc:
            # 持久化不可用时退回纯内存模式,不能影响主流程
            self.logger.warning("Agent", f"会话持久化初始化失败: {exc}")
            self._session_store = None
            self.context.sink = None

    def _persist_message(self, msg: Message):
        """把一条消息写入会话库(由 Context.sink 回调触发)。

        落库后把绝对序号回填到 ``msg.seq`` —— 滚动摘要按它记账。
        ``tool_tasks`` 一起落库 —— 会话恢复后才知道上一轮调了哪些工具。
        """
        if self._session_store is None:
            return
        try:
            from llm_chat_skill.core.runtime.image_payload import normalize_image_meta

            seq = self._session_store.append_message(
                session_id=self.session_id,
                role=msg.role,
                content=msg.content,
                turn_id=self.turn_id,
                tool_tasks=msg.tool_tasks,
                images=normalize_image_meta(msg.images) if msg.images else None,
                usage=usage_snapshot() if msg.role == "assistant" else None,
                artifacts=msg.artifacts,
            )
            msg.seq = int(seq)
        except Exception as exc:
            self._unsaved_turn = self.turn_id
            self.logger.warning("Agent", f"会话消息落库失败: {exc}")

    async def _maybe_rollup(self):
        """会话过长时把早期内容压成滚动摘要。

        **原文不删除** —— 只是给 LLM 一个压缩视图;存储始终全量保留。
        """
        if self._session_store is None:
            return
        try:
            await self.mem.short_term.rollup(
                self.context,
                session_id=self.session_id,
                logger=self.logger,
            )
        except Exception as exc:
            self.logger.warning("Agent", f"会话摘要滚动失败: {exc}")

    def _flush_digest_window(self) -> None:
        """把窗口里剩下的轮次交出去归纳。

        为什么在 reset 时一定要冲：`reset` 之后这些轮次不会再参与任何一次
        归纳（上下文已经清空），不冲就等于白攒 —— 用户聊了三轮才说出的
        "以后都按这个来"，会随着 reset 一起消失。
        """
        if not self.persist_memory:
            return
        # 这里不包 try：`window_for` / `flush` 都是纯内存操作（dict + list），
        # 真正的失败点在后台 task 里，由 `_spawn_memory_task` 的 done 回调记录
        from llm_chat_skill.core.memory.digest_window import window_for

        batch = window_for(self.session_id).flush()
        if not batch:
            return
        self._spawn_memory_task(
            self.mem.long_term.digest(batch, session_id=self.session_id)
        )
