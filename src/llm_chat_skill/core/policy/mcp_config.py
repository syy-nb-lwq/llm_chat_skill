"""MCP 服务器配置的纯解析（叶子模块）。

只依赖 stdlib 与 `infra.config`，**不 import 任何 core / tools 模块** ——
`core.policy.workspace_view`、`core.policy.path_resolver` 与
`tools.sources.mcp_source` 都要读这份配置，放在这里才不会互相成环。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List


def parse_mcp_servers(raw: str) -> List[Dict[str, Any]]:
    """把 `MCP_SERVERS` 配置解析成规范化的服务器 dict 列表。

    配置是 JSON 数组（单个服务器也允许写成对象）：

    ```json
    [
      {"name": "filesystem", "type": "stdio",
       "server_path": "npx -y @modelcontextprotocol/server-filesystem D:\\\\workspace"},
      {"name": "git", "type": "stdio", "server_path": "uvx mcp-server-git --repository ."},
      {"name": "remote", "type": "http", "server_url": "https://example.com/mcp"}
    ]
    ```

    **坏配置不能拖垮启动** —— 解析失败只跳过那个服务器并记录原因，其余照常工作。

    返回的 dict 字段：`name` / `type` / `server_path` / `server_url` / `description`。
    """
    from llm_chat_skill.infra.logger import get_logger

    logger = get_logger()
    text = (raw or "").strip()
    if not text:
        return []

    try:
        data = json.loads(text)
    except Exception as exc:
        logger.warning("MCP", f"MCP_SERVERS 不是合法 JSON,已忽略: {exc}")
        return []

    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        logger.warning("MCP", "MCP_SERVERS 必须是数组或对象,已忽略")
        return []

    servers: List[Dict[str, Any]] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            logger.warning("MCP", f"MCP_SERVERS[{idx}] 不是对象,已跳过")
            continue
        name = str(item.get("name") or f"mcp_{idx}").strip()
        conn_type = str(item.get("type") or "stdio").strip().lower()
        if conn_type not in ("stdio", "http"):
            logger.warning("MCP", f"MCP 服务器 {name} 的 type={conn_type!r} 不支持,已跳过")
            continue
        server_path = str(item.get("server_path") or "").strip()
        server_url = str(item.get("server_url") or "").strip()
        if conn_type == "stdio" and not server_path:
            logger.warning("MCP", f"MCP 服务器 {name} 缺少 server_path,已跳过")
            continue
        if conn_type == "http" and not server_url:
            logger.warning("MCP", f"MCP 服务器 {name} 缺少 server_url,已跳过")
            continue
        if not item.get("enabled", True):
            logger.info("MCP", f"MCP 服务器 {name} 已禁用,跳过")
            continue

        servers.append({
            "name": name,
            "type": conn_type,
            "server_path": server_path,
            "server_url": server_url,
            "description": str(item.get("description") or f"MCP 服务器 {name}"),
        })
    return servers


def mcp_dirs() -> List[Path]:
    """从 MCP filesystem 配置里抠出被授权的目录（只留真实存在的）。

    **为什么需要**：用户的项目在 `D:/llm_chat_workspace`，
    而产物目录是 `memory/workspace` —— 只看产物目录的话，
    agent 依然"看不见"自己刚建的项目文件。

    配置形如：
        npx -y @modelcontextprotocol/server-filesystem D:\\dirA D:\\dirB
    这里把后面那些**真实存在的目录**取出来。
    """
    out: List[Path] = []
    try:
        from llm_chat_skill.infra.config import config

        servers = parse_mcp_servers(getattr(config, "mcp_servers", "") or "")
    except Exception:
        return out

    for server in servers or []:
        try:
            cmd = str(server.get("server_path") or server.get("command") or "")
            if "filesystem" not in cmd:
                continue
            for token in cmd.split():
                candidate = Path(token.strip('"').strip("'"))
                if candidate.is_dir():
                    out.append(candidate)
        except Exception:
            continue
    return out
