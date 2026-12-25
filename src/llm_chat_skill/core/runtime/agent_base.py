"""BaseAgent - 所有 Agent 的基类,统一 LLM 调用"""
import asyncio
import json
import re
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional

from llm_chat_skill.infra.llm import get_llm_client
from llm_chat_skill.infra.token_usage import tracking_usage
from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.core.policy.exception_policy import downgrade


def _try_validate_schema(obj: Any, schema: Dict) -> Optional[str]:
    """用 jsonschema 严格校验对象,返回错误信息;通过则返回 None。

    优先 jsonschema(精确),失败回退到简化检查(类型 + required + enum + 嵌套 dict.key)。
    这样即使 jsonschema 包缺失也能保持向后兼容,但行为更宽松。
    """
    # 1. 优先用 jsonschema(已加入 requirements)
    try:
        import jsonschema
        try:
            jsonschema.validate(obj, schema)
            return None
        except jsonschema.ValidationError as e:
            return str(e.message)
    except ImportError:
        pass

    # 2. 回退:简化校验(原行为)
    if not isinstance(obj, dict):
        return "object expected"

    required = schema.get("required", [])
    for key in required:
        # 支持点号路径 "a.b.c"
        parts = key.split(".")
        cur: Any = obj
        for p in parts:
            if not isinstance(cur, dict) or p not in cur:
                return f"missing required: {key}"
            cur = cur[p]

    props = schema.get("properties", {})
    for k, spec in props.items():
        if k not in obj:
            continue
        v = obj[k]
        # enum
        if "enum" in spec and v not in spec["enum"]:
            return f"{k} not in enum {spec['enum']}"
        # type
        expected = spec.get("type")
        if expected:
            tmap = {
                "string": str, "number": (int, float), "integer": int,
                "boolean": bool, "object": dict, "array": list,
            }
            py_type = tmap.get(expected)
            if py_type and not isinstance(v, py_type):
                # number 允许 int 兼容 float
                if expected == "number" and isinstance(v, bool):
                    return f"{k} should be {expected}"
                if not (expected == "number" and isinstance(v, int)):
                    return f"{k} type mismatch: expected {expected}"
        # items (数组内类型)
        if expected == "array" and "items" in spec and isinstance(v, list):
            item_spec = spec["items"]
            for i, item in enumerate(v):
                # 嵌套 object 校验
                if item_spec.get("type") == "object":
                    err = _try_validate_schema(item, item_spec)
                    if err:
                        return f"{k}[{i}].{err}"
                else:
                    if "enum" in item_spec and item not in item_spec["enum"]:
                        return f"{k}[{i}] not in enum"
    return None


# Feature Flag
def _soul_enabled() -> bool:
    try:
        from llm_chat_skill.infra.config import config
        return bool(getattr(config, 'soul_enabled', False))
    except Exception:
        return False


class BaseAgent(ABC):
    """所有 Agent 的基类"""

    name: str = "BaseAgent"

    def __init__(self):
        self.llm = get_llm_client()
        self.logger = get_logger()
        self._soul_loader = None

    @property
    def soul_loader(self):
        """延迟获取 SoulLoader"""
        if self._soul_loader is None and _soul_enabled():
            try:
                from llm_chat_skill.core.runtime.soul import get_soul_loader
                self._soul_loader = get_soul_loader()
            except Exception as exc:
                downgrade(exc, where='core/agent_base.py')
        return self._soul_loader

    def get_soul_prompt(self) -> str:
        """获取 Soul system prompt"""
        loader = self.soul_loader
        if loader is None:
            return ""
        try:
            soul = loader.load()
            return soul.to_system_prompt()
        except Exception:
            return ""

    @abstractmethod
    def system_prompt(self) -> str: ...

    async def think(
        self,
        user_prompt: str,
        *,
        output_schema: Optional[Dict] = None,
        temperature: Optional[float] = None,
        retries: int = 3,
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Any:
        """单轮 LLM 调用"""
        messages = self._build_messages(user_prompt, images=images)
        last_err = None
        for attempt in range(1, retries + 1):
            self.logger.info(self.name, f"LLM 请求 (尝试 {attempt}/{retries})")
            try:
                raw = await self.llm.chat_with_retry(messages, temperature=temperature)
            except Exception as e:
                last_err = str(e)
                self.logger.error(self.name, f"LLM 调用失败: {e}")
                if attempt >= retries:
                    raise
                continue

            self.logger.info(self.name, f"LLM 响应: {raw[:100]}...")
            if output_schema is None:
                return raw
            parsed = _try_parse_json(raw, output_schema)
            if parsed is not None:
                return parsed
            last_err = "JSON 解析失败"
            self.logger.warning(self.name, f"{last_err},重试 ({attempt}/{retries})")
        raise ValueError(f"{self.name}: 重试 {retries} 次仍无法产出符合 schema 的输出: {last_err}")

    def _build_messages(
        self, user_prompt: str, *, images: Optional[List[Dict[str, Any]]] = None
    ) -> List[Dict[str, Any]]:
        """system(+soul) + user。流式与非流式共用，保证两条路径喂的是同一份提示词。

        `images` 非空时，user 消息的 content 变成 **OpenAI 兼容的 content 数组**
        （text 段 + image_url 段）—— 这就是"模型能看图"的全部改动。
        没有图时仍是普通字符串，行为与以前完全一样。
        """
        messages: List[Dict[str, Any]] = []

        # 添加 Soul prompt (如果启用)
        soul_prompt = self.get_soul_prompt()
        if soul_prompt:
            messages.append({"role": "system", "content": soul_prompt})

        # 添加 Agent 自己的 system prompt
        system = self.system_prompt()
        if system:
            if messages and messages[0]["role"] == "system":
                # 合并 Soul 和 system prompt
                messages[0]["content"] = messages[0]["content"] + "\n\n" + system
            else:
                messages.append({"role": "system", "content": system})

        if images:
            from llm_chat_skill.core.runtime.image_payload import build_content_parts

            messages.append({"role": "user", "content": build_content_parts(user_prompt, images)})
        else:
            messages.append({"role": "user", "content": user_prompt})
        return messages

    async def think_json(
        self,
        user_prompt: str,
        schema: Dict,
        *,
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict:
        return await self.think(user_prompt, output_schema=schema, images=images)

    async def think_json_stream(
        self,
        user_prompt: str,
        schema: Dict,
        *,
        on_task: Optional[Callable[[Dict], None]] = None,
        images: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict:
        """流式版的 `think_json`：**边生成边解析**。

        比非流式强在两点（见 `core/stream_json.py` 的模块说明）：

        1. 根对象一闭合就停止解析，计量时短暂等候用量尾帧；
        2. JSON 尾部被截断时，把已经闭合的 tool_task 捞回来照常执行，
           而不是整段判失败再来一次（重试一次 ≈ 8s，p90 的主因）。

        `on_task` 每拿到一个**完整**的任务对象就回调一次 —— 现在只用于
        观测/日志，也为将来的"先到的任务先执行"留了口子。
        """
        from llm_chat_skill.core.runtime.stream_json import JsonStreamParser

        messages = self._build_messages(user_prompt, images=images)
        parser = JsonStreamParser()
        self.logger.info(self.name, "LLM 请求 (流式)")
        stream = await self.llm.chat(messages, stream=True)
        chunks = 0
        try:
            async for delta in stream:
                if not delta:
                    continue
                chunks += 1
                parser.feed(delta)
                if on_task is not None:
                    for task in parser.new_tasks():
                        try:
                            on_task(task)
                        except Exception as exc:
                            downgrade(exc, where="core/agent_base.py::on_task")
                if parser.done:
                    if tracking_usage():
                        # 模型可能在 JSON 之后才发送 usage。只消费有限尾帧，不再解析或触发工具。
                        async def drain_usage():
                            for _ in range(16):
                                if await anext(stream, None) is None:
                                    return

                        try:
                            await asyncio.wait_for(drain_usage(), timeout=1.0)
                        except (TimeoutError, asyncio.TimeoutError, OSError, RuntimeError) as exc:
                            downgrade(exc, where="agent_base.stream_usage")
                    break
        finally:
            # 提前 break 时把上游生成器关掉，否则连接与任务会挂着
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception as exc:
                    downgrade(exc, where="core/agent_base.py::aclose")

        obj = parser.result()
        if obj is not None and _validate_against(obj, schema):
            return obj

        salvaged = parser.salvage()
        if salvaged is not None and _validate_against(salvaged, schema):
            self.logger.warning(
                self.name,
                f"规划 JSON 不完整，已抢救出 {len(salvaged.get('tool_tasks') or [])} 个完整任务"
                f"（共收到 {chunks} 片）",
            )
            return salvaged

        raise ValueError(f"{self.name}: 流式输出无法解析为符合 schema 的结果")


_JSON_RE = re.compile(r"\{[\s\S]*\}")


def _passes_schema(obj: Any, schema: Optional[Dict]) -> bool:
    """schema 的**宽松**校验：required 键 + 顶层 enum。

    与非流式路径（`_try_parse_json`）保持同一口径 —— 两条路径对"这份计划
    能不能用"的判断必须一致，否则会出现"流式能过、普通调用不能过"的怪事。
    """
    if schema is None:
        return True
    if not isinstance(obj, dict):
        return False
    required = schema.get("required", [])
    if not all(_has_key(obj, k) for k in required):
        return False
    props = schema.get("properties", {})
    for k, spec in props.items():
        if k not in obj:
            continue
        if "enum" in spec and obj[k] not in spec["enum"]:
            return False
    return True


def _validate_against(obj: Any, schema: Optional[Dict]) -> bool:
    """流式路径用：对象是否可用于后续解析。"""
    return _passes_schema(obj, schema)


def _try_parse_json(raw: str, schema: Optional[Dict]) -> Optional[Dict]:
    """尝试提取 JSON 并(可选)按 schema 校验"""
    if not raw:
        return None
    m = _JSON_RE.search(raw)
    if not m:
        return None
    try:
        obj = json.loads(m.group())
    except Exception:
        return None
    if not _passes_schema(obj, schema):
        return None
    return obj


def _has_key(obj: Any, dotted_key: str) -> bool:
    cur = obj
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True
