"""工具层"""
from .base import Tool, ToolResult, ToolSchema, ToolParam, ToolRegistry, register_registry_bootstrap
from .hub import ToolHub, ToolInfo, get_tool_hub
from .weather import WeatherTool
from .search import SearchTool

# 导出工具源
from .sources import SourceType, ToolSource

# 导入 builtin 只为触发它向 hub 登记 bootstrap（内置工具仍然由 get_tool_hub() 自动注册）。
from . import builtin as _builtin  # noqa: F401


def _register_builtin_tools(reg: ToolRegistry) -> None:
    """向注册表登记内置工具（由 tools/base.py 的 bootstrap 机制回调）。"""
    reg.register(WeatherTool())
    reg.register(SearchTool())


# 注册表 bootstrap：`tools/base.py` 不 import 具体工具（否则 base↔weather/search 成环）。
register_registry_bootstrap(_register_builtin_tools)

__all__ = [
    "Tool", "ToolResult", "ToolSchema", "ToolParam",
    "WeatherTool", "SearchTool",
    "ToolHub", "ToolInfo", "get_tool_hub",
    "SourceType", "ToolSource",
]
