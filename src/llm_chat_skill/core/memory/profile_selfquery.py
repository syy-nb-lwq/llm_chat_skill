"""画像自述识别（"你记得我什么"）—— 与常规注入管道分开的一条路。

## 为什么必须单开一条

画像进提示词有两条常规管道，它们对**自述型问题**都是零输出：

| 管道 | 覆盖什么 | 遇到"你记得我什么" |
|---|---|---|
| 常驻块（system） | 无条件的偏好 / 雷区 | 事实类不常驻 → **空** |
| 按需召回（user 侧） | 事实 / 习惯 / 方法，靠二元组命中 | 这句话与画像零字面重合 → **空** |

更糟的是这句话在 L1 几乎必判 `chitchat`，而 `NO_RECALL_INTENTS`
会直接短路召回。于是库里明明有画像，模型看到的是空白。

实机（2026-12-04）：库中 4 条 active 画像，用户问「你记住我哪些事了」，
模型答"没有存下任何关于你的个人信息"，还自行补了一段"我不会自动把聊天
变成长期记忆"的机制说明。用户因此以为系统根本没在记。

## 关键区别

自述型问题要的不是"相似度检索"，是**枚举**。相似度在这里天然为零 ——
它问的是"你有哪些记忆"，不是"和 X 相关的记忆"。用检索去答枚举，
注定命中不了。
"""
from __future__ import annotations

from typing import Any, Iterable, List

#: 显式短语：见到就命中，不再看其它条件（用户问得很直白）
EXPLICIT_PHRASES = (
    "你记得我什么",
    "你记住我什么",
    "你记了我什么",
    "你记了什么",
    "你记得我哪些",
    "你记住我哪些",
    "你了解我什么",
    "你知道我什么",
    "我的画像",
    "我的偏好",
    "我有哪些偏好",
    "我有什么偏好",
    "我的雷区",
    "关于我你知道",
    "关于我的信息",
)

#: 记忆/认知类动词 —— 自述型问题一定绕着这些词转
_RECALL_VERBS = (
    "记得", "记住", "记了", "记下", "记忆",
    "了解", "知道", "画像", "偏好", "雷区",
)

#: 疑问标志 —— 用来排除陈述句（"我记得你说过要带伞"不是自述型提问）
_QUESTION_MARKERS = (
    "吗", "么", "什么", "哪些", "哪个", "啥", "多少", "几个", "哪几", "？", "?",
)

#: 指代型标记 —— 这类问题问的是"某件具体的事"，该走会话内检索，不是列清单
_REFERENTIAL_MARKERS = (
    "上次", "上回", "之前", "刚才", "刚刚", "那次", "那个", "昨天", "前天",
    "前面说", "刚才说", "刚才那",
)

#: 卡片式的类型标签（与 `type` 字段对应）
_TYPE_LABELS = {
    "preference": "偏好",
    "constraint": "雷区",
    "habit": "习惯",
    "method": "方法",
    "fact": "事实",
}

#: 清单块的字符上限。一次列全部画像，比常驻块（400）宽松，但也不能无限。
PROFILE_LIST_MAX_CHARS = 800

_HEAD = (
    "[用户画像清单]\n"
    "以下是从过往对话里沉淀的、关于用户本人的长期信息。"
    "它们用来回答「你记得我什么 / 我有哪些偏好」这类问题，"
    "**不是本轮任务的背景** —— 不要拿它们去引申任务内容。"
)

_EMPTY_TAIL = (
    "（当前没有任何记录 —— 如实告诉用户「还没记下什么」，"
    "不要编造具体细节，也不要解释内部机制）"
)


def _norm(text: str) -> str:
    return "".join((text or "").split()).lower()


#: 删除/修改记忆的动作词 —— 这类句子要执行 forget_memory，不能被自述短路吃掉
_MEMORY_MUTATION_MARKERS = (
    "删掉", "删除", "忘掉", "忘记", "清除", "去掉", "取消", "改一下", "改成",
)


def is_profile_selfquery(text: str) -> bool:
    """这句话是不是在问"你记住了我什么"。

    宁可漏判也不误判：误判会让一份画像清单混进正常任务，
    诱导模型把用户背景当成本轮要求。
    """
    raw = text or ""
    if not raw.strip():
        return False
    s = _norm(raw)

    # 「把关于 X 的记忆删掉，然后告诉我你还记得我什么」——先执行删除，
    # 不能被自述短路成纯闲聊（2026-12-24 实测：0 工具、谎称已删）。
    if any(m in s for m in _MEMORY_MUTATION_MARKERS) and any(
        k in s for k in ("记忆", "偏好", "记录", "画像")
    ):
        return False

    if any(p in s for p in EXPLICIT_PHRASES):
        return True

    # 指代型优先：「你还记得上次那个方案吗」问的是具体的事，不是清单
    if any(m in s for m in _REFERENTIAL_MARKERS):
        return False

    if "我" not in s:
        return False
    if "你" not in s and "助手" not in s:
        return False
    if not any(v in s for v in _RECALL_VERBS):
        return False
    return any(q in s for q in _QUESTION_MARKERS)


def build_profile_list_block(
    entries: Iterable[Any], max_chars: int = PROFILE_LIST_MAX_CHARS
) -> str:
    """把画像条目拼成"清单"块（含空态说明）。

    与 `build_profile_block` 的区别：那个是**常驻背景**（越少越好），
    这个是**回答自述型问题的依据**（该全就全，但要写清"不是本轮任务"）。
    """
    lines: List[str] = []
    used = len(_HEAD)
    for entry in entries or []:
        content = str(getattr(entry, "content", "") or "").strip()
        if not content:
            continue
        kind = str(getattr(entry, "type", "") or "").strip()
        label = _TYPE_LABELS.get(kind, "")
        line = f"- [{label}] {content}" if label else f"- {content}"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)

    if not lines:
        return f"{_HEAD}\n{_EMPTY_TAIL}"
    return f"{_HEAD}\n" + "\n".join(lines)


def selfquery_block(text: str, long_term: Any) -> str:
    """识别 + 取条目 + 拼块，一处收口。

    `long_term` 是 `core.memorykit.LongTermMemory`（画像的唯一读入口）。
    任何异常都返回空串 —— 自述型问题答得不全，好过整轮失败。
    """
    if not is_profile_selfquery(text):
        return ""
    try:
        entries = long_term.profile_entries(limit=50)
    except Exception:
        return ""
    return build_profile_list_block(entries or [])
