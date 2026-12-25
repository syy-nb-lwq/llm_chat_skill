"""按请求和消息距离裁剪模型输入，原始会话保持不变。"""
import re

from llm_chat_skill.agents.confirm import clip_head_tail


_RECALL = re.compile(
    r"之前|以前|当时|曾经|最初|开头|原文|逐字|回顾|总结|汇总|聊过|提过|说过|"
    r"第.{1,5}(?:轮|次|条)|对话历史|时间线|上下文|修改前|earlier|history|summari[sz]", re.I
)


def history_lines(window, query: str, limit: int, *, summary: bool = False):
    """近两轮、明确回忆和主题相关的消息沿用完整窗口，其余旧消息只给首尾。"""
    recall = summary or bool(_RECALL.search(query or ""))
    terms = set(re.findall(r"(?=([一-鿿]{3}|\b[a-z0-9_]{4,}))", (query or "").lower()[:512]))
    for index, message in enumerate(window):
        user = message["role"] == "user"
        content = (message["content"] or "").strip()
        cap = limit
        if not recall and index < len(window) - 4:
            lower = content.lower()
            if not any(term in lower for term in terms):
                cap = 160 if user else 96
        role = "用户" if user else "助手"
        if cap == limit and (user or index != len(window) - 1):
            excerpt = content[:limit] + "..." if len(content) > limit else content
        else:
            excerpt = clip_head_tail(content, cap)
        yield f"- {role}: {excerpt}"
