"""子智能体工具 —— 主智能体用来「派活」的入口。

## 用法

规划层可以在 `tool_tasks` 里放：

```json
{"id": "t1", "type": "run_subagents", "params": {
  "tasks": [
    {"name": "查政策", "goal": "查 2026 年微短剧最新的监管要求，列出关键条款"},
    {"name": "查案例", "goal": "找两个近期被处罚的微短剧案例，写出处罚原因"}
  ]
}}
```

几个子任务会**并行**执行，每个在自己的上下文里干活，只回结论。

## 主智能体怎么"探测完成情况"

两个层次：

1. **本轮同步**：`run_subagents` 会等所有子任务结束（受超时保护），
   返回里带每个子任务的状态/耗时/用过的工具/结论。规划层下一轮就能看到。
2. **过程可见**：池子会通过 `core.event_bus` 推 `subagent_spawned` /
   `subagent_progress` / `subagent_done`，前端流转面板能实时看到。

## 边界（都在池子里实现，这里只传参）

- 并发上限、单个超时、深度上限
- 子智能体能不能再派由**角色能力**决定（docs/29 §3.4）：worker 的工具表里
  根本没有本工具，所以它想派也派不了
- **失败会出现在返回文本里**，并要求主智能体如实汇报
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.tools.base import Tool, ToolParam, ToolResult, ToolSchema

#: 子任务状态 → 报告包状态（coverage 按后者统计，docs/29 §7.1）
_STATUS_TO_PACKET: Dict[str, str] = {
    "done": "ok",
    "ok": "ok",
    "partial": "partial",
    "failed": "failed",
    "timeout": "timeout",
    "blocked": "blocked",
    "cancelled": "cancelled",
}


def _children_of(report) -> List[Dict[str, Any]]:
    """把一批子任务压成父节点能收的 `children`（docs/29 §7.1）。

    只留五个键 + attempt：父节点需要知道"谁、什么岗位、成没成、为什么停、
    花了多少"，不需要子任务的过程细节 —— 那些走事件流观测。
    """
    out: List[Dict[str, Any]] = []
    for t in getattr(report, "tasks", []) or []:
        out.append({
            "node_id": str(getattr(t, "node_id", "") or getattr(t, "id", "") or ""),
            "role": str(getattr(t, "role", "") or ""),
            "goal": str(getattr(t, "goal", "") or "")[:80],
            "status": _STATUS_TO_PACKET.get(str(getattr(t, "status", "") or ""), "failed"),
            "stop_reason": str(getattr(t, "stop_reason", "") or ""),
            "steps": int(getattr(t, "steps", 0) or 0),
            "attempt": max(1, int(getattr(t, "attempt", 1) or 1)),
        })
    return out


class RunSubAgentsTool(Tool):
    """派一个或多个子智能体并行执行子任务。"""

    name = "run_subagents"
    description = (
        "并行委派并直接返回各子任务回执。tasks 每项必填独立 goal，可选 name、role。只需汇总回执时 goal_done=true，无需再查状态。\n"
        "适合：一个任务能拆成几件可以同时做的事（查多个来源、分别造几个工具、"
        "各自处理一批数据）。\n"
        "不适合：有先后依赖的步骤（那种按顺序拆成多个 tool_task 更合适）。\n"
        "注意：子任务失败会在返回里明确列出，回答时必须如实说明。"
    )
    required_flag = "subagents_enabled"

    def __init__(self):
        self.logger = get_logger()

    def schema(self) -> ToolSchema:
        catalog = self._role_catalog()
        role_hint = (
            f"\n可选岗位（写在子任务的 role 字段里，不写则用通才）：\n{catalog}"
            if catalog else ""
        )
        return ToolSchema(
            name=self.name,
            description=self.description + role_hint,
            params=[
                ToolParam(
                    name="tasks",
                    type="array",
                    required=True,
                    description=(
                        '子任务列表：[{"name": "短名", "goal": "具体要做什么、'
                        '要产出什么", "role": "岗位(可选)"}]。'
                        'goal 要写成能独立执行的一句话。'
                    ),
                ),
            ],
            returns={
                "summary": "成功/失败/超时计数",
                "tasks": "[{name, role, status, result, error, duration_ms}]",
            },
        )

    @staticmethod
    def _role_catalog() -> str:
        """岗位一览（给 planner 选岗用）。"""
        try:
            from llm_chat_skill.core.subagents.agentkit.roles import default_roles

            lines = []
            for role in default_roles():
                if role.role_id == "generalist":
                    continue    # 通才是兜底，不必推荐
                lines.append(
                    f"  - {role.role_id}: {role.purpose}"
                    f"（工具: {', '.join(role.tools.allow) or '无'}）"
                )
            return "\n".join(lines)
        except Exception:
            return ""

    async def execute(self, tasks: Optional[List[Dict[str, Any]]] = None) -> ToolResult:
        from llm_chat_skill.core.runtime.event_bus import emit
        from llm_chat_skill.core.subagents import current_depth, current_role, get_subagent_pool

        specs = tasks
        if isinstance(specs, str):
            try:
                specs = json.loads(specs)
            except (TypeError, ValueError):
                return ToolResult(
                    success=False,
                    error='tasks 必须是数组（不能是这段字符串）：[{"name":"查政策","goal":"…"}]',
                )
        if not isinstance(specs, list) or not specs:
            return ToolResult(
                success=False,
                error=(
                    "tasks 不能为空。给一个子任务列表："
                    '[{"name":"查政策","goal":"查 2026 年微短剧最新监管要求"}]'
                ),
            )

        # 规划层常把字段写成 description/task/prompt，或只给字符串 —— 统一归一化，
        # 缺 goal 的显式报错（以前被 run_many 静默过滤成"共 0 个子任务"，
        # 模型看不出原因，2026-12-24 实测 4/4 次全败）。
        normalized: List[Dict[str, Any]] = []
        for idx, item in enumerate(specs):
            if isinstance(item, str):
                item = {"goal": item}
            if not isinstance(item, dict):
                return ToolResult(
                    success=False,
                    error=f"第 {idx + 1} 个子任务格式不对：需要一个对象，含 goal 字段",
                )
            goal = str(
                item.get("goal") or item.get("task") or item.get("prompt")
                or item.get("description") or ""
            ).strip()
            if not goal:
                return ToolResult(
                    success=False,
                    error=(
                        f"第 {idx + 1} 个子任务缺少 goal。正确格式："
                        '[{"name": "短名", "goal": "具体要做什么、要产出什么"}]'
                    ),
                )
            fixed = dict(item)
            fixed["goal"] = goal
            if not fixed.get("name"):
                fixed["name"] = str(item.get("id") or f"task{idx + 1}")
            normalized.append(fixed)
        specs = normalized

        pool = get_subagent_pool()

        async def on_event(event: str, payload: dict):
            # 转推给当前轮的事件流（前端能看到子智能体在干什么）
            await emit(event, payload)

        # 向后兼容：老 specs（只有 goal/name/role）继续走 run_many，行为完全不变。
        # 只有当 spec 带协作字段时才建 session 走 run_plan（docs/25 兼容承诺）。
        collab_keys = {"depends_on", "inputs", "outputs", "acceptance_criteria"}
        is_collab = any(collab_keys & set(s.keys()) for s in specs if isinstance(s, dict))

        self.logger.info("SubAgents", f"派出 {len(specs)} 个子任务（协作模式={is_collab}）")
        # 深度真实传递（docs/29 §5.1）：不再是写死的 1 ——
        # 写死的话第三层调工具仍自称第 1 层，"到顶"判断会整体失效。
        child_depth = current_depth() + 1
        if not is_collab:
            report = await pool.run_many(specs, depth=child_depth, on_event=on_event)
            data = report.to_dict()
            data["summary"] = report.summary_line()
            # 父节点据此判断"这结论是汇总来的还是自己编的"（docs/29 §7.2）
            data["children"] = _children_of(report)
            text = report.as_text()
            return ToolResult(
                success=report.done > 0,
                data={**data, "text": text},
                error="" if report.all_ok else report.summary_line(),
                meta={
                    "total": len(report.tasks), "done": report.done,
                    "failed": report.failed, "timeout": report.timeout,
                },
            )

        # 协作模式：建 session → 建图 → 登记 → 拓扑调度 → 裁决（生命周期绑定本轮）
        from llm_chat_skill.core.subagents.agentkit.runtime import CollaborationSession, get_store
        from llm_chat_skill.core.runtime.exec_context import current_agent_id, get_exec_context

        # 看门狗租约 / 落库 / 返工配额一律从配置读（docs/25 决策 #1，docs/27 §11）
        try:
            from llm_chat_skill.infra.config import config as cfg
            lease_ttl = getattr(cfg, "subagent_lease_ttl_s", 5.0)
            lease_grace = getattr(cfg, "subagent_lease_grace_s", 2.0)
            persist_on = getattr(cfg, "orchestration_persist_enabled", True)
            retention_days = getattr(cfg, "orchestration_retention_days", 14)
            max_rework = getattr(cfg, "subagent_max_rework_attempts", 1)
            rework_budget = getattr(cfg, "subagent_rework_total_budget", 0)
        except (ImportError, AttributeError, ValueError):
            lease_ttl, lease_grace = 5.0, 2.0
            persist_on, retention_days = True, 14
            max_rework, rework_budget = 1, 0

        ctx = get_exec_context()
        session = CollaborationSession(
            execution_id=current_agent_id() or ctx.execution_id or "",
            session_id=ctx.session_id or "",
            lease_ttl_s=lease_ttl,
            lease_grace_s=lease_grace,
            store=get_store() if persist_on else None,
            max_rework_attempts=max_rework,
            rework_total_budget=rework_budget,
        )

        # tools 解析器：按角色白名单填实际工具（generalist 用全量已注册工具）
        from llm_chat_skill.tools.hub import get_tool_hub
        from llm_chat_skill.core.subagents.agentkit.roles import default_roles

        role_map = {r.role_id: r for r in default_roles()}

        def tools_for(role_id: str) -> list:
            role = role_map.get(role_id)
            names = list(get_tool_hub().names() or [])
            if role is None or role.tools.allow_all:
                return names
            allowed = [n for n in names if role.tools.allows(n)]
            return allowed or ["read_file"]

        plan, problems = session.build_plan(
            specs, roles=role_map, allowed_tools_resolver=tools_for,
            # 派活的人是谁的岗位 —— child_roles 越权 + 扇出闸门都要它。
            # 不传的话那两道校验永远不触发（等于死代码，docs/29 §3.4）。
            parent_role=role_map.get(current_role()) if current_role() else None,
        )
        if problems:
            return ToolResult(
                success=False,
                error="协作计划校验失败：" + "; ".join(problems),
            )
        session.register(plan)
        report = await pool.run_plan(plan, session=session, depth=child_depth, on_event=on_event)
        result = session.collect(plan)
        # 收尾：状态定稿并落库（rejected 非空 → failed，便于区分"跑完了但没过"）
        session.close(status="finished" if not result.rejected else "failed")
        if persist_on:
            # purge_expired 内部已降级，这里不需要再包一层宽捕获
            get_store().purge_expired(days=int(retention_days))

        data = {**report.to_dict(), **result.to_dict(), "summary": result.summary_line()}
        data["children"] = _children_of(report)
        return ToolResult(
            success=bool(result.accepted),
            data={**data, "text": result.as_text()},
            error="" if not result.rejected else result.summary_line(),
            meta={
                "total": len(report.tasks), "done": report.done,
                "failed": report.failed, "timeout": report.timeout,
                "accepted": len(result.accepted), "rejected": len(result.rejected),
            },
        )


class ResumeSubAgentsTool(Tool):
    """续跑上一轮没做完的协作批次（docs/27 §7）。

    为什么是**显式**工具而不是自动续跑：用户下一句很可能和旧任务无关，
    自动续跑会凭空多烧一轮 token，还会污染回答。所以由主智能体看着办：
    先 `subagent_status` 看有没有 `resumable` 的批次，再决定要不要续。
    """

    name = "resume_subagents"
    description = (
        "继续执行**上一轮没做完**的协作批次（跨对话轮次续跑）。\n"
        "什么时候用：`subagent_status` 里看到 persisted 有 resumable=true 的批次，"
        "且用户确实要接着做那件事。\n"
        "已经通过验收的任务不会重跑；失败且还有返工额度的会重做一次。"
    )
    required_flag = "subagents_enabled"

    def __init__(self):
        self.logger = get_logger()

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            params=[
                ToolParam(
                    name="plan_id",
                    type="string",
                    required=False,
                    description="要续跑的批次 id；不填则取本会话最近一个未完成批次",
                ),
            ],
            returns={
                "resumed": "是否真的续跑了",
                "plan_id": "批次 id",
                "summary": "通过/未通过计数",
                "text": "给人看的汇总",
            },
        )

    async def execute(self, plan_id: Optional[str] = None) -> ToolResult:
        from llm_chat_skill.core.subagents.agentkit.runtime import (
            CollaborationSession,
            SnapshotError,
            get_store,
        )
        from llm_chat_skill.core.subagents.agentkit.roles import default_roles
        from llm_chat_skill.core.runtime.exec_context import get_exec_context
        from llm_chat_skill.core.subagents import get_subagent_pool

        ctx = get_exec_context()
        if not ctx.session_id:
            return ToolResult(
                success=False,
                error="没有会话上下文（session_id 为空），无法续跑 —— 跨轮续跑必须知道是哪个会话",
            )

        try:
            from llm_chat_skill.infra.config import config as cfg
            if not getattr(cfg, "orchestration_persist_enabled", True):
                return ToolResult(
                    success=False,
                    error="编排落库已关闭（orchestration_persist_enabled=false），没有可续跑的批次",
                )
            retention_days = getattr(cfg, "orchestration_retention_days", 14)
            stale_s = getattr(cfg, "orchestration_owner_stale_s", 300.0)
        except (ImportError, AttributeError, ValueError):
            retention_days, stale_s = 14, 300.0

        store = get_store()
        if plan_id:
            row = store.load_run(ctx.session_id, str(plan_id))
            if row is None:
                return ToolResult(success=False, error=f"找不到批次 {plan_id}")
        else:
            row = store.latest_unfinished(ctx.session_id)
            if row is None:
                return ToolResult(
                    success=False,
                    error="本会话没有未完成的协作批次，不需要续跑",
                )

        status = str(row.get("status") or "")
        if status not in ("running", "interrupted"):
            return ToolResult(
                success=False,
                error=f"批次 {row.get('plan_id')} 已收尾（status={status}），无需续跑",
            )
        if store.is_owner_alive(row, stale_s=float(stale_s)):
            return ToolResult(
                success=False,
                error=(
                    f"批次 {row.get('plan_id')} 可能仍在执行"
                    f"（pid={row.get('owner_pid')}，心跳未过期），放弃续跑以免重复干活"
                ),
            )

        snapshot = row.get("snapshot") or {}
        try:
            session = CollaborationSession.from_snapshot(
                snapshot, store=store, session_id=ctx.session_id,
            )
        except SnapshotError as exc:
            return ToolResult(success=False, error=str(exc))

        plan = session.plan
        role_map = {r.role_id: r for r in default_roles()}
        problems = plan.validate(roles=role_map) if plan is not None else ["批次里没有任务图"]
        if problems:
            return ToolResult(
                success=False,
                error="续跑前校验失败（图已损坏，请重新派活）：" + "; ".join(problems),
            )

        session.register(plan)
        pool = get_subagent_pool()

        async def on_event(event: str, payload: dict):
            from llm_chat_skill.core.runtime.event_bus import emit

            await emit(event, payload)

        self.logger.info(
            "SubAgents", f"续跑批次 {session.plan_id}：{len(plan.tasks)} 个节点"
        )
        report = await pool.run_plan(
            plan, session=session, depth=1, on_event=on_event, resume=True,
        )
        result = session.collect(plan)
        session.close(status="finished" if not result.rejected else "failed")
        store.purge_expired(days=int(retention_days))

        data = {
            **report.to_dict(),
            **result.to_dict(),
            "summary": result.summary_line(),
            "resumed": True,
        }
        return ToolResult(
            success=bool(result.accepted),
            data={**data, "text": result.as_text()},
            error="" if not result.rejected else result.summary_line(),
            meta={
                "plan_id": session.plan_id,
                "accepted": len(result.accepted),
                "rejected": len(result.rejected),
                "resumed": True,
            },
        )


class SubAgentStatusTool(Tool):
    """查子智能体的当前状态（运行中也能查）。"""

    name = "subagent_status"
    description = (
        "查看子智能体任务的状态（运行中/已完成/失败/超时）与进度。"
        "想知道「刚才派的活做到哪了」时用它。"
    )
    required_flag = "subagents_enabled"

    def __init__(self):
        self.logger = get_logger()

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            params=[],
            returns={
                "tasks": "[{id, name, status, progress, duration_ms}]",
                "persisted": "[{plan_id, status, nodes, done, failed, pending, resumable, reason}]",
            },
        )

    async def execute(self) -> ToolResult:
        from llm_chat_skill.core.subagents import get_subagent_pool

        pool = get_subagent_pool()
        items = pool.status()

        # 落库批次的摘要（跨轮可续跑的线索）；读不到就当没有，不影响本轮状态
        persisted = []
        try:
            from llm_chat_skill.core.subagents.agentkit.runtime import list_resumable
            from llm_chat_skill.core.runtime.exec_context import get_exec_context

            session_id = get_exec_context().session_id
            if session_id:
                persisted = list_resumable(session_id)
        except (ImportError, AttributeError, ValueError, OSError):
            persisted = []

        return ToolResult(
            success=True,
            data={
                "count": len(items),
                "active": pool.active_count(),
                "tasks": items,
                "persisted": persisted,
                "hint": (
                    "有 resumable=true 的批次时，用户说要接着做可以用 resume_subagents 续跑"
                    if any(p.get("resumable") for p in persisted) else ""
                ),
            },
        )
