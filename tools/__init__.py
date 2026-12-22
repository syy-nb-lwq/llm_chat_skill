"""工具层"""
from .base import Tool, ToolResult, ToolSchema, ToolParam
from .hub import ToolHub, ToolInfo, get_tool_hub
from .weather import WeatherTool
from .search import SearchTool

# 导出工具源
from .sources import SourceType, ToolSource

# 导入 builtin 只为触发它向 hub 登记 bootstrap（内置工具仍然由 get_tool_hub() 自动注册）。
from . import builtin as _builtin  # noqa: F401

__all__ = [
    "Tool", "ToolResult", "ToolSchema", "ToolParam",
    "WeatherTool", "SearchTool",
    "ToolHub", "ToolInfo", "get_tool_hub",
    "SourceType", "ToolSource",
]
