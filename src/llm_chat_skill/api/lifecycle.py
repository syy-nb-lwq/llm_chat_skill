"""应用启动/关闭编排（组合根）：配置校验、Provider、ToolHub、自演化循环、长期记忆。

HTTP 层（api/app.py）只通过 lifespan 调用这里的 `startup(app)` / `shutdown(app)`。
原先是 backend/main.py 里的 `@app.on_event("startup"/"shutdown")`。

**WebSocket 订阅注册不在这里做**：`register_handlers()` 由 api/app.py 的 lifespan
调用。这里也调一次的话，总共注册两条 ALL_TOPICS 订阅 → 同一个 chat 会被
dispatcher 处理两遍 → 用户问一句收到两份不同的回答（2026-12-22 实测）。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from llm_chat_skill.core.runtime.session import sessions
from llm_chat_skill.infra.config import ConfigError, config
from llm_chat_skill.infra.logger import get_logger

logger = get_logger()


async def _gc_loop():
    while True:
        await asyncio.sleep(60)
        await sessions.gc()


async def start_reflect_loop(app) -> bool:
    from llm_chat_skill.core.runtime.reflect import SelfReflectLoop

    if getattr(app.state, "reflect_loop", None) is None:
        app.state.reflect_loop = SelfReflectLoop()
    await app.state.reflect_loop.start()
    return True


async def stop_reflect_loop(app):
    reflect_loop = getattr(app.state, "reflect_loop", None)
    if reflect_loop is not None:
        await reflect_loop.stop()
        app.state.reflect_loop = None


async def startup(app):
    try:
        config.validate()
    except ConfigError as exc:
        logger.error("startup", f"config validation failed: {exc}")
        raise

    sessions.ttl_s = int(config.session_ttl_s)

    from llm_chat_skill.infra.providers.registry import init_providers_from_config

    init_providers_from_config()

    app.state.gc_task = asyncio.create_task(_gc_loop())
    app.state.reflect_loop = None

    from llm_chat_skill.tools.hub import get_tool_hub
    from llm_chat_skill.tools.sources.python_source import create_python_source

    hub = get_tool_hub()
    try:
        hub.register_source(
            create_python_source(
                name="builtin",
                directories=[str(Path(__file__).resolve().parent.parent / "tools")],
            )
        )
    except ValueError:
        pass

    # MCP 工具源(可选):配了 MCP_SERVERS 才会启用。
    # 每个服务器独立注册 —— 一个连不上不影响其它,也不影响启动。
    _register_mcp_sources(hub)

    try:
        await hub.connect_all()
        logger.info("startup", f"tool hub initialized with {len(hub.names())} tools")
    except Exception as exc:
        logger.warning("startup", f"tool hub connect failed: {exc}")

    # 恢复 agent 自己造过的工具 —— 否则每次重启它就"忘掉"学会的能力，
    # "能力自增长"就是假的。
    try:
        from llm_chat_skill.tools.proposal import restore_published

        restored = restore_published(hub)
        if restored:
            logger.info(
                "startup",
                f"restored {restored} agent-created tools "
                f"(total {len(hub.names())})",
            )
    except Exception as exc:
        logger.warning("startup", f"restore agent tools failed: {exc}")

    if config.self_evolution_enabled:
        try:
            await start_reflect_loop(app)
            logger.info("startup", "self reflection loop started")
        except Exception as exc:
            logger.warning("startup", f"self reflection loop start failed: {exc}")

    _init_long_term_memory()


def _register_mcp_sources(hub) -> int:
    """注册 MCP 工具源(可选)。返回成功注册的服务器数。

    设计要点:
    - **一个服务器挂掉不影响其它** —— 逐个 try,失败只记日志
    - **也不影响启动** —— MCP 全部连不上,agent 照常跑(只是少了那些工具)
    - **不静默**:连上了多少、失败多少,都进日志,`/api/health` 也能看到

    安全提醒:MCP 服务器是第三方进程(`npx`/`uvx` 拉的),等于引入了
    第三方代码执行面。**只应由管理员配置**,不要让终端用户自助添加。
    """
    if not config.mcp_enabled:
        return 0

    from llm_chat_skill.tools.sources.mcp_source import MCPSource, parse_mcp_servers

    try:
        sources = parse_mcp_servers(config.mcp_servers)
    except Exception as exc:
        logger.warning("startup", f"解析 MCP_SERVERS 失败,已跳过 MCP: {exc}")
        return 0

    if not sources:
        return 0

    registered = 0
    for src in sources:
        try:
            hub.register_source(MCPSource(src))
            registered += 1
        except ValueError:
            # 同名已注册 —— 跳过,不报错
            continue
        except Exception as exc:
            logger.warning("startup", f"注册 MCP 服务器 {src.name} 失败: {exc}")

    logger.info("startup", f"已注册 {registered}/{len(sources)} 个 MCP 服务器")
    return registered


def _init_long_term_memory() -> None:
    """初始化长期记忆(用户画像)的 embedding 并绑定到存储。

    不接线的话 `SemanticMemoryStore.embedding_service` 恒为 None,
    向量检索整条路径是死的(docs/13 §1.2 R3)。

    **但"接线"不等于"该用"**:`EMBEDDING_PROVIDER` 留空时只做 FTS 检索,
    这样反而比接一个随机向量服务准确 —— 详见 `infra/embedding.py` 里
    `is_synthetic` 的说明。失败一律降级为 FTS-only。
    """
    if not config.semantic_memory_enabled:
        logger.info("startup", "semantic memory disabled, skip embedding init")
        return

    provider = (config.embedding_provider or "").strip()
    if not provider:
        logger.info(
            "startup",
            "未配置 EMBEDDING_PROVIDER:长期记忆只用 FTS + 常驻注入"
            "(要语义检索请配 openai/local)",
        )
        return

    try:
        from llm_chat_skill.core.memory.semantic_memory import get_semantic_memory
        from llm_chat_skill.infra.embedding import init_embedding_service

        api_key = config.embedding_api_key or config.openai_api_key
        base_url = config.embedding_base_url or config.openai_base_url
        service = init_embedding_service(
            provider=provider,
            api_key=api_key,
            base_url=base_url,
            model=config.embedding_model,
            dimension=config.embedding_dimension,
        )
        store = get_semantic_memory()
        store.min_similarity = float(config.embedding_min_similarity)
        enabled = store.set_embedding_service(service)
        logger.info(
            "startup",
            f"embedding 已初始化: provider={provider}, 语义通道={'开' if enabled else '关(降级 FTS)'}",
        )
    except Exception as exc:
        logger.warning("startup", f"embedding 初始化失败(降级 FTS-only): {exc}")


async def shutdown(app):
    gc_task = getattr(app.state, "gc_task", None)
    if gc_task is not None:
        gc_task.cancel()
        try:
            await gc_task
        except asyncio.CancelledError:
            pass

    await sessions.close_all()
    await stop_reflect_loop(app)

    from llm_chat_skill.tools.hub import get_tool_hub

    try:
        await get_tool_hub().disconnect_all()
    except Exception as exc:
        logger.warning("shutdown", f"tool hub shutdown failed: {exc}")
