"""路径锚点契约：数据目录必须来自 infra.paths，不再依赖 __file__ 的层数。"""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_repo_root_has_markers():
    from llm_chat_skill.infra.paths import REPO_ROOT

    assert (REPO_ROOT / "pyproject.toml").exists()
    assert REPO_ROOT == ROOT


def test_memory_dir_uses_configured_data_root_or_repo_default():
    from llm_chat_skill.infra.paths import MEMORY_DIR, REPO_ROOT

    configured = os.environ.get("LLM_CHAT_SKILL_DATA_DIR")
    assert MEMORY_DIR == (Path(configured).resolve() if configured else REPO_ROOT) / "memory"


def test_no_raw_data_path_anchors():
    """除 infra/paths.py 外，业务代码不得再写 `parent.parent / "memory"` 之类。"""
    pattern = re.compile(r'parent\.parent\s*/\s*["\'](memory|soul|\.env)')
    # 也拦截 `parents[N] / "memory"` 写法
    pattern_idx = re.compile(r'parents\[\d+\]\s*/\s*["\'](memory|soul|\.env)')
    allowed = {ROOT / "src" / "llm_chat_skill" / "infra" / "paths.py"}
    hits = []
    for sub in ("api", "core", "agents", "tools", "skills", "infra"):
        for path in (ROOT / "src" / "llm_chat_skill" / sub).rglob("*.py"):
            if path in allowed or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if pattern.search(text) or pattern_idx.search(text):
                hits.append(str(path.relative_to(ROOT)))
    assert not hits, f"仍有直接写死数据路径锚点的文件（改用 infra.paths）: {hits}"
