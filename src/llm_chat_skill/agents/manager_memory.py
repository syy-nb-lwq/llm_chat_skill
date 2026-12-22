"""Manager 的记忆/画像辅助方法（自 `agents/manager.py` 拆出）。

`_enrich_with_hints` 负责把历史经验拼进规划输入；`profile_block` 是画像
常驻注入的兼容入口；`_search_session_history` 只对付指代型提问。

`ManagerAgent` 通过 mixin 继承这些方法，对外公共 API 完全不变。
"""
from typing import List

from llm_chat_skill.agents.manager_shared import _has_referential_marker
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.core.memory.profile_selfquery import is_profile_selfquery


class ManagerMemoryMixin:
    """规划前的记忆召回与用户画像读取。"""

    async def _enrich_with_hints(
        self, user_input: str, session_id: str = "", intent: str = ""
    ) -> str:
        """读取历史教训 hints 与**相关画像**，拼到规划输入里

        优先使用语义记忆,回退到普通记忆。
        另外:指代型提问("上次那个方案…")会检索**本会话历史**,
        让"回来继续问答"真正可用。

        `intent` 传 L1 的判定结果：闲聊没有信息缺口要补，不做画像召回。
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

        # 画像**按需召回**：命中才出现，没命中一个字都不加。
        # 常驻块里只有偏好与雷区；事实类（"用户是做短剧的"）走这里 ——
        # 它一旦常驻，问天气都会被扯到短剧上。
        #
        # 例外：**自述型提问**（"你记得我什么"）要的是枚举，不是检索 ——
        # 这类问句与画像零字面重合，走召回必然是空。改列全量清单，
        # 并跳过召回，否则同一批条目会被注入两遍（权重被无意放大）。
        list_block = ""
        profile_hints: List[str] = []
        if is_profile_selfquery(user_input):
            list_block = self._profile_selfquery_block(user_input)
        else:
            profile_hints = await self._recall_profile_hints(user_input, intent=intent)

        if not hints and not profile_hints and not list_block:
            return user_input

        blocks = [user_input]
        if hints:
            hints_text = "\n".join(f"- {h}" for h in hints)
            blocks.append(f"[历史经验提示]:\n{hints_text}")
        if profile_hints:
            profile_text = "\n".join(f"- {h}" for h in profile_hints)
            blocks.append(
                "[相关画像（只在确实与本轮任务相关时参考，不要主动引申）]:\n"
                f"{profile_text}"
            )
        if list_block:
            blocks.append(list_block)
        return "\n\n".join(blocks)

    def _profile_selfquery_block(self, user_input: str) -> str:
        """自述型提问 → 全量画像清单；失败返回空（不影响规划）。"""
        try:
            from llm_chat_skill.core.memory.memorykit import get_memory

            from llm_chat_skill.core.memory.profile_selfquery import selfquery_block

            return selfquery_block(user_input, get_memory().long_term)
        except Exception as exc:
            downgrade(exc, where='agents/manager_memory.py')
            return ""

    async def _recall_profile_hints(
        self, user_input: str, *, intent: str = ""
    ) -> List[str]:
        """召回与本轮相关的画像片段；失败一律返回空（不影响规划）。"""
        try:
            from llm_chat_skill.core.memory.memorykit import get_memory

            hits = await get_memory().long_term.recall(
                user_input, intent=intent, limit=2
            )
        except Exception as exc:
            downgrade(exc, where='agents/manager_memory.py')
            return []
        out: List[str] = []
        for entry in hits or []:
            # recall 返回 (entry, score) 或 entry —— 两种都兼容
            item = entry[0] if isinstance(entry, tuple) else entry
            content = str(getattr(item, "content", "") or "").strip()
            if not content:
                continue
            kind = str(getattr(item, "type", "") or "").strip()
            out.append(f"[{kind}] {content}" if kind else content)
        return out

    def profile_block(self) -> str:
        """取用户画像文本块(长期记忆常驻注入)。

        **只是兼容转发** —— 画像的唯一读入口是 `core/memorykit/long_term.py`,
        主链已经直接走那里。保留这个方法是为了不打断既有调用方，
        不要再在它里面加逻辑（否则又多一条读路径）。
        """
        try:
            from llm_chat_skill.core.memory.memorykit import get_memory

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
            from llm_chat_skill.core.memory.session_memory import get_session_memory_store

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
