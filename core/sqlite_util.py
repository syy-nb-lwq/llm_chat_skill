"""兼容 shim：实现已迁到 infra.db.pool。

保留本模块是因为测试通过 `monkeypatch.setattr(core.sqlite_util, "connect", ...)`
替换连接工厂；store 层继续以 `sqlite_util.connect(...)` 属性调用，
patch 本模块的属性仍然生效。新代码请直接写 `from infra.db import pool`。
"""
from __future__ import annotations

from infra.db.pool import BUSY_TIMEOUT_MS, connect

__all__ = ["BUSY_TIMEOUT_MS", "connect"]
