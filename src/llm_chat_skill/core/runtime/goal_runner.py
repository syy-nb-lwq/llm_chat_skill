"""目标循环 —— 把「一轮问答」变成「把目标做完」。

## 问题

`Agent.handle()` 原来是一条直线：规划一次 → 执行一次 → 生成回答 → 结束。
所以「造个工具、用它、再拿结果算东西」这种任务，只要第一次规划没把全部步骤
都想清楚，就没有第二次机会 —— **一轮就完了**。

## 这个模块做什么

```
round = 1
while round <= max_rounds:
    plan = 规划(目标, 已知结果)
    执行 plan 里的工具 → results
    findings += results
    if plan.goal_done:        # ← 规划层明确说"够了"
        stop("goal_done")
    if 没有任何新结果:          # ← 防原地打转
        stop("no_progress")
    if 超出预算:                # ← 防烧钱
        stop("budget")
    round += 1
```

## 三个关键设计

### 1. 循环由**规划层显式驱动**，不是自动无限跑

规划层每次输出 `goal_done`（布尔）。**默认 True** —— 所以
「你好」「算 1+1」这类请求行为和以前完全一样，永远只跑一轮，不会变慢。

只有当规划层说"还没完"（并给出 `remaining_note` 说清还差什么）时，
才会进入第二轮。

### 2. 无进展检测（最容易出事的地方）

模型可能连续几轮做**同一件无效的事**：同一个工具、同样的参数、同样的失败。
所以每轮记录「动作签名」（工具名 + 参数哈希），和上一轮完全相同就立刻停，
而不是把 6 轮预算全烧在重复动作上。

### 3. 停止原因必须可解释

停下来时要能说清为什么：`goal_done` / `max_rounds` / `budget` /
`no_progress` / `clarify` / `loop_disabled`。
这决定最终回答里那句"没做完，因为…"怎么写 —— 不能让用户以为全都做成了。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from llm_chat_skill.core.runtime.events import (
    EV_GOAL_CONTINUE,
    EV_GOAL_PREP_ONLY,
    EV_GOAL_ROUND,
    EV_GOAL_STOP,
)
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.core.runtime.step_ledger import StepLedger


#: 停止原因（docs/28 §4.4：封闭枚举，旧名保留为别名）
STOP_ACCEPTED = "accepted"
STOP_GOAL_DONE = STOP_ACCEPTED          # 旧名 → 新语义：验收通过
STOP_BUDGET_EXHAUSTED = "budget_exhausted"
STOP_MAX_ROUNDS = STOP_BUDGET_EXHAUSTED  # 旧名 → 新语义：预算用尽
STOP_BUDGET = "budget"
STOP_NO_PROGRESS = "no_progress"
STOP_STUCK = "stuck"
STOP_CANNOT = "cannot"
STOP_FUSE_TRIPPED = "fuse_tripped"
STOP_CLARIFY = "clarify"
STOP_DISABLED = "loop_disabled"
STOP_ERROR = "error"

#: 停止原因 → 给用户看的说法
STOP_MESSAGES = {
    STOP_GOAL_DONE: "目标已达成",
    STOP_MAX_ROUNDS: "步数预算用尽，还有没做完的部分",
    STOP_BUDGET: "总时长预算用尽，还有没做完的部分",
    STOP_NO_PROGRESS: "连续两轮做的是同一件事且没有新结果，判定这条路走不通",
    STOP_STUCK: "做法没变、动作重复，判定卡死",
    STOP_CANNOT: "执行方判断这件事做不到",
    STOP_FUSE_TRIPPED: "cycle 次数异常（疑似死循环），已强制停止",
    STOP_CLARIFY: "中途发现缺关键信息，需要你补充",
    STOP_DISABLED: "目标循环未启用",
    STOP_ERROR: "循环过程中出错",
}


@dataclass
class GoalResult:
    """一次目标循环的产出。"""

    tool_results: Dict[str, Any] = field(default_factory=dict)
    rounds: int = 0
    stop_reason: str = STOP_GOAL_DONE
    findings: str = ""
    elapsed_ms: float = 0.0
    #: 花了多少步（LLM 调用 + 工具执行，docs/28 §2 —— 预算的真实单位）
    steps: int = 0
    #: 每轮的简要记录(可观测)
    round_log: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def completed(self) -> bool:
        # 目标循环未启用（只跑单轮）也属于"本轮正常做完"：
        # 否则回答层会把每一轮都说成"没有完全完成"，技能沉淀也永不触发。
        return self.stop_reason in (STOP_GOAL_DONE, STOP_DISABLED)

    @property
    def explanation(self) -> str:
        return STOP_MESSAGES.get(self.stop_reason, self.stop_reason)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rounds": self.rounds,
            "stop_reason": self.stop_reason,
            "completed": self.completed,
            "explanation": self.explanation,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "steps": self.steps,
            "tool_count": len(self.tool_results),
            "round_log": self.round_log,
        }


#: 只有"准备"作用的工具 —— 它们跑完不等于任务完成
#:
#: 实机踩过：用户说「先造一个算 BMI 的工具，**然后用它**算一下 1.75/70」，
#: 规划层造完工具就判定 `goal_done=true`，于是只跑了一轮，
#: 用户永远拿不到计算结果。
#:
#: 模型对"完成"的判断在**准备型动作**上系统性偏乐观，所以这里不靠它，
#: 用一条确定性规则兜住：只是准备好了东西、还有轮次，就再跑一轮。
PREPARATORY_TOOLS = {
    "create_tool",
    "write_script",
    "list_scripts",
    "list_created_tools",
    "subagent_status",
}

#: 只读工具 —— 只产生"看到了什么"，不改变磁盘。
#:
#: 注意：**不能**把它们并进 `PREPARATORY_TOOLS`。问答型任务的合法形态就是
#: "读几个文件再回答"，把它判成"没做完"会让每轮问答都多跑一轮甚至撞上
#: `max_rounds`。它们只在**连续只读**时才是有意义的信号（见 `READ_ONLY_NOTE`）。
READ_ONLY_TOOLS = {
    "read_file", "read_text_file", "read_multiple_files", "read_document",
    "locate_document", "list_directory", "directory_tree",
    "list_allowed_directories", "list_scripts", "list_created_tools",
    "search_files", "list_directory_with_sizes", "get_file_info",
}

#: 连续只读时追加给规划层的约束。
#:
#: 实机（2026-12-02 20:44）：「继续」被执行成三轮勘察 —— 14 次工具调用、
#: 0 次写盘，代码全贴在聊天里。规划层当时没有任何"必须落一个产物"的约束，
#: 所以"只读不写"是完全合法的计划。
READ_ONLY_NOTE = """## 【进度提示】你已经连续 {n} 轮只在读文件，没有写任何东西

如果用户要的是"把某件事做出来"（继续 / 接着写 / 把它完成），
本轮**必须落一个产物**：`write_script`、`python_exec`（用 open() 写文件）、
MCP 的 `write_file` / `edit_file`。

- 不要重复读上面【前几轮已经拿到的结果】里已经出现过的文件 —— 内容就在那儿
- 只读不写 = 这一轮等于没做；用户要的是文件，不是讲解
- 只有"确实缺一个关键信息、没有它就无法决定写什么"时才可以再读，
  且这一轮读完必须写
"""


def is_read_only_round(tool_tasks: List[Dict[str, Any]]) -> bool:
    """这一轮是不是**全是只读动作**。"""
    types = {
        str((t or {}).get("type") or "").strip()
        for t in (tool_tasks or [])
        if isinstance(t, dict)
    }
    types.discard("")
    return bool(types) and types.issubset(READ_ONLY_TOOLS)


def _path_key(value: Any) -> str:
    """把一个路径参数归一化，用来判断"是不是同一个文件"。"""
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    while "//" in text:
        text = text.replace("//", "/")
    if len(text) > 1 and text[1] == ":":
        text = text[0].lower() + text[1:]
    return text.lower().rstrip("/")


#: 读类工具的族名 —— `read_file` 和 `read_text_file` 读同一个文件是**同一件事**，
#: 签名必须一样，否则"换个工具再读一遍"永远逃得过打转检测。
_READ_FAMILY = {
    "read_file": "read", "read_text_file": "read", "read_multiple_files": "read",
    "read_document": "read", "locate_document": "read", "get_file_info": "read",
    "list_directory": "list", "directory_tree": "list",
    "list_allowed_directories": "list", "list_scripts": "list",
    "list_created_tools": "list", "list_directory_with_sizes": "list",
    "search_files": "search", "web_search": "search", "web_fetch": "fetch",
}

#: 这些参数名里装的是路径
_PATH_PARAM_NAMES = ("path", "paths", "file", "files", "dir", "directory", "target")


def is_only_preparatory(tool_tasks: List[Dict[str, Any]]) -> bool:

    """这一轮是不是**只做了准备**（造工具/存脚本），没有任何实质动作。"""
    types = {
        str((t or {}).get("type") or "").strip()
        for t in (tool_tasks or [])
        if isinstance(t, dict)
    }
    types.discard("")
    if not types:
        return False
    return types.issubset(PREPARATORY_TOOLS)


def action_signature(tool_tasks: List[Dict[str, Any]]) -> str:
    """动作签名：**这件事作用在哪些资源上**（而不是用了哪个工具）。

    早先的签名是"工具名 + 参数"，于是第 1 轮 `read_document{path: X}`、
    第 2 轮 `read_text_file{path: X}` 算两个不同动作 —— 读同一个文件读到天荒地老
    也不触发打转检测（实机 2026-12-02：三轮勘察全是这个形态）。

    现在按"动作族 + 路径集合"签名：
    - 读类（`read_*` / `list_*` / `search_*`）归一到同一族，路径一样就是同一动作
    - 写类保留工具名（写脚本和写文件不是一回事）
    - 没有路径参数时退回"工具名 + 参数"，保持旧行为
    """
    parts = []
    for t in tool_tasks or []:
        if not isinstance(t, dict):
            continue
        name = str(t.get("type") or "")
        params = t.get("params") or {}
        family = _READ_FAMILY.get(name)
        paths: List[str] = []
        if isinstance(params, dict):
            for key in _PATH_PARAM_NAMES:
                value = params.get(key)
                if isinstance(value, list):
                    paths.extend(_path_key(v) for v in value)
                elif value is not None:
                    paths.append(_path_key(value))
        paths = [p for p in paths if p]

        if family and paths:
            parts.append(f"{family}::{','.join(sorted(set(paths)))}")
            continue

        try:
            blob = json.dumps(params, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            blob = str(params)
        parts.append(f"{name}::{blob}")
    return "|".join(sorted(parts))


def summarize_results(tool_results: Dict[str, Any], max_chars_per_tool: int = 600) -> str:
    """把一轮工具结果压成"已知信息"，喂给下一轮规划。

    太长会把提示词挤爆，所以每个工具截断；失败的工具也要写进去
    （"这个办法不通"本身就是重要信息）。
    """
    if not tool_results:
        return ""
    lines = []
    for tid, res in tool_results.items():
        ok = getattr(res, "success", False)
        data = getattr(res, "data", None)
        err = getattr(res, "error", "") or ""
        try:
            blob = json.dumps(data, ensure_ascii=False) if data is not None else ""
        except Exception:
            blob = str(data)
        if len(blob) > max_chars_per_tool:
            blob = blob[:max_chars_per_tool] + "…"
        if ok:
            lines.append(f"- [{tid}] 成功：{blob or '(无数据)'}")
        else:
            lines.append(f"- [{tid}] 失败：{err[:300] or '(未知原因)'}")
    return "\n".join(lines)


def merge_results(target: Dict[str, Any], new: Dict[str, Any]) -> None:
    """把新一轮结果并进总结果（同 id 覆盖，避免 id 冲突丢数据）。"""
    for k, v in (new or {}).items():
        key = k
        n = 2
        while key in target and target[key] is not v:
            key = f"{k}#{n}"
            n += 1
        target[key] = v



#: 收敛引擎的终止原因 → 目标循环的对外说法（docs/28 §4.4 映射表）
_REASON_MAP = {
    "accepted": STOP_GOAL_DONE,
    "partial": STOP_BUDGET_EXHAUSTED,
    "budget_exhausted": STOP_MAX_ROUNDS,
    "no_progress": STOP_NO_PROGRESS,
    "stuck": STOP_STUCK,
    "cannot": STOP_CANNOT,
    "fuse_tripped": STOP_FUSE_TRIPPED,
    "cancelled": STOP_CLARIFY,
}


async def _run_with_checks(
    *,
    first_plan,
    plan_fn: Callable[[str], Awaitable[Any]],
    execute_fn: Callable[[Any], Awaitable[Dict[str, Any]]],
    emit: Optional[Callable[[str, dict], Awaitable[None]]],
    checks: Sequence[Any],
    ledger: StepLedger,
    max_cycles: int,
    is_clarify: Optional[Callable[[Any], bool]],
    started: float,
) -> GoalResult:
    """断言驱动的主链循环（docs/28 §4 / §5.1）。

    与旧路径的差别只有一个：**停不停由断言决定**，`goal_done` 不再是权威。
    """
    from llm_chat_skill.core.runtime.convergence import AttemptPolicy, run_attempt

    result = GoalResult()
    findings_parts: List[str] = []

    async def _emit(event: str, payload: dict) -> None:
        if emit is None:
            return
        try:
            await emit(event, payload)
        except Exception as exc:
            downgrade(exc, where='core/goal_runner.py')

    if is_clarify is not None and is_clarify(first_plan):
        result.stop_reason = STOP_CLARIFY
        result.rounds = 0
        result.elapsed_ms = (time.perf_counter() - started) * 1000
        result.round_log.append({"round": 0, "stop": STOP_CLARIFY})
        return result

    async def _plan(cycle_no: int, _prev) -> Any:
        if cycle_no <= 1:
            return first_plan
        return await plan_fn("\n".join(findings_parts[-1:]).strip())

    async def _exec(plan) -> Dict[str, Any]:
        results = await execute_fn(plan)
        merge_results(result.tool_results, results)
        text = summarize_results(results)
        if text:
            findings_parts.append(text)
        return results

    async def _hook(cycle_no: int, plan) -> None:
        await _emit(EV_GOAL_ROUND, {
            "round": cycle_no,
            "max_rounds": max_cycles,
            "plan_detail": getattr(plan, "intent_detail", "") or "",
        })

    policy = AttemptPolicy.from_config()
    policy.max_cycles_fuse = max(1, int(max_cycles))

    outcome = await run_attempt(
        plan_fn=_plan,
        execute_fn=_exec,
        checks=list(checks),
        ledger=ledger,
        policy=policy,
        initial_plan=first_plan,
        cycle_hook=_hook,
    )

    result.rounds = outcome.cycles
    result.stop_reason = _REASON_MAP.get(outcome.stop_reason, STOP_ERROR)
    result.findings = "\n".join(findings_parts).strip()
    result.elapsed_ms = (time.perf_counter() - started) * 1000
    result.round_log.append({
        "round": outcome.cycles,
        "stop": result.stop_reason,
        "detail": outcome.reason_text(),
        "checks": outcome.failed_checks(),
    })
    await _emit(EV_GOAL_STOP, {
        "reason": result.stop_reason,
        "detail": outcome.reason_text(),
        "rounds": result.rounds,
    })
    return result


async def run_goal_loop(
    *,
    first_plan,
    plan_fn: Callable[[str], Awaitable[Any]],
    execute_fn: Callable[[Any], Awaitable[Dict[str, Any]]],
    emit: Optional[Callable[[str, dict], Awaitable[None]]] = None,
    enabled: bool = True,
    max_rounds: int = 6,
    budget_s: float = 180.0,
    is_clarify: Optional[Callable[[Any], bool]] = None,
    max_steps: int = 0,
    checks: Sequence[Any] = (),
) -> GoalResult:
    """跑目标循环。

    Args:
        first_plan: 已经拿到的第一轮计划（避免重复规划）
        plan_fn: `async (prior_findings) -> PlanResult`，后续轮重新规划
        execute_fn: `async (plan) -> Dict[str, ToolResult]`，执行一轮工具
        emit: 事件回调
        enabled: 关掉就只跑一轮（和旧行为完全一致）
        max_rounds: **cycle 熔断**（旧名保留；不是预算，docs/28 §3.1）
        budget_s: 总时长预算
        is_clarify: 判断计划是不是"需要澄清"（命中就停）
        max_steps: 步数预算（0 = 不限）。给了就按步算，不再按轮算
        checks: 机器可判的验收断言。非空时走断言驱动（docs/28 §4）
    """
    logger = get_logger()
    started = time.perf_counter()
    result = GoalResult()
    ledger = StepLedger(
        max_steps=int(max_steps or 0),
        max_seconds=float(budget_s) if budget_s else 0.0,
        max_cycles_fuse=max(1, int(max_rounds)),
    )

    # 有断言 → 走统一收敛引擎（主链与子智能体同一份判定逻辑，I11）
    if checks and enabled:
        return await _run_with_checks(
            first_plan=first_plan, plan_fn=plan_fn, execute_fn=execute_fn,
            emit=emit, checks=checks, ledger=ledger,
            max_cycles=max_rounds, is_clarify=is_clarify, started=started,
        )

    async def _emit(event: str, payload: dict) -> None:
        if emit is None:
            return
        try:
            await emit(event, payload)
        except Exception as exc:
            downgrade(exc, where='core/goal_runner.py')
    if not enabled:
        result.stop_reason = STOP_DISABLED
        try:
            results = await execute_fn(first_plan)
        except Exception as exc:
            result.stop_reason = STOP_ERROR
            logger.warning("GoalLoop", f"执行失败: {exc}")
            results = {}
        merge_results(result.tool_results, results)
        result.rounds = 1
        result.findings = summarize_results(results)
        result.elapsed_ms = (time.perf_counter() - started) * 1000
        result.round_log.append({"round": 1, "stop": STOP_DISABLED})
        return result

    plan = first_plan
    last_sig: Optional[str] = None
    last_findings = ""
    read_only_streak = 0
    prior_findings = ""
    retried_failed = False  # 工具失败后最多自动重规划一次，防打转

    for round_no in range(1, max(1, int(max_rounds)) + 1):
        result.rounds = round_no
        # 步数/时长预算：撞上就收尾，别把预算烧在下一轮规划上
        if ledger.exhausted:
            result.stop_reason = STOP_MAX_ROUNDS
            result.round_log.append({
                "round": round_no, "stop": STOP_MAX_ROUNDS,
                "steps": ledger.steps_used,
            })
            logger.info("GoalLoop", f"预算用尽（{ledger.steps_used} 步），停止")
            break
        await _emit(EV_GOAL_ROUND, {
            "round": round_no,
            "max_rounds": max_rounds,
            "plan_detail": getattr(plan, "intent_detail", "") or "",
        })

        # 第 2 轮起每轮都重规划一次 —— 记账（1 次 LLM 调用 + 若干工具步）
        if round_no > 1:
            ledger.record_llm("planner")

        try:
            results = await execute_fn(plan)
        except Exception as exc:
            logger.warning("GoalLoop", f"第 {round_no} 轮执行失败: {exc}")
            result.stop_reason = STOP_ERROR
            break

        ledger.cycle_done()
        for tool_name in (results or {}):
            ledger.record_tool(str(tool_name))

        merge_results(result.tool_results, results)
        round_findings = summarize_results(results)

        # 无进展检测：**同一件事**再做一遍，而且拿到的东西和上一轮一样 → 停下。
        #
        # 两个条件都比原来宽了一档，因为老判据在这个形态下永不触发：
        # - 动作相同：老签名是"工具名+参数"，换成 `read_text_file` 读同一个文件
        #   就算新动作（实机三轮勘察就是这么溜过去的）；
        # - 无新信息：老判据要求 `not round_findings`，而读成功必然有结果，
        #   于是"读成功"永远算进展。
        sig = action_signature(getattr(plan, "tool_tasks", []) or [])
        same_action = bool(sig) and sig == last_sig
        same_info = bool(round_findings) and round_findings.strip() == last_findings
        if same_action and (not round_findings or same_info):
            result.stop_reason = STOP_NO_PROGRESS
            result.round_log.append({"round": round_no, "stop": STOP_NO_PROGRESS})
            logger.info("GoalLoop", "判定原地打转（动作与结果都没变），停止")
            break
        last_sig = sig
        last_findings = round_findings.strip()

        if round_findings:
            prior_findings = (prior_findings + "\n" + round_findings).strip()

        # --- 是否继续 ---
        goal_done = bool(getattr(plan, "goal_done", True))
        tasks = list(getattr(plan, "tool_tasks", []) or [])

        # 连续只读计数：只读轮本身合法（问答型任务就这样），但**连着两轮都只读**
        # 且模型还说"没做完"，那多半是在原地勘察 —— 下一轮规划要强制落盘。
        if tasks and is_read_only_round(tasks):
            read_only_streak += 1
        else:
            read_only_streak = 0

        # 兜底：只做了"准备"（造工具/存脚本），却被判成完成。
        # 模型在这类动作上系统性偏乐观，不能只靠它的判断。
        if (
            goal_done
            and tasks
            and is_only_preparatory(tasks)
            and round_no < max_rounds
        ):
            goal_done = False
            await _emit(EV_GOAL_PREP_ONLY, {
                "round": round_no,
                "tools": [str((t or {}).get("type")) for t in tasks],
                "reason": "这一轮只是准备好了工具/脚本,还没用它完成任务",
            })

        # 兜底：有工具失败却宣布完成 → 带着失败信息自动重规划一次，
        # 而不是把"要不要再试一次"推给用户（2026-12-23 实机探查）。
        failed_tools = [
            name for name, r in (results or {}).items()
            if not getattr(r, "success", True)
        ]
        if goal_done and failed_tools and not retried_failed and round_no < max_rounds:
            goal_done = False
            retried_failed = True
            prior_findings = (
                prior_findings + "\n本轮失败的工具：" + "、".join(failed_tools)
                + "。请依据失败原因修正参数或换路径，不要直接让用户重试。"
            ).strip()
            await _emit(EV_GOAL_CONTINUE, {
                "round": round_no,
                "next_round": round_no + 1,
                "remaining": f"本轮工具失败（{'、'.join(failed_tools)}），自动重规划一次",
            })
            result.round_log.append({
                "round": round_no,
                "stop": "",
                "remaining": "工具失败，自动重规划一次",
            })

        if goal_done or not tasks:
            result.stop_reason = STOP_GOAL_DONE
            result.round_log.append({"round": round_no, "stop": STOP_GOAL_DONE})
            break
        if round_no >= max_rounds:
            result.stop_reason = STOP_MAX_ROUNDS
            result.round_log.append({"round": round_no, "stop": STOP_MAX_ROUNDS})
            break
        if (time.perf_counter() - started) > budget_s:
            result.stop_reason = STOP_BUDGET
            result.round_log.append({"round": round_no, "stop": STOP_BUDGET})
            break

        # 还没完 → 带着已知结果再规划一轮
        remaining = (getattr(plan, "remaining_note", "") or "").strip()
        await _emit(EV_GOAL_CONTINUE, {
            "round": round_no,
            "next_round": round_no + 1,
            "remaining": remaining,
        })
        result.round_log.append({
            "round": round_no,
            "stop": "",
            "remaining": remaining,
        })

        try:
            note = ""
            if read_only_streak:
                note = READ_ONLY_NOTE.format(n=read_only_streak)
            findings_for_planner = prior_findings
            if note:
                findings_for_planner = (prior_findings + "\n\n" + note).strip()
            plan = await plan_fn(findings_for_planner)
        except Exception as exc:
            logger.warning("GoalLoop", f"第 {round_no + 1} 轮规划失败: {exc}")
            result.stop_reason = STOP_ERROR
            break

        if is_clarify is not None and is_clarify(plan):
            result.stop_reason = STOP_CLARIFY
            break

    result.findings = prior_findings
    result.steps = ledger.steps_used
    result.elapsed_ms = (time.perf_counter() - started) * 1000
    await _emit(EV_GOAL_STOP, result.to_dict())
    return result
