"""模块边界的 pytest 入口 —— 与 CI 的 check_import_boundaries.py 同源。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import check_import_boundaries
    finally:
        sys.path.pop(0)
    return check_import_boundaries


def test_no_new_boundary_violations():
    mod = _load()
    current = mod.scan()
    baseline = mod.load_baseline()
    added = {k: sorted(set(current[k]) - set(baseline[k])) for k in mod.KEYS}
    assert not any(added.values()), (
        "出现新的跨层依赖或循环依赖；有意改善后请运行 "
        "`python scripts/check_import_boundaries.py --update`：\n" + repr(added)
    )


def test_baseline_is_empty():
    """循环依赖 / 跨层反向依赖已清零，基线不得再回填。

    Phase 3 结束后三项基线均为空（见
    docs/superpowers/plans/2026-12-22-architecture-restructure.md）：
    出现新项要改代码，而不是把基线调大。
    """
    mod = _load()
    baseline = mod.load_baseline()
    filled = {k: baseline[k] for k in mod.KEYS if baseline[k]}
    assert not filled, f"边界基线应为空，但仍有存量项：{filled!r}"
