"""内置工具注册（自 `tools/hub.py` 拆出，A4 结构拆分）。

`ensure_builtin_tools(hub)` 负责把内置工具注册进给定 hub：

- **按名字幂等**：已注册的跳过，不重复注册；
- **部分失败可重试**：任何一处失败就返回 False，调用方保持"未完成"，
  下次调用还会再试一遍（已注册的按名字跳过）。

`tools/hub.py` 里的 `_builtin_tools_added` 仍然由调用方维护 ——
测试会直接 monkeypatch 该标志来跳过注册。
"""
from typing import TYPE_CHECKING

from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.tools.hub import register_hub_bootstrap

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from llm_chat_skill.tools.hub import ToolHub


def ensure_builtin_tools(hub: "ToolHub") -> bool:
    """把内置工具注册进 hub。返回是否**全部**注册成功。"""
    # 每个工具独立注册、按名字幂等：部分失败后重试能补齐。
    #
    # `ok` 记录是否**全部**成功：只要有一处失败就保持"未完成"，
    # 下次调用还会再试一遍（已注册的按名字跳过，不会重复注册）。
    ok = True

    def _register_if_absent(inst):
        nonlocal ok
        try:
            if inst.name not in hub._tools:
                hub.register_python_tool(inst)
        except Exception as exc:
            ok = False
            downgrade(exc, where=f'tools/builtin.py:register {type(inst).__name__}')

    try:
        from llm_chat_skill.tools.search import SearchTool
        from llm_chat_skill.tools.weather import WeatherTool
        from llm_chat_skill.tools.web_fetch import WebFetchTool

        _register_if_absent(WeatherTool())
        _register_if_absent(SearchTool())
        _register_if_absent(WebFetchTool())
    except Exception as exc:
        ok = False
        downgrade(exc, where='tools/builtin.py')
    # 代码执行/脚本工具 —— 受 CODE_EXEC_ENABLED 控制。
    # 这是**安全开关**:执行的是 LLM 生成的代码,对外服务前应当关掉
    # 或换成容器隔离(见 tools/python_exec.py 顶部的安全模型说明)。
    try:
        from llm_chat_skill.infra.config import config

        if config.code_exec_enabled:
            from llm_chat_skill.tools.python_exec import PythonExecTool
            from llm_chat_skill.tools.script_writer import ListScriptsTool, WriteScriptTool

            _register_if_absent(PythonExecTool(timeout_s=config.code_exec_timeout_s))
            _register_if_absent(WriteScriptTool())
            _register_if_absent(ListScriptsTool())
    except Exception as exc:
        ok = False
        downgrade(exc, where='tools/builtin.py')
    # 文档工具 —— 读文档 + 定位锚点
    try:
        from llm_chat_skill.tools.document import LocateDocumentTool, ReadDocumentTool

        _register_if_absent(ReadDocumentTool())
        _register_if_absent(LocateDocumentTool())
    except Exception as exc:
        ok = False
        downgrade(exc, where='tools/builtin.py')
    # 文件工具 —— 读任意文本文件(源码/配置/日志),上限 10MB
    #
    # 和 `read_document` 分开:文档工具做的是"解析成带锚点的结构",
    # 这里做的是"把文件原样读出来",两者的失败原因和用法都不一样。
    try:
        from llm_chat_skill.tools.file_read import ReadFileTool
        from llm_chat_skill.tools.memory_forget import ForgetMemoryTool

        _register_if_absent(ReadFileTool())
        # 长期记忆管理：用户说「忘掉 X」时走这个工具，不再让 agent 去翻文件
        _register_if_absent(ForgetMemoryTool())
    except Exception as exc:
        ok = False
        downgrade(exc, where='tools/builtin.py')
    # 元工具:让 agent 自己造工具(受 TOOL_CREATION_ENABLED 控制)
    try:
        from llm_chat_skill.infra.config import config

        if config.tool_creation_enabled:
            from llm_chat_skill.tools.meta_tools import (
                CreateToolTool,
                ListCreatedToolsTool,
                ReportCapabilityGapTool,
            )

            _register_if_absent(CreateToolTool())
            _register_if_absent(ListCreatedToolsTool())
            # 自诊断：让 agent 自己申报"我缺什么能力"
            _register_if_absent(ReportCapabilityGapTool())

        if config.tool_repair_enabled:
            from llm_chat_skill.tools.meta_tools import RepairToolTool

            _register_if_absent(RepairToolTool())

        # 工具健康度（任何时候都可查，和造工具无关）
        try:
            from llm_chat_skill.tools.meta_tools import ToolHealthTool

            _register_if_absent(ToolHealthTool())
        except Exception as exc:
            downgrade(exc, where='tools/builtin.py')
        # 产物登记:把授权目录里已有的文件变成可下载产物
        try:
            from llm_chat_skill.tools.artifact_publish import PublishArtifactTool

            _register_if_absent(PublishArtifactTool())
        except Exception as exc:
            downgrade(exc, where='tools/builtin.py')
        # 视频:探测 / 拼接(ffmpeg 由我们受控调用,python_exec 里的 subprocess 仍然禁)
        try:
            from llm_chat_skill.tools.video import VideoConcatTool, VideoProbeTool

            _register_if_absent(VideoProbeTool())
            _register_if_absent(VideoConcatTool())
        except Exception as exc:
            downgrade(exc, where='tools/builtin.py')
        # 子智能体:把互不依赖的子任务派出去并行做
        if config.subagents_enabled:
            from llm_chat_skill.core.subagents import get_subagent_pool
            from llm_chat_skill.tools.subagent_tool import (
                ResumeSubAgentsTool,
                RunSubAgentsTool,
                SubAgentStatusTool,
            )

            # 池子的限制来自配置,而不是写死在代码里
            pool = get_subagent_pool()
            pool.max_concurrent = max(1, int(config.subagent_max_concurrent))
            pool.max_depth = max(0, int(config.subagent_max_depth))
            pool.timeout_s = float(config.subagent_timeout_s)
            # 步数：角色预算优先，这里只设上限熔断（docs/28 D2）
            pool.max_steps = max(1, int(config.subagent_max_steps))
            pool.max_cycles_fuse = max(1, int(config.subagent_max_cycles_fuse))

            _register_if_absent(RunSubAgentsTool())
            _register_if_absent(SubAgentStatusTool())
            _register_if_absent(ResumeSubAgentsTool())
    except Exception as exc:
        ok = False
        downgrade(exc, where='tools/builtin.py')

    return ok


# 导入即登记：`tools.hub.get_tool_hub()` 新建 hub 时会回调这里（见 tools/hub.py）。
# 依赖方向固定为 builtin → hub —— hub 不再 import builtin，循环由此断开。
register_hub_bootstrap(ensure_builtin_tools)
