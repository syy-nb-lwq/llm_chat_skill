"""画像的**常驻 / 召回**分工 —— 按需召回这条路的契约。

## 为什么单独一个文件

`build_profile_block()` 原来把 5 种画像类型全量注入，事实类（"用户是做横屏短剧的"）
跟着每一轮走 —— 问天气、问股票、问代码都会被扯到短剧上。实测 22 条历史回复里
4 条出现画像词，**没有一条是在问相关话题**。

改法是拆成两条路：

- **常驻**：偏好 / 雷区。是"指令"，模型不需要判断该不该用，照做就行。
- **召回**：事实 / 习惯 / 方法，以及**限定型**偏好。是"背景"，命中才出现，
  没命中就一个字都不加。

这个文件守的正是第二条路：别名怎么来、怎么命中、什么时候必须不命中。
"""
import types

import pytest

from llm_chat_skill.core.memory.memory_db import PROFILE_MEMORY_TYPES, MemoryDB
from llm_chat_skill.core.memory.profile_llm import clean_recall_keys
from llm_chat_skill.core.memory.semantic_memory import (
    PROFILE_STANDING_TYPES,
    SemanticMemoryStore,
)


@pytest.fixture
def db(tmp_path):
    return MemoryDB(db_path=tmp_path / "semantic_memory.db")


@pytest.fixture
def store(db):
    """**不接 embedding** —— 生产环境 `embedding_provider` 为空，走 FTS + CJK。

    `MockEmbedding` 是随机向量（任意两句 ≈0.81），会把真实的召回信号盖掉，
    用它测"该不该召回"等于没测。
    """
    return SemanticMemoryStore(memory_db=db)


def _fact(db, content, recall_keys=None, **kw):
    meta = {"recall_keys": list(recall_keys)} if recall_keys else {}
    meta.update(kw.pop("metadata", {}))
    return db.add(type="fact", content=content, metadata=meta, confidence=0.9, **kw)


# ===== 1. 常驻块只装"指令类" =====

def test_standing_types_are_preference_and_constraint():
    assert set(PROFILE_STANDING_TYPES) == {"preference", "constraint"}
    # 事实类绝不能进常驻 —— 它是"背景"，不是"指令"
    assert "fact" not in PROFILE_STANDING_TYPES


def test_standing_block_excludes_fact(db, store):
    _fact(db, "用户是做横屏短剧的")
    db.add(type="preference", content="回答不要用表情符号", confidence=0.9)

    block = store.build_profile_block(query="随便聊聊")
    assert "表情符号" in block       # 偏好：常驻
    assert "横屏短剧" not in block    # 事实：不进常驻


def test_standing_block_empty_for_unrelated_topic(db, store):
    """无关话题下必须**一个字都没有**，连标题都不该出现。"""
    _fact(db, "用户是做横屏短剧的")
    _fact(db, "用户制作的横屏短剧单集时长约90秒")
    _fact(db, "用户想做电商")

    assert store.build_profile_block(query="今天天气怎么样") == ""
    assert store.build_profile_block(query="分析一下隆基绿能") == ""


def test_standing_block_has_no_orphan_heading(db, store):
    """只有限定条目时，不能输出"用户画像"标题 + "以上…"却没有"以上"。"""
    db.add(
        type="preference",
        content="在 minimax 上优先使用国内站",
        confidence=0.9,
        metadata={"applies_to": "minimax"},
    )
    block = store.build_profile_block(query="minimax 的接口怎么调")
    assert "minimax" in block
    assert "以上只在与本轮请求相关时才用" not in block


# ===== 2. 别名：写入侧 =====

def test_clean_recall_keys_drops_redundant_and_oversized():
    content = "用户是做横屏短剧的"
    keys = clean_recall_keys(
        ["短剧", "分镜", content, "", "x" * 40, "分镜"],
        content=content,
    )
    # 去掉：复述 content 的、空的、超长的、重复的
    assert keys == ["短剧", "分镜"]


def test_clean_recall_keys_handles_non_list():
    assert clean_recall_keys(None) == []
    assert clean_recall_keys("短剧") == []


@pytest.mark.asyncio
async def test_writer_persists_recall_keys(db, store):
    """写入侧必须把别名落进 metadata，否则检索侧永远拿不到。"""
    import llm_chat_skill.core.memory.memory_writer as mw

    writer = mw.MemoryWriter(semantic_memory=store)
    cand = mw.MemoryCandidate(
        type="fact",
        content="用户是做横屏短剧的",
        confidence=0.9,
        normalized_key="fact:|用户是做横屏短剧的",
        recall_keys=["分镜", "脚本"],
    )
    await writer._write_one(
        cand, result=mw.WriteResult(), session_id="s1", turn_id="t1"
    )

    entry = db.get_recent(types=["fact"], limit=1)[0]
    assert entry.metadata.get("recall_keys") == ["分镜", "脚本"]


# ===== 3. 别名：检索侧（这条是整件事的目的） =====

@pytest.mark.asyncio
async def test_recall_keys_enable_hit_without_content_overlap(db, store):
    """query 与 content **零字面重合**，只能靠别名召回。

    这是整个改动的核心场景：存的是「用户是做横屏短剧的」，
    用户说的是「帮我写个分镜脚本」—— 没有别名，关键词通道必然召回不到。
    """
    query = "帮我写个分镜脚本"

    _fact(db, "用户是做横屏短剧的")                       # 没有别名
    no_alias = await store.recall_profile(query, limit=2)
    assert no_alias == []

    db.add(
        type="fact",
        content="用户是做横屏短剧的",
        confidence=0.9,
        metadata={"recall_keys": ["分镜", "脚本"]},
    )
    with_alias = await store.recall_profile(query, limit=2)
    assert [e.content for e, _ in with_alias] == ["用户是做横屏短剧的"]


@pytest.mark.asyncio
async def test_recall_uses_aliases_for_colloquial_query(db, store):
    """口语长句也要能召回（长句会稀释分数，所以门槛不能高）。"""
    _fact(db, "用户想做电商", recall_keys=["开网店", "线上卖货"])
    hits = await store.recall_profile("我想开个网店，有什么建议", limit=2)
    assert [e.content for e, _ in hits] == ["用户想做电商"]


# ===== 4. 什么时候必须不召回 =====

@pytest.mark.asyncio
async def test_recall_skips_unrelated_topic(db, store):
    _fact(db, "用户是做横屏短剧的", recall_keys=["分镜", "脚本"])
    assert await store.recall_profile("今天天气怎么样") == []
    assert await store.recall_profile("分析一下隆基绿能") == []
    # 讨论"画像机制"本身也不该召回 —— 元层不是对象层
    assert await store.recall_profile("画像该怎么召回") == []


@pytest.mark.asyncio
async def test_recall_skips_chitchat_intent(db, store):
    """闲聊没有信息缺口要补，连检索都不该做。"""
    _fact(db, "用户是做横屏短剧的", recall_keys=["分镜"])
    assert await store.recall_profile("帮我写个分镜脚本", intent="chitchat") == []
    assert await store.recall_profile("帮我写个分镜脚本", intent="task") != []


@pytest.mark.asyncio
async def test_recall_does_not_duplicate_standing_entry(db, store):
    """无条件型偏好已在常驻块里，召回不能再拿一遍（同一条注入两遍 = 权重翻倍）。"""
    db.add(type="preference", content="回答不要用表情符号", confidence=0.9)
    hits = await store.recall_profile("回答里不要用表情符号", limit=2)
    assert hits == []


@pytest.mark.asyncio
async def test_scoped_preference_recalled_only_when_topic_absent(db, store):
    """限定型偏好：话题命中时由常驻块负责，不命中时才靠召回。"""
    db.add(
        type="preference",
        content="在 minimax 上优先使用国内站",
        confidence=0.9,
        metadata={"applies_to": "minimax", "recall_keys": ["国内版", "国服"]},
    )

    # 话题里出现了限定名 → 常驻块已注入，召回不重复
    assert await store.recall_profile("minimax 的接口怎么调") == []
    assert "minimax" in store.build_profile_block(query="minimax 的接口怎么调")

    # 话题里没出现限定名但语义相关（"国内版"是别名）→ 靠召回
    hits = await store.recall_profile("这个国内版好用吗", limit=2)
    assert [e.content for e, _ in hits] == ["在 minimax 上优先使用国内站"]


@pytest.mark.asyncio
async def test_recall_returns_empty_on_search_failure(db, store, monkeypatch):
    """检索炸了只能返回空 —— 画像召回失败不能影响规划。"""

    async def boom(*a, **kw):
        raise RuntimeError("db 挂了")

    monkeypatch.setattr(store, "search", boom)
    assert await store.recall_profile("帮我写个分镜脚本") == []


# ===== 5. 注入层：没命中就一个字都不加 =====

class _FakeManager:
    """只保留 `_enrich_with_hints` 用到的依赖。"""

    semantic_memory = None
    memory_store = types.SimpleNamespace(get_skill_hints=lambda q: [])
    logger = types.SimpleNamespace(warning=lambda *a, **k: None)

    def __init__(self, profile_hints):
        self._profile_hints = profile_hints

    async def _recall_profile_hints(self, user_input, *, intent=""):
        return list(self._profile_hints)

    _search_session_history = staticmethod(lambda *a, **k: [])


@pytest.mark.asyncio
async def test_enrich_adds_nothing_when_no_profile_hit():
    from llm_chat_skill.agents.manager_memory import ManagerMemoryMixin

    m = _FakeManager(profile_hints=[])
    m._enrich_with_hints = types.MethodType(
        ManagerMemoryMixin._enrich_with_hints, m
    )
    out = await m._enrich_with_hints("今天天气怎么样", session_id="")
    assert out == "今天天气怎么样"          # 原样返回，没有占位文本


@pytest.mark.asyncio
async def test_enrich_appends_profile_hint_when_hit():
    from llm_chat_skill.agents.manager_memory import ManagerMemoryMixin

    m = _FakeManager(profile_hints=["[fact] 用户是做横屏短剧的"])
    m._enrich_with_hints = types.MethodType(
        ManagerMemoryMixin._enrich_with_hints, m
    )
    out = await m._enrich_with_hints("帮我写个分镜脚本", session_id="")
    assert out.startswith("帮我写个分镜脚本")
    assert "[相关画像" in out
    assert "横屏短剧" in out
    # 必须带"别引申"的约束，否则又会被当成当前任务
    assert "不要主动引申" in out


def test_profile_types_constant_unchanged():
    """召回池是全集：限定型偏好也靠召回，不能被类型过滤漏掉。"""
    assert set(PROFILE_MEMORY_TYPES) == {
        "preference", "habit", "method", "constraint", "fact"
    }
