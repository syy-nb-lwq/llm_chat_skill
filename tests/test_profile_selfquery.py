"""画像自述（"你记得我什么"）—— 枚举路径的契约。

## 这个文件守的是什么

2026-12-04 实机：库里有 4 条 active 画像，用户问「你记住我哪些事了」，
模型答"没有存下任何关于你的个人信息"，还补了一段"我不会自动记忆"的说明。

根因不是模型撒谎，是三件事叠在一起：

1. 常驻块只装 preference/constraint —— 事实类（短剧、90 秒、电商）不在里面；
2. 召回靠二元组命中 —— "你记住我哪些事了"与画像零字面重合；
3. 这句话在 L1 必判 chitchat —— `NO_RECALL_INTENTS` 直接短路召回。

所以自述型问题必须单开一条**枚举**路径：不检索，直接列全量，
并且写清"这是清单，不是本轮任务背景"。

判定宁可漏不可误：误判会把用户背景塞进正常任务，诱导模型偏离。
"""
from llm_chat_skill.core.memory.profile_selfquery import (
    build_profile_list_block,
    is_profile_selfquery,
    selfquery_block,
)


class _Entry:
    def __init__(self, type_, content):
        self.type = type_
        self.content = content


class _FakeLongTerm:
    def __init__(self, entries):
        self._entries = entries
        self.calls = 0

    def profile_entries(self, limit=50):
        self.calls += 1
        return self._entries


# ===== 1. 识别：该命中的 =====

def test_recognizes_direct_questions():
    for text in (
        "你记住我哪些事了",
        "你记得我什么",
        "你还记得我吗",
        "你了解我什么",
        "你知道我什么",
        "我有哪些偏好",
        "我的画像",
        "关于我你知道些什么",
    ):
        assert is_profile_selfquery(text), text


def test_tolerates_spacing_and_case():
    assert is_profile_selfquery("你 记住 我 哪些 事 了 ？")


# ===== 2. 识别：不该命中的（误判代价更高）=====

def test_ignores_normal_tasks():
    for text in (
        "今天天气怎么样",
        "帮我写个分镜脚本",
        "用 minimax 生成视频",
        "",
        "   ",
    ):
        assert not is_profile_selfquery(text), text


def test_referential_questions_go_to_session_search():
    """「你还记得上次那个方案吗」问的是具体的事，不该列全量清单。"""
    for text in (
        "你还记得上次那个方案吗",
        "你记得刚才说的那件事吗",
        "你知道我昨天说的那个项目吗",
    ):
        assert not is_profile_selfquery(text), text


def test_statements_are_not_questions():
    """陈述句（用户在说自己记住了什么）不是自述型提问。"""
    assert not is_profile_selfquery("我记得你说过要带伞")
    assert not is_profile_selfquery("你能记住这点就好")


def test_needs_both_sides_and_a_verb():
    assert not is_profile_selfquery("记忆是什么")          # 没有"我"
    assert not is_profile_selfquery("我记得要带伞吗")      # 没有"你"


# ===== 3. 清单块 =====

def test_block_lists_every_type_with_labels():
    block = build_profile_list_block([
        _Entry("fact", "用户是做横屏短剧的。"),
        _Entry("preference", "在 minimax 上优先使用国内站"),
        _Entry("constraint", "不要用国际站"),
        _Entry("habit", "习惯先给结论"),
        _Entry("method", "排期用倒推法"),
    ])
    assert "[事实] 用户是做横屏短剧的。" in block
    assert "[偏好] 在 minimax 上优先使用国内站" in block
    assert "[雷区] 不要用国际站" in block
    assert "[习惯] 习惯先给结论" in block
    assert "[方法] 排期用倒推法" in block


def test_block_says_not_background():
    """必须写清"不是本轮任务" —— 否则整份清单会被当成任务约束。"""
    block = build_profile_list_block([_Entry("fact", "用户是做横屏短剧的。")])
    assert "不是本轮任务的背景" in block


def test_empty_block_forbids_making_things_up():
    block = build_profile_list_block([])
    assert "没有任何记录" in block
    assert "不要编造" in block


def test_block_truncates_by_chars():
    entries = [_Entry("fact", "很长的事实" * 40) for _ in range(10)]
    block = build_profile_list_block(entries, max_chars=200)
    assert len(block) <= 400          # 截断生效，不会无限膨胀


def test_block_skips_blank_content():
    block = build_profile_list_block([_Entry("fact", "   "), _Entry("fact", "")])
    assert "没有任何记录" in block


# ===== 4. 收口函数 =====

def test_selfquery_block_returns_empty_for_normal_task():
    lt = _FakeLongTerm([_Entry("fact", "用户是做横屏短剧的。")])
    assert selfquery_block("今天天气怎么样", lt) == ""
    assert lt.calls == 0              # 不是自述型就不该读库


def test_selfquery_block_reads_entries_once():
    lt = _FakeLongTerm([_Entry("fact", "用户是做横屏短剧的。")])
    block = selfquery_block("你记住我哪些事了", lt)
    assert "用户是做横屏短剧的。" in block
    assert lt.calls == 1


def test_selfquery_block_survives_store_failure():
    class _Broken:
        def profile_entries(self, limit=50):
            raise RuntimeError("db locked")

    assert selfquery_block("你记得我什么", _Broken()) == ""
