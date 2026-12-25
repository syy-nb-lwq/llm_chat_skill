"""Agent 的阻塞式决策状态机（docs/46）。

职责：
1. 在一轮开头消费上一轮 pending decision（点选或自由意见），写入 `tc.decision_resolution`；
2. 在规划后决定本轮是否必须发决策卡（模型声明 or MAJOR 确定性判据命中）；
3. 发卡时保存 pending、推 `EV_DECISION_REQUEST`、零工具调用、不进 critic、不写记忆。

跨轮状态只存 `self.context.metadata["pending_decision"]` —— 与 session 同生命周期，
切会话不带入；消费即清空，重放/过期 id 不重复应用。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional

from llm_chat_skill.core.intents.decision import DecisionRequest, DecisionResolution, new_decision_id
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
        tc.decision_reply = ""
        self._meta().pop("decision_resolution", None)
        req = self._pending_decision()
        text = str(tc.user_input or "").strip()
        meta = getattr(tc, "client_meta", None) or {}
        client_did = str(meta.get("decision_id") or "").strip()
        option_id = str(meta.get("option_id") or "").strip()
        if (client_did or option_id) and (not req or client_did != req.decision_id):
            tc.decision_stale = True
            tc.decision_reply = "这个选择已过期，未执行操作。请使用最新的决策卡。"
            return
        if not req:
            return

        cleaned = text.strip("。.!！?？~～、 ")
        if option_id:
            opt = next((o for o in req.options if o.id == option_id), None)
            if opt is None or (cleaned and cleaned != opt.label.strip("。.!！?？~～、 ")):
                tc.decision_reply = "选项与当前决策不一致，请重新选择。"
                return
        else:
            # 只接受完整匹配，严禁用「覆盖」匹配「不要覆盖」。
            opt = next((o for i, o in enumerate(req.options, 1)
                        if cleaned == o.label or cleaned.casefold() == o.id.casefold()
                        or (client_did and cleaned == str(i))), None)

        choice = opt.label if opt else cleaned
        if re.fullmatch(r"(?:先)?(?:取消(?:这次操作|操作|任务)?|算了|停止(?:执行)?|不用了|换个话题|不做了)", choice):
            tc.decision_reply = "已取消这次操作。"
        elif not opt and re.search(r"^(?:请|麻烦|还是|我)?(?:不[要用行是]|别|拒绝|不同意|暂不|先不|取消|停止|换个话题)", cleaned):
            tc.decision_reply = "已停止原操作，未采用先前的选项。"

        resolution = DecisionResolution(
            decision_id=req.decision_id,
            choice_id=opt.id if opt else "",
            choice_label=choice,
            is_custom=opt is None,
            raw_input=text,
        )
        self._clear_pending_decision()
        tc.decision_resolution = resolution
        tc.decision_request = req
        scope = self._meta().pop("pending_policy_scope", None)
        tc.policy_scope = scope
        if tc.decision_reply:
            return
        if scope is not None and resolution.choice_id == "b":
            tc.approved_scope = scope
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

    def _finish_decision_reply(self, tc: Any) -> str:
        """否定、过期或无效的选择在规划前结束，不执行原任务。"""
        self._emit_decision_resolution(tc)
        tc.answer = tc.decision_reply
        self.context.add_assistant_message(tc.answer)
        tc.emit(EV_MESSAGE_FINAL, {"content": tc.answer})
        return tc.answer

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

    @staticmethod
    def _decision_scope(plan):
        # 只在会话内保存原始任务签名，绝不将参数回传至卡片。
        tasks = [(t.get("type") or t.get("name") or t.get("tool"),
                  t.get("params") or t.get("args") or {})
                 for t in (getattr(plan, "tool_tasks", None) or ()) if isinstance(t, dict)]
        return json.dumps(tasks, sort_keys=True, default=str) if tasks else None

    def _maybe_request_decision(self, tc: Any) -> Optional[DecisionRequest]:
        """规划后判断本轮是否必须发决策卡。"""
        resolution = getattr(tc, "decision_resolution", None)
        if getattr(tc, "decision_stale", False):
            return None

        plan = tc.plan
        raw = getattr(plan, "decision_request", None)
        if raw:
            req = DecisionRequest.from_dict(raw)
            if req is not None and not (resolution and resolution.decision_id == req.decision_id):
                req.source = "llm"
                return req
            plan.decision_request = None  # 已消费或无效的卡片不再阻塞目标循环

        # 确定性硬阻断：哪怕模型没声明 decision，也绝不替用户拍板
        risk = classify_decision_risk(tc.user_input, plan, self.context)
        scope = self._decision_scope(plan)
        approved = getattr(tc, "approved_scope", None)
        if scope and scope == approved:
            return None
        # 点击“立即执行”后，输入文本里可能已没有外发/覆盖等关键词。
        # 目标改变或原动作再次出现时不能沿用已消费的授权。
        if scope and (approved or scope == getattr(tc, "policy_scope", None)):
            previous = DecisionRequest.from_dict(tc.decision_request.to_dict())
            previous.decision_id = new_decision_id()
            previous.reason = "待执行的操作已变化或需要再次执行，请重新确认。"
            previous.pending_action = {}
            return previous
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
        meta.pop("pending_policy_scope", None)
        if request.source == "policy":
            meta["pending_policy_scope"] = self._decision_scope(tc.plan)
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
