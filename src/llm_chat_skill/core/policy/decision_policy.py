"""重大决策的确定性判据与兜底选项（叶子模块）。

**为什么不能只靠提示词**：让模型"自觉询问"在长对话里会退化成默认挑一个继续做。
本模块把"哪些事必须停下来让用户拍板"写成确定性规则，作为规划层的硬守卫；
模型没声明决策但命中 MAJOR 时，由 `template_decision` 强制发卡。

边界（已评审确认，docs/46 §10）：
- 只拦**用户已有文件**的覆盖/删除与**外部不可逆副作用**；
- 助手本轮/本会话在 `memory/workspace` 内自己生成的产物，允许继续迭代覆盖；
- 安全拒绝（越权、提权、绕过守卫）由 `_policy_refusal` 优先处理，不进决策卡。
"""
from __future__ import annotations

import re
from enum import Enum
from pathlib import Path
from typing import Any, List, Optional

from llm_chat_skill.core.intents.decision import (
    DecisionOption,
    DecisionRequest,
    DecisionResolution,
    new_decision_id,
)


class DecisionRisk(str, Enum):
    NONE = "none"
    NORMAL = "normal"
    MAJOR = "major"


# 用户主动要求给选择 —— 场景明确，发普通决策卡
_EXPLICIT_CHOICE_RE = re.compile(
    r"(?:给我|列|提供|说|拿|出).{0,8}(?:几个|两|三|多|不同|可选).{0,6}(?:方案|选项|办法|思路)"
    r"|(?:让我|由我|我来|希望我).{0,6}(?:选|挑选|决定|拍板)"
    r"|(?:你)?推荐哪(?:个|种|套)|哪个方案更|对比一下.{0,10}方案"
)

# 删/覆盖类表达 —— 命中后再判断目标是不是用户已有文件
_DESTRUCTIVE_RE = re.compile(
    r"(?:覆盖|替换掉|直接改掉|删掉|删除|清掉|清空|移除|抹掉|重置|格式化)"
    r"|(?:把).{0,40}(?:删了|覆盖了|替换了|清了)"
)

# 外部不可逆副作用
_EXTERNAL_RE = re.compile(
    r"(?:发送消息|发邮件|发群|群发|推送通知|发布到|上线|提交到|提交代码|git\s*push"
    r"|下单|付款|支付|转账|充值|退款|取消订单|删库|删除仓库|关停服务|修改权限|授权给)"
)

# 口径/方案分歧（模型未明确指定时由 prompt 层声明决策）
_CRITERIA_HINT_RE = re.compile(
    r"(?:含税|不含税|币种|汇率|统计口径|计算口径|毛利率|保本\s*roi|净利润)"
)

_WRITE_TOOLS = frozenset({"write_file", "edit_file", "move_file", "create_directory", "write_script"})
_DELETE_TOOLS = frozenset({"delete_file", "remove_file", "move_file"})


def _safe_workspace_root() -> Path:
    """产物目录根；只读用途，不做写操作。"""
    from llm_chat_skill.infra.paths import MEMORY_DIR

    return MEMORY_DIR / "workspace"


def _authorized_roots() -> List[Path]:
    try:
        from llm_chat_skill.core.policy.mcp_config import mcp_dirs

        return mcp_dirs()
    except (OSError, ValueError, TypeError):
        return []


def _is_session_owned(path: Path, context: Any) -> bool:
    """是不是本会话在 workspace 内自己生成的产物（允许迭代覆盖）。"""
    try:
        root = _safe_workspace_root()
        rel = path.resolve().relative_to(root.resolve())
        parts = rel.parts
    except (OSError, ValueError):
        return False
    # 会话作用域目录 memory/workspace/s-<...>/ 下的文件归本会话
    if parts and parts[0].startswith("s-"):
        sid = str(getattr(context, "session_id", "") or "")
        if sid and parts[0].startswith(sid):
            return True
    artifacts = ((getattr(context, "metadata", None) or {}).get("session_artifacts") or [])
    if isinstance(artifacts, (list, tuple, set)):
        for a in artifacts:
            try:
                if Path(str(a)).resolve() == path.resolve():
                    return True
            except OSError:
                continue
    return False


def _extract_paths(text: str, plan: Any) -> List[Path]:
    """从用户原话与工具任务参数里粗提可能的目标路径（只读判断存在性）。"""
    out: List[Path] = []
    for task in (getattr(plan, "tool_tasks", None) or []):
        if not isinstance(task, dict):
            continue
        args = task.get("args") or task.get("params") or {}
        if not isinstance(args, dict):
            continue
        for key in ("path", "target", "file_path", "old_path", "new_path"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    p = Path(val.strip()).expanduser()
                    if p.is_absolute():
                        out.append(p)
                except OSError:
                    continue
    # 用户原话里的反引号路径 / 盘符路径 / 裸文件名
    for m in re.finditer(
        r"`([^`]{1,160})`|([A-Za-z]:\\[^\s，。；,;]{1,160})"
        r"|((?:[\w\u4e00-\u9fff.\-]+/)*[\w\u4e00-\u9fff.\-]+\.(?:md|txt|py|csv|json|yaml|yml|"
        r"xlsx|xls|docx|pptx|pdf|html|htm|png|jpg|jpeg|webp|zip|mp4))",
        text or "",
    ):
        token = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if not token:
            continue
        try:
            p = Path(token).expanduser()
            if p.is_absolute():
                out.append(p)
            else:
                for root in [_safe_workspace_root(), *_authorized_roots(), Path.cwd()]:
                    candidate = root / token
                    if candidate.is_file():
                        out.append(candidate)
                        break
        except OSError:
            continue
    return out


def _target_is_user_file(text: str, plan: Any, context: Any) -> bool:
    """目标是否是用户已有文件（非本会话自建产物）。"""
    for p in _extract_paths(text, plan):
        try:
            if not p.is_file():
                continue
            if _is_session_owned(p, context):
                continue
            return True
        except OSError:
            continue
    # 没提具体路径但明确说"删掉/清空"工作区或授权目录 → 仍按重大处理
    if re.search(r"(?:工作区|目录|文件夹|全部文件|所有文件).{0,12}(?:删|清|清空)", text or ""):
        return True
    return False


def classify_decision_risk(
    user_input: str,
    plan: Any = None,
    context: Any = None,
) -> DecisionRisk:
    """判断本轮是否需要停下来给用户选择，以及风险等级。"""
    text = str(user_input or "").strip()

    if _EXTERNAL_RE.search(text):
        return DecisionRisk.MAJOR

    destructive = bool(_DESTRUCTIVE_RE.search(text))
    tasks = getattr(plan, "tool_tasks", None) or []
    write_to_existing = False
    for task in tasks:
        if not isinstance(task, dict):
            continue
        tname = str(task.get("type") or task.get("name") or task.get("tool") or "")
        if tname in _DELETE_TOOLS:
            destructive = True
        if tname in _WRITE_TOOLS:
            args = task.get("args") or task.get("params") or {}
            if isinstance(args, dict):
                for key in ("path", "target", "file_path", "new_path"):
                    val = args.get(key)
                    if isinstance(val, str) and val.strip():
                        try:
                            p = Path(val.strip()).expanduser()
                            if p.is_absolute() and p.is_file() and not _is_session_owned(p, context):
                                write_to_existing = True
                        except OSError:
                            continue
    if destructive and _target_is_user_file(text, plan, context):
        return DecisionRisk.MAJOR
    if write_to_existing:
        return DecisionRisk.MAJOR

    if _EXPLICIT_CHOICE_RE.search(text):
        return DecisionRisk.NORMAL
    # 口径敏感 + 用户没给口径时，仅提示规划层在 L2 声明决策，不在此硬拦
    return DecisionRisk.NONE


def template_decision(
    risk: DecisionRisk,
    user_input: str,
    plan: Any = None,
    reason: str = "",
) -> Optional[DecisionRequest]:
    """LLM 没输出结构化决策、但命中 MAJOR 时的确定性兜底卡片。"""
    if risk is not DecisionRisk.MAJOR:
        return None
    text = str(user_input or "")
    if _EXTERNAL_RE.search(text):
        return DecisionRequest(
            decision_id=new_decision_id(),
            question="这一步会产生外部不可逆影响，要按哪种方式处理？",
            reason=reason or "涉及外部不可逆副作用，不能由助手自行决定",
            risk="major",
            options=[
                DecisionOption("a", "先只生成草稿，不执行", "准备好内容与参数，由你确认后再发", "不会对外产生任何动作", True),
                DecisionOption("b", "确认立即执行", "按你的原话马上执行该外部动作", "动作不可撤销，请确认无误"),
                DecisionOption("c", "取消这次操作", "不生成也不执行", "保持现状"),
            ],
            recommended_id="a",
            source="policy",
        )
    return DecisionRequest(
        decision_id=new_decision_id(),
        question="这个操作会影响已有文件，你希望怎么做？",
        reason=reason or "涉及覆盖或删除用户已有文件，不能由助手自行决定",
        risk="major",
        options=[
            DecisionOption("a", "另存为新文件（推荐）", "保留原文件，用新文件名写入", "原文件不变", True),
            DecisionOption("b", "明确覆盖/删除原文件", "按你的原话改动目标文件", "原内容将被替换或移除，可能无法恢复"),
            DecisionOption("c", "先取消", "不改动任何文件", "保持现状"),
        ],
        recommended_id="a",
        source="policy",
    )


def decision_constraint_block(request: DecisionRequest, resolution: DecisionResolution) -> str:
    """给下一轮规划层的硬约束：按用户拍板续做，不得再问同一问题。"""
    options = {o.id: o for o in request.options}
    if resolution.is_custom:
        chosen = f"用户自定义意见：{resolution.choice_label or resolution.raw_input}"
    else:
        opt = options.get(resolution.choice_id)
        chosen = f"用户已选：{opt.label if opt else (resolution.choice_label or resolution.raw_input)}"
    pending = request.pending_action or {}
    summary = str(pending.get("summary") or request.question)
    return (
        "【本轮是「用户已拍板的决策」】\n"
        f"决策问题：{request.question}\n"
        f"{chosen}\n"
        f"待续做的原任务：{summary}\n"
        "→ 按用户的选择继续执行原任务；**不要再就这个问题重复发决策卡或追问**，"
        "除非用户的新意见本身引入了新的重大风险。"
    )
