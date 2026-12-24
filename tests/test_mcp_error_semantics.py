"""MCP 工具调用的错误语义 —— 失败不能报成成功。

实机证据（2026-12-21 后端日志 / 会话 s-1797947180438-03ceaa15）：

    write_file('workspace/local_agent/agent_server.py')
    → resolve_target 落到 memory\\workspace\\local_agent\\...（父目录不存在）
    → MCP filesystem 返回
        {"content":[{"type":"text","text":"ENOENT: no such file or directory, ..."}],
         "isError": true}
    → 旧代码只检查 result.get("error")（服务器从不给这个字段）
    → 日志打出「write_file 执行成功」，模型以为写好了，事后只能编叙述。

这里锁住两件事：
1. `isError` / JSON-RPC `error` 都要变成 `success=False`（A）。
2. 写类工具调用前会把授权根内的父目录建好（B）。
"""
from __future__ import annotations

import pytest


def _source_with_tools(*names):
    from llm_chat_skill.tools.sources.mcp_source import create_mcp_source

    src = create_mcp_source(name="filesystem")
    src._connected = True
    for name in names:
        src._tools[name] = {"name": name, "description": "", "inputSchema": {}}
    # 走 stdio 分支（`_send_request` 在下面被替换掉）
    src._process = object()
    return src


@pytest.mark.asyncio
async def test_mcp_is_error_becomes_failure(monkeypatch):
    """`isError: true` 的 MCP 结果必须判失败，错误文案要能透出来。"""
    src = _source_with_tools("write_file")

    async def _fake(method, params):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{
                    "type": "text",
                    "text": "ENOENT: no such file or directory, open 'C:\\no_such_root\\a.py'",
                }],
                "isError": True,
            },
        }

    monkeypatch.setattr(src, "_send_request", _fake)
    result = await src.call_tool("write_file", {"path": "C:\\no_such_root\\a.py", "content": "x"})

    assert result.success is False
    assert "ENOENT" in result.error


@pytest.mark.asyncio
async def test_mcp_jsonrpc_error_becomes_failure(monkeypatch):
    """JSON-RPC 层的 `error` 以前被 `response.get("result", {})` 直接丢掉。"""
    src = _source_with_tools("read_text_file")

    async def _fake(method, params):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32602, "message": "Invalid params"},
        }

    monkeypatch.setattr(src, "_send_request", _fake)
    result = await src.call_tool("read_text_file", {"path": "C:\\no_such_root\\b.txt"})

    assert result.success is False
    assert "Invalid params" in result.error


@pytest.mark.asyncio
async def test_mcp_success_still_returns_content(monkeypatch):
    """正常结果不能被上面的改动破坏：data 仍是 content 数组。"""
    src = _source_with_tools("write_file")

    async def _fake(method, params):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": "Successfully wrote to C:\\x\\a.py"}]},
        }

    monkeypatch.setattr(src, "_send_request", _fake)
    result = await src.call_tool("write_file", {"path": "C:\\x\\a.py", "content": "x"})

    assert result.success is True
    assert result.data == [{"type": "text", "text": "Successfully wrote to C:\\x\\a.py"}]


def test_ensure_parent_dirs_creates_missing_parent_under_root(tmp_path, monkeypatch):
    """写类工具的父目录不存在时自动建出来（只在授权根内部）。"""
    import llm_chat_skill.core.policy.path_resolver as pr
    from llm_chat_skill.tools.sources.mcp_source import ensure_parent_dirs

    root = tmp_path / "llm_chat_workspace"
    root.mkdir()
    monkeypatch.setattr(pr, "authorized_roots", lambda: [root])

    target = root / "local_agent" / "sub" / "agent_server.py"
    assert not target.parent.exists()

    created = ensure_parent_dirs("write_file", {"path": str(target)})

    assert target.parent.is_dir()
    assert created == [str(target.parent)]


def test_ensure_parent_dirs_ignores_read_tools(tmp_path, monkeypatch):
    """只读工具不该创建任何目录。"""
    import llm_chat_skill.core.policy.path_resolver as pr
    from llm_chat_skill.tools.sources.mcp_source import ensure_parent_dirs

    root = tmp_path / "llm_chat_workspace"
    root.mkdir()
    monkeypatch.setattr(pr, "authorized_roots", lambda: [root])

    target = root / "nope_dir" / "a.md"
    created = ensure_parent_dirs("read_text_file", {"path": str(target)})

    assert created == []
    assert not target.parent.exists()


def test_ensure_parent_dirs_never_creates_outside_roots(tmp_path, monkeypatch):
    """授权根之外的绝对路径不碰 —— 建了 MCP 服务器也不会放行写。"""
    import llm_chat_skill.core.policy.path_resolver as pr
    from llm_chat_skill.tools.sources.mcp_source import ensure_parent_dirs

    root = tmp_path / "llm_chat_workspace"
    root.mkdir()
    outside = tmp_path / "outside" / "x.txt"
    monkeypatch.setattr(pr, "authorized_roots", lambda: [root])

    created = ensure_parent_dirs("write_file", {"path": str(outside)})

    assert created == []
    assert not outside.parent.exists()


def test_ensure_parent_dirs_skips_relative_and_existing(tmp_path, monkeypatch):
    from llm_chat_skill.tools.sources.mcp_source import ensure_parent_dirs

    # 相对路径：交给服务器自己解释，这里不动文件系统
    assert ensure_parent_dirs("write_file", {"path": "rel_dir/a.txt"}) == []

    # 父目录已存在：不报错、不重复建
    existing_dir = tmp_path / "exists"
    existing_dir.mkdir()
    assert ensure_parent_dirs("write_file", {"path": str(existing_dir / "a.txt")}) == []
