"""唯一启动入口：组合 api 与 infra，交给 uvicorn。"""
from __future__ import annotations


def main() -> None:
    import uvicorn

    from llm_chat_skill.api.app import app

    uvicorn.run(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
