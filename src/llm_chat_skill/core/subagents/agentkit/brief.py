"""任务简报与报告包 —— 主智能体与子智能体之间**唯一**的两种契约。

## 为什么要有"契约"

没有契约时，主智能体派活靠一句自然语言（"你去查一下政策"），
子智能体回来靠一段散文（"我查到了一些东西"）。后果是：

- 子智能体不知道**做到什么程度算完成**（没有验收标准）；
- 主智能体不知道**哪些做成了、哪些没做成**（没有结构化状态）；
- 出问题没法复盘（没有 task_id 把派活和回报对上）。

所以定两个结构：**TaskBrief（派下去）** 与 **ReportPacket（交上来）**，
中间再有一个 **DelegationPlan（一批任务的依赖图）**。

## 三条硬规则

1. **简报必须有验收标准** —— 没有验收标准的任务不允许下发；
2. **报告必须自检** —— `status=ok` 但 `acceptance_check.passed=false`，
   在主智能体那里**不算成功**；
3. **状态必须如实** —— `partial/failed` 不许报成 `ok`。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from llm_chat_skill.core.subagents.agentkit.roles import Budget, RoleProfile

# ===== 报告状态 =====

STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_TIMEOUT = "timeout"
STATUS_BLOCKED = "blocked"
STATUS_CANCELLED = "cancelled"

STATUSES: Tuple[str, ...] = (
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_FAILED,
    STATUS_TIMEOUT,
    STATUS_BLOCKED,
    STATUS_CANCELLED,
)


@dataclass
class AcceptanceCheck:
    """一条**机器可判**的验收断言（docs/28 §4.1）。

    为什么要它：`acceptance_criteria` 是给人和模型看的**话术**，
    "做了个开头"也能自称满足。断言必须能被确定性代码判定，
    模型的 `goal_done` 不得覆盖它（I1）。

    支持的 `kind`：

    | kind | spec | 判定 |
    |---|---|---|
    | `file_exists` | `{"path": "...", "min_bytes": 1}` | 存在且够大 |
    | `cmd_exit0` | `{"cmd": ["python","-m","x","--help"], "timeout_s": 30}` | 退出码 0 |
    | `text_match` | `{"path": "...", "pattern": "..."}` | 正则命中 |
    | `artifact_min` | `{"count": 2}` | 产物数达标 |
    | `field_present` | `{"path": "...", "json_key": "..."}` | 结构化产物含键 |
    | `manual` | `{"rubric": "..."}` | 交 L3 人工/模型判定，**必须给证据** |
    """

    id: str
    kind: str
    spec: Dict[str, Any] = field(default_factory=dict)
    #: required 全绿才算 accepted；非 required 只影响完成度
    required: bool = True
    weight: int = 1
    #: 人类可读描述（写进简报，让子智能体知道这条要什么）
    note: str = ""

    KIND_FILE_EXISTS = "file_exists"
    KIND_CMD_EXIT0 = "cmd_exit0"
    KIND_TEXT_MATCH = "text_match"
    KIND_ARTIFACT_MIN = "artifact_min"
    KIND_FIELD_PRESENT = "field_present"
    KIND_MANUAL = "manual"

    KINDS = (
        KIND_FILE_EXISTS, KIND_CMD_EXIT0, KIND_TEXT_MATCH,
        KIND_ARTIFACT_MIN, KIND_FIELD_PRESENT, KIND_MANUAL,
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "spec": dict(self.spec),
            "required": self.required,
            "weight": self.weight,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "AcceptanceCheck":
        data = data if isinstance(data, dict) else {}
        return cls(
            id=str(data.get("id") or ""),
            kind=str(data.get("kind") or cls.KIND_MANUAL),
            spec=dict(data.get("spec") or {}),
            required=bool(data.get("required", True)),
            weight=int(data.get("weight") or 1),
            note=str(data.get("note") or ""),
        )


@dataclass
class TaskBrief:
    """主智能体 → 子智能体的任务简报。"""

    task_id: str
    goal: str
    #: 这个任务派给哪个角色（用于按角色裁剪工具/技能、校验授权）
    role_id: str = ""
    acceptance_criteria: List[str] = field(default_factory=list)
    #: 机器可判的验收断言（docs/28 §4.1）。空 = 退回旧语义（有产出即收）。
    checks: List[AcceptanceCheck] = field(default_factory=list)
    deliverable: Dict[str, Any] = field(default_factory=dict)
    #: 已装配好的上下文块（`ContextBlock.to_dict()` 的列表）
    context: List[Dict[str, Any]] = field(default_factory=list)
    tools: List[str] = field(default_factory=list)
    skills: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    #: 从黑板读哪些槽位
    inputs: List[str] = field(default_factory=list)
    #: 往黑板写哪些槽位
    outputs: List[str] = field(default_factory=list)
    budget: Budget = field(default_factory=Budget)
    escalate_when: List[str] = field(default_factory=list)
    report_schema: str = "report.v1"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "role_id": self.role_id,
            "acceptance_criteria": list(self.acceptance_criteria),
            "checks": [c.to_dict() for c in self.checks],
            "deliverable": dict(self.deliverable),
            "context": list(self.context),
            "tools": list(self.tools),
            "skills": list(self.skills),
            "depends_on": list(self.depends_on),
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "budget": self.budget.to_dict(),
            "escalate_when": list(self.escalate_when),
            "report_schema": self.report_schema,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "TaskBrief":
        """反向构造（F6-4 快照恢复用）。缺键走默认值，不硬下标。

        只解释**已知字段**：快照里出现未知键（版本更新写入的）直接忽略，
        不抛异常 —— 否则一次字段增删就让旧批次无法续跑（docs/27 I15 只挡版本，不挡字段）。
        """
        if not isinstance(data, dict):
            return cls(task_id="", goal="")
        allowed = set(cls.__dataclass_fields__)
        kwargs: Dict[str, Any] = {}
        for key, value in data.items():
            if key not in allowed:
                continue
            if key == "budget":
                value = Budget.from_dict(value)
            elif key == "checks":
                value = [AcceptanceCheck.from_dict(c) for c in (value or [])
                         if isinstance(c, dict)]
            elif key in ("acceptance_criteria", "context", "tools", "skills",
                         "depends_on", "inputs", "outputs", "escalate_when"):
                value = list(value or [])
            elif key == "deliverable":
                value = dict(value or {})
            kwargs[key] = value
        kwargs.setdefault("task_id", "")
        kwargs.setdefault("goal", "")
        return cls(**kwargs)


@dataclass
class ReportPacket:
    """子智能体 → 主智能体的报告包。"""

    task_id: str
    status: str = STATUS_FAILED
    summary: str = ""
    #: 结论要点（**压过**，不给原始大对象）
    findings: List[str] = field(default_factory=list)
    #: 证据（来源链接、文件、命令输出摘要）
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    #: 产物路径或引用
    artifacts: List[str] = field(default_factory=list)
    #: 自检结果：{"passed": bool, "items": [{"criterion": ..., "met": bool, "note": ...}]}
    acceptance_check: Dict[str, Any] = field(default_factory=dict)
    open_questions: List[str] = field(default_factory=list)
    confidence: float = 0.0
    tools_used: List[str] = field(default_factory=list)
    #: 自造工具的提案摘要
    proposed_tools: List[Dict[str, Any]] = field(default_factory=list)
    cost: Dict[str, Any] = field(default_factory=dict)

    # ===== 尝试身份（docs/27 §2 / §6.4）=====
    #:
    #: 返工不换图节点 id（`task_id` 恒定），换的是执行身份。这样图不变、
    #: 黑板键不变、下游 `depends_on`/`inputs` 都不用重映射。
    attempt: int = 1
    #: 本次执行身份；空 = 与 `task_id` 相同（首次尝试）
    attempt_id: str = ""
    #: 非首次时，指向前一次尝试的身份（`t0003` → `t0003@r2` 的 `rework_of` 是 `t0003`）
    rework_of: str = ""

    # ===== 收敛结果（docs/28 §4.4）=====
    #: 封闭枚举：accepted / partial / no_progress / stuck / cannot /
    #: budget_exhausted / fuse_tripped / cancelled / blocked
    stop_reason: str = ""
    #: 每条断言的判定明细（`CheckResult.to_dict()`）
    checks: List[Dict[str, Any]] = field(default_factory=list)
    #: 本 attempt 内成功续借了几次
    grants: int = 0

    # ===== 子树（docs/29 §7.1）=====
    #:
    #: 没有这四个字段时，主链看到协调者交了结论，无法判断它是
    #: **汇总了三个下级**还是**自己编的** —— 三层结构下这是最难查的假成功。
    #: `delegated=True` 但 `children` 为空，直接判失败（`runtime._to_packet`）。
    delegated: bool = False
    #: 直属子节点摘要（五个键：node_id / role / status / stop_reason / steps）。
    #: **不递归**：孙节点不进父的 children，完整树走事件流观测。
    children: List[Dict[str, Any]] = field(default_factory=list)
    #: 子树总步数（含后代）。和自己花的步数分开记，才看得出"监督成本"。
    subtree_steps: int = 0
    #: 覆盖度：{"planned": n, "accepted": n, "failed": n} —— 必须与 children 一致
    coverage: Dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """真正成功 = 状态 ok **且** 自检通过。

        只有 `status == "ok"` 是不够的 —— 模型对自己的产出过于乐观
        （`docs/17` P1-6：5.6 秒的假成片被当成成片交付）。
        """
        if self.status != STATUS_OK:
            return False
        return bool(self.acceptance_check.get("passed"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "summary": self.summary,
            "findings": list(self.findings),
            "evidence": list(self.evidence),
            "artifacts": list(self.artifacts),
            "acceptance_check": dict(self.acceptance_check),
            "open_questions": list(self.open_questions),
            "confidence": self.confidence,
            "tools_used": list(self.tools_used),
            "proposed_tools": list(self.proposed_tools),
            "cost": dict(self.cost),
            "attempt": self.attempt,
            "attempt_id": self.attempt_id,
            "rework_of": self.rework_of,
            "stop_reason": self.stop_reason,
            "checks": [dict(c) for c in self.checks],
            "grants": self.grants,
            "delegated": self.delegated,
            "children": [dict(c) for c in self.children],
            "subtree_steps": self.subtree_steps,
            "coverage": dict(self.coverage),
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ReportPacket":
        """反向构造（F6-4 快照恢复用）。缺键走默认值；未知键忽略。

        **不重新判定 `ok`**：验收结果以报告包里的 `acceptance_check` 为准，
        恢复时照抄 —— 否则续跑会把"上次没通过"悄悄改成"通过"。
        """
        if not isinstance(data, dict):
            return cls(task_id="")
        allowed = set(cls.__dataclass_fields__)
        kwargs: Dict[str, Any] = {}
        for key, value in data.items():
            if key not in allowed:
                continue
            if key in ("findings", "evidence", "artifacts", "open_questions",
                       "tools_used", "proposed_tools", "checks", "children"):
                value = list(value or [])
            elif key in ("acceptance_check", "cost", "coverage"):
                value = dict(value or {})
            elif key == "confidence":
                try:
                    value = float(value or 0.0)
                except (TypeError, ValueError):
                    value = 0.0
            elif key == "attempt":
                try:
                    value = max(1, int(value or 1))
                except (TypeError, ValueError):
                    value = 1
            elif key == "grants":
                try:
                    value = max(0, int(value or 0))
                except (TypeError, ValueError):
                    value = 0
            elif key in ("subtree_steps",):
                try:
                    value = max(0, int(value or 0))
                except (TypeError, ValueError):
                    value = 0
            kwargs[key] = value
        kwargs.setdefault("task_id", "")
        return cls(**kwargs)


@dataclass
class DelegationPlan:
    """一批任务及其依赖图。"""

    tasks: List[TaskBrief] = field(default_factory=list)

    def task_ids(self) -> List[str]:
        return [t.task_id for t in self.tasks]

    def edges(self) -> List[Tuple[str, str]]:
        """从 depends_on 推导出的边：`[(上游, 下游), ...]`。"""
        out: List[Tuple[str, str]] = []
        for task in self.tasks:
            for dep in task.depends_on or []:
                out.append((dep, task.task_id))
        return out

    def validate(
        self,
        *,
        parent_budget: Optional[Budget] = None,
        roles: Optional[Dict[str, RoleProfile]] = None,
    ) -> List[str]:
        """校验整个计划。返回问题列表（空 = 合法）。"""
        problems: List[str] = []
        seen: Dict[str, TaskBrief] = {}
        for task in self.tasks:
            if task.task_id in seen:
                problems.append(f"task_id 重复: {task.task_id}")
            seen[task.task_id] = task

        for task in self.tasks:
            role = None
            if roles and task.role_id:
                role = roles.get(task.role_id)
            problems.extend(
                BriefValidator.validate_task(
                    task,
                    role=role,
                    parent_budget=parent_budget,
                )
            )
            for dep in task.depends_on or []:
                if dep not in seen:
                    problems.append(
                        f"任务 {task.task_id} 依赖不存在的任务: {dep}"
                    )

        problems.extend(_find_cycles(self.tasks))
        return problems

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tasks": [t.to_dict() for t in self.tasks],
            "edges": [list(e) for e in self.edges()],
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "DelegationPlan":
        """反向构造（F6-4 快照恢复用）。只认 `tasks`，`edges` 由 depends_on 重算。"""
        tasks = [
            TaskBrief.from_dict(t)
            for t in ((data or {}).get("tasks") or [])
            if isinstance(t, dict)
        ]
        return cls(tasks=tasks)


class BriefValidator:
    """简报校验器 —— 校验不过就不许下发。"""

    @staticmethod
    def validate_task(
        brief: TaskBrief,
        *,
        role: Optional[RoleProfile] = None,
        parent_budget: Optional[Budget] = None,
    ) -> List[str]:
        problems: List[str] = []
        if not (brief.task_id or "").strip():
            problems.append("task_id 不能为空")
        if not (brief.goal or "").strip():
            problems.append("goal 为空")
        if not brief.acceptance_criteria:
            problems.append("缺少验收标准")
        if not brief.tools:
            problems.append("没有授权任何工具（子智能体会无事可做）")

        if parent_budget is not None:
            ok, reason = brief.budget.fits_within(parent_budget)
            if not ok:
                problems.append(reason)

        if role is not None:
            for tool in brief.tools:
                if not role.tools.allows(tool):
                    problems.append(
                        f"越权工具: {tool}"
                        f"（角色 {role.role_id} 只允许: "
                        f"{', '.join(role.tools.allow) or '（无）'}）"
                    )
            if role.skills:
                for skill in brief.skills:
                    if skill not in role.skills:
                        problems.append(
                            f"越权技能: {skill}"
                            f"（角色 {role.role_id} 只允许: {', '.join(role.skills)}）"
                        )
        return problems


def _find_cycles(tasks: Sequence[TaskBrief]) -> List[str]:
    """依赖成环检测（DFS 三色）。返回问题列表。"""
    graph: Dict[str, List[str]] = {t.task_id: list(t.depends_on or []) for t in tasks}
    WHITE, GRAY, BLACK = 0, 1, 2
    color: Dict[str, int] = {node: WHITE for node in graph}
    problems: List[str] = []

    def dfs(node: str, stack: List[str]) -> None:
        color[node] = GRAY
        stack.append(node)
        for dep in graph.get(node, []):
            if dep not in color:
                continue
            if color[dep] == GRAY:
                cycle = stack[stack.index(dep):] + [dep]
                problems.append("依赖成环: " + " → ".join(cycle))
                return
            if color[dep] == WHITE:
                dfs(dep, stack)
        stack.pop()
        color[node] = BLACK

    for node in graph:
        if color[node] == WHITE:
            dfs(node, [])
    return problems
