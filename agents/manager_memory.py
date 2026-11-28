"""Manager 的记忆/画像辅助方法（自 `agents/manager.py` 拆出）。

`_enrich_with_hints` 负责把历史经验拼进规划输入；`profile_block` 是画像
常驻注入的兼容入口；`_search_session_history` 只对付指代型提问。

`ManagerAgent` 通过 mixin 继承这些方法，对外公共 API 完全不变。
"""
from typing import List

from agents.manager_shared import _has_referential_marker
from core.exception_policy import downgrade


class ManagerMemoryMixin:
    """规划前的记忆召回与用户画像读取。"""

    async def _enrich_with_hints(
        self, user_input: str, session_id: str = ""
    ) -> str:
        """读取历史教训 hints,拼到 user_input 前面

        优先使用语义记忆,回退到普通记忆。
        另外:指代型提问("上次那个方案…")会检索**本会话历史**,
        让"回来继续问答"真正可用。
        """
        hints: List[str] = []

        # 尝试语义记忆(执行经验类);画像走常驻注入,不在这里按需召回
        if self.semantic_memory:
            try:
                results = await self.semantic_memory.search_context(
                    user_input, limit=3
                )
                hints.extend(results)
            except Exception as exc:
                downgrade(exc, where='agents/manager_memory.py')
        # 回退到普通记忆
        if not hints:
            hints = self.memory_store.get_skill_hints(user_input)

        # 会话内检索(短期记忆):只对指代型提问触发,避免噪声
        session_hints = self._search_session_history(user_input, session_id)
        hints.extend(session_hints)

        if not hints:
            return user_input

        hints_text = "\n".join(f"- {h}" for h in hints)
        return f"{user_input}\n\n[历史经验提示]:\n{hints_text}"

    def profile_block(self) -> str:
        """取用户画像文本块(长期记忆常驻注入)。

        **只是兼容转发** —— 画像的唯一读入口是 `core/memorykit/long_term.py`,
        主链已经直接走那里。保留这个方法是为了不打断既有调用方，
        不要再在它里面加逻辑（否则又多一条读路径）。
        """
        try:
            from core.memorykit import get_memory

            return get_memory().long_term.profile_block()
        except Exception as exc:
            self.logger.warning("Manager", f"读取用户画像失败: {exc}")
            return ""

    #: 兼容旧调用名
    def _build_profile_block(self) -> str:
        return self.profile_block()

    @staticmethod
    def _search_session_history(
        user_input: str, session_id: str
    ) -> List[str]:
        """在当前会话历史里检索与本轮相关的片段。

        触发条件:输入含指代词(上次/之前/刚才/那个…)。命中才返回,否则不打扰。
        """
        if not session_id or not _has_referential_marker(user_input):
            return []
        try:
            from core.session_memory import get_session_memory_store

            store = get_session_memory_store()
            hits = store.search(session_id, user_input, limit=3)
        except Exception:
            return []
        out: List[str] = []
        for msg in hits:
            content = (msg.content or "").strip()
            if not content:
                continue
            if len(content) > 300:
                content = content[:300] + "..."
            who = "用户" if msg.role == "user" else "助手"
            out.append(f"[本次会话历史] {who}: {content}")
        return out
