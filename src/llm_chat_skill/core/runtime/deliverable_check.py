"""最终回答的交付物校验 —— 不让 agent 声称交付了不存在的文件。

## 为什么要有这个

实机事故（2026-12-04 16:00）：4 个工具失败 3 个，agent 回答"成片已经有了，
不用等那条异步链路"，让用户去看 `样片_MiniMax_成片.mp4` —— 那是 11-18 的旧文件；
它自己计划的 `竹影剑决_成片.mp4` 根本没生成（`python_exec` 被 `subprocess`
黑名单拦下，`publish_artifact` 依赖失败）。

工具失败当时**只被记进了 trace**（`core/agent_turn.py`），没有任何一道闸
检查"最终回答里提到的文件到底存不存在"。于是模型说什么就发什么。

## 做什么

三件确定性判断，不指望模型自省：

1. 抽取回答里"看起来像交付物"的路径（白名单扩展名 + 反引号/引号/路径分隔符）；
2. 校验存在性 —— 不存在 → missing；存在但不是本轮产物 → stale；
3. 本轮有工具失败（或压根没执行工具）而回答里没有失败表述 → 追加说明。

**只追加勘误句，不改模型原句** —— 删改原句容易破坏正常回答。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

#: 只有这些扩展名才可能是"交付物"。散文里的 main.py / os.system 之类不算。
DELIVERABLE_EXTS = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".flv",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".md", ".docx", ".xlsx", ".pptx", ".pdf", ".csv",
    ".html", ".json", ".txt",
}

#: 回答里提到"失败了"的迹象 —— 出现了就不再追加失败说明。
FAILURE_HINTS = (
    "失败", "没生成", "未生成", "没有生成", "没产出", "未产出", "没有产出",
    "未能", "没能", "被拦", "拦截", "无法", "出错", "错误", "error", "failed",
    "没跑通", "不成功", "拿不到", "没有拿到", "没跑起来", "超时",
)

#: 回答里"我做过某事"的迹象。本轮一次工具都没调时说这些话 = 幻觉执行。
EXECUTION_CLAIMS = (
    "提交了", "提交到", "请求了", "调用了", "发起了", "跑了一次", "跑了一遍",
    "执行了", "跑通了", "接口返回", "返回了",
)

#: 路径候选：反引号/引号包裹，或含路径分隔符。
_PATH_TOKEN_RE = re.compile(
    r"[`\"'“”‘’]?([^\s`\"'“”‘’，。；：、（）()\[\]{}<>]{1,120}\.[A-Za-z0-9]{1,8})[`\"'“”‘’]?"
)
#: 明显不是路径的东西
_SKIP_TOKEN_RE = re.compile(r"^(https?://|www\.|/api/|\.\.?[/\\])", re.IGNORECASE)

#: 这些语境下提到文件名是"建议/提及/要求读取"，不是"本轮已生成的交付物"
#: （2026-12-23 实机探查：回答建议用户"也可以看 package.json / README.txt"，
#: 被误判成缺失并追加 3 条「⚠️ 并未生成」）
_MENTION_HINTS = (
    "也可以", "比如", "试试", "建议", "可以改", "改成", "参考", "看看",
    "是否", "请告诉我", "传上来", "读一下", "而非", "不是", "没有", "未",
    "如果", "或者", "除了", "这类", "那种", "要确认", "想确认", "把文件",
    # 说明「目录/工作区里有哪些文件」是陈述现状，不是声称本轮交付
    "工作区里", "目录里", "里有", "包含", "其中",
    # 举例 / 占位的路径（「例如 `D:\...\xxx.png`」）不是交付物
    "例如", "举例", "示例",
    # 旧路径/现状清单语境（移动后的原路径、工作区现有文件清单）
    "原路径", "旧路径", "移动前", "修改前", "现有的文件", "看到的", "可能的",
)

#: 回答在"声称交付/展示成果"时才值得报 stale —— 否则只是提到其它文件
#: （移动前旧路径、工作区清单、输入素材），报「历史遗留」纯属噪声。
_DELIVERY_CLAIM_HINTS = (
    "已生成", "已写入", "已保存", "已创建", "已发布", "已登记", "生成好了",
    "写好了", "保存好了", "产物", "可下载", "下载地址", "成片", "给你", "请看",
    "输出文件", "产出",
)


def _has_delivery_claim(ans: str) -> bool:
    return any(h in (ans or "") for h in _DELIVERY_CLAIM_HINTS)

#: token 附近出现这些词 = 在报告「已删除 / 不存在」，缺文件是预期结果
_DELETION_HINTS = ("删除", "删掉", "清理", "移除", "已删", "不存在", "没有这个文件")


def _is_mention_context(ans: str, start: int) -> bool:
    """token 前文是否属于"提及/建议"而非"声称已生成"。"""
    prefix = ans[max(0, start - 40):start]
    return any(h in prefix for h in _MENTION_HINTS)


def _is_deletion_context(ans: str, start: int, end: int) -> bool:
    """token 附近是否在说「已删除 / 不存在」。"""
    window = ans[max(0, start - 30): min(len(ans), end + 30)]
    return any(h in window for h in _DELETION_HINTS)


@dataclass
class CheckResult:
    """校验结论。``annotated`` 是可以直接发给用户的那份答案。"""

    #: 回答里承诺了、但工作区里根本没有的文件
    missing: List[str] = field(default_factory=list)
    #: 存在、但不是本轮产物（历史遗留）的文件
    stale: List[str] = field(default_factory=list)
    #: 本轮有工具失败，而回答里没说 —— 需要追加失败说明
    needs_failure_note: bool = False
    #: 本轮没执行任何工具，而回答却说"我提交了/调用了" —— 需要追加说明
    needs_execution_note: bool = False
    #: 加了勘误之后的答案（原句保持不动）
    annotated: str = ""

    @property
    def has_note(self) -> bool:
        return bool(self.missing or self.stale or self.needs_failure_note or self.needs_execution_note)


def _ext_of(name: str) -> str:
    return Path(name).suffix.lower()


def _looks_like_deliverable(token: str, raw: str) -> bool:
    """这个 token 值得校验吗？"""
    if not token or _SKIP_TOKEN_RE.match(token):
        return False
    if _ext_of(token) not in DELIVERABLE_EXTS:
        return False
    # 示例/占位路径（`D:\...\xxx.png`、`foo_xxx.txt`）不是真实交付物
    if "..." in token or "…" in token or "xxx" in token.lower():
        return False
    # 只认"被引起来"或"带路径分隔符"的 —— 正文里随口提一句文件名不算交付
    quoted = any(q in raw for q in ("`", '"', "'", "“", "”"))
    has_sep = "/" in token or "\\" in token
    return quoted or has_sep


def _candidate_tokens(ans: str) -> List[str]:
    out: List[str] = []
    for match in _PATH_TOKEN_RE.finditer(ans):
        token = match.group(1).strip().rstrip(".,;:!?")
        if not token:
            continue
        raw = match.group(0)
        if _is_mention_context(ans, match.start()):
            continue
        if _is_deletion_context(ans, match.start(), match.end()):
            continue
        if _looks_like_deliverable(token, raw):
            out.append(token)
    # 去重保序
    seen = set()
    uniq = []
    for token in out:
        if token not in seen:
            seen.add(token)
            uniq.append(token)
    return uniq


def _normalize(token: str) -> str:
    return token.replace("\\", "/").lstrip("./")


def _find_by_name(root: Path, name: str, max_depth: int = 4, max_seen: int = 20000) -> Optional[Path]:
    """在工作区子目录里按**文件名**找（只给裸文件名用）。

    **为什么需要**（实机 2026-12-22）：回答里写 `` `使用说明.md` `` 这种裸文件名，
    文件其实在 `workspace/local_agent/使用说明.md`。`_resolve` 原来只看
    `workspace_root/使用说明.md` 和进程 cwd，于是把**存在的**文件判成 missing
    → 追加「⚠️ 并未生成」→ 模型下一轮把这条警告当事实复述
    「使用说明.md 依然不存在」。

    有深度与总量上限：这是兜底存在性判断，不能为一个大工作区把一轮拖慢。
    """
    try:
        base_depth = len(root.parts)
        seen = 0
        suffix_hit: Optional[Path] = None
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            if len(cur.parts) - base_depth >= max_depth:
                dirnames[:] = []
            for fn in filenames:
                seen += 1
                if seen > max_seen:
                    return suffix_hit
                if fn == name:
                    return cur / fn
                # 回答里常把长文件名简写成尾部（如 `长沙出差报销.xlsx` 对应
                # `孙阳阳（10.20-11.23）长沙出差报销.xlsx`）——按后缀兜底匹配
                if suffix_hit is None and fn.endswith(name):
                    suffix_hit = cur / fn
        return suffix_hit
    except OSError:
        pass
    return None


def _resolve(root: Path, token: str) -> Optional[Path]:
    """在工作区里找这个 token。

    - 直接命中（相对路径或绝对路径）；
    - 裸文件名 → 在工作区子目录里按名字找；
    - 命中"第一段是前缀"的简写（`样片_镜头01/03/04.mp4` 这种）。
    """
    norm = _normalize(token)
    # `python_exec` 的产物路径以 `workspace/` 开头，而 root 已是 workspace 根
    candidates = [root / norm]
    if norm.startswith("workspace/"):
        candidates.append(root / norm[len("workspace/"):])
    for direct in candidates:
        try:
            if direct.is_file():
                return direct
        except OSError:
            pass
    # 裸文件名（没有目录段）：工作区子目录里按文件名找
    if "/" not in norm and "\\" not in token:
        hit = _find_by_name(root, norm)
        if hit is not None:
            return hit
    # 简写：`样片_镜头01/03/04.mp4` → 用第一段做前缀找
    first = norm.split("/")[0]
    # **盘符不是 glob 模式**：绝对路径的第一段是 `D:`，`root.rglob("D:*")`
    # 在 3.13 抛 `NotImplementedError: Non-relative patterns are unsupported`
    # —— 它不是 OSError，下面接不住，会一路炸穿 `_verify_deliverables`。
    # 实机（2026-12-21）：write_file 失败后回答引用了绝对路径，整轮连
    # message_final 都没发出去。
    if first and first != norm and ":" not in first:
        try:
            for path in root.rglob(first + "*"):
                if path.is_file():
                    return path
        except (OSError, NotImplementedError):
            pass
    # 绝对路径也看一眼
    try:
        p = Path(token)
        if p.is_file():
            return p
    except OSError:
        pass
    return None


def _is_session_artifact(
    path: Path,
    session_artifacts: Sequence[str],
    session_start: float = 0.0,
) -> bool:
    """这个文件算不算"本会话的产物"？

    两种口径都算：
    - 本轮工具结果里登记过的（``session_artifacts``）；
    - mtime 晚于会话开始时间 —— 本会话早前几轮生成的文件也算，
      只是这一轮没产出而已（说它是"历史遗留"是冤枉）。
    """
    names = {Path(a).name for a in session_artifacts or ()}
    if path.name in names:
        return True
    if session_start > 0:
        try:
            if path.stat().st_mtime >= session_start:
                return True
        except OSError:
            pass
    return False


def check_answer(
    ans: str,
    *,
    workspace_root: Optional[Path] = None,
    extra_roots: Optional[Iterable[Path]] = None,
    session_artifacts: Optional[Iterable[str]] = None,
    failed_tools: Optional[Iterable[str]] = None,
    executed_tools: Optional[Iterable[str]] = None,
    session_start: float = 0.0,
) -> CheckResult:
    """检查最终回答，必要时追加勘误句。

    ``extra_roots`` 是工作区之外的合法文件区（如 `memory/uploads/`）：
    回答里提到上传的文档/图片时，在那里能找到就不是“并未生成”。
    """
    text = ans or ""
    artifacts = list(session_artifacts or ())
    failed = list(failed_tools or ())
    executed = list(executed_tools or ())

    result = CheckResult(annotated=text)

    if workspace_root is not None:
        root = Path(workspace_root)
        extras = [Path(r) for r in (extra_roots or ())]
        claims_delivery = _has_delivery_claim(text)
        for token in _candidate_tokens(text):
            found = _resolve(root, token)
            via_extra = False
            if found is None:
                for extra in extras:
                    found = _resolve(extra, token)
                    if found is not None:
                        via_extra = True
                        break
            if found is None:
                result.missing.append(token)
            elif via_extra:
                # 上传区里的附件不是本轮交付物，也不该被说成历史遗留
                continue
            elif claims_delivery and not _is_session_artifact(
                found, artifacts, session_start
            ):
                result.stale.append(token)

    if failed and not any(hint in text for hint in FAILURE_HINTS):
        result.needs_failure_note = True

    if not executed and any(claim in text for claim in EXECUTION_CLAIMS):
        result.needs_execution_note = True

    notes: List[str] = []
    for name in result.missing:
        notes.append(f"⚠️ 注意：上面提到的 `{name}` **并未生成**（工作区里没有这个文件）。")
    for name in result.stale:
        notes.append(
            f"⚠️ 注意：上面提到的 `{name}` 是**历史遗留文件**，不是本轮生成的产物。"
        )
    if result.needs_failure_note:
        tools = "、".join(f"`{t}`" for t in failed)
        notes.append(f"⚠️ 本轮有工具执行失败（{tools}），上面的内容不包含这些失败工具的结果。")
    if result.needs_execution_note:
        notes.append(
            "⚠️ 本轮**没有执行任何工具**，上面描述的提交/调用并未真实发生，"
            "请勿据此判断任务已完成。"
        )

    if notes:
        result.annotated = text.rstrip() + "\n\n" + "\n".join(notes)
    return result
