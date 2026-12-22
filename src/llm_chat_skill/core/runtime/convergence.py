"""三层收敛判定 —— 完成由**断言**决定，不由"有没有产出"决定（docs/28 §4）。

## 要解决的问题

改造前两套终止条件都不对：

- 主链：`plan.goal_done` —— 模型自评"够了"，会系统性偏乐观；
- 子智能体：`if findings: DONE` —— 拿到任意一条成功结果就交差，
  于是"做了个开头就汇报完成"，后半截永远做不到（`docs/28` D3）。

## 三层分工

```
L1 断言（确定性，0 token）  → 全绿就 accepted
L2 进展（确定性，0 token）  → 连续 K 次无新证据 → no_progress
L3 策略（LLM，必要时一次）  → 改变策略 / 诚实放弃 / 申请预算
```

L1 用 `AcceptanceCheck`（`core/agentkit/brief.py`）判定，`manual` 类交 L3，
但**必须带证据引用**，否则不算通过（I1）。

## 与旧路径的关系

`checks` 为空时走 `fallback_accepted` 回调（旧语义）：
子智能体传"有成功结果即算完"，主链传 `plan.goal_done`。
这保证没有断言的场景行为与今天一致，也让 `convergence_policy=legacy` 可回退。
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence

from llm_chat_skill.core.subagents.agentkit.brief import AcceptanceCheck
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.core.runtime.step_ledger import StepLedger
from llm_chat_skill.infra.logger import get_logger

#: 可预期的失败（检查器/规划/执行/模型调用）。用元组而不是 Exception ——
#: 棘轮要求新增捕获必须说清"捕获什么"（scripts/check_except_baseline.py）。
_EXPECTED_ERRORS = (
    RuntimeError, ValueError, TypeError, KeyError, IndexError,
    AttributeError, OSError, subprocess.SubprocessError, re.error,
)

# ===== 终止原因（封闭枚举，docs/28 §4.4）=====

STOP_ACCEPTED = "accepted"
STOP_PARTIAL = "partial"
STOP_NO_PROGRESS = "no_progress"
STOP_STUCK = "stuck"
STOP_CANNOT = "cannot"
STOP_BUDGET_EXHAUSTED = "budget_exhausted"
STOP_FUSE_TRIPPED = "fuse_tripped"
STOP_CANCELLED = "cancelled"
STOP_BLOCKED = "blocked"

#: 这些原因说明"有交付物但没做完"，状态算 partial（可解锁下游，docs/25 决策 #3）
_PARTIAL_CAPABLE = (
    STOP_NO_PROGRESS, STOP_STUCK, STOP_CANNOT, STOP_BUDGET_EXHAUSTED,
)

#: 这几种原因才值得换执行身份重做（docs/28 §4.5）。
#: `budget_exhausted` / `fuse_tripped` 不返工 —— 重做一遍仍会撞同一面墙。
REWORKABLE = (STOP_NO_PROGRESS, STOP_STUCK, STOP_CANNOT)

#: 中文解释（给回答层 / 日志用，别让用户看到枚举值）
_REASON_TEXT = {
    STOP_ACCEPTED: "验收断言全部通过",
    STOP_PARTIAL: "部分验收项通过",
    STOP_NO_PROGRESS: "连续几次没有新证据，判定原地打转",
    STOP_STUCK: "策略没变、动作重复，判定卡死",
    STOP_CANNOT: "执行方明确表示做不到",
    STOP_BUDGET_EXHAUSTED: "步数/时间预算用尽，续借未获批",
    STOP_FUSE_TRIPPED: "撞到 cycle 熔断（执行异常）",
    STOP_CANCELLED: "被取消",
    STOP_BLOCKED: "上游失败导致阻塞",
}


def reason_text(reason: str) -> str:
    return _REASON_TEXT.get(reason, reason or "未知原因")


# ===== L1：断言判定 =====


@dataclass
class CheckResult:
    """一条断言的判定结果。"""

    check_id: str
    passed: bool
    detail: str = ""
    #: 证据引用（文件路径、命令、step 序号）—— `manual` 类必须非空
    evidence: List[str] = field(default_factory=list)
    required: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "check_id": self.check_id,
            "passed": self.passed,
            "detail": self.detail,
            "evidence": list(self.evidence),
            "required": self.required,
        }


def _resolve(path_str: str, workdir: Optional[Path]) -> Path:
    p = Path(path_str).expanduser()
    if workdir is not None and not p.is_absolute():
        p = workdir / p
    return p


def run_checks(
    checks: Sequence[AcceptanceCheck],
    *,
    artifacts: Optional[Iterable[str]] = None,
    workdir: Optional[Path] = None,
    cmd_timeout_s: float = 60.0,
) -> List[CheckResult]:
    """跑一遍所有断言。**永不抛异常**：单条出错只记 fail，不拖垮整批。"""
    arts = [str(a) for a in (artifacts or []) if a]
    out: List[CheckResult] = []
    for check in checks or []:
        try:
            out.append(_run_one(check, arts, workdir, cmd_timeout_s))
        except _EXPECTED_ERRORS as exc:  # 检查器自己坏了，也不能让任务崩
            downgrade(exc, where="core/convergence.py::run_checks")
            out.append(CheckResult(
                check_id=check.id, passed=False, required=check.required,
                detail=f"检查异常: {exc}",
            ))
    return out


def _run_one(
    check: AcceptanceCheck,
    artifacts: List[str],
    workdir: Optional[Path],
    cmd_timeout_s: float,
) -> CheckResult:
    kind = check.kind or AcceptanceCheck.KIND_MANUAL
    spec = check.spec or {}
    cid, required = check.id, check.required

    if kind == AcceptanceCheck.KIND_FILE_EXISTS:
        path = _resolve(str(spec.get("path") or ""), workdir)
        min_bytes = int(spec.get("min_bytes") or 1)
        if not path.is_file():
            return CheckResult(cid, False, f"文件不存在: {path}", required=required)
        size = path.stat().st_size
        if size < min_bytes:
            return CheckResult(cid, False, f"文件太小: {size} < {min_bytes} 字节", required=required)
        return CheckResult(cid, True, f"{path} ({size} 字节)", [str(path)], required=required)

    if kind == AcceptanceCheck.KIND_TEXT_MATCH:
        path = _resolve(str(spec.get("path") or ""), workdir)
        pattern = str(spec.get("pattern") or "")
        if not path.is_file():
            return CheckResult(cid, False, f"文件不存在: {path}", required=required)
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:2_000_000]
        except OSError as exc:
            return CheckResult(cid, False, f"读不了: {exc}", required=required)
        if pattern and re.search(pattern, text):
            return CheckResult(cid, True, f"命中 /{pattern}/", [str(path)], required=required)
        return CheckResult(cid, False, f"未命中 /{pattern}/", [str(path)], required=required)

    if kind == AcceptanceCheck.KIND_ARTIFACT_MIN:
        need = int(spec.get("count") or 1)
        ok = len(artifacts) >= need
        return CheckResult(
            cid, ok, f"产物 {len(artifacts)} / 需要 {need}", list(artifacts[:5]),
            required=required,
        )

    if kind == AcceptanceCheck.KIND_FIELD_PRESENT:
        path = _resolve(str(spec.get("path") or ""), workdir)
        key = str(spec.get("json_key") or "")
        if not path.is_file():
            return CheckResult(cid, False, f"文件不存在: {path}", required=required)
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError) as exc:
            return CheckResult(cid, False, f"不是合法 JSON: {exc}", required=required)
        ok = _has_dotted_key(data, key)
        return CheckResult(
            cid, ok, f"键 {key} {'存在' if ok else '缺失'}", [str(path)],
            required=required,
        )

    if kind == AcceptanceCheck.KIND_CMD_EXIT0:
        cmd = spec.get("cmd")
        if not isinstance(cmd, list) or not cmd:
            return CheckResult(cid, False, "spec.cmd 必须是命令数组", required=required)
        timeout = float(spec.get("timeout_s") or cmd_timeout_s)
        try:
            proc = subprocess.run(  # noqa: S603 - 命令来自本地简报，非网络输入
                [str(c) for c in cmd],
                cwd=str(workdir) if workdir else None,
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(cid, False, f"命令超时 {timeout}s", required=required)
        except OSError as exc:
            return CheckResult(cid, False, f"起不来: {exc}", required=required)
        # 只要求退出码 0；stdout 为空也可能是正确的（如 --quiet）
        ok = proc.returncode == 0
        detail = f"exit={proc.returncode}"
        if not ok and (proc.stderr or "").strip():
            detail += f" stderr={(proc.stderr or '').strip()[:200]}"
        return CheckResult(cid, ok, detail, [" ".join(map(str, cmd))], required=required)

    # manual：不在这里判，等 L3 给证据（I1）
    return CheckResult(
        cid, False, "需要 L3 判定（manual）", required=required,
    )


def _has_dotted_key(obj: Any, key: str) -> bool:
    if not key:
        return False
    cur = obj
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def all_required_passed(results: Sequence[CheckResult]) -> bool:
    required = [r for r in results if r.required]
    if not required:
        return False
    return all(r.passed for r in required)


def passed_ratio(results: Sequence[CheckResult]) -> float:
    required = [r for r in results if r.required]
    if not required:
        return 0.0
    return sum(1 for r in required if r.passed) / len(required)


def failed_summary(results: Sequence[CheckResult]) -> List[str]:
    return [
        f"{r.check_id}: {r.detail or '未通过'}"
        for r in results if not r.passed
    ]


def apply_manual_verdicts(
    results: List[CheckResult],
    verdicts: Dict[str, Dict[str, Any]],
) -> List[CheckResult]:
    """把 L3 对 `manual` 断言的判定合进来。**必须有证据引用**（I1）。"""
    if not verdicts:
        return results
    for res in results:
        verdict = verdicts.get(res.check_id)
        if not isinstance(verdict, dict) or res.passed:
            continue
        evidence = [str(e) for e in (verdict.get("evidence") or []) if e]
        if not evidence:
            res.detail = "L3 判定缺少证据引用，按未通过处理"
            continue
        res.passed = bool(verdict.get("passed"))
        res.evidence = evidence
        res.detail = str(verdict.get("note") or "L3 判定")
    return results


# ===== L2：进展度量 =====


@dataclass
class ProgressSnapshot:
    """一个 cycle 结束时的"我在哪"快照。只比确定性信号。"""

    checks_passed: int = 0
    required_total: int = 0
    evidence_fp: FrozenSet[str] = frozenset()

    def advanced_over(self, prev: Optional["ProgressSnapshot"]) -> bool:
        """相对上一轮是否有进展：断言通过数增加 或 出现新证据。"""
        if prev is None:
            return True
        if self.checks_passed > prev.checks_passed:
            return True
        return bool(self.evidence_fp - prev.evidence_fp)

    def regressed_from(self, prev: Optional["ProgressSnapshot"]) -> bool:
        """断言通过数回退（I7）——通常意味着产物被覆盖/删了。"""
        return prev is not None and self.checks_passed < prev.checks_passed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checks_passed": self.checks_passed,
            "required_total": self.required_total,
            "evidence": sorted(self.evidence_fp)[:20],
        }


def progress_snapshot(
    results: Sequence[CheckResult],
    *,
    artifacts: Optional[Iterable[str]] = None,
    workdir: Optional[Path] = None,
) -> ProgressSnapshot:
    """算进展快照。

    证据指纹 = 断言通过状态 + 产物指纹（路径/大小/修改时间）+ 命令输出摘要。
    **不拿 detail 文本当证据** —— 模型换个措辞就会被误判成"有进展"。
    """
    required = [r for r in results if r.required]
    fp = {f"check:{r.check_id}={int(r.passed)}" for r in results}
    for art in artifacts or []:
        if not art:
            continue
        path = _resolve(str(art), workdir)
        try:
            if path.is_file():
                st = path.stat()
                fp.add(f"file:{path}:{st.st_size}:{st.st_mtime_ns}")
            else:
                fp.add(f"path:{path}")
        except OSError:
            fp.add(f"path:{art}")
    for r in results:
        if r.passed and r.evidence:
            digest = hashlib.sha1("|".join(r.evidence).encode("utf-8")).hexdigest()[:12]
            fp.add(f"ev:{r.check_id}:{digest}")
    return ProgressSnapshot(
        checks_passed=sum(1 for r in required if r.passed),
        required_total=len(required),
        evidence_fp=frozenset(fp),
    )


# ===== L3：策略自评 =====


@dataclass
class StrategyAdvice:
    """L3 的结论。"""

    #: 要不要换策略（false + 签名重复 = 卡死）
    strategy_change: bool = True
    #: 本轮动作签名，用来判"是不是又在做同一件事"
    signature: str = ""
    #: 非空 = 诚实放弃（比假完成好）
    give_up_reason: str = ""
    #: > 0 = 申请追加步数（docs/28 §3.3）
    budget_request: int = 0
    #: 对 `manual` 断言的判定：{check_id: {"passed": bool, "evidence": [...]}}
    manual_verdicts: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    next_actions: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_change": self.strategy_change,
            "signature": self.signature,
            "give_up_reason": self.give_up_reason,
            "budget_request": self.budget_request,
            "manual_verdicts": dict(self.manual_verdicts),
            "next_actions": list(self.next_actions),
        }


#: L3 用到的 JSON schema（喂给 BaseAgent.think_json）
STRATEGY_SCHEMA = {
    "type": "object",
    "required": ["strategy_change", "signature"],
    "properties": {
        "strategy_change": {"type": "boolean"},
        "signature": {"type": "string"},
        "give_up_reason": {"type": "string"},
        "budget_request": {"type": "integer"},
        "manual_verdicts": {"type": "object"},
        "next_actions": {"type": "array"},
    },
}


def make_llm_judge(think_json: Callable[..., Awaitable[Any]]) -> Callable[[str], Awaitable[Dict]]:
    """把任意 `think_json(prompt, schema)` 包成 L3 judge。

    这样 `convergence` 不必 import 任何 agent 类，主链与子智能体各自注入。
    """

    async def judge(prompt: str) -> Dict[str, Any]:
        data = await think_json(prompt, STRATEGY_SCHEMA)
        return data if isinstance(data, dict) else {}

    return judge


async def consult_strategy(
    *,
    goal: str,
    failed: Sequence[str],
    tried_signatures: Iterable[str],
    signature: str,
    judge: Optional[Callable[[str], Awaitable[Dict[str, Any]]]] = None,
    ledger: Optional[StepLedger] = None,
) -> StrategyAdvice:
    """问"接下来怎么办"。

    没有 judge 时退化成**确定性规则**（动作签名重复 → 卡死）：
    宁可保守，也不要让一次幻觉把任务判成"做不到"。
    """
    tried = set(tried_signatures or ())
    if judge is None:
        return StrategyAdvice(
            strategy_change=signature not in tried,
            signature=signature,
        )

    prompt = _strategy_prompt(goal, failed, tried, signature, ledger)
    try:
        data = await judge(prompt)
    except _EXPECTED_ERRORS as exc:
        # L3 失败保守处理：按"做不到"收尾，不假成功（docs/28 §8）
        downgrade(exc, where="core/convergence.py::consult_strategy")
        return StrategyAdvice(
            strategy_change=False, signature=signature,
            give_up_reason=f"策略评估失败: {exc}",
        )

    verdicts = data.get("manual_verdicts")
    return StrategyAdvice(
        strategy_change=bool(data.get("strategy_change", True)),
        signature=str(data.get("signature") or signature),
        give_up_reason=str(data.get("give_up_reason") or ""),
        budget_request=max(0, int(data.get("budget_request") or 0)),
        manual_verdicts=dict(verdicts) if isinstance(verdicts, dict) else {},
        next_actions=list(data.get("next_actions") or []),
    )


def _strategy_prompt(goal, failed, tried, signature, ledger) -> str:
    usage = ledger.summary() if ledger is not None else {}
    return (
        "你在执行一个任务，验收断言还没全部通过。判断下一步该怎么办。\n\n"
        f"目标：{goal}\n\n"
        f"未通过的验收项：\n" + ("\n".join(f"- {f}" for f in failed) or "- （无）") + "\n\n"
        f"已经试过的动作（签名）：{sorted(tried) or '（无）'}\n"
        f"本轮动作签名：{signature}\n"
        f"预算用量：{usage}\n\n"
        "只输出 JSON：\n"
        '{"strategy_change": true/false,   // 下一轮是否要换做法\n'
        ' "signature": "下一轮动作的简短签名",\n'
        ' "give_up_reason": "",            // 非空表示确实做不到\n'
        ' "budget_request": 0,             // 需要追加多少步，0 表示不需要\n'
        ' "next_actions": [{"tool": "...", "why": "..."}]}\n\n'
        "要求：\n"
        "1. 如果打算继续用**同样的**工具和参数，strategy_change 必须为 false；\n"
        "2. 只有在客观上不可能完成（缺权限、缺数据、目标自相矛盾）时才填 give_up_reason；\n"
        "3. 不要为了让断言通过而编造结果。"
    )


# ===== 统一执行器 =====


@dataclass
class AttemptPolicy:
    """一次 attempt 的收敛策略。"""

    no_progress_k: int = 2
    max_cycles_fuse: int = 30
    #: 续借：最多几次、单次最多占原预算多少、用到多少开始申请
    max_grants: int = 1
    grant_ratio: float = 0.5
    grant_threshold: float = 0.8

    @classmethod
    def from_config(cls, *, no_progress_k: Optional[int] = None) -> "AttemptPolicy":
        try:
            from llm_chat_skill.infra.config import config as cfg

            return cls(
                no_progress_k=int(
                    no_progress_k if no_progress_k is not None
                    else getattr(cfg, "no_progress_k", 2)
                ),
                max_cycles_fuse=int(getattr(cfg, "goal_max_cycles", 8) or 30),
            )
        except (ImportError, AttributeError, ValueError):
            return cls(no_progress_k=no_progress_k or 2)


@dataclass
class AttemptResult:
    """一次 attempt 的收敛结论。"""

    stop_reason: str = STOP_CANNOT
    cycles: int = 0
    checks: List[CheckResult] = field(default_factory=list)
    grants: int = 0
    why: str = ""
    progress: Optional[ProgressSnapshot] = None

    @property
    def accepted(self) -> bool:
        return self.stop_reason == STOP_ACCEPTED

    @property
    def status(self) -> str:
        """映射到报告包状态：ok / partial / failed（docs/28 §4.4）。"""
        if self.stop_reason == STOP_ACCEPTED:
            return "ok"
        if self.stop_reason in _PARTIAL_CAPABLE and self._required_passed() > 0:
            return "partial"
        return "failed"

    def _required_passed(self) -> int:
        return sum(1 for r in self.checks if r.required and r.passed)

    def reason_text(self) -> str:
        base = reason_text(self.stop_reason)
        if self.why:
            return f"{base}（{self.why}）"
        return base

    def failed_checks(self) -> List[Dict[str, Any]]:
        return [r.to_dict() for r in self.checks if not r.passed]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stop_reason": self.stop_reason,
            "status": self.status,
            "cycles": self.cycles,
            "grants": self.grants,
            "why": self.why,
            "checks": [r.to_dict() for r in self.checks],
        }


async def run_attempt(
    *,
    goal: str = "",
    plan_fn: Callable[[int, Any], Awaitable[Any]],
    execute_fn: Callable[[Any], Awaitable[Dict[str, Any]]],
    checks: Sequence[AcceptanceCheck] = (),
    ledger: Optional[StepLedger] = None,
    policy: Optional[AttemptPolicy] = None,
    initial_plan: Any = None,
    judge: Optional[Callable[[str], Awaitable[Dict[str, Any]]]] = None,
    fallback_accepted: Optional[Callable[[Any, Dict[str, Any]], bool]] = None,
    cycle_hook: Optional[Callable[[int, Any], Awaitable[None]]] = None,
    artifacts_fn: Optional[Callable[[Dict[str, Any]], Iterable[str]]] = None,
    workdir: Optional[Path] = None,
    grant_fn: Optional[Callable[[int], bool]] = None,
) -> AttemptResult:
    """跑一次 attempt，直到收住（docs/28 §5.1）。

    `checks` 为空时用 `fallback_accepted(results, plan)` 保持旧语义；
    两者都没有 → 不判成功，按 `cannot` 收尾（避免"什么都没验就当成了"）。
    """
    policy = policy or AttemptPolicy.from_config()
    ledger = ledger or StepLedger(max_steps=120, max_seconds=300)
    logger = get_logger()
    max_cycles = max(1, int(policy.max_cycles_fuse))

    prev: Optional[ProgressSnapshot] = None
    no_progress = 0
    tried: set = set()
    plan = initial_plan
    results: Dict[str, Any] = {}
    checks_res: List[CheckResult] = []
    why = ""

    for cycle_no in range(1, max_cycles + 1):
        # 预算在**开跑前**检查：撞墙先试续借，续借不成才算真用尽
        if ledger.exhausted:
            if not await _try_escalate(
                goal=goal, ledger=ledger, checks_res=checks_res,
                policy=policy, grant_fn=grant_fn, judge=judge,
            ):
                return AttemptResult(
                    STOP_BUDGET_EXHAUSTED, cycle_no - 1, checks_res,
                    ledger.grants, why=why or f"用量 {ledger.usage_ratio():.0%}",
                    progress=prev,
                )

        try:
            if cycle_no == 1 and initial_plan is not None:
                plan = initial_plan
            else:
                plan = await plan_fn(cycle_no, prev)
        except _EXPECTED_ERRORS as exc:
            downgrade(exc, where="core/convergence.py::run_attempt.plan")
            return AttemptResult(
                STOP_CANNOT, cycle_no, checks_res, ledger.grants,
                why=f"规划失败: {exc}", progress=prev,
            )

        try:
            results = await execute_fn(plan) or {}
        except _EXPECTED_ERRORS as exc:
            downgrade(exc, where="core/convergence.py::run_attempt.execute")
            results = {}

        ledger.cycle_done()
        if cycle_hook is not None:
            try:
                await cycle_hook(cycle_no, plan)
            except _EXPECTED_ERRORS as exc:
                downgrade(exc, where="core/convergence.py::run_attempt.hook")

        # ----- L1 -----
        arts = list(artifacts_fn(results)) if artifacts_fn else _guess_artifacts(results)
        if checks:
            checks_res = run_checks(checks, artifacts=arts, workdir=workdir)
            if all_required_passed(checks_res):
                return AttemptResult(
                    STOP_ACCEPTED, cycle_no, checks_res, ledger.grants,
                    progress=progress_snapshot(checks_res, artifacts=arts, workdir=workdir),
                )
        else:
            # 没有断言 → 旧语义兜底（保持兼容），但仍要走 L2 防打转
            if fallback_accepted is not None and _safe_bool(fallback_accepted, results, plan):
                return AttemptResult(
                    STOP_ACCEPTED, cycle_no, checks_res, ledger.grants,
                    progress=prev,
                )

        # ----- L2 -----
        snap = progress_snapshot(checks_res, artifacts=arts, workdir=workdir)
        if snap.regressed_from(prev):
            logger.warning(
                "Convergence",
                f"断言通过数回退：{prev.checks_passed} → {snap.checks_passed}（产物可能被覆盖）",
            )
        if prev is not None and not snap.advanced_over(prev):
            no_progress += 1
            if no_progress >= max(1, int(policy.no_progress_k)):
                return AttemptResult(
                    STOP_NO_PROGRESS, cycle_no, checks_res, ledger.grants,
                    why=f"连续 {no_progress} 次无新证据", progress=snap,
                )
        else:
            no_progress = 0
        prev = snap

        # ----- L3 -----
        failed = failed_summary(checks_res)
        sig = _action_signature(plan)
        advice = await consult_strategy(
            goal=goal, failed=failed, tried_signatures=tried,
            signature=sig,
            judge=judge, ledger=ledger,
        )
        if advice.manual_verdicts and checks_res:
            checks_res = apply_manual_verdicts(checks_res, advice.manual_verdicts)
            if checks and all_required_passed(checks_res):
                return AttemptResult(
                    STOP_ACCEPTED, cycle_no, checks_res, ledger.grants, progress=snap,
                )
        if advice.give_up_reason:
            return AttemptResult(
                STOP_CANNOT, cycle_no, checks_res, ledger.grants,
                why=advice.give_up_reason, progress=snap,
            )
        if advice.budget_request > 0 and ledger.near_limit(policy.grant_threshold):
            # 只在真快用尽时续借，别一有请求就加预算（§3.3）
            if _grant(ledger, advice.budget_request, policy, grant_fn):
                why = f"续借 +{advice.budget_request} 步"
        if (
            not advice.strategy_change
            and advice.signature in tried
            and advice.signature not in ("", "none")
        ):
            return AttemptResult(
                STOP_STUCK, cycle_no, checks_res, ledger.grants,
                why="策略没变且动作重复" + (f"（{why}）" if why else ""), progress=snap,
            )
        tried.add(advice.signature or sig)
        if advice.next_actions:
            why = f"下一步: {advice.next_actions[0]}"

    logger.error("Convergence", f"撞到 cycle 熔断（{max_cycles}），疑似执行异常")
    return AttemptResult(
        STOP_FUSE_TRIPPED, max_cycles, checks_res, ledger.grants,
        why=f"cycle 熔断 {max_cycles}" + (f"；最近：{why}" if why else ""), progress=prev,
    )


def _safe_bool(fn, results, plan) -> bool:
    try:
        return bool(fn(results, plan))
    except _EXPECTED_ERRORS as exc:
        downgrade(exc, where="core/convergence.py::fallback_accepted")
        return False


def _action_signature(plan: Any) -> str:
    """本 cycle 的动作签名 = 工具名 + 参数哈希。

    **不能用"未通过的断言 id"当签名** —— 那些每个 cycle 都一样，
    会被误判成"在原地打转"（实测踩过）。
    """
    tasks = getattr(plan, "tool_tasks", None)
    if tasks is None and isinstance(plan, dict):
        tasks = plan.get("tool_tasks") or plan.get("tasks") or plan.get("tools")
    if not tasks:
        return "none"
    parts: List[str] = []
    for task in tasks:
        if isinstance(task, dict):
            name = task.get("type") or task.get("tool") or ""
            params = json.dumps(task.get("params") or {}, sort_keys=True, ensure_ascii=False)
            parts.append(f"{name}:{params[:120]}")
        else:
            parts.append(str(task))
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _guess_artifacts(results: Dict[str, Any]) -> List[str]:
    """从工具结果里猜产物路径（不依赖具体 ToolResult 类型）。"""
    out: List[str] = []
    for res in (results or {}).values():
        arts = getattr(res, "artifacts", None)
        if isinstance(arts, (list, tuple)):
            out.extend(str(a) for a in arts if a)
            continue
        data = getattr(res, "data", None)
        if isinstance(data, dict):
            for key in ("artifact", "artifacts", "path", "output_path", "file"):
                val = data.get(key)
                if isinstance(val, str) and val:
                    out.append(val)
                elif isinstance(val, (list, tuple)):
                    out.extend(str(v) for v in val if v)
    return out


def _grant(
    ledger: StepLedger,
    requested: int,
    policy: AttemptPolicy,
    grant_fn: Optional[Callable[[int], bool]],
) -> bool:
    """续借的双闸门（I3）：次数 + 比例。"""
    if ledger.grants >= max(0, int(policy.max_grants)):
        return False
    cap = int(max(1.0, ledger.max_steps * max(0.0, policy.grant_ratio)))
    extra = min(int(requested), max(1, cap))
    if grant_fn is not None and not grant_fn(extra):
        return False
    return ledger.grant(extra)


async def _try_escalate(
    *,
    goal: str,
    ledger: StepLedger,
    checks_res: Sequence[CheckResult],
    policy: AttemptPolicy,
    grant_fn: Optional[Callable[[int], bool]],
    judge: Optional[Callable[[str], Awaitable[Dict[str, Any]]]],
) -> bool:
    """撞墙前申请追加预算。返回是否续上了。"""
    if judge is None:
        # 没有 judge 就没法说清"再给几步能做成什么"，不硬续
        return False
    failed = failed_summary(checks_res)
    advice = await consult_strategy(
        goal=goal, failed=failed, tried_signatures=(), signature="escalate",
        judge=judge, ledger=ledger,
    )
    request = advice.budget_request
    if request <= 0:
        return False
    return _grant(ledger, request, policy, grant_fn)
