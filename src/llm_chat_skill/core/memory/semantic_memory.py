"""SemanticMemoryStore - 语义记忆存储,支持语义检索

分层(docs/13 §2.1):
- 短期记忆 = 会话内容(`core/session_memory.py`),不进这里
- 长期记忆 = 用户画像(`preference/habit/method/constraint/fact`),进这里
"""
import threading
from typing import Any, Dict, List, Optional, Tuple

from llm_chat_skill.core.memory.memory_db import (
    PROFILE_MEMORY_TYPES,
    MemoryDB,
    MemoryEntry,
    get_memory_db,
)
from llm_chat_skill.infra.embedding import BaseEmbeddingService
from llm_chat_skill.infra.logger import get_logger


#: RRF 常数(经验值 60,见 Cormack et al. 2009)
RRF_K = 60

#: 画像常驻注入的字符预算(粗略 ≈ token × 1.5)
PROFILE_BLOCK_MAX_CHARS = 400

#: **常驻注入**的类型：必须遵守、且对任何话题都成立的东西。
#:
#: 偏好与雷区是"指令"—— 模型不需要判断"该不该用"，照做就行，
#: 所以每轮都在场是对的。
PROFILE_STANDING_TYPES = ("preference", "constraint")

#: **按需召回**的类型：背景知识，只在话题真的相关时才该出现。
#:
#: fact / habit / method 是"事实"—— 它们没有"必须遵守"的语义，
#: 常驻注入只会诱导模型主动关联（问天气也扯到用户做短剧）。
#: 这类必须走检索：命中才出现，没命中就完全不出现。
#:
#: 限定型 preference（"在 minimax 上用国内站"）也走召回 —— 它常驻与否
#: 取决于 query 里有没有那个限定名，没提到时同样不该在场。
PROFILE_RECALL_TYPES = ("fact", "habit", "method")

#: 画像召回的**字符级**分数门槛（`core.text_match.score_fragments`：命中片段 / 总片段）。
#:
#: 为什么不用 RRF 融合分做门槛：中文场景几乎只有 CJK 一条通道命中
#: （FTS5 的 unicode61 切不开连续汉字），融合分恒为 1/61 ≈ 0.0164，
#: 没有任何区分度 —— 拿它分档等于没分。
#:
#: 0.1 的含义是"整句话里至少有一处二元组落在画像上"。长句天然吃亏
#: （10 个片段命中 1 个就是 0.1），所以不能更高；再高一点，
#: 「这个平台哪个好，minimax 还是别的」这种口语长句就永远召不回。
#:
#: 精度由另一侧保证：无关话题连一个二元组都命不中（"今天天气怎么样" → 0）。
RECALL_MIN_CJK_SCORE = 0.1

#: 这些意图下不做画像召回 —— 闲聊没有"信息缺口"要补。
NO_RECALL_INTENTS = frozenset({"chitchat"})


def _norm_for_match(text: str) -> str:
    """匹配用的归一化：去空白 + 小写。

    "minimax" / "MiniMax" / "Mini Max" 在中文输入法里都会出现，
    限定名对不上就等于没过滤。
    """
    return "".join((text or "").split()).lower()


def _applies_to_of(entry: Any) -> str:
    """取一条画像的限定名；全局条目返回空串。

    优先读 `metadata.applies_to`；老数据（这个字段之前不存在）没有它，
    只能算全局 —— 迁移脚本会把已知的几条补上（见 docs/13）。
    也兼容"只写了 tag 没写 metadata"的写入路径。
    """
    meta = getattr(entry, "metadata", None) or {}
    if isinstance(meta, dict):
        value = str(meta.get("applies_to") or "").strip()
        if value:
            return value
    tags = getattr(entry, "tags", None) or []
    return str(tags[0]).strip() if tags else ""

#: 向量通道的默认最小余弦相似度。
#:
#: 不能是 0 —— 那样任何带向量的记忆都会进融合,随机分数会盖掉全文检索的
#: 真实命中(实测:mock 向量下查"北京天气"返回"周报要有结论")。
DEFAULT_MIN_SIMILARITY = 0.35


class SemanticMemoryStore:
    """语义记忆存储
    
    结合 MemoryDB 和 Embedding 服务,提供:
    - 语义检索: 根据用户输入的语义查找相关记忆
    - 全文搜索: FTS5 关键词匹配
    - 向量相似度: Embedding 余弦相似度
    - 混合搜索: 结合关键词和语义
    """

    def __init__(
        self,
        memory_db: Optional[MemoryDB] = None,
        embedding_service: Optional[BaseEmbeddingService] = None,
        enable_semantic: bool = True,
        enable_fts: bool = True,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
    ):
        self.memory_db = memory_db or get_memory_db()
        self.embedding_service = None
        self.enable_semantic = False
        self.enable_fts = enable_fts
        self.min_similarity = min_similarity
        self.logger = get_logger()
        if embedding_service is not None:
            self.set_embedding_service(embedding_service, force=enable_semantic)

    def set_embedding_service(
        self, service: BaseEmbeddingService, *, force: bool = False
    ) -> bool:
        """绑定嵌入服务。

        **合成向量(如 MockEmbedding)默认被拒绝** —— 它的余弦相似度与语义无关
        (实测任意两句 ≈ 0.81),用来做语义检索会把全文检索的真实命中挤掉。

        Args:
            service: 嵌入服务
            force: True 时无视合成标记(仅供测试构造检索路径)

        Returns:
            是否真的启用了语义通道
        """
        self.embedding_service = service
        if getattr(service, "is_synthetic", False) and not force:
            self.enable_semantic = False
            self.logger.warning(
                "SemanticMemoryStore",
                f"嵌入服务 {type(service).__name__} 是合成向量,"
                "已禁用语义通道(只用 FTS)。要真语义检索请配 EMBEDDING_PROVIDER=openai/local",
            )
            return False
        self.enable_semantic = True
        return True

    async def add_memory(
        self,
        content: str,
        type: str = "context",
        metadata: Optional[Dict[str, Any]] = None,
        tags: Optional[List[str]] = None,
        generate_embedding: bool = True,
        scope: str = "user",
    ) -> MemoryEntry:
        """添加记忆
        
        Args:
            content: 记忆内容
            type: 记忆类型 (failure/success/preference/context)
            metadata: 额外元数据
            tags: 标签
            generate_embedding: 是否生成向量(需要 embedding_service)
            scope: 作用域（session/user/project/global/agent）。
                **之前写路径恒为 user**，检索也一律不过滤 —— scope 是死字段
                (docs/18 F0-4)。现在写进来的就是真作用域。
        """
        embedding = None
        
        if generate_embedding and self.embedding_service:
            try:
                embedding = await self.embedding_service.embed(content)
            except Exception as e:
                self.logger.warning("SemanticMemoryStore", f"生成嵌入向量失败: {e}")
        
        return self.memory_db.add(
            type=type,
            content=content,
            metadata=metadata,
            embedding=embedding,
            tags=tags,
            scope=scope,
        )

    async def search(
        self,
        query: str,
        *,
        types: Optional[List[str]] = None,
        type: Optional[str] = None,
        limit: int = 5,
        scopes: Optional[List[str]] = None,
        min_cjk_score: Optional[float] = None,
    ) -> List[Tuple[MemoryEntry, float]]:
        """混合检索:向量通道 + 全文通道,**RRF 融合**。

        为什么用 RRF 而不是加权求和(docs/13 §2.5 ④):
        向量分是 0~1 的余弦相似度,FTS 的 BM25 是任意量纲的负值 ——
        两者相加必须先归一化,而归一化本身没有可靠依据。
        RRF 只看**名次**,天然免疫量纲问题,且无参数敏感。

        Args:
            query: 查询串
            types: 记忆类型过滤(多个)
            type: 记忆类型过滤(单个,兼容旧调用)
            limit: 返回条数
            scopes: 作用域过滤（session/user/project/global/agent）。
                不传 = 不按作用域过滤（保持旧行为）。

        Returns:
            [(MemoryEntry, rrf_score)],按分数降序
        """
        if not query or not query.strip():
            return []

        type_filter = [type] if type else (types or None)

        entries: Dict[str, MemoryEntry] = {}
        ranks: Dict[str, List[int]] = {}

        def _record(rank: int, entry: MemoryEntry) -> None:
            entries[entry.id] = entry
            ranks.setdefault(entry.id, []).append(rank)

        # ---- 通道 1:向量 ----
        if self.enable_semantic and self.embedding_service:
            try:
                query_embedding = await self.embedding_service.embed(query)
                vector_hits = self.memory_db.search_vector(
                    query_embedding=query_embedding,
                    types=type_filter,
                    scopes=scopes,
                    limit=limit * 4,
                    threshold=self.min_similarity,
                )
                for rank, (entry, _score) in enumerate(vector_hits):
                    _record(rank, entry)
            except Exception as e:
                self.logger.warning("SemanticMemoryStore", f"语义检索失败(降级 FTS): {e}")

        # ---- 通道 2:全文(FTS5,擅长英文/数字词) ----
        if self.enable_fts:
            try:
                fts_hits = self.memory_db.search_fts(
                    query=query,
                    types=type_filter,
                    scopes=scopes,
                    limit=limit * 4,
                )
                for rank, (entry, _score) in enumerate(fts_hits):
                    _record(rank, entry)
            except Exception as e:
                self.logger.warning("SemanticMemoryStore", f"全文检索失败: {e}")

        # ---- 通道 3:CJK 二元组(Python 侧) ----
        # FTS5 的 unicode61 切不开中文,这一条通道才是中文场景的主力。
        # 不能省 —— 少了它,中文查询在 FTS-only 模式下**一条都搜不到**。
        try:
            cjk_hits = self.memory_db.search_cjk(
                query=query,
                types=type_filter,
                scopes=scopes,
                limit=limit * 4,
                **({"min_score": min_cjk_score} if min_cjk_score is not None else {}),
            )
            for rank, (entry, _score) in enumerate(cjk_hits):
                _record(rank, entry)
        except Exception as e:
            self.logger.warning("SemanticMemoryStore", f"CJK 检索失败: {e}")

        # ---- RRF 融合:每命中一个通道第 r 名,加 1/(k+r) ----
        fused: List[Tuple[MemoryEntry, float]] = []
        for entry_id, rank_list in ranks.items():
            score = sum(1.0 / (RRF_K + rank + 1) for rank in rank_list)
            fused.append((entries[entry_id], score))

        fused.sort(key=lambda x: -x[1])
        return fused[:limit]

    async def search_context(
        self, query: str, *, limit: int = 3,
        scopes: Optional[List[str]] = None,
    ) -> List[str]:
        """检索与本轮相关的「执行经验」类记忆,返回可注入的文本片段。

        只取 episode / failure / context —— 用户画像是**常驻注入**的,
        走 `build_profile_block()`,不在这里按需召回(docs/13 §2.8)。
        """
        results = await self.search(
            query=query,
            types=["episode", "failure", "context"],
            limit=limit,
            scopes=scopes,
        )

        contexts = []
        for entry, _score in results:
            contexts.append(f"[相关记忆 {entry.type}] {entry.content}")

        return contexts

    async def search_preferences(self, limit: int = 5) -> List[str]:
        """获取用户偏好(画像类)"""
        recent = self.memory_db.get_recent(
            types=list(PROFILE_MEMORY_TYPES),
            limit=limit,
        )
        return [f"[{entry.type}] {entry.content}" for entry in recent]

    async def recall_recent_context(
        self, query: str, *, limit: int = 5
    ) -> str:
        """回忆最近的上下文记忆

        用于处理"上次那个项目"等指代
        """
        results = await self.search(
            query=query,
            types=["episode", "context"],
            limit=limit,
        )

        if not results:
            return ""

        context_lines = ["=== 最近的上下文 ==="]
        for entry, _score in results:
            context_lines.append(f"- {entry.content}")
            if entry.metadata:
                context_lines.append(f"  (元数据: {entry.metadata})")

        return "\n".join(context_lines)

    # ---- 用户画像(长期记忆 L2) ----

    def get_profile(
        self, limit: int = 20, types: Optional[Tuple[str, ...]] = None
    ) -> List[MemoryEntry]:
        """取画像条目(按 置信度 × 重要度 排序)

        `types` 默认取全集 —— 面板/统计要看到"你记住了我什么"。
        **注入侧**要传 `PROFILE_STANDING_TYPES`：只有偏好与雷区该常驻，
        事实类走召回（见 `recall_profile`）。
        """
        entries = self.memory_db.get_recent(
            types=list(types or PROFILE_MEMORY_TYPES),
            limit=max(limit * 2, 20),
        )
        entries.sort(
            key=lambda e: (e.confidence * 0.6 + e.importance * 0.4, e.created_at),
            reverse=True,
        )
        return entries[:limit]

    async def recall_profile(
        self,
        query: str,
        *,
        intent: str = "",
        limit: int = 2,
        types: Optional[Tuple[str, ...]] = None,
    ) -> List[Tuple[MemoryEntry, float]]:
        """按需召回画像：**只在本轮话题真的相关时才返回**。

        ## 与 `build_profile_block` 的分工

        | | 常驻块 | 本方法 |
        |---|---|---|
        | 类型 | 偏好（无条件）/ 雷区 | 其余全部（含限定型偏好） |
        | 时机 | 每轮都在 system 里 | 规划前检索一次 |
        | 未命中 | 仍然注入 | **完全不出现** |

        ## 门槛

        精度由 `RECALL_MIN_CJK_SCORE`（字符级命中比例）控制，详见那个常量的注释。
        意图是 `chitchat` 时直接跳过 —— 闲聊没有信息缺口要补。

        召回结果里**约束/偏好排在前面**：它们一旦出现就会被当成规则执行，
        排在前面能保证在 `limit` 截断时不被事实类挤掉。

        没命中 → 返回空，调用方不该往提示词里塞任何东西。
        """
        if not query or not query.strip():
            return []
        if intent in NO_RECALL_INTENTS:
            return []

        pool = types or PROFILE_MEMORY_TYPES
        try:
            hits = await self.search(
                query,
                types=list(pool),
                limit=max(limit * 4, 8),
                min_cjk_score=RECALL_MIN_CJK_SCORE,
            )
        except Exception as exc:
            self.logger.warning("SemanticMemoryStore", f"画像召回失败(忽略): {exc}")
            return []

        haystack = _norm_for_match(query)
        out: List[Tuple[MemoryEntry, float]] = []
        for entry, score in hits:
            # 已在常驻块里的条目不要重复召回 —— 同一句话注入两遍，
            # 模型会当成两条独立信息，权重被无意放大。
            if entry.type in PROFILE_STANDING_TYPES:
                applies_to = _applies_to_of(entry)
                if not applies_to:
                    continue                     # 无条件型：常驻块里已有
                if _norm_for_match(applies_to) in haystack:
                    continue                     # 限定名命中：常驻块已按 query 注入
            out.append((entry, score))
            if len(out) >= limit:
                break

        # 稳定排序：规则类优先（`sort` 是稳定的，同组内保持相关度顺序）
        out.sort(key=lambda pair: 0 if pair[0].type in PROFILE_STANDING_TYPES else 1)
        return out

    def build_profile_block(
        self,
        limit: int = 20,
        max_chars: int = PROFILE_BLOCK_MAX_CHARS,
        query: str = "",
        types: Optional[Tuple[str, ...]] = None,
    ) -> str:
        """把**常驻**画像拼成可注入提示词的文本块

        只取 `PROFILE_STANDING_TYPES`（偏好 / 雷区）—— 事实类不再无条件
        注入，改由 `recall_profile` 按需召回。原因：事实类没有"必须遵守"
        的语义，常驻只会诱导模型主动关联（问股票也扯到用户做短剧）。

        预算上限按字符数卡,超了就截断 —— 画像最多 ~400 字符,
        不跟会话内容抢 token(docs/13 §2.8 召回策略)。

        ## 为什么要按 query 过滤（2026-11-20 加）

        画像里有两种东西，混在一起注入会出事：

        - **全局的**：「我是做横屏短剧的」「不喜欢表情符号」—— 任何话题都成立
        - **限定场景的**：「在 minimax 上优先用国内站」—— 只在聊 minimax 时成立

        以前不分，全都挂在 `[用户画像](请始终遵守)` 下面。于是用户说
        「我要做电商」，助手看到一条「不要使用国际站」就把它当成了
        「这个人拒绝一切国际站」，直接否掉跨境电商的建议 —— 而用户当时
        说的只是**某个 AI 服务商**用国内站还是海外站。

        现在：限定条目只在 `query` 里出现了它的限定名时才注入，**不相关就
        完全不出现**。不出现比"出现了但标注了适用条件"更可靠 —— 模型很可能
        忽略标注。
        """
        entries = self.get_profile(
            limit=max(limit * 2, 20), types=types or PROFILE_STANDING_TYPES
        )
        if not entries:
            return ""

        label = {
            "preference": "偏好",
            "habit": "习惯",
            "method": "方法",
            "constraint": "雷区",
            "fact": "事实",
        }
        haystack = _norm_for_match(query)

        global_lines: List[str] = []
        scoped_lines: List[str] = []
        for entry in entries:
            text = f"- [{label.get(entry.type, entry.type)}] {entry.content}"
            applies_to = _applies_to_of(entry)
            if not applies_to:
                global_lines.append(text)
                continue
            # query 空 = 不知道在聊什么（澄清分支等）→ 只注入全局的
            if haystack and _norm_for_match(applies_to) in haystack:
                scoped_lines.append(text)

        # 全局的先占预算，限定的用剩下的 —— 全局那条永远该在场
        lines: List[str] = []
        used = 0
        for text in global_lines:
            if used + len(text) > max_chars:
                break
            lines.append(text)
            used += len(text) + 1

        scoped_used: List[str] = []
        for text in scoped_lines:
            if used + len(text) > max_chars:
                break
            scoped_used.append(text)
            used += len(text) + 1

        if not lines and not scoped_used:
            return ""

        # 标题必须写清"这是历史事实，不是本轮任务"。
        #
        # 实机（2026-12-02）：画像里存着「用户做横屏短剧 / 单集约 90 秒 / 想做电商」，
        # 用户在一个**代码工程**里说了一句「先不用加入场景」，agent 立刻接到
        # 「剧本 / 分镜 / 90 秒单集」—— 那个工程里根本没有"场景"这个概念。
        # 原因就是标题只写了「长期记忆」，模型把它当成了当前上下文。
        #
        # 注意：`lines` 为空时**不输出标题**。否则会出现"[用户画像]"下面
        # 空无一物、紧跟一句"以上只在与本轮请求相关时才用"——"以上"没有指代对象。
        out: List[str] = []
        if lines:
            out.append("[用户画像](关于这个人的长期事实，**不是本轮任务**)")
            out.extend(lines)
            out.append(
                "（以上只在与本轮请求相关时才用；不要把它们当成用户现在正在做的事，"
                "也不要据此替换用户这轮说的领域。）"
            )
        if scoped_used:
            # 单独起一个小标题：这批只在当前话题下成立，别推广
            out.append("[当前话题相关](只在本话题成立，不要推广到其他场景)")
            out.extend(scoped_used)
        return "\n".join(out)

    def add_sync(
        self,
        content: str,
        type: str = "context",
        metadata: Optional[Dict[str, Any]] = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> MemoryEntry:
        """同步添加记忆(不生成向量)"""
        return self.memory_db.add(
            type=type,
            content=content,
            metadata=metadata,
            tags=tags,
            embedding=None,
            **kwargs,
        )

    def get_recent(
        self,
        type: Optional[str] = None,
        limit: int = 20,
        types: Optional[List[str]] = None,
    ) -> List[MemoryEntry]:
        """获取最近的记忆"""
        return self.memory_db.get_recent(
            type=type, limit=limit, types=types
        )

    def delete(self, id: str) -> bool:
        """硬删除记忆(连带清索引)"""
        return self.memory_db.delete(id)

    def forget(self, id: str) -> bool:
        """「忘掉这件事」:软删除 + 同步清索引(删除后不再被召回)"""
        return self.memory_db.soft_delete(id)

    def cleanup(self, days: int = 90) -> int:
        """清理过期记忆(画像类不参与清理)"""
        return self.memory_db.cleanup_old(days=days)

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        db_stats = self.memory_db.get_stats()
        return {
            **db_stats,
            "semantic_enabled": self.enable_semantic and self.embedding_service is not None,
            "fts_enabled": self.enable_fts,
        }


# ---- 全局单例 ----
_semantic_memory: Optional[SemanticMemoryStore] = None
_getter_lock = threading.Lock()


def get_semantic_memory() -> SemanticMemoryStore:
    """获取 SemanticMemoryStore 全局实例"""
    global _semantic_memory
    if _semantic_memory is None:
        with _getter_lock:
            if _semantic_memory is None:
                _semantic_memory = SemanticMemoryStore()
    return _semantic_memory


def reset_semantic_memory() -> None:
    """重置全局实例"""
    global _semantic_memory
    _semantic_memory = None
