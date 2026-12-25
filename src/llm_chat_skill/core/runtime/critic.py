"""ExecutionCritic - 执行批评器:在每次 DAG 执行后评估结果质量"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from llm_chat_skill.core.memory.memory import MemoryStore, SkillPatch, get_memory_store
from llm_chat_skill.infra.config import get_self_evolution_enabled
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.tools.base import ToolResult


#: 低于这个成功率才算"这一轮真的出问题了"，值得进失败账本。
#:
#: 为什么不是 `< 1.0`：一轮十几个工具里错一个路径是常态，rate=0.93 记成 failure
#: 会让账本里全是噪声（实机 2026-12-02 就是这么记的）。介于两者之间的情况
#: 仍然有日志和 trace，只是不占失败账本的坑。
FAILURE_RATE_THRESHOLD = 0.7


@dataclass
class EvaluationResult:
    """评估结果"""
    trace_id: str
    scenario: str
    success_rate: float
    fallback_count: int
    latency_ms: float
    user_corrected: bool
    diagnosis: str
    suggestion: Optional[Dict] = None
    confidence: float = 0.5
    records_generated: List[str] = field(default_factory=list)  # 生成的处理类型列表


@dataclass
class TaskExecutionSummary:
    """单个任务执行摘要"""
    task_id: str
    tool: str
    success: bool
    used_fallback: bool = False
    retry_count: int = 0
    error: str = ""
    # M0-02:补齐执行记录字段
    fallback_to: Optional[str] = None   # 声明的 fallback 目标任务 id
    latency_ms: float = 0.0            # 单任务耗时


@dataclass
class ExecutionContext:
    """执行上下文:包含一次完整执行的所有信息"""
    trace_id: str
    scenario: str
    intent: str
    selected_skill: Optional[str]
    tasks: List[TaskExecutionSummary]
    latency_ms: float
    user_feedback: Optional[str] = None  # 下一轮用户是否有纠正
    # M0-01:四级标识(每次 handle 唯一 execution_id,同 session 多轮不互相覆盖)
    execution_id: str = ""
    turn_id: str = ""
    session_id: str = "default"


class ExecutionCritic:
    """执行批评器

    职责:在每次 DAG 执行后,评估结果质量,决定是否生成改进建议。

    评估维度:
    - success_rate: 成功工具数 / 总工具数
    - fallback_count: 触发了 fallback 的次数
    - latency_ms: 总执行耗时
    - user_feedback: 用户是否追问/纠正

    评估策略:
    - success_rate < 0.5: 生成失败分析报告,存入 MemoryStore
    - fallback_count > 0 且结果仍差: 生成改进建议 SkillPatch
    - success_rate == 1.0 且快速: 记录成功路径,强化匹配权重
    - user_feedback == correction: 分析用户纠正,生成修正版 SkillPatch

    注意:Critic 完全异步执行,不影响 Agent.handle() 的返回时间。
    """

    def __init__(self, memory_store: Optional[MemoryStore] = None):
        self.memory = memory_store or get_memory_store()
        self.logger = get_logger()
    async def evaluate(
        self,
        context: ExecutionContext,
    ) -> EvaluationResult:
        """评估一次执行的质量,生成诊断和建议。

        这是异步方法,但应通过 ensure_future 在后台调用,
        不阻塞主流程。
        """
        # 计算评估维度
        #
        # **先算指标,再判开关。** 自演化关掉时只该跳过"落盘/生成补丁",
        # 不该谎报 success_rate=1.0 —— 技能质量账本(`_record_skill_usage`)
        # 不看这个开关,拿到假的 1.0 就会把每次使用都记成"用户满意"。
        total_tasks = len(context.tasks)
        if total_tasks == 0:
            success_rate = 1.0
        else:
            success_count = sum(1 for t in context.tasks if t.success)
            success_rate = success_count / total_tasks

        fallback_count = sum(1 for t in context.tasks if t.used_fallback)
        user_corrected = context.user_feedback is not None

        if not get_self_evolution_enabled():
            return EvaluationResult(
                trace_id=context.trace_id,
                scenario=context.scenario,
                success_rate=success_rate,
                fallback_count=fallback_count,
                latency_ms=context.latency_ms,
                user_corrected=user_corrected,
                diagnosis="self_evolution_disabled",
            )

        self.logger.info("ExecutionCritic", f"评估执行: {context.trace_id}")

        # 生成诊断和建议
        diagnosis, suggestion, confidence = await self._analyze(
            context, success_rate, fallback_count
        )

        # 根据评估结果决定记录什么
        records_generated: List[str] = []

        # ===== 记录区:任何失败都只记日志,不影响本轮 =====
        #
        # **自演化是"锦上添花",它挂了不能影响用户拿答案。**
        # 实机踩过:目录被外部清理掉(log 清理/部署脚本)之后,
        # `record_failure` 抛 FileNotFoundError,整个 evaluate() 崩掉,
        # 错误直接冒到用户界面上 —— 用户看到的是"[WinError 3]",
        # 而不是他的回答。
        #
        # 存储层已经自愈(目录没了会自己建),这里再加一道:
        # 万一还有别的 IO 问题(磁盘满/权限),也只丢一条记录,不影响其他。
        def _safe_write(action: str, fn, *args, **kwargs) -> bool:
            try:
                fn(*args, **kwargs)
                return True
            except Exception as exc:
                self.logger.warning(
                    "ExecutionCritic",
                    f"{action} 落盘失败(已忽略,不影响本轮): {exc}",
                )
                return False

        # 1. 失败情况:记录失败
        #
        # `success_rate < 1.0` 是旧判据，太松：实机一轮 14 个工具里 1 个路径读错
        # （rate=0.93）也整轮记 failure，失败账本被这种噪声稀释，真故障反而看不出。
        # 现在只有**过半数工具挂掉**或被用户纠正才进账本；介于中间的只留日志与 trace。
        if success_rate < FAILURE_RATE_THRESHOLD or user_corrected:
            if _safe_write(
                "失败记录",
                self.memory.record_failure,
                trace_id=context.trace_id,
                scenario=context.scenario,
                intent=context.intent,
                selected_skill=context.selected_skill or "",
                success_rate=success_rate,
                fallback_count=fallback_count,
                latency_ms=context.latency_ms,
                diagnosis=diagnosis,
                suggestion=suggestion,
                user_corrected=user_corrected,
                # M0-01:用 execution_id 落盘,同 session 多轮失败不再互相覆盖
                execution_id=context.execution_id or context.trace_id,
                session_id=context.session_id,
                turn_id=context.turn_id,
            ):
                records_generated.append("failure_record")
        elif success_rate < 1.0:
            # 有个别工具失败但整体做完了 —— 留一条日志，不污染失败账本
            self.logger.info(
                "ExecutionCritic",
                f"部分工具失败(rate={success_rate:.2f})，只记日志不进失败账本",
            )

        # 2. 有改进建议且置信度高:生成 SkillPatch
        #
        # **必须先在生成之前判"这条建议能不能落地"。**
        # 实机（2026-12-02 20:45）：14 个工具里错 1 个路径，`_analyze` 给出
        # `{"type":"improve_skill","target_skill":"","recommendations":[...]}`，
        # 而 `_extract_updates` 只认 method / capability / patterns → 永远 `{}`，
        # 于是每轮都以"补丁没有可应用的字段"被拦，**却照样落一条 SkillPatch**。
        # `memory/skill_patches/pending` 已经堆了 9 条空补丁，target_skill 全是 ""。
        # 这些记录永远不会被用上，只会把真实故障淹掉。
        patch_updates = self._extract_updates(suggestion) if suggestion else {}
        patch_target = (context.selected_skill or "").strip()

        if suggestion and confidence >= 0.7 and not patch_updates:
            records_generated.append("patch_skipped_no_fields")
            self.logger.info(
                "ExecutionCritic",
                f"建议只有自然语言描述，没有可应用字段，不生成补丁: {diagnosis[:80]}",
            )
        elif suggestion and confidence >= 0.7 and not patch_target:
            records_generated.append("patch_skipped_no_target")
            self.logger.info(
                "ExecutionCritic",
                f"没有选中技能，改技能无从下手，不生成补丁: {diagnosis[:80]}",
            )
        elif suggestion and confidence >= 0.7:
            patch = SkillPatch(
                id=f"patch_{context.trace_id}_{datetime.now().strftime('%H%M%S')}",
                trace_id=context.trace_id,
                timestamp=datetime.now().isoformat(),
                target_skill=context.selected_skill or "",
                patch_type="improve_skill",
                diagnosis=diagnosis,
                suggestion=suggestion,
                confidence=confidence,
                status="pending",
            )

            # 高置信度(>0.9)才尝试自动发布,但必须过校验闸(M3-06)
            if confidence >= 0.9:
                applied, report, reason = await self._try_auto_publish(patch)
                if report is not None:
                    patch.validation = report.to_dict()
                    patch.risk_level = report.risk_level
                if applied:
                    patch.status = "auto_approved"
                    records_generated.append("patch_auto_approved")
                else:
                    # 没过闸 → 降级为人工审批,并说明原因(M3-05 风险展示)
                    patch.status = "pending"
                    patch.blocked_reason = reason
                    patch.risk_level = "high"
                    records_generated.append("patch_auto_publish_blocked")
                    self.logger.warning(
                        "ExecutionCritic",
                        f"自动发布被拦截({patch.id}): {reason}",
                    )
            else:
                records_generated.append("patch_pending")
            if _safe_write("待审补丁", self.memory.add_pending_patch, patch):
                records_generated.append("patch_recorded")

        # 3. 成功情况:记录成功路径
        #    被用户纠正的轮次**不算成功** —— 它已经在上面记成失败了
        if success_rate == 1.0 and fallback_count == 0 and not user_corrected:
            if _safe_write(
                "成功记录",
                self.memory.record_success,
                trace_id=context.trace_id,
                scenario=context.scenario,
                matched_skill=context.selected_skill or "",
                latency_ms=context.latency_ms,
                pattern=context.intent,
            ):
                records_generated.append("success_record")

        # 4. 用户纠正:只留信号，不生成补丁
        #
        # 原来这里会造一条 `patch_type="fix_method"`、
        # `suggestion={"type":"user_correction","content":...}` 的补丁。
        # **它没有任何消费方**：审批接口只认 method / capability / patterns，
        # 遇到它 `updates={}` → "批准成功但 applied=false"，等于点了个空按钮；
        # 生成侧也永远凑不出可应用字段（纠正原文不是代码）。
        # 实机 2026-12-02 21:32 又落了一条：`target_skill=""`，
        # 混在真实故障里，只会让补丁清单看起来比实际严重。
        #
        # 纠正本身的价值已经在上面第 1 步落了失败记录（user_corrected=True +
        # diagnosis 带原文），规划前的 hints 与自演化面板都能读到。这里只补一条
        # 可检索的日志标记，让"这一轮被纠正过"在 trace 里一眼可见。
        if user_corrected and context.user_feedback:
            records_generated.append("correction_noted")
            self.logger.info(
                "ExecutionCritic",
                f"用户纠正（不生成补丁）: {context.user_feedback[:120]}",
            )

        result = EvaluationResult(
            trace_id=context.trace_id,
            scenario=context.scenario,
            success_rate=success_rate,
            fallback_count=fallback_count,
            latency_ms=context.latency_ms,
            user_corrected=user_corrected,
            diagnosis=diagnosis,
            suggestion=suggestion,
            confidence=confidence,
            records_generated=records_generated,
        )

        self.logger.info(
            "ExecutionCritic",
            f"评估完成: rate={success_rate:.2f}, fallback={fallback_count}, "
            f"records={records_generated}"
        )
        return result

    async def _analyze(
        self,
        context: ExecutionContext,
        success_rate: float,
        fallback_count: int,
    ) -> tuple[str, Optional[Dict], float]:
        """分析执行情况,生成诊断和建议。

        策略:
        1. 优先用规则快速判断(无 LLM 调用)
        2. 仅在规则不足以判断时调用 LLM

        Returns: (diagnosis, suggestion, confidence)
        """
        # 规则1: 完全成功
        if success_rate == 1.0 and fallback_count == 0:
            return "执行完全成功,无需改进", None, 1.0

        # 规则2: 完全失败
        if success_rate == 0.0:
            failed_tools = [t.tool for t in context.tasks if not t.success]
            return (
                f"所有工具执行失败: {failed_tools}",
                None,  # 需要人工分析
                0.3,
            )

        # 规则3: 部分成功
        if success_rate < 1.0:
            failed_tasks = [t for t in context.tasks if not t.success]
            success_tasks = [t for t in context.tasks if t.success]

            diagnosis_parts = []
            suggestion_parts = []

            for t in failed_tasks:
                if t.error:
                    diagnosis_parts.append(f"{t.tool} 失败: {t.error}")
                    # 根据错误类型生成建议
                    if "超时" in t.error:
                        suggestion_parts.append(f"增加 {t.tool} 的 timeout_s")
                    elif "不存在" in t.error:
                        suggestion_parts.append(f"检查 {t.tool} 的参数是否正确")

            for t in success_tasks:
                if t.used_fallback:
                    diagnosis_parts.append(f"{t.tool} 使用了 fallback")
                    suggestion_parts.append(f"{t.tool} 的主路径不稳定,建议优化")

            diagnosis = "; ".join(diagnosis_parts) if diagnosis_parts else "部分工具执行失败"
            suggestion = None
            if suggestion_parts:
                suggestion = {
                    "type": "improve_skill",
                    "target_skill": context.selected_skill,
                    "recommendations": suggestion_parts,
                }

            # 置信度:基于成功率和是否有具体建议
            confidence = success_rate * 0.5 + (0.5 if suggestion else 0)

            return diagnosis, suggestion, confidence

        return "未知情况", None, 0.0

    @staticmethod
    def _extract_updates(suggestion: Dict) -> Dict[str, object]:
        """从 suggestion 中提取可应用的字段。

        只有这三类字段能被落到技能文件里。自然语言 `recommendations` 不行 ——
        没人知道该往哪个文件的哪一行写。
        """
        updates: Dict[str, object] = {}
        if "method" in suggestion:
            updates["method"] = suggestion["method"]
        if "capability" in suggestion:
            updates["capability"] = suggestion["capability"]
        if "patterns" in suggestion:
            updates["patterns"] = suggestion["patterns"]
        return updates

    async def _try_auto_publish(self, patch: "SkillPatch"):
        """M3-06:高置信度补丁的自动发布,必须同时满足三个条件:

        1. 静态校验通过(结构 / 工具引用 / DAG 无环)
        2. 至少有一个回归样例,且**全部通过**(M3-03 结果校验)
        3. 写审计记录

        任一条不满足 → 不落盘,补丁降级为人工审批,并返回拦截原因。

        Returns:
            (applied: bool, report: Optional[ValidationReport], reason: str)
        """
        from llm_chat_skill.core.runtime.result_validator import ResultValidator
        from llm_chat_skill.skills.manager import get_skill_store
        from llm_chat_skill.skills.validator import new_issues, split_issues, validate_skill
        from llm_chat_skill.tools.hub import get_tool_hub

        updates = self._extract_updates(patch.suggestion or {})
        if not updates:
            return False, None, "补丁没有可应用的字段"

        if not patch.target_skill:
            return False, None, "补丁没有指定目标技能"

        store = get_skill_store()
        candidate = store.preview_update(patch.target_skill, updates)
        if candidate is None:
            return False, None, f"找不到技能 {patch.target_skill}"

        try:
            tool_names = list(get_tool_hub().names() or [])
        except Exception:
            tool_names = []

        # 基线已有的问题不阻断补丁,只拦新引入的问题
        baseline = store.get_by_name(patch.target_skill)
        baseline_errors, _ = (
            split_issues(validate_skill(baseline, tool_names)) if baseline else ([], [])
        )
        candidate_errors, warnings = split_issues(validate_skill(candidate, tool_names))
        errors = new_issues(baseline_errors, candidate_errors)

        report = await ResultValidator().validate(
            candidate, static_issues=errors, warnings=warnings
        )

        # 记进技能质量账本:验收样例通过率是"这个技能靠不靠谱"的第一手证据
        # (docs/14 §2.4)。记账失败不该影响发布流程。
        try:
            from llm_chat_skill.core.skills.skill_quality import get_skill_quality_store

            get_skill_quality_store().record_sample_run(
                patch.target_skill,
                version=candidate.version,
                total=report.total,
                passed=report.passed,
                failed_cases=[c.name for c in report.cases if not c.passed],
            )
        except Exception as exc:
            self.logger.warning("Critic", f"记录样例结果失败: {exc}")

        if errors:
            return False, report, "静态校验未通过: " + "; ".join(errors)
        if not report.has_regression:
            return False, report, "技能缺少回归样例,自动发布前需要先补齐"
        if not report.ok:
            failed = [c.name for c in report.cases if not c.passed]
            return False, report, "回归样例未通过: " + ", ".join(failed)

        written = store.update_skill(patch.target_skill, updates)
        if not written:
            return False, report, "写入技能文件失败"

        audit_path = self.memory.write_audit(
            "auto_publish",
            {
                "patch_id": patch.id,
                "target_skill": patch.target_skill,
                "confidence": patch.confidence,
                "diagnosis": patch.diagnosis,
                "updates": updates,
                "files": written,
                "validation": report.to_dict(),
                "reviewer": "auto",
            },
        )
        self.logger.info(
            "ExecutionCritic",
            f"自动发布通过校验: {patch.target_skill} -> {written} (审计: {audit_path})",
        )
        return True, report, ""

def build_execution_context(
    trace_id: str,
    scenario: str,
    intent: str,
    selected_skill: Optional[str],
    tool_results: Dict[str, ToolResult],
    latency_ms: float,
    user_feedback: Optional[str] = None,
    *,
    task_specs: Optional[Dict[str, Dict[str, Any]]] = None,
    execution_id: str = "",
    turn_id: str = "",
    session_id: str = "default",
) -> ExecutionContext:
    """从工具执行结果构建 ExecutionContext。

    Args:
        task_specs: task_id → 任务规格(type / retry / timeout_s / fallback_to)。
            提供时用真实工具名与声明的 fallback,不再从 task_id 反推(M0-02)。
        execution_id / turn_id / session_id: 标识(M0-01)。
    """
    tasks: List[TaskExecutionSummary] = []
    specs = task_specs or {}

    for task_id, result in tool_results.items():
        # 目标循环会把重复 id 改名成 `t1#2`（merge_results），但 task_specs
        # 的键是原始 id —— 这里退回基名，否则多轮任务从第二轮起就拿不到
        # retry / fallback 规格，归因会退化。
        spec = (
            specs.get(task_id)
            or specs.get(str(task_id).split("#", 1)[0])
            or {}
        )
        meta = getattr(result, "meta", {}) or {}

        # 历史记录可能只有末轮的规格，不能归给另一个同 id 的工具。
        if meta.get("tool") and meta["tool"] != spec.get("type"):
            spec = {}
        tool_name = (
            meta.get("tool")
            or spec.get("type")
            or (task_id if task_id.startswith("tool:") else f"task_{task_id}")
        )

        # 重试次数:meta.attempts 是实际尝试次数,减 1 即重试次数
        attempts = meta.get("attempts")
        if attempts is not None:
            retry_count = max(0, int(attempts) - 1)
        elif meta.get("retry_count") is not None:
            retry_count = int(meta.get("retry_count") or 0)
        else:
            retry_count = int(spec.get("retry") or 0)

        # fallback:任务声明了 fallback_to,或运行时确实走了 fallback
        fallback_to = spec.get("fallback_to") or meta.get("fallback_to")
        used_fallback = bool(meta.get("used_fallback", False)) or bool(fallback_to)

        tasks.append(TaskExecutionSummary(
            task_id=task_id,
            tool=tool_name,
            success=result.success,
            used_fallback=used_fallback,
            retry_count=retry_count,
            error=result.error or "",
            fallback_to=fallback_to,
            latency_ms=float(meta.get("latency_ms") or 0.0),
        ))

    return ExecutionContext(
        trace_id=trace_id,
        scenario=scenario,
        intent=intent,
        selected_skill=selected_skill,
        tasks=tasks,
        latency_ms=latency_ms,
        user_feedback=user_feedback,
        execution_id=execution_id,
        turn_id=turn_id,
        session_id=session_id,
    )


def patch_is_actionable(
    suggestion: Optional[Dict], target_skill: Optional[str]
) -> bool:
    """这条改进建议能不能真正落到某个技能上。

    **判据只有一份，生成侧和清理侧共用。** 生成侧（`ExecutionCritic.evaluate`）
    用它决定要不要落库；清理侧（`core/patch_maintenance.py`）用它判断存量记录
    是不是空壳。两边各写一份的话，迟早出现"生成时拦住了、清理时没认出来"。

    两个必要条件：
    1. 有目标技能 —— 不知道改哪个文件，任何字段都无处安放。
    2. `suggestion` 里至少有一个可应用字段（method / capability / patterns）——
       只有自然语言 `recommendations` 时，没人知道该往哪儿写。

    2026-11-18～12-02 的 13 条存量补丁全部 `target_skill=""` 且只有
    recommendations，就是这条判据的反面样本。
    """
    if not (target_skill or "").strip():
        return False
    updates = ExecutionCritic._extract_updates(suggestion or {})
    return bool(updates)
