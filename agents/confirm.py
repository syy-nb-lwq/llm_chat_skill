"""确认即执行 —— 认出"用户在确认上一轮的方案"，并把方案从上下文里捞出来。

## 为什么要有这个

实机事故（2026-12-04 15:54 / 15:56，会话 `s-1796370338270-5e59aadc`）：

- 用户说"好的"（确认剧本）→ L1 判成 `chitchat`，**0 个工具**，agent 又问了 3 个问题；
- 用户说"按你说的来" → 同样 0 个工具，agent 反而说"提交没有拿到返回数据"
  （那一轮其实一次工具都没调 —— 工具失败只写进了 trace，没人核对）。

根因不是模型笨，是**系统里没有"确认"这个概念**：
L1 的闭集标签里只有 task/chitchat/teach/retry/manager/clarify，
"好的"最像 chitchat，于是走了"直接答、别动手"的路。

## 三条约束，缺一条就等于没做

1. 认得出确认短语 —— 但只认**短促**的确认句，带具体内容的长句是新指令；
2. 上一轮确实留了个"待确认方案" —— 没有就不接管，别把闲聊里的"好的"劫持；
3. 方案在**回答结尾** —— 上下文裁剪只留头部会把结尾裁掉，所以裁剪改成"头 + 尾"。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

#: 短促的确认/授权短语。
#:
#: 只收"说完就没了"的短句 —— 用户要下新指令时一定会带上具体内容。
CONFIRM_PHRASES = {
    "好", "好的", "行", "行吧", "可以", "可以了", "没问题", "对的", "对", "是", "是的",
    "嗯", "嗯嗯", "收到", "确认", "通过", "过了", "过关", "继续", "开始", "开始吧",
    "按你说的来", "按你说的", "就按你说的来", "就这么办", "照你说的来", "照办",
    "那就开工", "开工吧", "动手吧", "执行吧", "搞起来", "辛苦了",
}

#: 上一轮回答里出现这些，说明它在"等你点头"。
#:
#: 实机原文："你回复\"通过\"，我就按 01→09 的顺序逐段调用..."
#:
#: 注意**不放裸的问号** —— "你好，有什么可以帮你的？"也是问句，
#: 但它不是在等确认。宁可漏判（漏判 = 保持原样，最多多问一句），
#: 也不误判（误判 = 把客套话变成执行指令）。
_PROPOSAL_MARKERS = (
    "确认", "通过", "回复", "你回", "回我", "点头", "拍板", "就可以开始",
    "我就开始", "我就开工", "我就按", "我就去", "我就生成", "我就调用",
    "等你", "可以吗", "行吗", "你看这样行", "确认后",
)

#: 上一轮回答结尾的这些，说明它已经把话说完了、不是在等你确认。
_CLOSERS = (
    "已生成", "已完成", "如下", "结果如下", "报告如下", "总结如下", "以上",
)


def looks_like_confirm(text: str) -> bool:
    """这句话是不是在对上一轮的方案说"好"？

    - 长度必须短：带具体内容的长句是**新指令**，不是确认；
    - 去掉句末语气词和标点后要落在短语表里。
    """
    raw = (text or "").strip()
    if not raw:
        return False
    if len(raw) > 12:
        return False
    cleaned = raw.strip("。.!！?？~～、 \t\r\n")
    cleaned = cleaned.rstrip("吧了啊呀啦嘛哦噢喔呢")
    if not cleaned:
        return False
    return cleaned in CONFIRM_PHRASES


def clip_head_tail(text: str, max_chars: int) -> str:
    """裁剪长消息，但**保留结尾**。

    为什么不能只留头部：agent 的"待确认方案"几乎总是写在回答**结尾**
    （"……你回复'通过'，我就开始生成"）。只留头部 = 把方案裁掉，
    后面再怎么识别"好的"也没得可认。

    中间的省略用 `…` 标出来，让模型知道这里被截断过。
    """
    content = text or ""
    if len(content) <= max_chars:
        return content
    if max_chars <= 0:
        return ""
    head = max_chars // 2
    tail = max_chars - head
    return content[:head] + "…" + content[-tail:]


def _last_assistant_message(context: Any) -> Optional[str]:
    """上一条助手消息的正文（没有上下文/没有助手消息 → None）。"""
    if context is None:
        return None
    messages = getattr(context, "messages", None) or []
    for msg in reversed(messages):
        if getattr(msg, "role", "") == "assistant":
            content = (getattr(msg, "content", "") or "").strip()
            return content or None
    return None


def pending_action_from_context(context: Any) -> Optional[Dict[str, Any]]:
    """从上一轮回答里找"待用户确认的方案"。

    找不到就返回 None —— 这时"好的"只是一句客套，不该被劫持成执行指令。
    """
    last = _last_assistant_message(context)
    if not last:
        return None
    tail = last[-400:]
    if any(marker in tail for marker in _PROPOSAL_MARKERS):
        # 结尾已经在"给结果"了 → 不是在等确认
        if any(closer in last[-80:] for closer in _CLOSERS):
            return None
        return {
            "summary": clip_head_tail(tail, 300),
            "tool_tasks": [],
        }
    return None


def confirm_resumes_pending(text: str, pending_action: Optional[Dict[str, Any]]) -> bool:
    """这一轮是不是"确认上一轮方案、按它执行"？"""
    if not pending_action:
        return False
    return looks_like_confirm(text)


def confirm_constraint_block(pending_action: Optional[Dict[str, Any]]) -> str:
    """给规划层的硬约束：用户在确认，按上一轮的方案做，别再问。"""
    summary = (pending_action or {}).get("summary", "")
    return (
        "【本轮是「确认上一轮方案」】\n"
        "用户这句话是对你上一轮给出的方案的确认，不是新任务。\n"
        f"上一轮的待执行方案：{summary}\n"
        "→ 直接为那个方案规划工具调用并执行；**不要再向用户提问**，"
        "也不要重新复述方案。"
    )


#: 会话里出现"待确认方案"的标记（供观测/日志用）
_CONFIRM_RE = re.compile(r"确认|通过|回复|你回|点头", re.IGNORECASE)
