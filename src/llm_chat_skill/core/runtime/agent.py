"""Agent 核心 - 多智能体协作"""
import asyncio
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional

from llm_chat_skill.agents.manager import ManagerAgent, IntentType
from llm_chat_skill.agents.learning import LearningAgent
from llm_chat_skill.agents.orchestrator import OrchestratorAgent
from llm_chat_skill.agents.skill_trainer import SkillTrainer
from llm_chat_skill.core.runtime.agent_feedback import EMPTY_ANSWER_TEXT, FeedbackMixin  # noqa: F401  (对外 re-export)
from llm_chat_skill.core.runtime.agent_decisions import DecisionMixin
from llm_chat_skill.core.runtime.agent_intents import QuickIntentMixin
from llm_chat_skill.core.runtime.agent_memory import MemoryPersistenceMixin
from llm_chat_skill.core.runtime.agent_turn import TurnPipelineMixin
from llm_chat_skill.core.runtime.context import Context
from llm_chat_skill.core.runtime.critic import ExecutionCritic, build_execution_context
from llm_chat_skill.core.runtime.dag import DAGExecutor
from llm_chat_skill.core.runtime.identity import IdentityContext
from llm_chat_skill.core.memory.memory import get_memory_store
from llm_chat_skill.core.memory.memorykit import get_memory
from llm_chat_skill.core.runtime.turn_context import TurnContext
from llm_chat_skill.infra.config import config
from llm_chat_skill.core.runtime.events import (
    EV_ERROR,
    EV_MESSAGE_DELTA,
)
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.core.policy.exception_policy import downgrade


_sync_loop: Optional[asyncio.AbstractEventLoop] = None
#: 同步入口的互斥锁 —— 同一 loop 不能被两个线程同时 run_until_complete
_sync_lock = threading.Lock()


def _get_sync_loop() -> asyncio.AbstractEventLoop:
    """同步适配器专用的事件循环(整个进程复用一个)。

    复用而不是每次 ``asyncio.run`` 新建 loop:工具里的 httpx AsyncClient
    会绑定到首次使用的 loop,换 loop 后复用会报 "Event loop is closed"。
    """
    global _sync_loop
    if _sync_loop is None or _sync_loop.is_closed():
        _sync_loop = asyncio.new_event_loop()
    return _sync_loop


def _run_sync(coro):
    """在同步上下文中执行协程。

    - 当前线程没有运行中的事件循环:在复用的 sync loop 上执行
    - 已经有运行中的事件循环(例如在 async 代码里误用同步入口):
      放到独立线程的新 loop 上执行,避免 "asyncio.run() cannot be called
      from a running event loop"。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        with _sync_lock:
            return _get_sync_loop().run_until_complete(coro)

    import concurrent.futures

    def _run_in_thread():
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_run_in_thread).result()


class Agent(FeedbackMixin, MemoryPersistenceMixin, DecisionMixin, QuickIntentMixin, TurnPipelineMixin):
    """多智能体协作入口"""

    def __init__(
        self,
        session_id: str = "default",
        persist_session: bool = False,
    ):
        self.session_id = session_id
        self.logger = get_logger()
        self.trace_id = f"session-{session_id}-{int(time.time())}"

        # M0-01:每次 handle() 生成新的四级标识
        self.identity: Optional[IdentityContext] = None
        self.execution_id: str = ""
        self.turn_id: str = ""

        self.manager = ManagerAgent()
        self.learning = LearningAgent()
        self.orchestrator = OrchestratorAgent()
        self.dag = DAGExecutor(self.learning)
        self.trainer = SkillTrainer()
        self.critic = ExecutionCritic(get_memory_store())

        self.context = Context()
        self.dag_enabled = bool(config.skill_dag_enabled)

        # 记忆三层门面：工作 / 短期 / 长期（见 core/memorykit/__init__.py 的职责表）
        # 主链只认这三张脸，不再直接摸底层 store。
        self.mem = get_memory()
        #: 本轮的工作记忆，在 handle() 里 begin_turn 创建
        self.working = None
        #: 执行上下文的 contextvar token（轮末 reset 用），由 _begin_turn 设置
        self._exec_tokens: tuple = ()

        # 会话持久化(短期记忆):仅在服务端会话里开启
        self.persist_session = bool(persist_session)
        self._session_store = None
        if self.persist_session:
            self._setup_session_persistence()

        # 用户画像写入(长期记忆):跟随 semantic_memory_enabled 开关
        self.persist_memory = bool(getattr(config, "semantic_memory_enabled", False))
        self._memory_tasks: set = set()
        self._profile_cache: Optional[str] = None
        #: 能力清单缓存(每轮清一次,见 _get_capability_block)
        self._capability_cache: Optional[str] = None

        # 用户纠正信号(自演化的质量信号):
        # 上一轮的执行上下文 —— 下一轮如果用户在纠正,就用它重评
        self._last_exec_ctx = None
        # 最近若干轮的执行上下文(供前端对历史消息打「不对」)
        self._exec_ctxs: "OrderedDict[str, Any]" = OrderedDict()
        # execution_id → 该轮最终回答，供隐式纠正按内容定位目标轮次
        self._exec_answer_texts: "OrderedDict[str, str]" = OrderedDict()
        # 后台反馈重评任务
        self._feedback_tasks: set = set()
        #: 轮末"附加价值"任务（critic / 技能收割 / 工具自修复）。
        #: 这些任务不影响本轮回答的正确性，但**曾经被 await**，
        #: 会话队列又是串行的 → 用户下一条消息要等它们跑完（实测 13s）。
        self._bg_tasks: set = set()
        self.memory = self.critic.memory

    # ===== 用户画像写入(长期记忆) =====

    def _get_profile_block(self, query: str = "") -> str:
        """本轮的用户画像块(**每轮只读一次**)。

        读取失败一律返回空串 —— 画像读不到不能影响回答。

        `query` 传本轮用户输入：**限定场景**的画像只在话题相关时才注入
        （"在 minimax 上用国内站"不该在聊电商时出现）。

        缓存在 `self._profile_cache` 里,`handle()` 开头清空:
        上一轮的画像写入是异步的,同一轮内重复读没有意义,
        但**下一轮**必须读到最新值。
        """
        if self._profile_cache is not None:
            return self._profile_cache
        block = ""
        if self.persist_memory:
            try:
                # 长期记忆的唯一读入口（画像 ≤400 字，常驻注入）
                block = self.mem.long_term.profile_block(query=query)
            except Exception as exc:
                self.logger.warning("Agent", f"读取用户画像失败: {exc}")
        self._profile_cache = block
        return block

    def _get_capability_block(self) -> str:
        """本轮的能力清单(**每轮只读一次**)。

        为什么要注入:回答层的 system prompt 如果只说"你是回答助手",
        模型被问"你能做什么"时会退回基础模型的通用自我认知
        ——"我只是个文本模型,不能执行代码"。哪怕系统里明明有执行环境。

        实机踩过:用户问"能不能执行代码/发网络请求/读写文件",
        agent 一条条回答"不能"。它不知道自己兜里有什么。
        """
        if self._capability_cache is not None:
            return self._capability_cache
        block = ""
        try:
            from llm_chat_skill.core.policy.capabilities import build_capability_block

            block = build_capability_block()
        except Exception as exc:
            self.logger.warning("Agent", f"生成能力清单失败: {exc}")
        self._capability_cache = block
        return block

    # ===== 目标循环配置 =====

    def _goal_loop_enabled(self) -> bool:
        """要不要跑多轮（关掉就退化成"只跑一轮"，和旧行为一致）。"""
        try:
            from llm_chat_skill.infra.config import config

            return bool(getattr(config, "goal_loop_enabled", True))
        except Exception:
            return True

    def _goal_max_cycles(self) -> int:
        """cycle 熔断 —— 不是预算（docs/28 §3.1），正常路径碰不到。"""
        try:
            from llm_chat_skill.infra.config import config

            # 旧键 goal_max_rounds 作兼容读
            value = getattr(config, "goal_max_cycles", None)
            if value is None:
                value = getattr(config, "goal_max_rounds", 8)
            return max(1, int(value))
        except Exception:
            return 8

    def _goal_max_rounds(self) -> int:
        """旧名保留（内部还有调用点），等价于 cycle 熔断。"""
        return self._goal_max_cycles()

    def _goal_max_steps(self) -> int:
        """步数预算 —— 真正的主闸门。"""
        try:
            from llm_chat_skill.infra.config import config

            return max(1, int(getattr(config, "goal_max_steps", 120)))
        except Exception:
            return 120

    def _goal_budget_s(self) -> float:
        """总时长预算 —— 第二道闸。"""
        try:
            from llm_chat_skill.infra.config import config

            return max(10.0, float(getattr(config, "goal_time_budget_s", 300)))
        except Exception:
            return 300.0

    # ===== 方法论自增长（后台，不阻塞回答） =====

    async def _harvest_skill(self, user_input: str, tool_results: Dict,
                             rounds: int, planned_tasks: List,
                             session_id: str = "") -> None:
        """把一次成功的多步任务记进**能力档案**，够格了才产出技能。

        注意时序变了：这里不再"做完就产一条技能"，
        而是记账 —— 同类观察攒够次数才晋升，已晋升的走修订。

        **永远不抛异常**：这是附加价值，失败不能影响主流程。
        """
        try:
            from llm_chat_skill.infra.config import config

            if not getattr(config, "skill_harvest_enabled", True):
                return
            from llm_chat_skill.core.skills.skill_harvest import harvest

            specs = {}
            for t in (planned_tasks or []):
                try:
                    specs[t.id] = {"type": t.type, "params": dict(t.params or {})}
                except Exception:
                    continue
            outcome = await harvest(
                user_input,
                tool_results,
                rounds=rounds,
                task_specs=specs,
                session_id=session_id,
            )
            if outcome.status in ("drafted", "revision"):
                label = "产出修订" if outcome.status == "revision" else "够格，产出技能草稿"
                self.logger.info(
                    "Agent", f"{label}: {outcome.skill.name}（档案 {outcome.competence_key}）"
                )
            elif outcome.reason:
                self.logger.info("Agent", f"沉淀[{outcome.status}] {outcome.reason}")
        except Exception as exc:
            self.logger.warning("Agent", f"方法论提炼失败(忽略): {exc}")

    async def _repair_tools(self) -> None:
        """检查有没有"自己造的、反复失败"的工具，有就试着修一版。

        **永远不抛异常** —— 自修复是附加价值，失败不能影响主流程。
        只修有 create_tool 提案的工具；内置工具源码不动。
        """
        try:
            from llm_chat_skill.infra.config import config

            if not getattr(config, "tool_repair_enabled", True):
                return
            from llm_chat_skill.core.policy.tool_health import get_health_store
            from llm_chat_skill.core.policy.tool_repair import auto_repair

            bad = get_health_store().unhealthy()
            if not bad:
                return
            results = await auto_repair(max_repairs=1)
            for r in results:
                if r.published:
                    self.logger.info("Agent", f"自动修复工具: {r.tool} -> {r.reason}")
                elif r.attempted:
                    self.logger.info("Agent", f"尝试修复未成功: {r.tool} — {r.reason}")
        except Exception as exc:
            self.logger.warning("Agent", f"工具自修复失败(忽略): {exc}")

    # ===== 分阶段耗时记录 =====

    def _new_trace(self):
        """建一条本轮 trace(观测失败绝不能影响业务)"""
        try:
            from llm_chat_skill.core.runtime.trace import TurnTrace

            scope = ""
            agent_id = "main"
            try:
                from llm_chat_skill.core.runtime.exec_context import get_exec_context

                ctx = get_exec_context()
                scope = ctx.scope_key
                agent_id = ctx.agent_id or "main"
            except Exception as exc:
                downgrade(exc, where='core/agent.py')
            return TurnTrace(
                trace_id=self.trace_id,
                session_id=self.session_id,
                turn_id=self.turn_id,
                scope=scope,
                agent_id=agent_id,
            )
        except Exception:
            return None

    def _finish_trace(self, trace, turn_start: float, *, error: str = "") -> None:
        """收尾并落盘"""
        if trace is None:
            return
        try:
            from llm_chat_skill.core.runtime.trace import STAGE_TOTAL, get_trace_recorder

            trace.since(STAGE_TOTAL, turn_start)
            if error:
                trace.error = error[:200]
            get_trace_recorder().record(trace)
        except Exception as exc:
            self.logger.warning("Agent", f"记录 trace 失败: {exc}")

    async def _begin_turn(self, tc: TurnContext) -> None:
        """一轮的准备工作 —— 身份、执行上下文、工作记忆、画像、trace。

        这些都是 `handle` 的**前置副作用**（contextvar、Context、异步写画像），
        每轮只做一次。结果全部写进 `tc`，后面的 stage 只读 `tc`，
        不再靠局部变量在函数之间传递。
        """
        user_input = tc.user_input
        # 只发图片、不写字：空串会被 L0 结构守卫判成「空输入 → 澄清」，
        # 模型反而说没收到图片。有可用图片时补一句默认提问再往下走。
        from llm_chat_skill.core.runtime.image_payload import resolve_input_text

        resolved = resolve_input_text(user_input, tc.images)
        if resolved != user_input:
            user_input = resolved
            tc.user_input = resolved
        self.context.metadata.pop("correction_target_excerpt", None)
        # 先清空上一轮的 token：若本轮在建上下文之前就失败，
        # finally 里的 reset 也不会误动上一轮残留的 token。
        self._exec_tokens = ()
        # M0-01:每次 handle 生成新的 execution_id,同 session 多轮不互相覆盖
        self.identity = IdentityContext(
            session_id=self.session_id,
        )
        self.execution_id = self.identity.execution_id
        self.turn_id = self.identity.turn_id
        self.trace_id = self.identity.execution_id

        # 执行上下文：这一轮"是谁在跑、跑在哪个隔离空间"。
        # 工具层（python_exec / write_script）靠它决定写入哪个目录 ——
        # 没有它就是全局单例目录,并发时会串味（docs/17 P0-2）。
        try:
            from llm_chat_skill.core.runtime.exec_context import set_exec_context

            self._exec_tokens = set_exec_context(
                session_id=self.session_id,
                execution_id=self.execution_id,
                agent_id="main",
            )
        except Exception:
            self._exec_tokens = ()

        # 工作记忆：这一轮的工作台（计划 / 工具结果 / 结论）。
        # 一轮一个，轮末在 finally 里 end_turn —— 不清就是内存泄漏。
        self.working = self.mem.begin_turn(
            execution_id=self.execution_id,
            session_id=self.session_id,
        )

        # 会话过长时先滚动一次摘要(原文不删除,只是给 LLM 一个压缩视图)
        await self._maybe_rollup()

        self.context.add_user_message(user_input, images=tc.images)
        self.logger.info("Agent", f"INPUT: {user_input[:50]}")
        # 上一轮若发了决策卡，本轮先解析用户的选择/自定义意见（消费即清空）
        self._resolve_pending_decision(tc)

        # 用户画像与能力清单:每轮取一次,规划与回答生成共用同一份
        # (避免两处读不一致)
        self._profile_cache = None
        self._capability_cache = None
        # 上一轮的 emitter 可能还挂着（那一轮已经结束），先清掉
        try:
            from llm_chat_skill.core.runtime.event_bus import clear_emitter

            clear_emitter()
        except Exception as exc:
            downgrade(exc, where='core/agent.py')
        profile_block = self._get_profile_block(user_input)
        # 自述型提问（"你记得我什么"）在 task 路径同样要看到全量画像清单 ——
        # 原来只有 chitchat 快捷分支补了它（2026-12-24 复测：判成 task 后模型答"没拿到"）
        try:
            from llm_chat_skill.core.memory.profile_selfquery import selfquery_block

            extra = selfquery_block(user_input, self.mem.long_term)
            if extra:
                profile_block = (profile_block + "\n\n" + extra).strip()
        except (OSError, RuntimeError, ValueError, AttributeError) as exc:
            downgrade(exc, where='core/agent.py')
        capability_block = self._get_capability_block()

        # 分阶段耗时记录(产品化的最低观测要求,见 core/trace.py)
        trace = self._new_trace()
        if trace is not None:
            trace.profile_chars = len(profile_block or "")

        # ===== 用户纠正检测 =====
        # 本轮输入可能是在纠正**上一条**回答 —— 那是自演化唯一的 ground truth,
        # 必须接进去,否则 critic 永远只知道"工具调没调通"。
        signal = self._detect_correction(user_input)
        if signal is not None:
            fut = self._apply_correction(signal)
            if fut is not None:
                tc.pending_async.append(fut)

        tc.profile_block = profile_block
        tc.capability_block = capability_block
        tc.trace = trace

    def _make_emitter(self, on_event, pending_async: list):
        """把一轮的事件派发器做成闭包。

        规则：
        - 同步 `on_event`：直接调
        - 异步 `on_event`：把协程挂到 `pending_async`，由 `_drain_pending` 按顺序 await
          （不能 ensure_future 直接调度，否则回调会并发执行、事件乱序）
        """
        def emit(event: str, payload: dict):
            """派发事件。
            - 同步 on_event: 直接调用
            - 异步 on_event: 创建 future + 串行 await(由 _drain_pending 完成)
              不能用 ensure_future 调度,否则 sleep 0.01s 的回调会并发跑、append 乱序。
            """
            # 最终回答带上 execution_id —— 前端要靠它把「👍/👎」关联到具体那条回答
            if event == "message_final" and self.execution_id:
                payload = {**payload, "execution_id": self.execution_id,
                           "turn_id": self.turn_id}
            if on_event is None:
                return
            if not asyncio.iscoroutinefunction(on_event):
                try:
                    on_event(event, payload)
                except Exception as exc:
                    downgrade(exc, where='core/agent.py')
                return
            try:
                # 把"调用 on_event 并返回结果"包装成 future
                fut: asyncio.Future = asyncio.Future()

                async def _wrap():
                    try:
                        await on_event(event, payload)
                        if not fut.done():
                            fut.set_result(None)
                    except Exception as e:
                        if not fut.done():
                            fut.set_exception(e)

                # 关键:不立即 schedule _wrap,挂到 pending,等 drain 时串行 await。
                # 用一个 _deferred 协程持有 _wrap 引用,让 event loop 在 await 时才启动。
                async def _deferred():
                    await _wrap()

                # 保存 _deferred 协程本身,drain 时用 ensure_future 启动并 await
                pending_async.append(_deferred())
            except Exception as exc:
                downgrade(exc, where='core/agent.py')
        return emit

    async def _drain_pending(self, pending_async: list) -> None:
        """按 emit 顺序串行 await 所有 pending 任务。"""
        while pending_async:
            batch = pending_async[:]
            pending_async.clear()
            for coro in batch:
                try:
                    await asyncio.ensure_future(coro)
                except Exception as exc:
                    downgrade(exc, where='core/agent.py')
    async def _stream_answer(
        self,
        user_input: str,
        tool_results: dict,
        skill,
        *,
        profile_block: str,
        capability_block: str,
        goal_note: str,
        trace,
        turn_start: float,
        emit,
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """流式生成回答，同时记录「首 token 延迟」与「生成长度」。"""
        from llm_chat_skill.core.runtime.trace import STAGE_FIRST_TOKEN, STAGE_GENERATE

        from llm_chat_skill.core.runtime.answer_filter import ToolCallFilter

        buf = []
        gen_start = time.perf_counter()
        first_seen = False
        # 跨 token 过滤模型幻觉出来的 <tool_call> 等标记，避免把内部标记
        # 当正文推给用户（实机踩过：报销表那次输出了半截 tool_call + 代码）。
        answer_filter = ToolCallFilter()
        async for d in self.orchestrator.stream(
            user_input, tool_results, skill, self.context,
            profile_block=profile_block,
            capability_block=capability_block,
            goal_note=goal_note,
            images=images,
        ):
            for safe in answer_filter.feed(d):
                if not safe:
                    continue
                if trace is not None and not first_seen:
                    trace.since(STAGE_FIRST_TOKEN, turn_start)
                    first_seen = True
                buf.append(safe)
                emit(EV_MESSAGE_DELTA, {"delta": safe})
        for safe in answer_filter.flush():
            buf.append(safe)
            emit(EV_MESSAGE_DELTA, {"delta": safe})
        if trace is not None:
            trace.since(STAGE_GENERATE, gen_start)
        return self._ensure_answer("".join(buf))

    def _new_turn_context(
        self,
        user_input: str,
        images: Optional[List[Dict[str, Any]]],
        client_meta: Optional[Dict[str, Any]] = None,
    ) -> TurnContext:
        """建本轮的 TurnContext（`handle` 只做编排，不在这里拼参数）。"""
        return TurnContext(
            user_input=user_input,
            start=time.time(),
            turn_start=time.perf_counter(),
            images=list(images or []),
            client_meta=dict(client_meta or {}),
        )

    async def handle(
        self,
        user_input: str,
        on_event: Optional[Callable] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        client_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        """跑一轮对话。

        这里只表达"这一轮怎么走"：准备 → 规划 → 分流 → 执行 → 生成 → 落库 → 收尾。
        每一步的实现都在对应的 stage 方法里，跨 stage 的状态全在 `TurnContext` 上 ——
        不再靠闭包捕获十几个局部变量（那正是它以前拆不动的原因）。

        `images` 是用户这一轮粘进来的图片（只放路径）。规划和回答两层都会
        把它转成多模态 content —— 规划层要"看得见图"才知道该调什么工具。
        """
        tc = self._new_turn_context(user_input, images, client_meta)
        # `_begin_turn` 也必须在 try 内 —— 它会设置 exec context token、
        # 创建工作记忆。若它抛异常而 finally 没跑，这些副作用就泄漏到下一轮。
        try:
            await self._begin_turn(tc)
            tc.emit = self._make_emitter(on_event, tc.pending_async)
            self._install_global_emitter(tc)

            await self._plan_turn(tc)

            # 意图不明 → L3 澄清；需要拍板 → 决策卡（均零工具调用）
            if await self._handle_early_exits(tc):
                return tc.answer

            # 本轮正常推进 → 澄清计数归零。
            # 限制的是**连续**澄清:用户答完能问出结果,就允许下一轮再问。
            self._reset_clarify_state()

            # 快捷意图：闲聊 / 教导 / 重试 各自是一个 stage
            quick = await self._handle_quick_intents(tc)
            if quick is not None:
                # finally 里的 _finish_trace 用 `ans` 记 reply_chars ——
                # 快捷意图的回答必须回填，否则 trace 显示"回复 0 字"。
                tc.answer = quick
                return tc.answer

            await self._execute_goal_loop(tc)

            # 循环中途才发现"缺关键信息"：走澄清层，而不是让回答层硬编。
            if tc.plan is not None and tc.plan.intent == IntentType.CLARIFY:
                tc.answer = await self._handle_clarification(tc)
                return tc.answer

            tc.answer = await self._synthesize(tc)
            self._persist_turn(tc)
            return tc.answer

        except Exception as e:
            self.logger.error("Agent", f"ERROR: {e}")
            tc.emit(EV_ERROR, {"message": str(e)})
            tc.error = str(e)
            raise
        finally:
            await self._end_turn(tc)

    def _install_global_emitter(self, tc: TurnContext) -> None:
        """把 emitter 放进执行上下文。

        工具（如 run_subagents）和子智能体深处没有 `on_event` 参数可传，
        靠这个把进度事件推出来。

        注意 `tc.emit` 是**同步**函数（它把协程塞进 `pending_async` 再统一 await），
        而 event_bus 需要 async 接口，所以这里包一层。
        """
        try:
            from llm_chat_skill.core.runtime.event_bus import set_emitter

            async def _async_emit(event: str, payload: dict):
                tc.emit(event, payload)

            set_emitter(_async_emit)
        except Exception as exc:
            downgrade(exc, where='core/agent.py')

    def _persist_turn(self, tc: TurnContext) -> None:
        """阶段 5：把这一轮的轨迹交给后台（critic / 技能收割 / 工具自修复）。

        **这些任务不 await**（`_spawn_background`）—— 它们只产出附加价值：
        质量评分、技能沉淀、工具自修复。任何一个慢都不该让用户等，
        更不该让**下一条消息**排在它后面。

        实机（2026-12）：三项加起来 13s，而它们全跑在 `_end_turn` 里，
        会话队列串行 → 用户看到的"回答完了但发不出下一句"就是这个。
        """
        # 记下执行 id → 最终回答，供隐式纠正按内容定位被纠正的轮次
        if self.execution_id and tc.answer:
            self._exec_answer_texts[self.execution_id] = tc.answer
            while len(self._exec_answer_texts) > 20:
                self._exec_answer_texts.popitem(last=False)
        # 长期记忆：把「这一问 + 这一答」交进累积窗口。
        #
        # 为什么放在轮末而不是轮首：归纳要看的是"用户问了什么、助手答了什么、
        # 他接着又怎么纠正" —— 这些在本轮结束前才齐。轮首只有一句提问，
        # 那正是"记住一句话"的做法。
        self._schedule_memory_write(tc.user_input, tc.answer)

        execution_context = build_execution_context(
            trace_id=self.trace_id,
            scenario=tc.skill_name or "",
            intent=tc.plan.intent,
            selected_skill=tc.skill_name,
            tool_results=tc.tool_results,
            latency_ms=tc.duration_ms,
            # M0-02:传入任务规格,让 critic 拿到真实工具名/retry/fallback
            task_specs={
                t.id: {
                    "type": t.type,
                    "retry": t.retry,
                    "timeout_s": t.timeout_s,
                    "fallback_to": t.fallback_to,
                }
                for t in tc.planned_tasks
            },
            # M0-01:四级标识
            execution_id=self.execution_id,
            turn_id=self.turn_id,
            session_id=self.identity.session_id if self.identity else self.session_id,
        )
        # 工具自修复：自己造的工具反复失败 → 让它自己修一版
        # （后台跑，不阻塞回答；只动 agent 自己造的，内置源码不碰）
        # 以下三项**都只产出附加价值**，一律挂后台、当场不 await。
        # 顺序无关紧要，但都排在回答之后启动，避免抢本轮的执行资源。
        self._spawn_background("repair_tools", self._repair_tools())
        # 方法论自增长：**只有真的做完了**才沉淀经验
        # （失败的轨迹没有复用价值）
        if tc.goal is not None and tc.goal.completed:
            self._spawn_background(
                "harvest_skill",
                self._harvest_skill(
                    tc.user_input, tc.tool_results, tc.goal.rounds,
                    tc.planned_tasks,
                    session_id=self.identity.session_id if self.identity else self.session_id,
                ),
            )

        # critic：算质量分、记技能使用结果、产出改进补丁。
        # **不能等它** —— 它要打模型、写补丁，实测 10s 量级。
        self._spawn_background(
            "critic", self._evaluate_with_skill_quality(execution_context)
        )
        # 存住这一轮的执行上下文 —— 下一轮用户如果纠正,
        # 就能拿它重评(docs/14 §2.3)
        self._last_exec_ctx = execution_context
        if execution_context.execution_id:
            self._exec_ctxs[execution_context.execution_id] = execution_context
            # 只留最近 20 轮,别无限涨
            while len(self._exec_ctxs) > 20:
                self._exec_ctxs.popitem(last=False)

    def _spawn_background(self, label: str, coro) -> None:
        """把"附加价值"任务挂到后台：持引用防 GC，异常只记日志。

        ## 为什么不能 await

        critic / 技能收割 / 工具自修复都是**锦上添花**：它们失败不影响
        这一轮回答的正确性，但都很慢（critic 要打模型，10s 量级）。
        以前它们挂在 `pending_async` 里由 `_end_turn` 统一 await，
        而会话队列是**串行**的 —— 后果是用户发下一条消息时，
        上一轮的后台任务还没跑完，整条队列跟着等（实测 13s）。

        ## 为什么不直接 create_task

        不持引用的话，任务可能在跑完前被 GC 回收（asyncio 文档明确要求持引用）；
        异常也没有人接，会变成 "Task exception was never retrieved"。

        Args:
            label: 日志里用的名字，出问题能定位是哪一项。
            coro: 协程对象。**调度失败时会被 close**，否则留下 never awaited 告警。
        """
        try:
            task = asyncio.create_task(coro, name=f"bg:{label}")
        except (RuntimeError, TypeError) as exc:
            try:
                coro.close()
            except Exception as close_exc:
                downgrade(close_exc, where="core/agent.py::_spawn_background")
            self.logger.warning("Agent", f"后台任务调度失败({label}): {exc}")
            return

        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                self.logger.warning("Agent", f"后台任务失败({label}): {exc}")

        task.add_done_callback(_done)

    async def cancel_background(self) -> None:
        """会话回收/关停时取消所有在途后台任务，避免遗留 pending task。"""
        tasks = [
            t
            for group in (
                getattr(self, "_bg_tasks", ()),
                getattr(self, "_memory_tasks", ()),
                getattr(self, "_feedback_tasks", ()),
            )
            for t in tuple(group)
            if not t.done()
        ]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def flush_background(self, timeout: float = 0.0) -> None:
        """等后台任务跑完（测试 / 关停 / 需要顺序保证时用）。

        `timeout` 为 0 表示无限等；超时只告警不抛 —— 后台任务永远不能
        把调用方拖垮。

        **只做一次快照，不循环**：任务完成后由 done_callback 从集合里摘掉，
        而回调是 `call_soon` 投递的，`gather` 返回时它可能还没跑。
        写成 `while self._bg_tasks: await gather(...)` 会在
        "已经完成但还没被摘掉"的状态里空转（实测直接把测试跑挂）。
        """
        pending = [t for t in self._bg_tasks if not t.done()]
        if not pending:
            # 顺手把已完成的摘掉：否则集合会一直挂着旧引用
            self._bg_tasks = {t for t in self._bg_tasks if not t.done()}
            return

        gathered = asyncio.gather(*pending, return_exceptions=True)
        if timeout and timeout > 0:
            try:
                await asyncio.wait_for(gathered, timeout=timeout)
            except asyncio.TimeoutError:
                self.logger.warning(
                    "Agent", f"后台任务未在 {timeout}s 内完成: {len(pending)} 个"
                )
                return
        else:
            await gathered

        # 回调可能还没执行，这里主动把已完成的摘掉，避免集合长期挂着旧引用
        for task in list(self._bg_tasks):
            if task.done():
                self._bg_tasks.discard(task)

    async def _end_turn(self, tc: TurnContext) -> None:
        """轮末收尾：还原执行上下文、drain 事件、收 trace、收工作记忆。

        **不管这一轮成功还是抛异常，都必须走这里** —— 它是生命周期边界。

        **只 drain 事件回调**（顺序必须保证，否则前端收到的事件乱序）。
        critic / 技能收割 / 工具自修复已经由 `_persist_turn` 挂到后台，
        不在这里等 —— 等了就会把下一条消息堵在会话队列里。
        """
        # 还原执行上下文（子智能体各自设置自己的 agent_id）
        try:
            from llm_chat_skill.core.runtime.exec_context import reset_exec_context

            reset_exec_context(self._exec_tokens)
        except Exception as exc:
            downgrade(exc, where='core/agent.py')

        # 统一 await 所有异步 emit,保证事件按 emit 顺序完成
        if tc.pending_async:
            results = await asyncio.gather(*tc.pending_async, return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    self.logger.warning("Agent", f"emit task failed: {r}")

        if tc.trace is not None:
            tc.trace.reply_chars = len(tc.answer)
            self._finish_trace(tc.trace, tc.turn_start, error=tc.error)

        # 工作记忆收尾：失败先落盘取证，然后清空。
        # **必须在这里做** —— 它是一轮的生命周期边界，而不是 GC 的事。
        try:
            dumped = self.mem.end_turn(
                self.working,
                failed=bool(tc.error),
                reason=(tc.error or "")[:200],
            )
            if dumped:
                self.logger.info("Agent", f"本轮失败，工作记忆已落盘: {dumped}")
        except Exception as exc:
            self.logger.warning("Agent", f"工作记忆收尾失败: {exc}")
        finally:
            self.working = None

        # 等本轮画像写入落库，避免「记住了」却因进程退出丢失
        await self.flush_memory()

    def reset(self):
        """清空工作上下文。

        **不删除已落库的消息** —— 会话内容始终保留、可检索;
        只是把"工作上下文"的起点挪到当前位置,恢复会话时不再装回旧内容。
        """
        self._flush_digest_window()
        self.context.clear()
        # 工作记忆跟着一起清 —— reset 的语义是"忘掉这一轮在做什么"
        if self.working is not None:
            try:
                self.mem.end_turn(self.working)
            except Exception as exc:
                downgrade(exc, where='core/agent.py')
            self.working = None
        if self._session_store is not None:
            try:
                self.mem.short_term.reset(self.session_id)
            except Exception as exc:
                self.logger.warning("Agent", f"标记会话重置失败: {exc}")
        self.logger.info("Agent", "RESET")

    def chat(
        self,
        user_input: str,
        on_event: Optional[Callable] = None,
    ) -> str:
        """同步适配入口 —— 供脚本 / 测试等同步调用方使用。

        内部走与 WebSocket 完全相同的异步主链路 ``handle()``,
        避免出现两套行为不一致的实现。
        """
        return _run_sync(self.handle(user_input, on_event))

    # ===== 实体提取(给 Skill DAG 的 ${user_input.x} 用) =====

    _KNOWN_CITIES = {
        "北京", "上海", "广州", "深圳", "杭州", "成都", "武汉",
        "西安", "重庆", "厦门", "南京", "天津", "苏州", "青岛",
        "长沙", "大连", "沈阳", "郑州", "哈尔滨", "长春", "南昌",
        "合肥", "昆明", "福州", "济南", "太原", "石家庄", "兰州",
        "乌鲁木齐", "呼和浩特", "南宁", "贵阳", "海口", "银川", "西宁",
        "拉萨", "香港", "澳门", "台北",
    }

    def _get_last_tool_tasks(self) -> Optional[List[Dict]]:
        """获取上一次的 tool_tasks"""
        return self.context.get_last_tool_tasks()

    async def _complete_teaching(self, user_input: str, questions: str) -> str:
        """交互式教导: 使用 LLM 补充信息并完成教导"""
        self.logger.info("Agent", "进入交互式教导流程")

        # 先询问用户需要补充的信息
        prompt = f"""用户想要教一个技能,但提供的信息不完整。

原始输入: {user_input}

{questions}

请用友好的方式询问用户补充信息:"""

        try:
            # Agent 本身不是 BaseAgent,借用 orchestrator 的 LLM 客户端
            response = await self.orchestrator.llm.chat([
                {"role": "user", "content": prompt},
            ])
            # M1-07:不要把助手的追问当作用户消息回写 context。
            # 追问由调用方以 assistant 身份写入;用户消息在 handle() 入口已写入。
            return response
        except Exception as e:
            self.logger.error("Agent", f"交互式教导失败: {e}")
            return "好的，请继续告诉我更多信息。"

    def _extract_entities(self, text: str) -> Dict[str, Any]:
        """轻量实体提取。

        当前支持:
        - city:  已知中国城市名(直接字典匹配)
        - date:  today / tomorrow / YYYY-MM-DD
        """
        out: Dict[str, Any] = {}
        # 按"在输入里出现的位置"取最早的城市；并列时按名字排序，
        # 保证同一句话每次抽到的实体一致（set 遍历顺序在进程间是随机的）。
        hits = [(text.find(c), c) for c in self._KNOWN_CITIES if c in text]
        if hits:
            out["city"] = min(hits)[1]
        if "明天" in text:
            out["date"] = "tomorrow"
        elif "今天" in text or "今日" in text:
            out["date"] = "today"
        elif "后天" in text:
            out["date"] = "后天"  # wttr.in 不支持,让 weather 工具处理
        return out
