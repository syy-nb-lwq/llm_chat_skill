"""FastAPI 应用工厂。

启动/关闭编排在 api/lifecycle.py（组合根本身也在本目录），HTTP 层只负责
路由注册与中间件；WebSocket 端点挂在 api/websocket.py。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from llm_chat_skill.api import lifecycle, websocket
from llm_chat_skill.api.middleware.origin_guard import allowed_origins
from llm_chat_skill.api.routes import (
    artifacts,
    health,
    memories,
    reflections,
    sessions,
    skills,
    tools,
    traces,
)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    await lifecycle.startup(app)
    await websocket.register_handlers()
    try:
        yield
    finally:
        await lifecycle.shutdown(app)


def create_app() -> FastAPI:
    app = FastAPI(title="Skill Agent API", lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        # 本地单用户没有 cookie/token 鉴权，用不到凭证模式；
        # `allow_origins=["*"]` 与 `allow_credentials=True` 本身也是无效组合，
        # 浏览器会直接拒绝带凭证的响应。
        # origin 白名单见 api/middleware/origin_guard.py（局域网访问要把自己前端的
        # 地址写进 CORS_ALLOWED_ORIGINS）。
        allow_origins=allowed_origins(),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    for module in (health, sessions, traces, memories, reflections, skills, tools, artifacts):
        app.include_router(module.router)
    app.include_router(websocket.router)
    return app


app = create_app()
