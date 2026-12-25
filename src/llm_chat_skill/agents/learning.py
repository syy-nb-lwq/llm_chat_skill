"""Learning Agent - 流转中枢:执行工具、获取数据"""
import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union

from llm_chat_skill.core.runtime.step_ledger import current_ledger
from llm_chat_skill.infra.async_tasks import cancel_and_join
from llm_chat_skill.infra.logger import get_logger, redact_secrets
from llm_chat_skill.tools.base import ToolResult
from llm_chat_skill.core.runtime.events import (
    EV_THINKING,
    EV_TOOL_CALL,
    EV_TOOL_ERROR,
    EV_TOOL_RESULT,
)
from llm_chat_skill.tools.hub import get_tool_hub


# 参数值类型(支持 ${task.data.x} 占位符)
ParamValue = Union[str, int, float, bool, list, dict, None]


@dataclass
class ToolTask:
    """工具任务"""
    id: str
    type: str
    params: Dict = field(default_factory=dict)
    depends_on: List[str] = field(default_factory=list)
    parallel_group: Optional[str] = None  # 分组标记(仅事件元数据,不参与调度)
    retry: int = 0               # 失败后重试次数(0 = 不重试)
    timeout_s: int = 30          # 单次执行超时秒
    fallback_to: Optional[str] = None  # 失败时跳到的 task id


_VAR_RE = re.compile(r"\$\{([^}]+)\}")
#: 单段路径里的数组下标:`results[0]` / `items[1]`
_INDEX_RE = re.compile(r"^([^\[]*)((?:\[\d+\])*)$")


def _step(cur: Any, part: str) -> Any:
    """走一段路径。支持 `key`、`key[0]`、`[0]` 三种形态。

    取不到返回 None(调用方据此判空),不抛异常 ——
    上游少一个字段不该让整轮崩掉。
    """
    if cur is None:
        return None
    m = _INDEX_RE.match(part)
    if not m:
        return cur.get(part) if isinstance(cur, dict) else getattr(cur, part, None)

    key, idx_part = m.group(1), m.group(2)
    if key:
        cur = cur.get(key) if isinstance(cur, dict) else getattr(cur, key, None)
    for raw in re.findall(r"\[(\d+)\]", idx_part or ""):
        if cur is None:
            return None
        try:
            idx = int(raw)
        except ValueError:
            return None
        if isinstance(cur, (list, tuple)):
            cur = cur[idx] if 0 <= idx < len(cur) else None
        elif isinstance(cur, dict):
            # 少数工具把数组包在 {"0": ...} 里
            cur = cur.get(raw)
        else:
            return None
    return cur


def _resolve_value(value: Any, results: Dict[str, ToolResult],
                   user_input: Optional[Dict] = None) -> Any:
    """递归解析占位符。

    支持:
    - ${task.data.foo} / ${task.error} / ${task.success}
    - **${task.data.results[0].url}** —— 数组下标
    - ${user_input} / ${user_input.city} ...

    失败或缺值的上游会解析为空字符串(整体字符串场景)。

    **为什么要支持数组下标**:搜索类工具返回的是
    `{"results": [{title, url, content}, ...]}` —— 要链式调用
    (搜出链接 → 抓正文)就必须能取 `results[0].url`。
    没有下标语法时,规划器只能写个占位符文字,执行期直接失败。
    """
    if isinstance(value, str):
        def repl(m):
            path = m.group(1).strip()
            parts = path.split(".")
            if not parts:
                return ""
            root = parts[0]
            # user_input 引用
            if root == "user_input":
                if user_input is None:
                    return ""
                cur: Any = user_input
                for p in parts[1:]:
                    cur = _step(cur, p)
                    if cur is None:
                        return ""
                return "" if cur is None else str(cur)
            # 任务结果引用
            r = results.get(root)
            if r is None:
                return ""
            cur = r
            for p in parts[1:]:
                if p == "data":
                    if not r.success:
                        return ""
                    cur = r.data
                    continue
                if p == "error":
                    cur = getattr(r, "error", "")
                    continue
                if p == "success":
                    cur = getattr(r, "success", False)
                    continue
                cur = _step(cur, p)
                if cur is None:
                    return ""
            return "" if cur is None else str(cur)

        if "$" in value:
            return _VAR_RE.sub(repl, value)
        return value
    if isinstance(value, list):
        return [_resolve_value(v, results, user_input) for v in value]
    if isinstance(value, dict):
        return {k: _resolve_value(v, results, user_input) for k, v in value.items()}
    return value


def resolve_params(params: Any, results: Dict[str, ToolResult],
                   user_input: Optional[Dict] = None) -> Any:
    """公开 API:解析整个 params 树中的占位符。"""
    return _resolve_value(params, results, user_input)


class LearningAgent:
    """Learning Agent - 流转中枢

    职责:
    1. 工具注册
    2. 工具调用
    3. 工具结果处理(含 DAG + 变量替换 + 重试/超时)
    """

    def __init__(self):
        self.logger = get_logger()
        self.hub = get_tool_hub()
        self.tools = self.hub  # 兼容旧字段名
        self.registry = self.hub  # 兼容旧字段名

    async def execute_tool(
        self,
        tool_type: str,
        params: Dict,
        on_event: Optional[Callable] = None,
        *,
        task_id: Optional[str] = None,
        retry: int = 0,
        timeout_s: int = 30,
        fallback_to: Optional[str] = None,
    ) -> ToolResult:
        """执行单个工具(支持重试 + 超时)。

        结果 meta 始终携带 M0-02 要求的执行字段:
        attempts(实际尝试次数) / retry_count / timeout_s / fallback_to / latency_ms。
        """
        tool_info = self.hub.get_tool(tool_type)
        if not tool_info:
            return ToolResult(success=False, error=f"工具不存在: {tool_type}", meta={"attempts": 0, "tool": tool_type})

        # 参数拷贝,避免污染调用方
        local_params = dict(params) if params else {}

        async def _run_once() -> ToolResult:
            # **脱敏**：参数里可能有用户直接贴进来的 API key
            self.logger.info(tool_type, f"执行工具: {redact_secrets(local_params)}")
            try:
                result = await asyncio.wait_for(
                    self.hub.call_tool(tool_type, local_params),
                    timeout=timeout_s,
                )
                if result.success:
                    self.logger.info(tool_type, "执行成功")
                else:
                    self.logger.warning(tool_type, f"执行失败: {result.error}")
                return result
            except asyncio.TimeoutError:
                return ToolResult(success=False, error=f"超时({timeout_s}s)")
            except Exception as e:
                return ToolResult(success=False, error=str(e))

        attempts = max(1, retry + 1)
        last_err = "unknown"
        started = time.perf_counter()
        ledger = current_ledger()
        for attempt in range(1, attempts + 1):
            if ledger is not None and not ledger.can_start():
                result = self._budget_failure(tool_type, task_id, attempt - 1)
                if on_event:
                    await on_event(EV_TOOL_ERROR, {
                        "task_id": task_id or tool_type, "tool": tool_type, "error": result.error,
                    })
                return result
            # 检查和记账之间没有 await，并发 DAG 节点不能抢占同一个剩余名额。
            record = ledger.record_tool(tool_type, ok=False) if ledger is not None else None
            result = await _run_once()
            if record is not None:
                record.ok = result.success
            if result.success:
                # 把重试次数/耗时/超时等写入 meta,供 ExecutionCritic 评估
                result.meta = self._build_meta(
                    result,
                    attempts=attempt,
                    timeout_s=timeout_s,
                    fallback_to=fallback_to,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    tool=tool_type,
                    task_id=task_id,
                )
                if on_event:
                    await on_event(EV_TOOL_RESULT, {
                        "task_id": task_id or tool_type,
                        "tool": tool_type,
                        "data": result.data,
                        "meta": result.meta,
                    })
                return result
            last_err = result.error
            if attempt < attempts and (ledger is None or ledger.can_start()):
                if on_event:
                    await on_event(EV_THINKING, {
                        "stage": "tool_retry", "tool": tool_type,
                        "task_id": task_id, "attempt": attempt + 1, "max_attempts": attempts,
                    })
                self.logger.warning("Learning", f"{tool_type} 第 {attempt} 次失败: {last_err},重试")

        elapsed_ms = (time.perf_counter() - started) * 1000
        result = ToolResult(
            success=False,
            error=last_err,
            meta=self._build_meta(
                ToolResult(success=False),
                attempts=attempts,
                timeout_s=timeout_s,
                fallback_to=fallback_to,
                latency_ms=elapsed_ms,
                used_fallback=bool(fallback_to),
                tool=tool_type,
                task_id=task_id,
            ),
        )
        if on_event:
            await on_event(EV_TOOL_ERROR, {
                "task_id": task_id or tool_type,
                "tool": tool_type,
                "error": last_err,
            })
        return result

    @staticmethod
    def _budget_failure(tool: str, task_id: Optional[str], attempts: int = 0) -> ToolResult:
        return ToolResult(
            success=False, error="执行预算不足，已停止调用工具",
            meta={"budget_exhausted": True, "tool": tool, "task_id": task_id,
                  "attempts": attempts, "retry_count": max(0, attempts - 1)},
        )

    @staticmethod
    def _build_meta(
        result: ToolResult,
        *,
        attempts: int,
        timeout_s: int,
        fallback_to: Optional[str],
        latency_ms: float,
        used_fallback: Optional[bool] = None,
        tool: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Dict:
        """合并出标准的执行 meta(保留工具自带的字段)。"""
        meta: Dict = dict(result.meta or {})
        meta.update({
            "attempts": attempts,
            "retry_count": max(0, attempts - 1),
            "timeout_s": timeout_s,
            "fallback_to": fallback_to,
            "latency_ms": round(latency_ms, 3),
        })
        if used_fallback is not None:
            meta["used_fallback"] = used_fallback
        # 工具名/任务 id 一起带上,调用方不必再从外部映射
        if tool:
            meta["tool"] = tool
        if task_id:
            meta["task_id"] = task_id
        return meta

    async def execute_dag(
        self,
        tasks: List[ToolTask],
        on_event: Optional[Callable] = None,
        user_input: Optional[Dict] = None,
    ) -> Dict[str, ToolResult]:
        """DAG 执行

        - 自动拓扑调度,依赖完成才启动下游
        - 并行调度:所有依赖就绪的任务**同时**启动;`parallel_group` 只是
          事件里的元数据(供前端展示分组),**不参与调度** —— 旧注释写的
          "同 parallel_group 同步启动"与实现不符,已更正。
        - 支持变量替换(${task.data.x})
        - 失败时按 fallback 决定是否跳过下游
        """
        if not tasks:
            return {}

        ledger = current_ledger()
        if ledger is not None and not ledger.can_start(len(tasks)):
            return {t.id: self._budget_failure(t.type, t.id) for t in tasks}

        if _has_cycle(tasks):
            self.logger.error("Learning", "DAG 存在循环依赖")
            if on_event:
                await on_event(EV_TOOL_ERROR, {"tool": "dag", "error": "DAG 存在循环依赖"})
            return {}

        # 校验依赖完整性:找不到的依赖视为错误,不进入 pending
        all_ids = {t.id for t in tasks}
        results: Dict[str, ToolResult] = {}
        for t in tasks:
            missing = [d for d in t.depends_on if d not in all_ids]
            if missing:
                self.logger.error("Learning", f"任务 {t.id} 缺少依赖: {missing}")
                # 不能只是从 pending 里删掉：调用方（回答层 / critic / 重试）
                # 需要看到这个任务"被跳过"，而不是"从未存在"。
                error = f"skipped: 依赖不存在 {missing}"
                results[t.id] = ToolResult(success=False, error=error, meta={"attempts": 0, "tool": t.type})
                if on_event:
                    await on_event(EV_TOOL_ERROR, {
                        "task_id": t.id,
                        "tool": t.type,
                        "error": error,
                    })

        # 只保留依赖完整的任务
        pending: Dict[str, ToolTask] = {
            t.id: t for t in tasks
            if all(d in all_ids for d in t.depends_on)
        }
        running: Dict[str, asyncio.Task] = {}

        async def emit(event: str, payload: dict):
            if on_event:
                await on_event(event, payload)

        # 计算每个任务"上游失败时仍可启动"的依赖集合。
# 默认严格: 上游失败 → 下游被跳过。
# 例外: 上游 task.fallback_to == 本任务 id → 即使上游失败也允许启动(接管)。
        fallback_allow: Dict[str, set] = {}
        for t in pending.values():
            allowed: set = set()
            for d in t.depends_on:
                src = next((x for x in pending.values() if x.id == d), None)
                if src is not None and getattr(src, "fallback_to", None) == t.id:
                    allowed.add(d)
            fallback_allow[t.id] = allowed

        try:
            while pending or running:
                # 找出可启动的任务:依赖都完成 + 失败依赖在 allowed 集合里
                for task_id, task in list(pending.items()):
                    deps_ok = True
                    for d in task.depends_on:
                        r = results.get(d)
                        if r is None:
                            deps_ok = False
                            break
                        if not r.success and d not in fallback_allow[task_id]:
                            deps_ok = False
                            break
                    if deps_ok:
                        # 解析参数变量
                        # 必须传 user_input —— 否则 ${user_input.xxx} 占位符会被
                        # _resolve_value 当成"无 user_input"解析成空串，工具拿空参数执行。
                        resolved = resolve_params(task.params, results, user_input)
                        del pending[task_id]
                        if on_event:
                            await on_event(EV_TOOL_CALL, {
                                "task_id": task.id,
                                "tool": task.type,
                                "params": resolved,
                                "depends_on": task.depends_on,
                                "parallel_group": task.parallel_group,
                            })
                        coro = self.execute_tool(
                            task.type,
                            resolved,
                            emit,
                            task_id=task.id,
                            retry=task.retry,
                            timeout_s=task.timeout_s,
                            fallback_to=task.fallback_to,
                        )
                        running[task_id] = asyncio.create_task(coro)

                if not running and pending:
                    # 剩余任务因依赖失败而卡住 → 标记为 skipped
                    for task_id in list(pending.keys()):
                        task = pending[task_id]
                        skipped = ToolResult(
                            success=False,
                            error="skipped due to upstream failure",
                            meta={"attempts": 0, "tool": task.type},
                        )
                        results[task_id] = skipped
                        if on_event:
                            await on_event(EV_TOOL_ERROR, {
                                "task_id": task_id,
                                "tool": task.type,
                                "error": "skipped due to upstream failure",
                            })
                        del pending[task_id]
                    break

                if running:
                    done, _ = await asyncio.wait(
                        running.values(),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for finished in done:
                        for task_id, task_obj in list(running.items()):
                            if task_obj is finished:
                                try:
                                    results[task_id] = await task_obj
                                except Exception as e:
                                    results[task_id] = ToolResult(success=False, error=str(e))
                                del running[task_id]
                                break
        finally:
            await cancel_and_join(running.values())

        return results


def _has_cycle(tasks: List[ToolTask]) -> bool:
    """检测循环依赖"""
    visited = set()
    rec_stack = set()

    def dfs(task_id: str) -> bool:
        visited.add(task_id)
        rec_stack.add(task_id)
        for task in tasks:
            if task.id == task_id:
                for dep in task.depends_on:
                    if dep not in visited:
                        if dfs(dep):
                            return True
                    elif dep in rec_stack:
                        return True
        rec_stack.remove(task_id)
        return False

    for task in tasks:
        if task.id not in visited:
            if dfs(task.id):
                return True
    return False
