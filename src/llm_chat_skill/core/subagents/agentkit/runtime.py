"""协作编排层 —— 把 brief / blackboard / messaging 接到子智能体运行时。

## 职责边界

本模块是**编排层**，只做四件事：建图、登记、回灌、裁决。
不碰子智能体内部怎么干活（那是 `core/subagents.py` 的 `_execute`），
不碰契约层模块的内部实现（brief / blackboard / messaging 保持原样）。

依赖方向（单向，见 docs/25 §2.1）：

    tools/subagent_tool.py → core/subagents.py → core/agentkit/runtime.py
                                                  → brief / blackboard / messaging / roles / sources

契约层三个模块（brief / blackboard / messaging）**不得**反向 import 本模块；
`core/subagents.py` 只 import `runtime` 一个 agentkit 子模块，
让 `test_declared_wiring_matches_reality` 的 contract_only 断言继续成立。

## 生命周期（docs/25 术语节 / I14，docs/27 §5 修订）

一轮 = 一次 `Agent.handle()`。`CollaborationSession` 在该轮内创建、轮末丢弃，
**不跨 handle 复用**、不进模块级缓存、不用全局单例。

F6-4 之后多了一条：**快照**可以落库跨轮存在，但**对象本身仍不跨轮** ——
续跑是拿快照 `from_snapshot()` **重建一个新 session**，不是把一个老对象养到下一轮。
好处是 session 的字段永远只描述"这一轮"，不会因为跨轮复用而长出奇怪的状态机。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from llm_chat_skill.core.subagents.agentkit.brief import (
    STATUS_BLOCKED,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_TIMEOUT,
    AcceptanceCheck,
    DelegationPlan,
    ReportPacket,
    TaskBrief,
)
from llm_chat_skill.core.subagents.agentkit.blackboard import Blackboard
from llm_chat_skill.core.subagents.agentkit.messaging import (
    Message,
    MessageBus,
    MessageRejected,
)
from llm_chat_skill.core.subagents.agentkit.roles import Budget, RoleProfile, default_roles
from llm_chat_skill.core.subagents.agentkit.store import (
    SNAPSHOT_VERSION,
    STATUS_FINISHED,
    STATUS_RUNNING,
    OrchestrationStore,
)
from llm_chat_skill.core.memory.memorykit.working import WorkingMemory
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.infra.logger import get_logger


class SnapshotError(RuntimeError):
    """快照不能用（重建失败）。带人话原因，供工具直接回给用户。"""


class SnapshotVersionError(SnapshotError):
    """快照版本与当前代码不兼容 —— 拒绝续跑，不做静默迁移（docs/27 I15）。"""


@dataclass
class CollaborationResult:
    """一轮协作的整体结果（给主链读）。"""

    plan: DelegationPlan
    reports: Dict[str, ReportPacket] = field(default_factory=dict)
    accepted: List[str] = field(default_factory=list)
    rejected: List[str] = field(default_factory=list)
    messages: List[Message] = field(default_factory=list)
    #: 落库是否成功（没接 store 时为 False；接了但写失败也是 False，见 I18）
    persisted: bool = False
    #: 批次标识（续跑要用）
    plan_id: str = ""

    def summary_line(self) -> str:
        return (
            f"共 {len(self.plan.tasks)} 个任务："
            f"通过 {len(self.accepted)}，未通过 {len(self.rejected)}"
        )

    def as_text(self) -> str:
        """给主链 / 用户看的文本 —— 失败项必须出现，不许被吞。

        派过活的节点会把自己的子任务渲染成缩进树（docs/29 §7.3）：
        否则主链只知道"协调者说做完了"，看不到下面谁没成。
        """
        parts = [self.summary_line()]
        for brief in self.plan.tasks:
            packet = self.reports.get(brief.task_id)
            if packet is None:
                parts.append(f"\n### {brief.task_id}（无报告）\n目标：{brief.goal}")
                continue
            head = f"\n### {brief.task_id}（{packet.status}"
            if packet.delegated:
                head += "，已委派"
            head += "）"
            parts.append(
                head + f"\n目标：{brief.goal}\n结论：{packet.summary or '（无）'}"
            )
            for finding in (packet.findings or [])[:5]:
                parts.append(f"- {finding}")
            for question in packet.open_questions or []:
                parts.append(f"待确认：{question}")

            kids = list(packet.children or [])
            for i, kid in enumerate(kids):
                branch = "└" if i == len(kids) - 1 else "├"
                kid_status = str(kid.get("status") or "")
                mark = "" if kid_status in _USABLE_CHILD_STATUS else "  ← 未通过"
                parts.append(
                    f"  {branch} {kid.get('node_id') or '?'}"
                    f"（{kid.get('role') or '通才'}，{kid_status}{mark}）"
                    f" {kid.get('goal') or ''}"
                )
            coverage = packet.coverage or {}
            if coverage:
                parts.append(
                    f"  覆盖度：计划 {coverage.get('planned', 0)}，"
                    f"通过 {coverage.get('accepted', 0)}，"
                    f"未通过 {coverage.get('failed', 0)}"
                )
        if self.rejected:
            parts.append(
                "\n注意：有任务未通过验收。回答时必须如实说明哪些没做成、"
                "以及原因，不要把失败说成成功。"
            )
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "summary": self.summary_line(),
            "accepted": list(self.accepted),
            "rejected": list(self.rejected),
            "reports": {k: v.to_dict() for k, v in self.reports.items()},
            "messages": len(self.messages),
            "total": len(self.plan.tasks),
            "persisted": self.persisted,
            "plan_id": self.plan_id,
        }


class CollaborationSession:
    """一轮协作的状态容器。进程内、一轮即弃，不做跨轮持久化（I7/I14）。"""

    def __init__(
        self,
        *,
        owner: str = "main",
        peer_max_messages: int = 8,
        audit: bool = True,
        lease_ttl_s: float = 5.0,
        lease_grace_s: float = 2.0,
        execution_id: str = "",
        session_id: str = "",
        max_value_chars: int = 4000,
        store: Optional[OrchestrationStore] = None,
        plan_id: str = "",
        max_rework_attempts: int = 1,
        rework_total_budget: int = 0,
    ) -> None:
        self.owner = owner or "main"
        self.peer_max_messages = max(1, int(peer_max_messages))
        self.lease_ttl_s = float(lease_ttl_s)
        self.lease_grace_s = float(lease_grace_s)
        self.execution_id = execution_id
        self.session_id = session_id
        self.logger = get_logger()
        self.max_value_chars = max(1, int(max_value_chars))

        # ===== F6-4 落库（docs/27 §5）=====
        #: None = 不落库（旧行为，测试/单机试跑都走这条路）
        self.store = store
        self.plan_id = plan_id or f"p{int(time.time() * 1000)}"
        self.max_rework_attempts = max(0, int(max_rework_attempts))
        self.rework_total_budget = max(0, int(rework_total_budget))
        self.created_at = time.time()
        self._status = STATUS_RUNNING
        self._plan: Optional[DelegationPlan] = None
        self._attempts: Dict[str, int] = {}
        self._attempt_ids: Dict[str, str] = {}
        self._rework_reasons: Dict[str, str] = {}
        self._rework_total = 0
        self._persist_error = ""

        self._blackboard = Blackboard(max_value_chars=max_value_chars)
        self._bus = MessageBus(audit=audit, default_max_messages=self.peer_max_messages)
        self._workings: Dict[str, WorkingMemory] = {}
        self._task_seq = 0
        self._key_seq: Dict[str, int] = {}
        self._answered: set = set()
        self._callbacks: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[None]]] = {}
        self._leases: Dict[str, float] = {}
        self._watchdogs: Dict[str, Any] = {}  # msg_id → asyncio.Task
        self._reports: Dict[str, ReportPacket] = {}
        self._briefs: Dict[str, TaskBrief] = {}
        self._waiters: set = set()  # asyncio.Event 集合（唤醒调度器）

    # ===== 基础组件 =====

    @property
    def blackboard(self) -> Blackboard:
        return self._blackboard

    @property
    def plan(self) -> Optional[DelegationPlan]:
        """当前批次的任务图（`register` 之后才有；续跑重建后来自快照）。"""
        return self._plan

    @property
    def bus(self) -> MessageBus:
        return self._bus

    # ===== 每 agent 私有工作记忆（docs/25 §3.5 / I13） =====

    def working_for(self, agent_id: str) -> WorkingMemory:
        """取/建该 agent 的私有工作记忆（worker 专属，不与主链共享表）。"""
        aid = agent_id or "main"
        wm = self._workings.get(aid)
        if wm is None:
            wm = WorkingMemory(
                execution_id=self.execution_id,
                session_id=self.session_id,
            )
            self._workings[aid] = wm
        return wm

    def save_state(self, agent_id: str, state: Dict[str, Any]) -> None:
        """把当前执行现场存进该 agent 自己的工作记忆（发问前调用）。"""
        self.working_for(agent_id).write(
            f"agent:{agent_id}/resume",
            dict(state or {}),
            producer=agent_id,
            note="QUERY 前现场",
        )

    def load_state(self, agent_id: str) -> Dict[str, Any]:
        """回溯现场（唤醒后调用）。"""
        value = self.working_for(agent_id).read(f"agent:{agent_id}/resume", default={})
        return value if isinstance(value, dict) else {}

    def clear_working(self, agent_id: str) -> None:
        """子任务收尾时才调用 —— 回溯后不清除（§3.5 规则 2）。"""
        wm = self._workings.get(agent_id or "main")
        if wm is not None:
            wm.write(f"agent:{agent_id}/resume", {}, producer=agent_id)
            # 不 delete 槽位：WorkingMemory 没有 delete，写空即可代表已收尾

    # ===== 快照：落库与重建（docs/27 §4 / §5.1） =====

    @property
    def persistent(self) -> bool:
        """是否接了存储层（False = 一轮即弃的旧行为）。"""
        return self.store is not None

    def to_snapshot(self) -> Dict[str, Any]:
        """当前状态 → 可 JSON 序列化的快照。

        `plan` 段落库后**只读**（I16）：返工/续跑都只改 `attempts` / `reports`，
        所以这里永远从 `self._plan` 原样导出，不做任何删改。
        """
        plan_dict = self._plan.to_dict() if self._plan is not None else {"tasks": []}
        working: Dict[str, Any] = {}
        for agent_id, wm in self._workings.items():
            state = wm.read(f"agent:{agent_id}/resume", default=None)
            if isinstance(state, dict) and state:
                working[agent_id] = state
        return {
            "version": SNAPSHOT_VERSION,
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "owner": self.owner,
            "execution_id": self.execution_id,
            "created_at": self.created_at,
            "status": self._status,
            "max_rework_attempts": self.max_rework_attempts,
            "rework_total": self._rework_total,
            "settings": {
                "peer_max_messages": self.peer_max_messages,
                "lease_ttl_s": self.lease_ttl_s,
                "lease_grace_s": self.lease_grace_s,
                "max_value_chars": self.max_value_chars,
                "rework_total_budget": self.rework_total_budget,
            },
            "plan": plan_dict,
            "attempts": dict(self._attempts),
            "attempt_ids": dict(self._attempt_ids),
            "rework_reasons": dict(self._rework_reasons),
            "reports": {k: v.to_dict() for k, v in self._reports.items()},
            "blackboard": self._blackboard.snapshot(),
            "working": working,
            "seq": {"task": self._task_seq, "key": dict(self._key_seq)},
        }

    @classmethod
    def from_snapshot(
        cls,
        snapshot: Dict[str, Any],
        *,
        store: Optional[OrchestrationStore] = None,
        session_id: str = "",
    ) -> "CollaborationSession":
        """按快照**重建**一个新 session（对象不跨轮，I14 修订版）。

        只恢复状态，不做任何执行动作；调度由调用方（续跑工具）发起。
        版本不符抛 `SnapshotVersionError`；结构坏了抛 `SnapshotError`。
        """
        if not isinstance(snapshot, dict) or not snapshot:
            raise SnapshotError("批次快照为空，无法恢复")

        try:
            version = int(snapshot.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version != SNAPSHOT_VERSION:
            raise SnapshotVersionError(
                f"批次快照版本 {version or '未知'} 与当前 {SNAPSHOT_VERSION} 不兼容，请重新派活"
            )

        plan_data = snapshot.get("plan")
        if not isinstance(plan_data, dict) or not plan_data.get("tasks"):
            raise SnapshotError("批次快照里没有任务图，无法恢复")

        settings = snapshot.get("settings") or {}
        session = cls(
            owner=str(snapshot.get("owner") or "main"),
            peer_max_messages=settings.get("peer_max_messages", 8),
            lease_ttl_s=settings.get("lease_ttl_s", 5.0),
            lease_grace_s=settings.get("lease_grace_s", 2.0),
            execution_id=str(snapshot.get("execution_id") or ""),
            session_id=session_id or str(snapshot.get("session_id") or ""),
            max_value_chars=settings.get("max_value_chars", 4000),
            store=store,
            plan_id=str(snapshot.get("plan_id") or ""),
            max_rework_attempts=int(snapshot.get("max_rework_attempts", 1) or 0),
            rework_total_budget=int(settings.get("rework_total_budget", 0) or 0),
        )

        plan = DelegationPlan.from_dict(plan_data)
        session._plan = plan
        session._briefs = {b.task_id: b for b in plan.tasks}
        session._status = str(snapshot.get("status") or STATUS_RUNNING)

        # 报告包原样恢复（**不重判 ok**，否则会把"上次没通过"悄悄改成"通过"）
        for task_id, data in (snapshot.get("reports") or {}).items():
            session._reports[str(task_id)] = ReportPacket.from_dict(data)
        # 总线上也要标"已完成"：否则续跑时下游 ask() 会以为上游还在跑，白等一轮
        for task_id, packet in session._reports.items():
            session._bus.mark_done(task_id, packet.to_dict())
        session._attempts = {str(k): int(v or 1) for k, v in (snapshot.get("attempts") or {}).items()}
        session._attempt_ids = {str(k): str(v) for k, v in (snapshot.get("attempt_ids") or {}).items()}
        session._rework_reasons = {
            str(k): str(v) for k, v in (snapshot.get("rework_reasons") or {}).items()
        }
        session._rework_total = int(snapshot.get("rework_total") or 0)

        # 序列号必须跟着恢复：从 1 重新签发会与已有节点撞 id（I17）
        seq = snapshot.get("seq") or {}
        session._task_seq = int(seq.get("task") or len(plan.tasks))
        session._key_seq = {str(k): int(v or 0) for k, v in (seq.get("key") or {}).items()}

        # 黑板：按键覆盖式恢复（同名覆盖是既有语义）
        for key, entry in (snapshot.get("blackboard") or {}).items():
            if not isinstance(entry, dict):
                continue
            session._blackboard.write(
                str(key),
                entry.get("value", ""),
                producer=str(entry.get("producer") or ""),
                schema_hint=str(entry.get("schema_hint") or ""),
            )

        # per-agent 工作记忆：只恢复 resume 现场（§3.5 / §5.3）
        for agent_id, state in (snapshot.get("working") or {}).items():
            if isinstance(state, dict) and state:
                session.working_for(str(agent_id)).write(
                    f"agent:{agent_id}/resume", state, producer=str(agent_id), note="续跑恢复",
                )

        return session

    def persist(self) -> bool:
        """落库当前状态。没接 store 返回 False；写失败只记 debug（I18）。"""
        if self.store is None:
            return False
        if not self.session_id or not self.plan_id:
            return False
        ok = self.store.save_run(
            self.session_id,
            self.plan_id,
            self.to_snapshot(),
            status=self._status,
            owner_pid=None,
        )
        if not ok:
            self._persist_error = "落库失败（磁盘/权限/锁）"
        return ok

    def close(self, *, status: str = STATUS_FINISHED) -> bool:
        """批次收尾：状态定稿并落库。"""
        self._status = status
        if self.store is None:
            return False
        if not self.session_id or not self.plan_id:
            return False
        self.persist()  # 先落最终快照（含最后的报告/黑板）
        return self.store.close_run(self.session_id, self.plan_id, status=status)

    # ===== 返工：判定与简报（docs/27 §6） =====
    #
    # 分工：**判定与"写什么"在本层**（策略），"什么时候跑"在 subagents.run_plan（执行）。
    # 两者通过 last_report / can_rework / next_attempt / make_rework_brief 交接。

    def last_report(self, node_id: str) -> Optional[ReportPacket]:
        """该节点最近一次的报告包（续跑恢复后也在）。"""
        return self._reports.get(node_id)

    def current_attempt(self, node_id: str) -> int:
        """该节点已经执行过几次（1 = 只跑过首次）。"""
        return int(self._attempts.get(node_id) or 1)

    def attempt_id_for(self, node_id: str) -> str:
        """该节点当前的执行身份（首次 = 节点 id 本身）。"""
        return self._attempt_ids.get(node_id) or node_id

    def rework_budget_limit(self) -> int:
        """整批返工总量闸门：显式配置优先，否则取 max(1, ⌈节点数/2⌉)（§6.5）。"""
        if self.rework_total_budget > 0:
            return self.rework_total_budget
        n = len(self._plan.tasks) if self._plan is not None else 1
        return max(1, (max(1, n) + 1) // 2)

    def can_rework(self, node_id: str, packet: Optional[ReportPacket]) -> bool:
        """能不能把这个节点再派一次（四条件 + 三类显式排除，§5.2）。"""
        if packet is None or self.max_rework_attempts <= 0:
            return False
        status = str(getattr(packet, "status", "") or "")
        # partial 已解锁下游（决策 #3）；blocked 是上游的锅；cancelled 是人为取消
        if status in (STATUS_PARTIAL, STATUS_BLOCKED, STATUS_CANCELLED):
            return False
        # 预算用尽 / 撞熔断不返工（docs/28 §4.5）：重做一遍仍会撞同一面墙，
        # 该做的是加预算或修 bug，不是再跑一次。
        if str(getattr(packet, "stop_reason", "") or "") in (
            "budget_exhausted", "fuse_tripped",
        ):
            return False
        if packet.ok:
            return False
        if self.current_attempt(node_id) > self.max_rework_attempts:
            return False
        if self._rework_total >= self.rework_budget_limit():
            return False
        return True

    def next_attempt(self, node_id: str) -> Tuple[int, str]:
        """下一个执行身份：`(2, "t0003@r2")`。"""
        attempt = self.current_attempt(node_id) + 1
        return attempt, f"{node_id}@r{attempt}"

    def make_rework_brief(
        self,
        brief: TaskBrief,
        packet: ReportPacket,
        *,
        attempt: int,
    ) -> TaskBrief:
        """造返工简报：**只改 goal**，验收标准/角色/工具/依赖全部照抄（§6.2）。

        不放松验收标准是硬要求 —— 否则"返工"就变成"降标准过关"。
        """
        unmet = [
            str(item.get("criterion") or "")
            for item in ((packet.acceptance_check or {}).get("items") or [])
            if isinstance(item, dict) and not item.get("met")
        ]
        unmet = [u for u in unmet if u]

        lines = [f"【返工 · 第 {attempt} 次尝试】"]
        lines.append(
            f"上一次（第 {max(1, attempt - 1)} 次，状态 {packet.status}）未通过验收，原因："
        )
        if unmet:
            lines.append("- 未达成验收标准：" + "；".join(unmet))
        summary = (packet.summary or "").strip()
        if summary:
            lines.append(f"- 上次结论：{summary[:600]}")
        for question in (packet.open_questions or [])[:5]:
            lines.append(f"- 遗留问题：{question}")
        lines.append(
            "要求：针对上面每一条补齐；不要重复已完成的部分，不要换题目。"
        )
        lines.append("")
        lines.append(brief.goal)

        return TaskBrief(
            task_id=brief.task_id,
            goal="\n".join(lines),
            role_id=brief.role_id,
            acceptance_criteria=list(brief.acceptance_criteria),
            deliverable=dict(brief.deliverable),
            context=list(brief.context),
            tools=list(brief.tools),
            skills=list(brief.skills),
            depends_on=list(brief.depends_on),
            inputs=list(brief.inputs),
            outputs=list(brief.outputs),
            budget=brief.budget,
            escalate_when=list(brief.escalate_when),
            report_schema=brief.report_schema,
        )

    def begin_attempt(self, node_id: str, attempt_id: str, *, reason: str = "") -> int:
        """登记新尝试：占一次返工配额、把节点在总线上"复活"、落库。

        总线复活很关键：否则下游 `ask()` 会拿上一次失败的 report 当答案（§6.7 取舍）。
        """
        attempt = self._attempt_from_id(attempt_id, node_id)
        self._attempts[node_id] = max(self.current_attempt(node_id), attempt)
        self._attempt_ids[node_id] = attempt_id
        self._rework_total += 1
        if reason:
            self._rework_reasons[node_id] = reason
        try:
            self._bus.reopen_agent(node_id, max_messages=self.peer_max_messages)
        except Exception as exc:
            downgrade(exc, where="core/agentkit/runtime.py::begin_attempt")
        # 图状态变了（attempts/身份），先落库再跑 —— 崩了也知道跑的是第几次
        self.persist()
        return self._attempts[node_id]

    @staticmethod
    def _attempt_from_id(attempt_id: str, node_id: str) -> int:
        """从 `t0003@r2` 里解出 2；解不出按首次处理。"""
        text = str(attempt_id or "")
        if "@r" in text:
            tail = text.rsplit("@r", 1)[-1]
            try:
                return max(1, int(tail))
            except (TypeError, ValueError):
                return 1
        return 1 if text == node_id else 1

    def prepare_attempt(
        self, brief: TaskBrief,
    ) -> Optional[Tuple[TaskBrief, int, str]]:
        """决定这一轮用哪个身份跑（`run_plan` 启动节点前调用，docs/27 §6.1）。

        Returns:
            `(要跑的简报, attempt, attempt_id)`；返回 `None` = 该重做但额度已用完，
            调用方应保留上一份报告、**不要**原地重跑（I17）。
        """
        node_id = str(brief.task_id)
        prev = self._reports.get(node_id)
        if prev is None:
            # 首次执行
            return brief, self.current_attempt(node_id), self.attempt_id_for(node_id)

        if not self.can_rework(node_id, prev):
            return None

        attempt, attempt_id = self.next_attempt(node_id)
        rework_brief = self.make_rework_brief(brief, prev, attempt=attempt)
        self.begin_attempt(node_id, attempt_id, reason=str(prev.status or "failed"))
        self.logger.info(
            "Collaboration",
            f"{node_id} 第 {attempt} 次尝试（返工）：{str(prev.status or '')}",
        )
        return rework_brief, attempt, attempt_id

    # ===== id 签发（docs/25 §3.1 / §3.4 / I10） =====

    def issue_task_id(self, hint: str = "") -> str:
        """session 内单调签发 task_id。hint 只作注释，不进 id。"""
        self._task_seq += 1
        return f"t{self._task_seq:04d}"

    def issue_key(self, task_id: str, hint: str = "") -> str:
        """签发黑板 key，天然带 task_id 前缀，保证不覆盖。"""
        n = self._key_seq.get(task_id, 0) + 1
        self._key_seq[task_id] = n
        return f"{task_id}.k{n:04d}"

    # ===== 建图（docs/25 §3.2 / §4.1 / §5.1） =====

    DEFAULT_ACCEPTANCE = ["产出非空结论", "结论中不含明显的执行失败信息"]

    def _acceptance_for(self, spec: Dict[str, Any], role: Optional[RoleProfile]) -> List[str]:
        """继承顺序：spec 显式 → role 模板 → generalist 默认（决策 #2）。"""
        explicit = list(spec.get("acceptance_criteria") or [])
        if explicit:
            return explicit
        if role is not None:
            template = list(getattr(role, "acceptance_template", None) or [])
            if template:
                return template
        return list(self.DEFAULT_ACCEPTANCE)

    def _checks_for(self, spec: Dict[str, Any]) -> List[AcceptanceCheck]:
        """从 spec 读机器可判的验收断言（docs/28 §4.1）。

        **不做自动派生**：`acceptance_criteria` 是话术，冒充不了断言（I1）。
        spec 没写 `checks` 就返回空 → 子智能体退回旧语义。
        """
        raw = spec.get("checks")
        if not isinstance(raw, list):
            return []
        out: List[AcceptanceCheck] = []
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            check = AcceptanceCheck.from_dict(item)
            if not check.id:
                check.id = f"ac_{i + 1}"
            if check.kind not in AcceptanceCheck.KINDS:
                # 未知 kind 不静默通过：按 manual 处理，等 L3 带证据判
                check.kind = AcceptanceCheck.KIND_MANUAL
            out.append(check)
        return out

    def build_plan(
        self,
        specs: List[Dict[str, Any]],
        *,
        parent_budget: Optional[Budget] = None,
        roles: Optional[Dict[str, RoleProfile]] = None,
        allowed_tools_resolver: Optional[Callable[[str], List[str]]] = None,
        parent_role: Optional[RoleProfile] = None,
    ) -> Tuple[DelegationPlan, List[str]]:
        """specs → DelegationPlan。

        - id / key 一律重签（I10）：LLM 给的只作 hint，depends_on 按映射改写；
        - 验收标准按 role 模板继承（#2）；
        - tools / budget 按真实角色与运行时上限填；
        - 返回 (plan, problems)，problems 非空 = 整批拒绝。

        `parent_role` 非空时额外校验 `child_roles` 越权（docs/29 §3.4）——
        不传就不校验，保证老调用方零改动。
        """
        role_map = roles if roles is not None else {r.role_id: r for r in default_roles()}
        raw = [s for s in (specs or []) if isinstance(s, dict)]
        if not raw:
            return DelegationPlan(), []

        # 1) 先签发 id，建立 旧 id → 新 id 映射（spec 带 _new_id 的是深拷贝）
        id_map: Dict[str, str] = {}
        prepared: List[Dict[str, Any]] = []
        for original in raw:
            new_id = self.issue_task_id(hint=str(original.get("id") or ""))
            old_id = str(original.get("id") or "").strip()
            if old_id and old_id not in id_map:
                id_map[old_id] = new_id
            spec = dict(original)
            spec["_new_id"] = new_id
            spec["_key_map"] = {}
            prepared.append(spec)

        # 全局 hint→key 映射：下游 inputs 常引用上游声明的输出提示名
        global_key_map: Dict[str, str] = {}
        briefs: List[TaskBrief] = []
        for spec in prepared:
            new_id = str(spec.get("_new_id") or "")
            role_id = str(spec.get("role") or "").strip()
            role = role_map.get(role_id)
            if role is None:
                # 未知/缺省角色退回通才（与 subagents._resolve_role 一致）
                role = role_map.get("generalist")

            # depends_on：旧 id 映射到新 id；映射不到的保留原值让 validate 报悬空
            deps = [id_map.get(str(d).strip(), str(d).strip()) for d in (spec.get("depends_on") or [])]

            # 黑板 key 重签（inputs / outputs 按签发后的全名）
            outputs: List[str] = []
            for hint in spec.get("outputs") or []:
                key = self.issue_key(new_id, hint=str(hint))
                global_key_map[str(hint)] = key  # 跨 spec 可用
                outputs.append(key)
            # inputs 引用本批任一 spec 的 outputs 提示名 → 映射成签发后的全名
            inputs: List[str] = []
            for hint in spec.get("inputs") or []:
                name = str(hint).strip()
                inputs.append(global_key_map.get(name, name))

            tools = list(spec.get("tools") or [])
            if not tools:
                if allowed_tools_resolver is not None:
                    tools = list(allowed_tools_resolver(role_id) or [])
                elif role is not None:
                    # 角色白名单兜底（generalist 的 allow_all 由调用方解析，这里给最小集）
                    tools = list(role.tools.allow) or ["read_file"]

            budget = Budget()
            if role is not None:
                budget = role.budget
                if parent_budget is not None:
                    ok, _reason = budget.fits_within(parent_budget)
                    if not ok:
                        budget = parent_budget

            brief = TaskBrief(
                task_id=new_id,
                goal=str(spec.get("goal") or "").strip(),
                role_id=role_id,
                acceptance_criteria=self._acceptance_for(spec, role),
                # 机器可判的验收断言（docs/28 §4.1）：spec 里给了就用，
                # 没给就空 → 子智能体退回旧语义（有产出即收），保证向后兼容。
                checks=self._checks_for(spec),
                deliverable={"kind": "text", "keys": outputs},
                tools=tools,
                skills=list(spec.get("skills") or []),
                depends_on=deps,
                inputs=inputs,
                outputs=outputs,
                budget=budget,
                escalate_when=list(getattr(role, "escalate_when", None) or []),
            )
            briefs.append(brief)

        plan = DelegationPlan(tasks=briefs)
        problems = plan.validate(parent_budget=parent_budget, roles=role_map)
        problems.extend(self._check_child_roles(plan, parent_role))
        problems.extend(self._check_fanout(plan, parent_role))
        return plan, problems

    @staticmethod
    def _check_fanout(plan: DelegationPlan, parent_role: Optional[RoleProfile]) -> List[str]:
        """单层扇出闸门（docs/29 §5.2）。

        只在**子智能体派活**时生效（`parent_role` 非空）：main 的规划产物由
        树节点数（`subagent_max_tree_nodes`）与总预算兜住，不按扇出卡 ——
        主链一次铺 6 个并列检索是合理的，卡在 4 会把正常任务打回。
        """
        if parent_role is None:
            return []
        limit = int(_config_value("delegation_max_fanout", 4) or 0)
        cap = int(getattr(parent_role, "max_children", 0) or 0)
        if cap > 0:
            limit = min(limit, cap) if limit > 0 else cap
        if limit <= 0:
            return []
        count = len(plan.tasks)
        if count <= limit:
            return []
        return [
            f"fanout 超限: {count} > {limit}"
            f"（{parent_role.role_id} 单次最多派 {limit} 个，"
            f"请合并任务或分两批）"
        ]

    @staticmethod
    def _check_child_roles(plan: DelegationPlan, parent_role: Optional[RoleProfile]) -> List[str]:
        """父角色能不能派给这些孩子（docs/29 §3.4）。

        `parent_role` 为空 = 不校验（main 与老调用方）。这是刻意的：
        main 不在角色表里，它的派发由规划质量与总预算兜底，不由白名单管。
        """
        if parent_role is None or not parent_role.child_roles:
            return []
        allowed = set(parent_role.child_roles)
        bad = sorted({
            b.role_id for b in plan.tasks
            if b.role_id and b.role_id not in allowed
        })
        if not bad:
            return []
        return [
            f"{parent_role.role_id} 无权派给: {', '.join(bad)}"
            f"（只能派: {', '.join(parent_role.child_roles)}）"
        ]

    # ===== 登记与预算（docs/25 §4.1 / §5.1 / I3） =====

    def register(self, plan: DelegationPlan) -> None:
        """登记主 agent + 每个 task_id，按依赖边登记通信对（幂等）。"""
        # 主 agent 的预算豁免靠 messaging.send 里的 MAIN_AGENT_IDS 判断，
        # 这里给一个常规值即可（不会被用到）
        self._bus.register_agent(self.owner, max_messages=self.peer_max_messages)
        for brief in plan.tasks:
            self._bus.register_agent(brief.task_id, max_messages=self.peer_max_messages)
            self._briefs[brief.task_id] = brief
            self._attempts.setdefault(brief.task_id, 1)
        self._bus.allow_pairs_from_edges([list(e) for e in plan.edges()])
        self._plan = plan
        # 首次落库：图在此定型（之后只改 attempts/reports，I16）
        self.persist()

    def task_spec(self, brief: TaskBrief) -> Dict[str, Any]:
        """Brief → SubAgentPool 能吃的 spec，带 _brief 供回灌取验收标准。"""
        return {
            "id": brief.task_id,
            "name": brief.task_id,
            "goal": brief.goal,
            "role": brief.role_id,
            "depends_on": list(brief.depends_on),
            "inputs": list(brief.inputs),
            "outputs": list(brief.outputs),
            "_brief": brief,
        }

    # ===== 完成回灌（docs/25 §2.3 步骤5c / §5.5 / I13） =====

    def on_task_done(
        self,
        task_id: str,
        payload: Dict[str, Any],
        *,
        status: str,
        attempt: int = 1,
        attempt_id: str = "",
        rework_of: str = "",
    ) -> ReportPacket:
        """写黑板 → mark_done → flush 待答查询 → 唤醒 → 落库。幂等（_answered 集合）。"""
        payload = dict(payload or {})
        brief = payload.get("_brief") or self._briefs.get(task_id)
        packet = self._to_packet(
            task_id, payload, status=status, brief=brief,
            attempt=attempt, attempt_id=attempt_id, rework_of=rework_of,
        )
        self._attempts[task_id] = max(int(attempt), 1)
        self._attempt_ids[task_id] = attempt_id or task_id

        # 1) 写黑板（C-07）
        values = payload.get("values") or {}
        outputs = list(getattr(brief, "outputs", None) or payload.get("outputs") or [])
        for key in outputs:
            value = values.get(key, payload.get("result", ""))
            self._blackboard.write(key, value, producer=task_id)

        # 2) mark_done（留报告包，供 ask 从 report 答）
        self._bus.mark_done(task_id, packet.to_dict())
        self._reports[task_id] = packet

        # 3) flush 待答查询 → ANSWER（只回一次）
        for q in self._bus.pending_queries_for(task_id):
            if q.msg_id in self._answered:
                continue
            question = str((q.payload or {}).get("question") or "")
            answer = self._bus._answer_from_report(packet.to_dict(), question)
            try:
                self._bus.answer(
                    from_agent=task_id,
                    to_agent=q.from_agent,
                    question_msg_id=q.msg_id,
                    answer=answer,
                    thread_id=q.thread_id,
                )
            except MessageRejected as exc:
                # 不静默吞：记进报告包，不重试发送（docs/25 §8）
                packet.open_questions.append(f"ANSWER 发送被拒: {exc}")
                self.logger.warning("Collaboration", f"ANSWER 被拒: {exc}")
                continue
            self._answered.add(q.msg_id)
            self._leases.pop(q.msg_id, None)  # _cancel_lease：停看门狗
            working = self.load_state(q.from_agent)
            self._schedule_on_ready(q.msg_id, answer, working)

        # 4) 唤醒调度器启动下游（asyncio.Event，非阻塞）
        self._wake_waiters(task_id)
        # 5) 落库（报告 + 黑板 + attempts 都在这一步定稿；失败不影响执行）
        self.persist()
        return packet

    def _to_packet(
        self,
        task_id: str,
        payload: Dict[str, Any],
        *,
        status: str,
        brief=None,
        attempt: int = 1,
        attempt_id: str = "",
        rework_of: str = "",
    ) -> ReportPacket:
        """SubAgentTask payload → ReportPacket（docs/25 §3.3）。"""
        status_map = {
            "done": STATUS_OK,          # SubAgentTask.STATUS_DONE 的字符串值
            "ok": STATUS_OK,
            STATUS_OK: STATUS_OK,
            STATUS_PARTIAL: STATUS_PARTIAL,
            "failed": STATUS_FAILED,
            STATUS_FAILED: STATUS_FAILED,
            "timeout": STATUS_TIMEOUT,
            STATUS_TIMEOUT: STATUS_TIMEOUT,
            STATUS_BLOCKED: STATUS_BLOCKED,
            STATUS_CANCELLED: STATUS_CANCELLED,
        }
        normalized = status_map.get(str(status or "").lower(), STATUS_FAILED)
        result = str(payload.get("result") or "")
        findings = [x for x in (payload.get("findings") or []) if x][:5] or ([result] if result else [])
        criteria = list(getattr(brief, "acceptance_criteria", None) or [])
        # 有机器可判的断言时，**以断言为准**（docs/28 I1）——
        # 旧的"有 findings 就算通过"会让假完成蒙混过关。
        checks = list(payload.get("checks") or [])
        if checks:
            # 先看必选项。**全是可选项时不能 vacuous-true**（`all([])` 恒真）：
            # 那会让"三条断言全挂、但恰好都标了 required=False"的节点判成通过。
            required = [c for c in checks if c.get("required", True)]
            passed = all(bool(c.get("passed")) for c in (required or checks))
        else:
            passed = bool(criteria) and normalized in (STATUS_OK, STATUS_PARTIAL) and bool(findings)
            if normalized == STATUS_PARTIAL:
                passed = bool(findings)  # partial 的 findings 算部分通过

        # ===== 子树：透传 + 一致性校验（docs/29 §7.1 / §7.2）=====
        delegated = bool(payload.get("delegated"))
        children = [dict(c) for c in (payload.get("children") or []) if isinstance(c, dict)]
        stop_override = ""
        if delegated and not children:
            # 声称派了活，但账上一个子任务都没有。
            # 三层结构下这是**最难查的假成功**：主链根本看不到第三层，
            # 一句"我派了三个子智能体，它们都说做完了"就糊过去了。
            # 所以不猜、不信，直接判失败。
            normalized = STATUS_FAILED
            stop_override = "cannot"
            findings = list(findings) + ["（该节点声称已委派，但没有子任务记录）"]
            passed = False
        # 覆盖度**以 children 实数为准**，不采信 payload 自报的数
        coverage = _coverage_from(children)
        subtree_steps = int(payload.get("subtree_steps") or 0) or sum(
            int(c.get("steps") or 0) for c in children
        )

        return ReportPacket(
            task_id=task_id,
            status=normalized,
            summary=result or str(payload.get("error") or ""),
            findings=findings,
            open_questions=list(payload.get("open_questions") or []),
            tools_used=list(payload.get("tool_calls") or []),
            acceptance_check={"passed": passed, "items": [
                {"criterion": c, "met": passed} for c in criteria
            ]},
            attempt=max(1, int(attempt or 1)),
            attempt_id=attempt_id or task_id,
            rework_of=rework_of,
            stop_reason=stop_override or str(payload.get("stop_reason") or ""),
            checks=checks,
            grants=int(payload.get("grants") or 0),
            delegated=delegated,
            children=children,
            subtree_steps=subtree_steps,
            coverage=coverage,
            cost={
                "steps": int(payload.get("steps") or 0),
                "cycles": int(payload.get("cycles") or 0),
            },
        )

    # ===== 非阻塞取答复（docs/25 §4.1 / §5.4 / I11） =====

    def request_answer(
        self,
        *,
        from_agent: str,
        to_agent: str,
        question: str,
        on_ready: Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[None]],
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """发 QUERY + 登记回调 + 存现场到 from_agent 自己的工作记忆。立即返回。"""
        if state is not None:
            self.save_state(from_agent, state)
        try:
            msg = self._bus.ask(
                from_agent=from_agent, to_agent=to_agent, question=question,
            )
        except MessageRejected as exc:
            return {"answered": False, "state": "rejected", "answer": str(exc)}

        if msg.get("answered"):
            # 对方已完成 → 直接答（不让对方重做），但仍走回调保持统一
            self._callbacks[msg.get("msg_id", "")] = on_ready
            self._schedule_on_ready(msg.get("msg_id", ""), msg.get("answer", ""), self.load_state(from_agent))
            return msg

        self._callbacks[msg["msg_id"]] = on_ready
        import asyncio
        import time

        self._leases[msg["msg_id"]] = time.time()
        # 启动看门狗：定时续约；对方结束或失联时唤醒回调（非阻塞）
        self._watchdogs[msg["msg_id"]] = asyncio.create_task(
            self._watchdog_loop(msg["msg_id"], from_agent, to_agent)
        )
        return msg

    def _schedule_on_ready(self, msg_id: str, answer: str, working: Dict[str, Any]) -> None:
        """唤醒提问方回调（不 await —— 由事件循环调度）。"""
        callback = self._callbacks.get(msg_id)
        if callback is None:
            return
        self._callbacks.pop(msg_id, None)
        try:
            import asyncio

            async def _notify():
                await callback({"answer": answer, "msg_id": msg_id}, working)

            asyncio.create_task(_notify())
        except Exception as exc:
            downgrade(exc, where="core/agentkit/runtime.py::_schedule_on_ready")

    def _renew_lease(self, msg_id: str) -> None:
        """看门狗续约（可配 lease_ttl_s，不设定死超时）。"""
        import time

        if msg_id in self._leases:
            self._leases[msg_id] = time.time()

    async def _watchdog_loop(self, msg_id: str, from_agent: str, to_agent: str) -> None:
        """后台看门狗：对方活着就续约，失联就唤醒提问方带 unavailable。

        整个循环**只 await sleep**，不阻塞任何执行路径（I11）。
        对方正常结束时由 on_task_done 回 ANSWER 并唤醒，这里不重复唤醒。
        """
        import asyncio
        import time

        try:
            while msg_id in self._leases:
                await asyncio.sleep(max(0.01, self.lease_ttl_s / 2))
                if not self._bus.is_alive(to_agent):
                    # 对方已结束 → ANSWER 路径负责唤醒；这里只清租约
                    self._leases.pop(msg_id, None)
                    break
                last = self._leases.get(msg_id, 0)
                if time.time() - last > self.lease_ttl_s + self.lease_grace_s:
                    # 续约失败超宽限期 → 判失联，明确回复（不静默等）
                    self._schedule_on_ready(
                        msg_id, "对方未响应（看门狗判定失联）",
                        self.load_state(from_agent),
                    )
                    self._answered.add(msg_id)  # 防止 on_task_done 再回一次
                    self._leases.pop(msg_id, None)
                    break
                self._renew_lease(msg_id)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            downgrade(exc, where="core/agentkit/runtime.py::_watchdog_loop")
        finally:
            self._watchdogs.pop(msg_id, None)

    def _cancel_lease(self, msg_id: str) -> None:
        self._leases.pop(msg_id, None)
        wd = self._watchdogs.pop(msg_id, None)
        if wd is not None and not wd.done():
            wd.cancel()

    def _wake_waiters(self, task_id: str = "") -> None:
        """唤醒阻塞在依赖上的调度器事件（不阻塞提问方）。"""
        for ev in list(self._waiters):
            if not ev.is_set():
                ev.set()

    # ===== 裁决（docs/25 §3.3 / I8） =====

    def collect(self, plan: Optional[DelegationPlan] = None) -> CollaborationResult:
        """按 ReportPacket.ok 裁决 accepted / rejected（纯读，可重复调用）。"""
        target = plan or DelegationPlan(tasks=[])
        accepted: List[str] = []
        rejected: List[str] = []
        for brief in target.tasks:
            packet = self._reports.get(brief.task_id)
            if packet is not None and packet.ok:
                accepted.append(brief.task_id)
            else:
                rejected.append(brief.task_id)
        return CollaborationResult(
            plan=target,
            reports=dict(self._reports),
            accepted=accepted,
            rejected=rejected,
            messages=list(self._bus.messages()),
            persisted=bool(self.persistent and not self._persist_error),
            plan_id=self.plan_id,
        )

# ===== 存储入口（薄封装，保住"主链只 import runtime"这一条） =====
#
# `tools/subagent_tool.py` 只用下面两个函数，不直接 import store ——
# 否则 `test_declared_wiring_matches_reality` 的 declared 集合要跟着改，
# 而现在这张表表达的是"主链只认 roles / sources / runtime"，这个抽象更稳。
#
# 注意：缓存的是 **store**（无状态连接工厂），不是 session。
# session 仍然一轮一个，绝不进模块级缓存（I7/I14）。

_STORE_CACHE: Dict[str, OrchestrationStore] = {}


#: 子节点里算"可用"的状态：partial 已解锁下游（docs/25 决策 #3）
_USABLE_CHILD_STATUS = ("ok", "partial")


def _coverage_from(children: List[Dict[str, Any]]) -> Dict[str, int]:
    """从 children 实数算覆盖度（docs/29 §7.2）。

    **不采信 payload 自报的数字**：那是最容易被"总结得好看"污染的地方。
    """
    accepted = sum(1 for c in children if str(c.get("status") or "") in _USABLE_CHILD_STATUS)
    total = len(children)
    return {"planned": total, "accepted": accepted, "failed": total - accepted}


def _config_value(name: str, default: Any) -> Any:
    """读配置项；配置不可用（干净环境跑 demo/测试）时给默认值。"""
    try:
        from llm_chat_skill.infra.config import config as cfg

        value = getattr(cfg, name, default)
        return default if value is None else value
    except (ImportError, AttributeError, ValueError, OSError) as exc:
        # 干净环境（单测/demo）没有 infra.config 时也要能跑
        downgrade(exc, where="core/agentkit/runtime.py::_config_value")
        return default


def get_store() -> OrchestrationStore:
    """取进程内共享的 store（库路径由配置决定）。"""
    path = str(_config_value("orchestration_db_path", "") or "")
    key = path or "default"
    store = _STORE_CACHE.get(key)
    if store is None:
        store = OrchestrationStore(path or None)
        _STORE_CACHE[key] = store
    return store


def reset_store_cache() -> None:
    """测试用：清掉缓存的 store（换库路径后必须清）。"""
    _STORE_CACHE.clear()


def list_resumable(
    session_id: str,
    *,
    store: Optional[OrchestrationStore] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """本会话的未收尾批次 + 是否可续跑（给 `subagent_status` / 续跑工具用）。

    `resumable` 的判据在**这一层**（而不是 store）：store 只管存取，
    版本兼容和"主人是否还活着"是编排语义。
    """
    store = store or get_store()
    stale_s = float(_config_value("orchestration_owner_stale_s", 300.0))
    out: List[Dict[str, Any]] = []
    for item in store.list_unfinished(session_id, limit=limit):
        snapshot = item.get("snapshot") or {}
        raw_version = snapshot.get("version") if isinstance(snapshot, dict) else None
        version = int(raw_version or item.get("version") or 0)
        alive = store.is_owner_alive(item, stale_s=stale_s)
        out.append({
            "plan_id": item.get("plan_id", ""),
            "status": item.get("status", ""),
            "updated_at": item.get("updated_at", 0),
            "nodes": item.get("nodes", 0),
            "done": item.get("done", 0),
            "failed": item.get("failed", 0),
            "pending": item.get("pending", 0),
            "resumable": (version == SNAPSHOT_VERSION) and not alive,
            "reason": "" if (version == SNAPSHOT_VERSION and not alive)
                      else ("可能仍在执行" if alive else f"快照版本 {version} 不兼容"),
        })
    return out
