"""唯一启动入口：组合 api 与 infra，交给 uvicorn。"""
from __future__ import annotations


def main() -> None:
    import os

    import uvicorn

    from llm_chat_skill.api.app import app

    uvicorn.run(app, host=os.getenv("LLM_CHAT_BIND_HOST", "127.0.0.1"), port=8000)


if __name__ == "__main__":
    main()
