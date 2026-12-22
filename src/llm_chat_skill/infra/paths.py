"""仓库根与数据目录的唯一锚点。

此前 25 个文件各自写 `Path(__file__).parent.parent / "memory" / ...`。
Phase 4 把代码挪进 `src/llm_chat_skill/` 后 `parent.parent` 会从仓库根变成 `src/`，
所有数据路径会静默指到错误目录。改成"向上找 pyproject.toml / .git"后，
源码在哪一层都不影响解析结果（Docker 镜像里 .git 被 .dockerignore 排除，
但 pyproject.toml 会随 `COPY . .` 进镜像，所以两个标记都认）。
"""
from __future__ import annotations

import os
from pathlib import Path

_MARKERS = ("pyproject.toml", ".git")


def find_repo_root(start: Path | None = None) -> Path:
    """从 `start`（默认本文件）向上找带 pyproject.toml / .git 的目录。"""
    cur = (start or Path(__file__)).resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if any((candidate / marker).exists() for marker in _MARKERS):
            return candidate
    return cur


REPO_ROOT: Path = find_repo_root()

#: 数据根：默认仓库根；可用环境变量挪走（测试 / 多实例隔离）
DATA_ROOT: Path = Path(os.environ.get("LLM_CHAT_SKILL_DATA_DIR") or REPO_ROOT).resolve()
MEMORY_DIR: Path = DATA_ROOT / "memory"
SOUL_PATH: Path = DATA_ROOT / "soul" / "SOUL.md"
