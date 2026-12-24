"""Agent 的阻塞式决策状态机（docs/46）。

职责：
1. 在一轮开头消费上一轮 pending decision（点选或自由意见），写入 `tc.decision_resolution`；
2. 在规划后决定本轮是否必须发决策卡（模型声明 or MAJOR 确定性判据命中）；
3. 发卡时保存 pending、推 `EV_DECISION_REQUEST`、零工具调用、不进 critic、不写记忆。

跨轮状态只存 `self.context.metadata["pending_decision"]` —— 与 session 同生命周期，
切会话不带入；消费即清空，重放/过期 id 不重复应用。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from llm_chat_skill.core.intents.decision import DecisionRequest, DecisionResolution
from llm_chat_skill.core.policy.decision_policy import (
    DecisionRisk,
    classify_decision_risk,
    decision_constraint_block,
    template_decision,
)
from llm_chat_skill.core.runtime.events import (
    EV_DECISION_RESOLVED,
    EV_DECISION_REQUEST,
    EV_MESSAGE_DELTA,
    EV_MESSAGE_FINAL,
    EV_THINKING,
)


class DecisionMixin:
    """宿主 Agent 需提供：`context` / `logger` / `_drain_pending(tc.pending_async)`。"""

    def _meta(self) -> Dict[str, Any]:
        """取 session metadata 字典本体（空 dict 也是真值，不能 `or {}` 换新壳）。"""
        meta = getattr(self.context, "metadata", None)
        if not isinstance(meta, dict):
            meta = {}
            self.context.metadata = meta
        return meta

    def _pending_decision(self) -> Optional[DecisionRequest]:
        meta = self._meta()
        raw = meta.get("pending_decision")
        if not isinstance(raw, dict):
            return None
        req = DecisionRequest.from_dict(raw)
        if req is None:
            meta.pop("pending_decision", None)
            return None
        return req

    def _clear_pending_decision(self) -> None:
        self._meta().pop("pending_decision", None)

    def _resolve_pending_decision(self, tc: Any) -> None:
        """在一轮开头匹配用户对决策卡的回答；结果写进 `tc.decision_resolution`。"""
        tc.decision_resolution = None
        tc.decision_stale = False
        req = self._pending_decision()
        if req is None:
            return

        text = str(tc.user_input or "").strip()
        meta = getattr(tc, "client_meta", None) or {}
        client_did = str(meta.get("decision_id") or "").strip()
        option_id = str(meta.get("option_id") or "").strip()

        # 点击了过期卡片（decision_id 与当前 pending 不一致）→ 不误应用旧决策
        if client_did and client_did != req.decision_id:
            self._clear_pending_decision()
            tc.decision_stale = True
            self.logger.info("Agent", f"决策卡已过期: {client_did} != {req.decision_id}")
            return

        resolution: Optional[DecisionResolution] = None
        if option_id:
            opt = next((o for o in req.options if o.id == option_id), None)
            if opt is not None:
                resolution = DecisionResolution(
                    decision_id=req.decision_id,
                    choice_id=opt.id,
                    choice_label=opt.label,
                    is_custom=False,
                    raw_input=text,
                )

        if resolution is None:
            # 文本匹配：选项 label / 序号 / 字母（仅在用户点击或明确指向决策卡时）
            cleaned = text.strip("。.!！?？~～、 \t\r\n")
            for opt in req.options:
                if cleaned == opt.label or cleaned == opt.id or cleaned.upper() == opt.id.upper():
                    resolution = DecisionResolution(
                        decision_id=req.decision_id,
                        choice_id=opt.id,
                        choice_label=opt.label,
                        is_custom=False,
                        raw_input=text,
                    )
                    break
            if resolution is None and client_did:
                for idx, opt in enumerate(req.options, 1):
                    if cleaned in (str(idx), f"{idx}.", opt.id.upper(), f"{opt.id}."):
                        resolution = DecisionResolution(
                            decision_id=req.decision_id,
                            choice_id=opt.id,
                            choice_label=opt.label,
                            is_custom=False,
                            raw_input=text,
                        )
                        break
            # 近似文本匹配（如「另存为新文件」↔「另存为工作区新文件」）仍算点选；
            # 限制长度避免把一整段新任务误绑到某个短选项上。
            if resolution is None and 2 <= len(cleaned) <= 40:
                for opt in req.options:
                    if cleaned in opt.label or (opt.label in cleaned and len(cleaned) <= len(opt.label) + 6):
                        resolution = DecisionResolution(
                            decision_id=req.decision_id,
                            choice_id=opt.id,
                            choice_label=opt.label,
                            is_custom=False,
                            raw_input=text,
                        )
                        break

        if resolution is None:
            # 自由输入永不非法：用户自己的意见同样是有效决策
            resolution = DecisionResolution(
                decision_id=req.decision_id,
                choice_id="",
                choice_label=text,
                is_custom=True,
                raw_input=text,
            )

        self._clear_pending_decision()
        tc.decision_resolution = resolution
        tc.decision_request = req
        context_meta = self._meta()
        context_meta["decision_resolution"] = {
            "request": req.to_dict(),
            "resolution": resolution.to_dict(),
            "constraint_block": decision_constraint_block(req, resolution),
        }
        self.logger.info(
            "Agent",
            f"决策已回答: {req.decision_id} -> "
            f"{'自定义' if resolution.is_custom else resolution.choice_label}",
        )

    def _emit_decision_resolution(self, tc: Any) -> None:
        """决策被消费后通知前端收起卡片。在 emitter 安装后调用。"""
        resolution = getattr(tc, "decision_resolution", None)
        if resolution is None:
            return
        tc.emit(EV_DECISION_RESOLVED, resolution.to_dict())

    async def _handle_early_exits(self, tc: Any) -> bool:
        """分流：意图不明 → L3 澄清；需要用户拍板 → 发决策卡。

        Returns True 表示本轮已结束（零工具调用、不进 critic、不写长期记忆）。
        """
        from llm_chat_skill.agents.manager_types import IntentType

        if getattr(tc.plan, "intent", "") == IntentType.CLARIFY:
            tc.answer = await self._handle_clarification(tc)
            return True
        decision = self._maybe_request_decision(tc)
        if decision is not None:
            tc.answer = await self._handle_decision(tc, decision)
            return True
        return False

    def _maybe_request_decision(self, tc: Any) -> Optional[DecisionRequest]:
        """规划后判断本轮是否必须发决策卡。"""
        # 已消费的决策/过期卡片：本轮按用户新输入走，不再发卡
        if getattr(tc, "decision_resolution", None) is not None:
            return None
        if getattr(tc, "decision_stale", False):
            return None

        plan = tc.plan
        raw = getattr(plan, "decision_request", None)
        if raw:
            req = DecisionRequest.from_dict(raw)
            if req is not None:
                return req

        # 确定性硬阻断：哪怕模型没声明 decision，也绝不替用户拍板
        risk = classify_decision_risk(tc.user_input, plan, self.context)
        if risk is DecisionRisk.MAJOR:
            req = template_decision(risk, tc.user_input, plan, reason="命中重大决策硬阻断判据")
            if req is not None:
                self.logger.info("Agent", f"重大决策硬阻断: {req.question}")
                return req
        return None

    async def _handle_decision(self, tc: Any, request: DecisionRequest) -> str:
        """发决策卡并结束本轮：零工具调用、不进 critic、不写长期记忆。"""
        if not request.pending_action:
            plan = tc.plan
            detail = str(getattr(plan, "intent_detail", "") or tc.user_input)[:300]
            request.pending_action = {"summary": detail}
        meta = self._meta()
        meta["pending_decision"] = request.to_dict()

        text = request.to_text()
        self.context.add_assistant_message(text)
        tc.emit(EV_THINKING, {"stage": "deciding", "risk": request.risk})
        tc.emit(EV_MESSAGE_DELTA, {"delta": text})
        tc.emit(EV_DECISION_REQUEST, request.to_dict())
        tc.emit(EV_MESSAGE_FINAL, {"content": text, "decision_id": request.decision_id})
        await self._drain_pending(tc.pending_async)
        self.logger.info(
            "Agent", f"决策卡已发出: {request.decision_id} (风险 {request.risk}, 推荐 {request.recommended_id})"
        )
        return text
