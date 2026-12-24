"""Agent 的用户反馈 / 纠正信号处理。

从 `core/agent.py` 抽出（A4：控制主文件体积），逻辑与注释原样保留，
对外的公共 API 不变 —— `Agent` 通过 mixin 继承这些方法。

这里也承载两个与回答收尾相关的小工具（产物收集、空回答兜底），
它们同属"一轮结束后的质量处理"，随反馈链路一起放置。
"""
import asyncio
from dataclasses import replace
from typing import Optional

from llm_chat_skill.core.runtime.correction import CorrectionSignal, get_correction_detector
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.core.policy.exception_policy import downgrade

#: 上游返回空内容时的兜底文案(不给用户看空气泡)
#
# 定义放这里是为了避免 `core.agent` 与 mixin 互相 import；
# `core.agent` 仍会 re-export 这个名字，旧的 `from core.agent import ...` 不受影响。
EMPTY_ANSWER_TEXT = "抱歉,这次没能生成出有效回答。换个说法或补充一点信息,我再试一次。"


class FeedbackMixin:
    """用户纠正检测 + 显式反馈重评 + 技能质量记账。"""

    async def _evaluate_with_skill_quality(self, ctx):
        """跑 critic,并把这次真实使用记进技能质量账本(docs/14 §2.4)。

        **为什么"线上使用"比发布时的验收样例更可信**:
        验收样例只能证明"这一版没退化";线上信号才能证明"用户真的满意"。
        一个工具全调通、但用户每次都要纠正的技能,只有这一路能抓到。
        """
        result = await self.critic.evaluate(ctx)
        self._record_skill_usage(ctx, result)
        return result

    def _record_skill_usage(self, ctx, result) -> None:
        """把一次技能使用记进质量账本。"""
        skill_name = getattr(ctx, "selected_skill", None)
        if not skill_name:
            return
        try:
            corrected = bool(getattr(result, "user_corrected", False))
            rate = float(getattr(result, "success_rate", 1.0))
            ok = (not corrected) and rate >= 1.0
            from llm_chat_skill.core.skills.skill_quality import get_skill_quality_store

            get_skill_quality_store().record_usage(
                skill_name,
                ok=ok,
                execution_id=getattr(ctx, "execution_id", "") or "",
            )
        except Exception as exc:
            self.logger.warning("Agent", f"记录技能使用结果失败: {exc}")

    @staticmethod
    def _collect_artifacts(tool_results: dict) -> list:
        """从本轮工具结果里收集产物(文件/视频),给前端做下载链接。

        `python_exec` 会把生成的文件名放在 `data.artifacts` 里;
        其他工具如果也返回 artifacts 结构,同样能被收集到。

        这里只做**归一化 + 去重**,不做鉴权 —— 鉴权在下载接口上
        (`/api/artifacts/...` 要求会话令牌 + 路径必须在工作区内)。
        """
        out: list = []
        seen: set = set()
        try:
            for result in (tool_results or {}).values():
                data = getattr(result, "data", None)
                if not isinstance(data, dict):
                    continue
                for item in data.get("artifacts") or []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("path") or item.get("name") or "").strip()
                    if not name:
                        continue
                    key = name.replace("\\", "/").lstrip("/")
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({
                        "name": str(item.get("name") or key),
                        "path": key,
                        "size": int(item.get("size") or 0),
                        "url": f"/api/artifacts/{key}",
                    })
        except Exception as exc:
            try:
                get_logger().warning("Agent", f"收集产物失败: {exc}")
            except Exception as log_exc:
                downgrade(log_exc, where='core/agent.py')
        return out

    def _verify_deliverables(self, ans: str, tool_results: dict) -> str:
        """出口硬闸：回答里提到的交付物必须真的存在。

        实机事故（2026-12-04 16:00）：4 个工具失败 3 个，回答却说"成片已经有了"，
        让用户去看三周前的旧 mp4；它自己计划的成片根本没生成
        （`python_exec` 被 `subprocess` 黑名单拦下）。

        工具失败当时只被记进 trace，没有任何一道闸检查"回答里说的文件存不存在"。
        这里补上：确定性判断 + **只追加勘误句**，不删改模型原句。
        """
        try:
            from llm_chat_skill.core.runtime.deliverable_check import check_answer
            from llm_chat_skill.core.policy.workspace_view import session_start_time
            from llm_chat_skill.infra.paths import MEMORY_DIR
            from llm_chat_skill.tools.script_writer import workspace_dir

            results = tool_results or {}
            artifacts = self._collect_artifacts(results)
            failed = [
                name for name, r in results.items()
                if not getattr(r, "success", False)
            ]
            check = check_answer(
                ans,
                workspace_root=workspace_dir(),
                extra_roots=[MEMORY_DIR / "uploads"],
                session_artifacts=[a.get("path", "") for a in artifacts],
                failed_tools=failed,
                executed_tools=list(results.keys()),
                session_start=session_start_time(),
            )
            if check.has_note:
                self.logger.warning(
                    "Agent",
                    f"交付物校验：缺失={check.missing} 历史遗留={check.stale} "
                    f"失败工具={failed}",
                )
            return check.annotated
        except (OSError, ValueError, TypeError, AttributeError, KeyError, NotImplementedError) as exc:
            downgrade(exc, where='core/agent.py')
            return ans

    @staticmethod
    def _ensure_answer(ans: str) -> str:
        """空回答兜底 —— 不能给用户一个空气泡。

        实测:上游返回空内容时,前端只会渲染出一个空气泡,没有任何提示,
        用户会以为系统卡死了。换成一句明确的失败说明。
        """
        if (ans or "").strip():
            return ans
        return EMPTY_ANSWER_TEXT

    def _detect_correction(self, user_input: str) -> Optional[CorrectionSignal]:
        """检测本轮输入是不是在纠正**上一条**回答。

        没有上一条回答就无从纠正 —— 这是最重要的前置条件。
        """
        try:
            prev = self._last_assistant_text()
            return get_correction_detector().detect(user_input, previous_answer=prev)
        except Exception as exc:
            self.logger.warning("Agent", f"纠正检测失败: {exc}")
            return None

    def _last_assistant_text(self) -> str:
        """上下文里最后一条助手回答"""
        try:
            for msg in reversed(self.context.messages):
                if msg.role == "assistant" and (msg.content or "").strip():
                    return msg.content
        except Exception as exc:
            downgrade(exc, where='core/agent.py')
        return ""

    #: 纠正语里的高频虚词，不拿来做目标轮匹配
    _CORRECTION_STOPWORDS = frozenset({
        "不对", "不是", "刚才", "偏好", "用了", "是否", "我的", "你的",
        "我说", "你说", "这个", "那个", "什么", "怎么", "一下", "没有",
    })

    def _locate_correction_ctx(self, signal: CorrectionSignal):
        """按纠正语里的具体内容定位**被纠正的那一轮**，而不是总假定是上一轮。

        2026-12-23 实机探查：用户说「不对，我说的偏好是不用 f-string，你刚才是不是用了？」，
        系统却去重评上一轮天气查询。这里从最近的历史回答里按关键词回溯，
        优先命中"有工具执行"的轮次，并把该轮回答片段交给回答层核对。
        """
        import re

        tokens = re.findall(r"[A-Za-z0-9_\-]{2,}|[\u4e00-\u9fff]{2,6}", signal.text or "")
        keywords = [t for t in tokens if t.lower() not in self._CORRECTION_STOPWORDS][:8]
        if not keywords:
            return None, ""
        # f-string 这类语法偏好，用户说的是名字，代码里出现的是 f"..." / f'...'
        extra_patterns = ['f"', "f'"] if any("f-string" in k.lower() for k in keywords) else []
        hints = getattr(self, "_exec_answer_texts", None) or {}
        fallback = None
        for eid, ans in reversed(list(hints.items())):
            ctx = (self._exec_ctxs or {}).get(eid)
            if ctx is None or not ans:
                continue
            low = ans.lower()
            hit = any(k.lower() in low for k in keywords) or any(p in ans for p in extra_patterns)
            if not hit:
                continue
            # 实际写出了 f-string 代码块的轮次优先于只在文字里讨论偏好的轮次
            if extra_patterns and any(p in ans for p in extra_patterns) and "```" in ans:
                return ctx, ans[:800]
            if fallback is None:
                fallback = (ctx, ans[:800])
        return fallback or (None, "")

    def _apply_correction(self, signal: CorrectionSignal):
        """把纠正信号接到**被纠正的那一轮**执行上（默认上一轮）。

        上一轮 critic 已经跑完并记了"成功";现在用户说不对,
        就要**用纠正信息重评一次**,并把那条成功记录撤掉 ——
        否则统计里这条既算成功又算失败,采纳率就不准了。

        Returns:
            asyncio.Future 或 None(没有可重评的上下文时)
        """
        ctx, excerpt = self._locate_correction_ctx(signal)
        if ctx is None:
            ctx = self._last_exec_ctx
        self._last_exec_ctx = None
        if excerpt:
            self.context.metadata["correction_target_excerpt"] = excerpt
            self.logger.info(
                "Agent", f"纠正按内容定位到执行轮次: {getattr(ctx, 'execution_id', '')}"
            )
        if ctx is None:
            self.logger.info("Agent", "检测到用户纠正,但没有对应的上一轮执行上下文")
            return None

        self.logger.info(
            "Agent",
            f"检测到用户纠正({signal.kind}, conf={signal.confidence:.2f}): "
            f"{signal.text[:60]}",
        )
        return self._reevaluate(ctx, signal.text)

    def _reevaluate(self, ctx, feedback: str):
        """用反馈重评一次执行,并撤销它之前的成功记录。

        **必须先等后台 critic 跑完**：critic 现在不 await（见
        `Agent._spawn_background`），如果它还没把"上一轮成功"写进去就撤销，
        `remove_success` 会扑空，账本里这条既留在成功里、又记一次失败，
        采纳率就失真了。等待放在这里而不是轮首，是因为只有纠正这条路径
        真的依赖那个顺序。
        """
        retry_ctx = replace(ctx, user_feedback=feedback)
        return asyncio.ensure_future(self._reevaluate_after_critic(ctx, retry_ctx))

    async def _reevaluate_after_critic(self, ctx, retry_ctx):
        try:
            await self.flush_background(timeout=30)
        except Exception as exc:      # 等待本身失败也不能挡住重评
            downgrade(exc, where="core/agent_feedback.py::_reevaluate")
        try:
            self.memory.remove_success(ctx.trace_id)
        except Exception as exc:
            self.logger.warning("Agent", f"撤销上一轮成功记录失败: {exc}")
        # 重评用的是**同一个**技能 → 这次"被纠正"必须记到那个技能头上,
        # 否则技能质量账本里看不到真实的不满意(docs/14 §2.4)
        return await self._evaluate_with_skill_quality(retry_ctx)

    def apply_explicit_feedback(
        self,
        execution_id: str,
        accepted: bool,
        comment: str = "",
    ) -> bool:
        """处理用户显式反馈(前端 👍 / 👎)。

        这是比隐式纠正**更可靠**的信号 —— 用户明确按了"不对"。
        `accepted=False` 时等价于一次纠正:重评那一轮并生成改进补丁。

        Returns:
            是否受理(找不到对应的执行上下文时返回 False)
        """
        ctx = self._exec_ctxs.get(execution_id)
        if ctx is None:
            self.logger.info("Agent", f"找不到执行上下文: {execution_id}")
            return False
        if accepted:
            self.logger.info("Agent", f"用户确认回答正确: {execution_id}")
            return True

        feedback = (comment or "").strip() or "用户标记该回答不正确"
        self.logger.info("Agent", f"用户标记回答不正确: {execution_id}: {feedback}")
        fut = self._reevaluate(ctx, feedback)
        if fut is not None:
            self._feedback_tasks.add(fut)
            fut.add_done_callback(self._feedback_tasks.discard)
        return True

    async def flush_feedback(self) -> None:
        """等后台的反馈重评跑完(WS 处理器 / 测试用)。"""
        while self._feedback_tasks:
            pending = list(self._feedback_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
