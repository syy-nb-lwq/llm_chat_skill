"""MCP 工具源 - 接入 MCP (Model Context Protocol) 协议的工具"""
import asyncio
import json
import shlex
import sys
from typing import Any, Dict, List, Optional

from llm_chat_skill.tools.base import ToolParam, ToolResult, ToolSchema
from llm_chat_skill.tools.sources.base import SourceType, ToolSource, ToolSourceBase
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.core.policy.workspace_paths import WorkspacePathError, guard_write
from llm_chat_skill.infra.paths import MEMORY_DIR


def _workspace_root():
    """MCP 写路径守卫的工作区根 —— 与 `tools/script_writer.workspace_dir()` 同源。"""
    return MEMORY_DIR / "workspace"


def guard_mcp_write_params(tool_name: str, params: Dict[str, Any], workspace_root=None):
    """MCP 写类工具也过 `workspace_paths.guard_write` 这一份判据。

    **为什么需要**（2026-12-23 实机探查）：MCP filesystem 的 `write_file`
    绕过 `guard_write`，成功写入 `memory/workspace/_run/forbidden.txt`；
    而下载口 `/api/artifacts` 按 `workspace_paths` 拒绝 `_run/` ——
    同一个 workspace，写口比下载口松，正是"判据分散"要消灭的漏洞。

    只裁决**落在 workspace 根内**的写目标：仓库根 / 用户授权目录里的文件
    仍由 MCP 服务器自身的 allowed roots 约束，不在这里误伤。

    Returns:
        `None` 表示放行；否则返回可直接放进 `ToolResult.error` 的拒绝原因。
    """
    if not _is_write_tool(tool_name) or not isinstance(params, dict):
        return None
    root = workspace_root or _workspace_root()
    for key in _PATH_PARAM_KEYS & set(params.keys()):
        value = params[key]
        items = value if isinstance(value, list) else [value]
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            try:
                from pathlib import Path

                p = Path(item.strip()).expanduser()
                if not p.is_absolute():
                    continue
                try:
                    rel = p.relative_to(root)
                except ValueError:
                    continue
                guard_write(rel, root)
            except WorkspacePathError as exc:
                return f"写路径被拒绝[{exc.code}]: {exc}"
    return None


def parse_server_command(server_path: str) -> List[str]:
    """把配置里的 `server_path` 解析成可执行命令。

    配置形如:
        `npx -y @modelcontextprotocol/server-filesystem D:\\workspace`
        `uvx mcp-server-git --repository .`
        `python C:\\tools\\my_server.py --port 8080`
        `"C:\\Program Files\\node.exe" server.js`

    **踩过的坑**:原先写的是
        `sys.executable if not server_path.endswith(".exe") else server_path`
    于是 `npx -y xxx` 会变成 `python npx -y xxx` —— python 去执行一个叫 npx 的
    脚本,必然失败。MCP 服务器绝大多数是 `npx`/`uvx` 起的,**不是** .py 文件,
    所以不能默认用 python 解释器。

    规则:
    1. 首个 token 以 `.py` 结尾 → 用当前解释器跑它
    2. 否则 → 首个 token 就是可执行文件本身
    3. 引号内的空格要保留(Windows 路径常见)
    """
    raw = (server_path or "").strip()
    if not raw:
        raise ValueError("server_path 不能为空")

    # posix=False:保留引号,避免 Windows 反斜杠被当转义符
    tokens = shlex.split(raw, posix=False)
    cleaned: List[str] = []
    for t in tokens:
        t = t.strip()
        if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
            t = t[1:-1]
        if t:
            cleaned.append(t)

    if not cleaned:
        raise ValueError(f"无法解析 server_path: {server_path!r}")

    if cleaned[0].lower().endswith(".py"):
        return [sys.executable, *cleaned]
    return cleaned


def build_tool_schema(name: str, description: str, input_schema: Dict) -> ToolSchema:
    """把 MCP 的 inputSchema 转成项目的 ToolSchema。

    MCP 协议文档: https://modelcontextprotocol.io/
    """
    params = []
    properties = (input_schema or {}).get("properties", {}) or {}
    required = (input_schema or {}).get("required", []) or []

    for param_name, param_info in properties.items():
        params.append(ToolParam(
            name=param_name,
            type=(param_info or {}).get("type", "string"),
            description=(param_info or {}).get("description", ""),
            required=param_name in required,
            enum=(param_info or {}).get("enum"),
        ))

    return ToolSchema(
        name=name,
        description=description,
        params=params,
    )


#: 这些参数名装的是文件系统路径
_PATH_PARAM_KEYS = frozenset({"path", "paths", "source", "destination", "target"})

#: 这些工具是**写**，目标可能还不存在 —— 不能因为"找不到"就交回服务器按 cwd 拼
_WRITE_TOOL_HINTS = ("write", "create", "edit", "move", "copy", "mkdir", "rename")


def _is_write_tool(tool_name: str) -> bool:
    return any(h in (tool_name or "").lower() for h in _WRITE_TOOL_HINTS)


def _is_under(path, roots) -> bool:
    """path 是否落在任一授权根内（只做判断，不建任何东西）。"""
    try:
        target = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            if target.is_relative_to(root.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def ensure_parent_dirs(tool_name: str, params: Dict[str, Any]) -> List[str]:
    """写类工具调用前把父目录建好。

    **实机（2026-12-21）**：模型 `write_file('workspace/local_agent/agent_server.py')`
    → `resolve_target` 落到 `memory/workspace/local_agent/...`，但那个子目录
    不存在 → MCP filesystem 回 `ENOENT`；模型不会自己先 `create_directory`，
    而旧代码又把 `ENOENT` 当成功，于是它以为写好了、实际啥都没有。

    只在「工作区 / 授权目录 / 进程 cwd」内部建；根外的绝对路径一律不碰 ——
    建了 MCP 服务器也不会让写（它的 allowed roots 比这更窄）。

    Returns:
        新建出来的目录（字符串），用于日志；没有需要建的就返回空列表。
    """
    if not isinstance(params, dict) or not _is_write_tool(tool_name):
        return []

    try:
        from pathlib import Path

        from llm_chat_skill.core.policy.path_resolver import authorized_roots
    except (ImportError, OSError, RuntimeError) as exc:
        downgrade(exc, where="tools/sources/mcp_source.py")
        return []

    roots = list(authorized_roots())
    try:
        roots.append(Path.cwd())
    except OSError:
        pass

    created: List[str] = []
    for key in _PATH_PARAM_KEYS & set(params.keys()):
        value = params[key]
        items = value if isinstance(value, list) else [value]
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            try:
                p = Path(item.strip()).expanduser()
                if not p.is_absolute():
                    continue
                parent = p.parent
                if parent.exists() or not _is_under(parent, roots):
                    continue
                parent.mkdir(parents=True, exist_ok=True)
                created.append(str(parent))
            except (OSError, RuntimeError) as exc:
                downgrade(exc, where="tools/sources/mcp_source.py")
    return created


def prepare_path_params(tool_name: str, params: Dict[str, Any]) -> tuple:
    """把相对路径先解析成绝对路径，再交给 MCP 服务器。

    **为什么由我们解析**：MCP filesystem 服务器用**它自己的 cwd** 解释相对路径，
    那是仓库根。而用户授权的工程在 `D:\\llm_chat_workspace`，
    所以模型写 `llm_chat_workspace/workspace/x` 时，服务器拼出
    `D:\\pythonProject\\llm_chat_skill\\llm_chat_workspace\\...` 然后报"不存在"——
    和 `read_document` 踩的是同一个坑，只是报错文案不同。

    Returns:
        `(新参数, 说明行列表)`。说明行只在**失败**时回给模型 ——
        成功时不需要它，失败时要让它知道"我试过哪些位置"。
    """
    if not isinstance(params, dict):
        return params, []

    from llm_chat_skill.core.policy.path_resolver import resolve_input, resolve_target

    is_write = _is_write_tool(tool_name)
    out: Dict[str, Any] = dict(params)
    notes: List[str] = []

    for key in _PATH_PARAM_KEYS & set(out.keys()):
        value = out[key]
        is_list = isinstance(value, list)
        items = value if is_list else [value]
        converted: List[Any] = []

        for item in items:
            if not isinstance(item, str) or not item.strip():
                converted.append(item)
                continue
            text = item.strip()
            try:
                from pathlib import Path

                if Path(text).expanduser().is_absolute():
                    converted.append(item)
                    continue
            except OSError:
                converted.append(item)
                continue

            # `workspace` / `workspace/xxx` 前缀统一映射到工作区根（与 read_file /
            # python_exec 同口径）。否则 `resolve_input` 会撞上某个根下同名的
            # `workspace` 子目录（实测 `memory/workspace/workspace` 把 path="workspace"
            # 抢走，list_directory 列的是子目录里的文件）。
            norm = text.replace("\\", "/").rstrip("/")
            if norm.lower() == "workspace" or norm.lower().startswith("workspace/"):
                try:
                    from llm_chat_skill.tools.script_writer import workspace_dir

                    ws_root = Path(workspace_dir())
                    rel = norm[len("workspace"):].lstrip("/")
                    cand = ws_root / rel if rel else ws_root
                    if is_write or cand.exists():
                        converted.append(str(cand))
                        continue
                except (OSError, RuntimeError, ValueError):
                    pass

            res = resolve_input(text)
            if res.ok:
                converted.append(str(res.path))
                continue

            if is_write:
                target = resolve_target(text)
                if target is not None:
                    converted.append(str(target))
                    continue

            converted.append(item)
            notes.append(res.explain(text))

        out[key] = converted if is_list else converted[0]

    return out, notes


class MCPTool:
    """MCP 工具封装"""

    def __init__(self, name: str, description: str, input_schema: Dict, source: "MCPSource"):
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self._source = source

    def schema(self) -> ToolSchema:
        """转换为标准 ToolSchema"""
        return build_tool_schema(self.name, self.description, self.input_schema)

    async def execute(self, **kwargs) -> ToolResult:
        """执行 MCP 工具"""
        return await self._source.call_tool(self.name, kwargs)


class MCPSource(ToolSourceBase):
    """MCP 工具源

    通过 stdio 或 HTTP 连接 MCP 服务器,获取可用工具列表并执行。
    
    MCP 协议文档: https://modelcontextprotocol.io/
    """

    def __init__(self, source: ToolSource, read_timeout_s: int = 30):
        super().__init__(source)
        self._connected = False
        self._process = None
        self._reader = None
        self._writer = None
        self._request_id = 0
        #: 读取响应的超时(秒)。**必须有** —— 否则一个不回话的服务器
        #: 能让整个 agent 启动卡死(实测踩过)。
        # 下限 1 秒:超时设计本身就不应该长超过几秒——
        # 下限 5 秒时测试要等 5 秒,整套慢一百多秒。
        self.read_timeout_s = max(1, int(read_timeout_s))
        #: stderr 尾部(诊断用),由后台任务持续收集
        self._stderr_tail: List[str] = []
        self._stderr_task: Optional[asyncio.Task] = None
        # ===== 并发支持 =====
        #
        # **JSON-RPC over 单管道有两个硬性要求,少一个就会炸:**
        #
        # 1. **同一时刻只能有一个协程在读管道。**
        #    两个协程同时 `readline()` 同一个 StreamReader,asyncio 会直接抛
        #    `readuntil() called while another coroutine is already waiting for
        #    incoming data`。
        #    → 解法:一个**专职读协程**独占管道,其他协程通过 Future 拿结果。
        #
        # 2. **响应必须按 id 分发给对应的请求。**
        #    允许多个请求同时在途时,响应回来的顺序不保证和请求一致。
        #    → 解法:`_pending` 表:id → Future。
        #
        # **踩过的坑**:最早的实现是"发请求 → 直接读一行 → 当作响应",
        # 没有锁、没有 id 匹配。并行调两个 MCP 工具时 15 个调用只成了 1 个,
        # 报的错就是上面那句 asyncio 内部错误。
        # 这不只是 MCP 的问题 —— `agents/learning.py` 会用 `asyncio.create_task`
        # 并行执行工具任务,所以并行是常态,不是边缘情况。
        self._write_lock = asyncio.Lock()
        self._pending: Dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        #: 重连串行化：读协程被大响应打死后，下一次 call_tool 触发一次重连
        self._reconnect_lock = asyncio.Lock()

    # ===== 代理到 ToolSource =====
    #
    # `create_mcp_source()` 返回 **MCPSource 实例**,
    # 而 `parse_mcp_servers()` 返回 **ToolSource 规格** ——
    # 两种约定不一致,调用方一不小心就会拿到
    # `'MCPSource' object has no attribute 'name'`。
    # 这里把常用字段代理出来,两种拿法都能用。

    @property
    def name(self) -> str:
        return self.source.name

    @property
    def config(self) -> Dict[str, Any]:
        return self.source.config

    @property
    def description(self) -> str:
        return self.source.description

    async def connect(self) -> bool:
        """连接 MCP 服务器
        
        支持两种连接方式:
        1. stdio: 通过子进程 stdio 通信
        2. http: 通过 HTTP API 通信
        """
        connection_type = self.source.config.get("type", "stdio")
        server_path = self.source.config.get("server_path", "")
        server_url = self.source.config.get("server_url", "")

        try:
            if connection_type == "stdio":
                return await self._connect_stdio(server_path)
            elif connection_type == "http":
                return await self._connect_http(server_url)
            else:
                raise ValueError(f"不支持的连接类型: {connection_type}")
        except Exception as e:
            self._connected = False
            raise e

    async def disconnect(self):
        """断开 MCP 连接"""
        self._tools.clear()
        self._connected = False

        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None

        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None

        # 让还在等响应的协程立刻知道,而不是干等到超时
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("MCP 连接已断开"))
        self._pending.clear()

        if self._process:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=3)
            except asyncio.TimeoutError:
                self._process.kill()
            self._process = None

        if self._writer:
            # 只有 StreamWriter 有 close();`_reader` 是 StreamReader,
            # 没有 close() 方法 —— 原先对两者都调 close(),
            # 每次断开 MCP 都会抛
            # `AttributeError: 'StreamReader' object has no attribute 'close'`。
            # 读侧不用管:进程已经终止,管道随之关闭。
            try:
                self._writer.close()
            except Exception as exc:
                downgrade(exc, where='tools/sources/mcp_source.py')
        self._reader = None
        self._writer = None

    async def list_tools(self) -> List[Any]:
        """列出所有 MCP 工具"""
        return [
            MCPTool(name=t["name"], description=t["description"], 
                   input_schema=t.get("inputSchema", {}), source=self)
            for t in self._tools.values()
        ]

    async def _ensure_alive(self) -> Optional[str]:
        """读协程若已退出（超限/EOF/异常），在真正调用前重连一次。

        返回 None 表示可用；返回字符串表示重连失败的错误文案。
        """
        pump = self._reader_task
        if pump is not None and not pump.done():
            return None
        async with self._reconnect_lock:
            pump = self._reader_task
            if pump is not None and not pump.done():
                return None
            try:
                await self.disconnect()
                await self.connect()
                return None
            except (
                OSError, ConnectionError, ValueError, RuntimeError,
                TypeError, KeyError, asyncio.SubprocessError,
            ) as exc:
                # 覆盖 spawn 失败(OSError/FileNotFoundError)、配置错(ValueError)、
                # 事件循环/管道关闭(RuntimeError/SubprocessError)等重连故障
                return f"MCP 服务器 {self.source.name} 重连失败: {exc}"

    async def call_tool(self, tool_name: str, params: Dict[str, Any]) -> ToolResult:
        """调用 MCP 工具"""
        pump_dead = self._reader_task is not None and self._reader_task.done()
        if not self._connected or pump_dead:
            # 可能只是读协程死了：先尝试重连一次
            err = await self._ensure_alive()
            if err or not self._connected:
                return ToolResult(success=False, error=err or "MCP 源未连接")

        tool = self._tools.get(tool_name)
        if not tool:
            return ToolResult(success=False, error=f"工具不存在: {tool_name}")

        # 相对路径由我们解析，别交给服务器的 cwd
        params, path_notes = prepare_path_params(tool_name, params or {})
        # 写类工具统一过工作区写路径守卫（`_run/` `agents/` `tools/` 与软链越界）
        reject = guard_mcp_write_params(tool_name, params)
        if reject is not None:
            return ToolResult(success=False, error=reject)
        # 写类工具：父目录不存在时 MCP filesystem 只会回 ENOENT，模型不会
        # 自己先 create_directory —— 这里替它建好（只在授权根内部）。
        ensure_parent_dirs(tool_name, params)

        try:
            if self._process:
                # stdio 通信
                response = await self._call_stdio(tool_name, params)
            else:
                # HTTP 通信
                response = await self._call_http(tool_name, params)

            # **JSON-RPC 层错误**：`{"error": {...}}`。
            # 以前 `_call_stdio` 只取 `response["result"]`，这个错误被直接丢掉。
            if isinstance(response, dict) and response.get("error"):
                return ToolResult(
                    success=False,
                    error=self._with_notes(
                        self._describe_rpc_error(response["error"]), path_notes
                    ),
                )

            payload = response.get("result", response) if isinstance(response, dict) else response

            # **MCP 工具级错误**：`result.isError == true`，错误文案在 content 里。
            #
            # 实机（2026-12-21）：`write_file` 写一个不存在的父目录，服务器返回
            #     {"content":[{"type":"text","text":"ENOENT: no such file ..."}],
            #      "isError": true}
            # 旧代码只看 `result.get("error")` —— 那个字段 MCP 服务器从不给，
            # 于是失败被当成成功（日志里是 `write_file 执行成功`），模型只能
            # 事后编一套"我查了文件，不存在"的说法。
            if isinstance(payload, dict) and payload.get("isError"):
                return ToolResult(
                    success=False,
                    error=self._with_notes(
                        self._content_text(payload) or "MCP 工具返回错误", path_notes
                    ),
                )

            content = payload.get("content", payload) if isinstance(payload, dict) else payload
            return ToolResult(success=True, data=content)
        except Exception as e:
            return ToolResult(success=False, error=self._with_notes(str(e), path_notes))

    @staticmethod
    def _describe_rpc_error(err: Any) -> str:
        if isinstance(err, dict):
            msg = err.get("message") or err.get("data") or err
            code = err.get("code")
            return f"MCP 协议错误 {code}: {msg}" if code is not None else f"MCP 协议错误: {msg}"
        return f"MCP 协议错误: {err}"

    @staticmethod
    def _content_text(payload: Dict) -> str:
        """把 MCP 结果的 content 数组拼成纯文本（错误文案就在里面）。"""
        items = payload.get("content")
        if not isinstance(items, list):
            items = [items] if items else []
        parts: List[str] = []
        for item in items:
            if isinstance(item, dict):
                text = item.get("text")
                if text:
                    parts.append(str(text))
            elif isinstance(item, str) and item:
                parts.append(item)
        return "\n".join(parts).strip()

    @staticmethod
    def _with_notes(message: str, notes: List[str]) -> str:
        """失败时补上"这个路径我试过哪些位置"，帮模型一次改对。"""
        if not notes:
            return message
        return message + "\n" + "\n".join(notes)

    def get_tool_schema(self, tool_name: str) -> Optional[ToolSchema]:
        """获取工具 schema。

        `self._tools` 里存的是服务器返回的**原始 dict**
        (`_discover_tools` 直接塞进去的),不是 MCPTool 对象 ——
        所以这里不能直接 `tool.schema()`,那会抛
        `'dict' object has no attribute 'schema'`。
        """
        raw = self._tools.get(tool_name)
        if raw is None:
            return None
        if isinstance(raw, dict):
            return build_tool_schema(
                raw.get("name") or tool_name,
                raw.get("description", ""),
                raw.get("inputSchema") or {},
            )
        schema_fn = getattr(raw, "schema", None)
        if callable(schema_fn):
            return schema_fn()
        return None

    async def _connect_stdio(self, server_path: str) -> bool:
        """通过 stdio 连接 MCP 服务器"""

        # 启动 MCP 服务器进程
        cmd = parse_server_command(server_path)
        self._process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # 默认 StreamReader 单行上限是 64KiB；`directory_tree` 等大响应会超限，
            # `readline()` 抛 ValueError 直接把读协程打死（2026-12-24 实测）。
            limit=8 * 1024 * 1024,
        )
        self._reader = self._process.stdout
        self._writer = self._process.stdin

        # **专职读协程**:独占管道,按 id 把响应分发给等待者。
        # 其他协程一律不碰 `self._reader` —— 那是并发读的根源。
        self._reader_task = asyncio.create_task(self._pump_responses())

        # **必须持续抽干 stderr。**
        # stderr 是管道,缓冲区满了服务器就会阻塞在写 stderr 上,
        # 于是它不再读 stdin → 双方死锁。
        # npx/npm 第一次拉包时会往 stderr 打一堆日志,很容易撑满。
        self._stderr_task = asyncio.create_task(self._drain_stderr())

        # 发送 initialize 请求。
        #
        # **注意这里不能再读一次响应** —— `_send_request` 内部已经读过了
        # (它 return 的就是响应)。多读一次会等一条永远不会来的消息,
        # 表现为"连接一直挂着" —— 这正是之前实测到的现象。
        response = await self._send_request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "skill-agent", "version": "1.0"}
        })
        if response.get("error"):
            raise Exception(f"MCP 初始化失败: {response['error']}")

        # 发送 initialized 通知
        await self._send_notification("initialized", {})

        # 获取工具列表
        await self._discover_tools()
        self._connected = True
        return True

    async def _drain_stderr(self) -> None:
        """后台持续读 stderr,丢弃内容(只留最后几行用于诊断)。"""
        try:
            while True:
                line = await self._process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._stderr_tail.append(text)
                    del self._stderr_tail[:-20]
        except Exception as exc:
            downgrade(exc, where='tools/sources/mcp_source.py')
    async def _pump_responses(self) -> None:
        """专职读协程:独占 stdout,按 id 把响应分发给等待者。

        **为什么必须有它**:asyncio 的 StreamReader 不允许多个协程同时读。
        并行调工具时,两个 `_send_request` 各自去读同一个 reader →
        `readuntil() called while another coroutine is already waiting`。
        实测:15 个并行调用只成了 1 个。

        这里只有**一个**协程读管道,读到的消息按 `id` 交给对应的 Future。
        没有 id 的是服务器发来的通知,忽略(目前用不上)。
        """
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except Exception:
                    self.logger.warning(
                        "MCP", f"{self.source.name} 返回非 JSON: {text[:120]!r}"
                    )
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                if msg_id is None:
                    # 通知/服务器主动消息 —— 目前没有用途,丢掉
                    continue
                fut = self._pending.get(msg_id)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.warning("MCP", f"{self.source.name} 读取协程结束: {exc}")
        finally:
            # 读协程退出 = 连接已死。必须把状态置 False，否则健康接口仍报
            # connected，后续每次调用都只会干等/立刻失败且不会重建连接
            # （2026-12-24 实测：directory_tree 超 64KiB 后整个进程生命周期都不可用）。
            self._connected = False
            # 服务器断开:让所有等待者立刻知道,而不是干等到超时
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(
                        ConnectionError(
                            f"MCP 服务器 {self.source.name} 关闭了连接"
                            + (
                                f"; stderr: {' | '.join(self._stderr_tail[-3:])}"
                                if self._stderr_tail
                                else ""
                            )
                        )
                    )

    async def _connect_http(self, server_url: str) -> bool:
        """通过 HTTP 连接 MCP 服务器"""
        import aiohttp
        
        self._server_url = server_url.rstrip("/")
        
        async with aiohttp.ClientSession() as session:
            # 尝试获取工具列表
            try:
                async with session.get(f"{self._server_url}/tools") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        for tool in data.get("tools", []):
                            tool_name = tool.get("name")
                            if tool_name:
                                self._tools[tool_name] = {
                                    "name": tool_name,
                                    "description": tool.get("description", ""),
                                    "inputSchema": tool.get("inputSchema", {}),
                                }
                    self._connected = True
                    return True
            except Exception as exc:
                downgrade(exc, where='tools/sources/mcp_source.py')
        # 简单 HTTP 模式:假设返回 JSON
        self._http_session = aiohttp.ClientSession()
        self._connected = True
        return True

    async def _discover_tools(self):
        """发现 MCP 工具"""
        try:
            response = await self._send_request("tools/list", {})
            tools = response.get("result", {}).get("tools", [])
            for tool in tools:
                tool_name = tool.get("name")
                if tool_name:
                    self._tools[tool_name] = tool
        except Exception as exc:
            downgrade(exc, where='tools/sources/mcp_source.py')
    async def _call_stdio(self, tool_name: str, params: Dict) -> Dict:
        """通过 stdio 调用工具。

        **返回完整的 JSON-RPC 响应**（含 `error` / `result`），由 `call_tool`
        决定成功还是失败 —— 原先这里 `response.get("result", {})` 会把
        JSON-RPC 层的 `error` 吞掉，失败就成了"成功但无数据"。
        """
        return await self._send_request("tools/call", {
            "name": tool_name,
            "arguments": params,
        })

    async def _call_http(self, tool_name: str, params: Dict) -> Dict:
        """通过 HTTP 调用工具"""
        async with self._http_session.post(
            f"{self._server_url}/tools/call",
            json={"name": tool_name, "arguments": params}
        ) as resp:
            if resp.status == 200:
                return await resp.json()
            return {"error": f"HTTP {resp.status}"}

    async def _send_request(self, method: str, params: Dict) -> Dict:
        """发送 JSON-RPC 请求并等待**属于自己的**响应。

        **可以并发调用**:多个请求可以同时在途,响应由专职读协程按 id 分发。
        写操作用锁串行化(`write` + `drain` 必须是原子的,否则两个协程的
        JSON 会拼在一起,服务器直接解析失败)。
        """
        loop = asyncio.get_running_loop()
        async with self._write_lock:
            self._request_id += 1
            request_id = self._request_id
            fut: asyncio.Future = loop.create_future()
            self._pending[request_id] = fut

            # 读协程可能**先于**本请求读到 EOF 并退出:它退出时只会给当时
            # `_pending` 里的 Future 打异常,刚登记的这个不在其中 ——
            # 不额外检查的话请求方要干等满 read_timeout_s(实机表现为
            # "连接早就断了,却还要等几十秒才报超时")。
            pump = self._reader_task
            if pump is not None and pump.done():
                self._pending.pop(request_id, None)
                raise ConnectionError(
                    f"MCP 服务器 {self.source.name} 关闭了连接"
                    + (
                        f"; stderr: {' | '.join(self._stderr_tail[-3:])}"
                        if self._stderr_tail
                        else ""
                    )
                )

            request = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
            request_str = json.dumps(request) + "\n"
            self._writer.write(request_str.encode())
            await self._writer.drain()

        try:
            return await asyncio.wait_for(fut, timeout=self.read_timeout_s)
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"MCP 服务器 {self.source.name} 对 {method} 在 "
                f"{self.read_timeout_s}s 内没有响应"
                + (f"; stderr: {' | '.join(self._stderr_tail[-3:])}" if self._stderr_tail else "")
            )
        finally:
            self._pending.pop(request_id, None)

    async def _send_notification(self, method: str, params: Dict):
        """发送 JSON-RPC 通知(无响应)"""
        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        request_str = json.dumps(notification) + "\n"
        async with self._write_lock:
            self._writer.write(request_str.encode())
            await self._writer.drain()

    # 旧的 `_read_response()` 已删:读取现在由专职读协程 `_pump_responses()` 负责,
    # 请求方通过 `_pending` 表拿结果。
    # 保留一个"直接读一行"的方法很危险 ——
    # 它会和专职读协程抢同一个 StreamReader,并发时就会报
    # `readuntil() called while another coroutine is already waiting`.


def create_mcp_source(
    name: str = "mcp",
    connection_type: str = "stdio",
    server_path: str = "",
    server_url: str = "",
) -> MCPSource:
    """创建 MCP 工具源"""
    config = {
        "type": connection_type,
        "server_path": server_path,
        "server_url": server_url,
    }
    source = ToolSource(
        name=name,
        type=SourceType.MCP,
        config=config,
        description=f"MCP 工具源 ({connection_type})",
    )
    return MCPSource(source)


def parse_mcp_servers(raw: str) -> List[ToolSource]:
    """把 `MCP_SERVERS` 配置解析成 MCP 工具源列表。

    解析规则（容错、跳过坏条目）在 `core.policy.mcp_config.parse_mcp_servers`；
    这里只负责把规范化 dict 组装成 `ToolSource` 规格。
    """
    from llm_chat_skill.core.policy.mcp_config import parse_mcp_servers as _parse

    sources: List[ToolSource] = []
    for item in _parse(raw):
        sources.append(
            ToolSource(
                name=item["name"],
                type=SourceType.MCP,
                enabled=True,
                config={
                    "type": item["type"],
                    "server_path": item["server_path"],
                    "server_url": item["server_url"],
                },
                description=item["description"],
            )
        )
    return sources
