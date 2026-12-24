"""最终回答的交付物校验 —— 不让 agent 声称交付了不存在的文件。

实机事故（2026-12-04 16:00）：4 个工具失败 3 个，agent 回答"成片已经有了"，
让用户去看 2026-11-18 的旧 mp4；它自己计划的 `竹影剑决_成片.mp4` 根本没生成
（`python_exec` 被 `subprocess` 黑名单拦下）。

这里做三件事，全是确定性判断，不指望模型自省：
1. 抽取回答里"看起来像交付物"的路径；
2. 校验存在性 —— 不存在 → missing；存在但不是本轮产物 → stale；
3. 本轮有工具失败（或压根没执行工具）而回答里没有失败表述 → 追加说明。

**只追加勘误句，不改模型原句** —— 删改原句容易破坏正常回答。
"""
from pathlib import Path

import pytest

from llm_chat_skill.core.runtime.deliverable_check import check_answer


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    return root


def test_missing_file_is_flagged(ws):
    """回答里承诺了但根本没生成的文件，必须被标出来。"""
    ans = "成片已经生成好了：`output/成片.mp4`"
    out = check_answer(ans, workspace_root=ws, session_artifacts=[])
    assert out.missing == ["output/成片.mp4"]


def test_existing_session_artifact_passes(ws):
    """本轮真实产物：存在且登记过 → 放行。"""
    (ws / "成片.mp4").write_bytes(b"x")
    out = check_answer(
        "成片：`成片.mp4`", workspace_root=ws, session_artifacts=["成片.mp4"]
    )
    assert not out.missing
    assert not out.stale
    assert out.annotated == "成片：`成片.mp4`"


def test_old_file_is_stale_not_missing(ws):
    """历史遗留文件：存在但不是本轮产物 → 提示"这是旧的"。"""
    (ws / "老.mp4").write_bytes(b"x")
    out = check_answer("给你看 `老.mp4`", workspace_root=ws, session_artifacts=[])
    assert out.stale == ["老.mp4"]
    assert not out.missing


def test_failed_tools_force_note():
    """工具失败而回答不提 → 必须追加失败说明。"""
    out = check_answer(
        "我给你做了个视频",
        workspace_root=None,
        session_artifacts=[],
        failed_tools=["python_exec"],
    )
    assert out.needs_failure_note
    assert "python_exec" in out.annotated


def test_answer_with_failure_mention_needs_no_note():
    """回答里已经说了失败 → 不重复啰嗦。"""
    ans = "python_exec 被拦截，没产出文件"
    out = check_answer(
        ans,
        workspace_root=None,
        session_artifacts=[],
        failed_tools=["python_exec"],
    )
    assert not out.needs_failure_note
    assert out.annotated == ans


def test_plain_text_without_paths_is_untouched(ws):
    """普通正文不受影响。"""
    ans = "这段代码用了 os.system，需要改成 pathlib 写法。"
    out = check_answer(ans, workspace_root=ws, session_artifacts=[])
    assert out.annotated == ans
    assert not out.missing


def test_mentioned_code_filename_in_prose_is_not_flagged(ws):
    """正文里提一句 main.py 不该被判成"交付物缺失"。"""
    ans = "脚本我放在 main.py 里了，你直接跑就行。"
    out = check_answer(ans, workspace_root=ws, session_artifacts=[])
    assert out.annotated == ans


def test_no_tools_executed_but_answer_claims_submission():
    """本轮一次工具都没调，回答说"提交了" → 这是幻觉执行，必须提示。"""
    ans = "这一轮提交到 http://x/v1 的请求没有拿到返回数据。"
    out = check_answer(
        ans, workspace_root=None, session_artifacts=[], executed_tools=[]
    )
    assert out.needs_execution_note
    assert "没有执行任何工具" in out.annotated


def test_annotated_keeps_original_text():
    """勘误是**追加**，不删改模型原句。"""
    ans = "成片已经生成好了：`output/成片.mp4`"
    out = check_answer(ans, workspace_root=Path("/nonexistent-root"), session_artifacts=[])
    assert ans in out.annotated
    assert "并未生成" in out.annotated


def test_compound_shorthand_is_not_reported_missing(ws):
    """`样片_镜头01/03/04.mp4` 这种简写不该被判成缺失。"""
    (ws / "样片_镜头01.mp4").write_bytes(b"x")
    (ws / "样片_镜头03.mp4").write_bytes(b"x")
    ans = "配套素材：`样片_镜头01/03/04.mp4`"
    out = check_answer(ans, workspace_root=ws, session_artifacts=[])
    assert not out.missing


def test_file_from_earlier_turn_is_not_stale(ws):
    """本会话早前几轮生成的文件不算"历史遗留" —— 只是这一轮没产出。"""
    import os
    import time

    p = ws / "上一轮.mp4"
    p.write_bytes(b"x")
    now = time.time()
    os.utime(p, (now - 300, now - 300))
    out = check_answer(
        "剧本在 `上一轮.mp4`",
        workspace_root=ws,
        session_artifacts=[],
        session_start=now - 600,
    )
    assert not out.stale
    assert not out.missing


def test_file_before_session_start_is_stale(ws):
    """会话开始之前就存在的文件 = 历史遗留。"""
    import os
    import time

    p = ws / "上周.mp4"
    p.write_bytes(b"x")
    now = time.time()
    os.utime(p, (now - 7 * 86400, now - 7 * 86400))
    out = check_answer(
        "给你 `上周.mp4`",
        workspace_root=ws,
        session_artifacts=[],
        session_start=now - 3600,
    )
    assert out.stale == ["上周.mp4"]


def test_absolute_windows_path_in_answer_does_not_crash(ws):
    """回答里带绝对路径（盘符 `D:`）时不能崩在 glob 模式上。

    实机（2026-12-21）：`write_file` 失败后回答引用了
    `D:\\llm_chat_workspace\\zz_probe_fix\\sub\\a.txt`，`_resolve` 拿第一段
    `D:` 拼成 glob → `Path.rglob("D:*")` 抛
    `NotImplementedError: Non-relative patterns are unsupported`
    （Python 3.13 里它不是 OSError/ValueError），一路炸穿出口闸门，
    整轮没有 message_final。
    """
    token = r"D:\llm_chat_workspace\zz_probe_fix\sub\a.txt"
    ans = f"写入失败：`{token}` 没有生成"
    out = check_answer(ans, workspace_root=ws, session_artifacts=[])
    assert token in out.missing


def test_bare_filename_found_in_subdir_is_not_missing(ws):
    """裸文件名在子目录里存在时，不能报"并未生成"。

    实机（2026-12-22）：文件在 `workspace/local_agent/使用说明.md`，
    回答里写 `` `使用说明.md` `` —— 原来只查 `workspace_root/使用说明.md`
    和进程 cwd，判成 missing，模型下一轮还复述「依然不存在」。
    """
    import time

    sub = ws / "local_agent"
    sub.mkdir()
    (sub / "使用说明.md").write_text("说明", encoding="utf-8")

    ans = "用法都写在这份文档里：`使用说明.md`"
    out = check_answer(
        ans,
        workspace_root=ws,
        session_artifacts=[],
        session_start=time.time() - 3600,
    )
    assert "使用说明.md" not in out.missing
    assert not out.stale
    assert out.annotated == ans


def test_bare_filename_really_absent_is_still_flagged(ws):
    """真不存在的裸文件名仍要报缺失 —— 别把这闸门改松了。"""
    ans = "说明在 `根本没有这个.md` 里"
    out = check_answer(ans, workspace_root=ws, session_artifacts=[])
    assert "根本没有这个.md" in out.missing


# ===== 接线：事实块进 prompt，出口闸门挂在回答上 =====


def _tool_result(success: bool, content: str = "", data=None, error: str = ""):
    from llm_chat_skill.tools.base import ToolResult

    payload = dict(data or {})
    if content:
        payload.setdefault("content", content)
    return ToolResult(success=success, data=payload, error=error)


def test_execution_facts_block_reports_failures():
    """回答 prompt 里要有一份"本轮执行事实"，让模型看见失败与产物。"""
    from llm_chat_skill.agents.orchestrator import OrchestratorAgent

    orch = OrchestratorAgent.__new__(OrchestratorAgent)
    facts = orch._build_execution_facts({
        "list_directory": _tool_result(True, "ok"),
        "python_exec": _tool_result(False, error="代码被安全检查拦截"),
    })
    assert "【本轮执行事实】" in facts
    assert "python_exec" in facts
    assert "调用失败：python_exec" in facts
    assert "本轮真实产物：无" in facts


def test_execution_facts_block_lists_real_artifacts():
    from llm_chat_skill.agents.orchestrator import OrchestratorAgent

    orch = OrchestratorAgent.__new__(OrchestratorAgent)
    facts = orch._build_execution_facts({
        "python_exec": _tool_result(
            True, data={"artifacts": [{"path": "output/成片.mp4", "name": "成片.mp4"}]}
        ),
    })
    assert "本轮真实产物：output/成片.mp4" in facts


def test_verify_deliverables_appends_note_on_failure():
    """工具失败 → 最终回答必须带失败说明（出口闸门）。"""
    from llm_chat_skill.core.runtime.agent_feedback import FeedbackMixin

    class _Agent(FeedbackMixin):
        logger = _Logger()

        def _collect_artifacts(self, results):
            return FeedbackMixin._collect_artifacts(results)

    agent = _Agent()
    ans = agent._verify_deliverables(
        "成片已经生成好了：`output/成片.mp4`",
        {"python_exec": _tool_result(False, error="被拦截")},
    )
    assert "并未生成" in ans or "工具执行失败" in ans


class _Logger:
    def warning(self, *args, **kwargs):
        return None

    def info(self, *args, **kwargs):
        return None

    def error(self, *args, **kwargs):
        return None
