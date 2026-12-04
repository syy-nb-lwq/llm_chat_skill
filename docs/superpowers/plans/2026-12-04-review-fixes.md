# 代码审阅问题修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 2026-12-04 代码审阅确认的 11 个问题（2 高危 / 4 中危 / 5 低危）逐条修掉，每条都带一个能独立验证的测试。

**Architecture:** 不引入新框架、不动分层。后端新增一个纯函数的来源闸门（`backend/origin_guard.py`），CORS 与 WebSocket 握手共用同一份判据；`python_exec` 补两处实现级保证（`getattr`/`__dict__` 静态拦截、Windows 进程树清理）；前端加一个独立于 `pendingIndex` 的"本轮进行中"标志，并让事件监听可注销；技能写入改为"先降级旧版本、再原子写新版本"，registry 记录多 active 冲突；其余是局部健壮性修复（产物列表、软删除事务、会话队列与身份回收、配置模板 + CI 闸门）。

**Tech Stack:** Python 3.10–3.12、FastAPI、fastapi-websocket-pubsub、pydantic-settings、SQLite(FTS5)、pytest / pytest-asyncio、Vue 3 + Vite、ruff（只开 E4/E7/E9/F）。

## Global Constraints

- **不改这三个既有决定**：`require_auth` 保持 no-op；服务**不**绑 127.0.0.1（用户要保留局域网访问）；`code_exec_enabled` 保持默认 `true`。本计划只挡"浏览器里的陌生网页"这一类来源，非浏览器客户端（curl / CLI / Streamlit / 第三方 WS 客户端）不带 `Origin`，一律放行。
- **不新增 `except Exception`**：`scripts/check_except_baseline.py` 的棘轮基线是 365，只降不升。新代码一律用窄异常：`OSError` / `ValueError` / `sqlite3.OperationalError` / `yaml.YAMLError` / `subprocess.SubprocessError`。
- 事件名只能来自 `core/events.py`；本计划不新增事件。
- SQL 一律参数化；写用户数据文件用"临时文件 + `replace()`"。
- `ruff check .` 必须零告警（注意别留未使用导入，F401 会红）。
- **主要开发平台是 Windows**：涉及进程/路径的修复必须在 Windows 上实测，同时 POSIX 行为不能回退（CI 跑 ubuntu）。
- 每个任务结束提交一次，提交信息用中文 `fix:` / `feat:` 前缀，与仓库历史一致。
- 所有命令在仓库根 `D:\pythonProject\llm_chat_skill` 执行。

---

### Task 1: 浏览器来源闸门（CORS 白名单 + WebSocket 握手校验）

对应审阅发现 #1（高危：`0.0.0.0` + `allow_origins=["*"]` + WS 无 Origin 校验）。

**Files:**
- Create: `backend/origin_guard.py`
- Modify: `infra/config.py`（新增 `cors_allowed_origins` 字段）
- Modify: `backend/main.py:11`（导入 `WebSocket`）、`backend/main.py:35-46`（CORS 配置与 `/pubsub` 路由）
- Modify: `.env.example`（新增 `CORS_ALLOWED_ORIGINS`）
- Test: `tests/test_origin_guard.py`（新建）

**Interfaces:**
- Consumes: `infra.config.config`（pydantic-settings 单例，字段 `cors_allowed_origins: str`，逗号分隔）
- Produces:
  - `backend.origin_guard.allowed_origins() -> List[str]`
  - `backend.origin_guard.origin_allowed(origin: Optional[str]) -> bool`（`None`/空串 → `True`；命中白名单或白名单含 `*` → `True`；否则 `False`）
  - `backend/main.py` 里名为 `pubsub_route` 的 WebSocket 路由（`/pubsub`），握手前调 `origin_allowed`

- [ ] **Step 1: 写失败的测试**

创建 `tests/test_origin_guard.py`：

```python
"""浏览器来源闸门：CORS 与 WebSocket 握手共用一份判据。

本地单用户没有令牌，所以能挡住的只有"用户开着后端时，浏览器里陌生网页
fetch / WebSocket 驱动 agent"这一类。非浏览器客户端不带 Origin，一律放行。
"""
import sys
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from backend.main import app

    with TestClient(app) as c:
        yield c


def test_origin_allowed_unit(monkeypatch):
    from backend import origin_guard
    from infra.config import config

    monkeypatch.setattr(
        config, "cors_allowed_origins", "http://a.test,http://b.test", raising=False
    )
    assert origin_guard.origin_allowed(None) is True
    assert origin_guard.origin_allowed("") is True
    assert origin_guard.origin_allowed("http://a.test") is True
    assert origin_guard.origin_allowed("http://a.test/") is True
    assert origin_guard.origin_allowed("http://evil.test") is False


def test_origin_allowed_wildcard(monkeypatch):
    from backend import origin_guard
    from infra.config import config

    monkeypatch.setattr(config, "cors_allowed_origins", "*", raising=False)
    assert origin_guard.origin_allowed("http://evil.test") is True


def test_cors_header_absent_for_unknown_origin(client):
    r = client.get("/api/health", headers={"Origin": "http://evil.test"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_cors_header_present_for_allowed_origin(client):
    r = client.get("/api/health", headers={"Origin": "http://localhost:3000"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_websocket_rejects_unknown_origin(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/pubsub", headers={"origin": "http://evil.test"}):
            pass
```

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_origin_guard.py -v`
Expected: FAIL —— `test_origin_allowed_unit` 报 `ModuleNotFoundError: No module named 'backend.origin_guard'`。

- [ ] **Step 3: 加配置字段**

在 `infra/config.py` 的 `# Runtime` 段（`session_ttl_s` 之后）加：

```python
    # 浏览器来源白名单（CORS 与 WebSocket 握手共用一份判据）。
    # 逗号分隔；`*` = 不限制（等于把 agent 对所有网页敞开，不建议）。
    # 局域网访问要把前端实际地址写进来，例如 http://192.168.1.10:3000
    cors_allowed_origins: str = Field(
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:5173,http://127.0.0.1:5173",
        description="允许访问后端的浏览器 origin（逗号分隔，* = 不限制）",
    )
```

- [ ] **Step 4: 写闸门模块**

创建 `backend/origin_guard.py`：

```python
"""浏览器来源闸门：CORS 与 WebSocket 握手共用一份判据。

本地单用户没有令牌，所以能挡住的只有"用户开着后端时，浏览器里的陌生网页
fetch / WebSocket 驱动 agent"这一类（实测：allow_origins=["*"] + WS 无 Origin
校验时，任意网页都能读走全部会话并让 agent 执行代码）。

非浏览器客户端（curl / CLI / Streamlit / 第三方 WS 客户端）不带 Origin，
一律放行 —— 没有鉴权的前提下，伪造 Origin 本来也不难，Origin 只用来挡
"浏览器自动带上的"那种来源。
"""
from typing import List, Optional

from infra.config import config


def allowed_origins() -> List[str]:
    """把配置里的逗号分隔串拆成 origin 列表。"""
    raw = str(getattr(config, "cors_allowed_origins", "") or "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def origin_allowed(origin: Optional[str]) -> bool:
    """这个 Origin 能不能访问后端。None / 空串（非浏览器客户端）→ 放行。"""
    if not origin:
        return True
    allowed = allowed_origins()
    if "*" in allowed:
        return True
    return origin.rstrip("/") in {item.rstrip("/") for item in allowed}
```

- [ ] **Step 5: 接到 main.py**

`backend/main.py` 第 11 行的导入加上 `WebSocket`：

```python
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket
```

在导入区加：

```python
from backend.origin_guard import allowed_origins, origin_allowed
```

把第 35-46 行（CORS 中间件 + `endpoint.register_route(app, "/pubsub")`）整段替换为：

```python
app.add_middleware(
    CORSMiddleware,
    # 本地单用户没有 cookie/token 鉴权，用不到凭证模式；
    # `allow_origins=["*"]` 与 `allow_credentials=True` 本身也是无效组合，
    # 浏览器会直接拒绝带凭证的响应。
    # origin 白名单见 backend/origin_guard.py（局域网访问要把自己前端的
    # 地址写进 CORS_ALLOWED_ORIGINS）。
    allow_origins=allowed_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.websocket("/pubsub")
async def pubsub_route(websocket: WebSocket):
    """自己挂 /pubsub：握手前校验 Origin，再交给 PubSubEndpoint 的主循环。

    不用 `endpoint.register_route()` 是因为它直接进 main_loop，没有拦截点。
    `main_loop` 内部会 `accept()`，所以这里先 `close(1008)` 就能拒绝握手
    （TestClient 表现为 `websocket_connect` 抛 WebSocketDisconnect，已实测）。
    """
    origin = websocket.headers.get("origin")
    if not origin_allowed(origin):
        logger.warning("ws", f"拒绝来源 {origin} 的 WebSocket 握手")
        await websocket.close(code=1008)
        return
    await endpoint.main_loop(websocket)
```

- [ ] **Step 6: 补 .env.example**

在 `.env.example` 的 `# ----- 运行参数 -----` 段（`SESSION_TTL_S=3600` 之后）加：

```
# 允许访问后端的浏览器 origin（逗号分隔；* = 不限制，不建议）。
# 从局域网其它设备访问时，把前端实际地址写进来，例如 http://192.168.1.10:3000
CORS_ALLOWED_ORIGINS=http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173
```

- [ ] **Step 7: 跑测试确认通过**

Run: `pytest tests/test_origin_guard.py -v`
Expected: 5 passed。

- [ ] **Step 8: 跑相关回归**

Run: `pytest tests/test_backend.py tests/test_c01_auth.py tests/test_artifact_delivery.py -v`
Expected: 全绿（这些用例都不带 Origin，行为不变）。

- [ ] **Step 9: 提交**

```bash
git add backend/origin_guard.py backend/main.py infra/config.py .env.example tests/test_origin_guard.py
git commit -m "fix(security): CORS 收敛到 origin 白名单，WebSocket 握手校验 Origin"
```

---

### Task 2: python_exec 静态检查拦下 getattr / __dict__ 绕过

对应审阅发现 #2 前半（实测 `import os; getattr(os,"system")("...")` 能通过 `blocking_findings`）。

**Files:**
- Modify: `tools/python_exec.py`（`check_code()` 里的 getattr 分支，约 317-327 行；新增两个常量）
- Test: `tests/test_code_exec.py`（追加用例）

**Interfaces:**
- Consumes: 现有 `Finding` / `Severity` / `check_code` / `blocking_findings`
- Produces: 新增模块级常量 `DANGEROUS_ATTR_NAMES: Set[str]`、`DANGEROUS_ATTR_OWNERS: Set[str]`；`check_code` 对危险属性访问产出 `Severity.BLOCK` 的 finding（code 分别为 `dangerous_attr_access` / `dynamic_attr_access` / `dangerous_dict_access`）。`import os` 仍是 WARN（`test_findings_carry_severity_and_code` 断言不能破）。

- [ ] **Step 1: 写失败的测试**

在 `tests/test_code_exec.py` 的"1. 静态检查"段末尾追加：

```python
@pytest.mark.parametrize("code", [
    'import os\ngetattr(os, "system")("echo hi")',
    'import builtins\ngetattr(builtins, "__import__")("subprocess")',
    'import os\ngetattr(os, "spaw" + "nv")("cmd")',
    'import importlib\ngetattr(importlib, "import" + "_module")("subprocess")',
    'import builtins\nbuiltins.__dict__["__import__"]("os")',
])
def test_static_check_blocks_getattr_bypass(code):
    """getattr / __dict__ 是绕过黑名单最直接的两条路，必须硬拦。"""
    hard = blocking_findings(check_code(code))
    assert hard, f"{code!r} 绕过了静态检查"


def test_getattr_on_plain_object_still_allowed():
    """误伤检查：普通对象上的动态属性读取不能被拦（agent 的数据脚本常用）。"""
    code = 'row = object()\nname = "value"\ngetattr(row, name)'
    assert blocking_findings(check_code(code)) == []
```

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_code_exec.py -k "getattr" -v`
Expected: FAIL —— `test_static_check_blocks_getattr_bypass` 报 `assert []`（现在只产 WARN）。

- [ ] **Step 3: 加常量**

在 `tools/python_exec.py` 的 `DANGEROUS_QUALIFIED_CALLS` 定义之后加：

```python
#: 通过 getattr/setattr 间接取到的危险属性名（大小写不敏感匹配）。
#: 只列"能执行命令 / 动态执行代码 / 起子进程"的入口 —— 数据处理常用的
#: `getattr(row, col)` 不受影响（见 DANGEROUS_ATTR_OWNERS 的窄化规则）。
DANGEROUS_ATTR_NAMES: Set[str] = {
    "eval", "exec", "compile", "__import__", "import_module",
    "system", "popen", "startfile",
    "execv", "execve", "execl", "execle", "execlp", "execvp",
    "spawnl", "spawnv", "spawnve", "posix_spawn", "posix_spawnp",
    "fork", "forkpty", "cdll", "cdll",
}

#: 属性名**不是字面量**时，只有第一参数是这些模块/对象才拦。
#: 窄化是为了不误伤 `getattr(obj, dynamic_name)` 这类正常写法。
DANGEROUS_ATTR_OWNERS: Set[str] = {
    "os", "sys", "builtins", "importlib", "ctypes", "subprocess", "shutil", "pty",
}
```

- [ ] **Step 4: 改 check_code**

把 `tools/python_exec.py` 里这段（约 317-327 行）：

```python
            # getattr/setattr 只在裸调用时提醒(减少误报)
            if isinstance(node.func, ast.Name) and dotted in ("getattr", "setattr"):
                findings.append(
                    Finding(
                        Severity.WARN,
                        "getattr_bypass",
                        f"不建议调用 {dotted}()(第 {lineno} 行):"
                        f"常用它绕过静态检查",
                        lineno,
                    )
                )
```

替换为：

```python
            # getattr/setattr：静态看不到最终目标，按"能不能证明安全"处理
            if isinstance(node.func, ast.Name) and dotted in ("getattr", "setattr"):
                owner = _dotted_name(node.args[0]) if node.args else ""
                owner_root = owner.split(".")[0] if owner else ""
                target = node.args[1] if len(node.args) > 1 else None
                attr_name = (
                    target.value
                    if isinstance(target, ast.Constant) and isinstance(target.value, str)
                    else None
                )
                if attr_name is None and owner_root in DANGEROUS_ATTR_OWNERS:
                    # 危险模块 + 属性名不是字面量（拼接/变量）→ 静态无法判断，拦
                    findings.append(
                        Finding(
                            Severity.BLOCK,
                            "dynamic_attr_access",
                            f"禁止对 {owner_root} 用 {dotted}() 且属性名不是字面量"
                            f"(第 {lineno} 行):拼接出来的属性名能绕开静态检查",
                            lineno,
                        )
                    )
                elif attr_name is not None and attr_name.lower() in DANGEROUS_ATTR_NAMES:
                    findings.append(
                        Finding(
                            Severity.BLOCK,
                            "dangerous_attr_access",
                            f"禁止 {dotted}(..., {attr_name!r})(第 {lineno} 行):"
                            f"它是动态执行 / 命令执行的入口",
                            lineno,
                        )
                    )
                else:
                    findings.append(
                        Finding(
                            Severity.WARN,
                            "getattr_bypass",
                            f"不建议调用 {dotted}()(第 {lineno} 行):"
                            f"常用它绕过静态检查",
                            lineno,
                        )
                    )

        # --- __dict__ 下标取危险属性（builtins.__dict__["__import__"]）---
        if isinstance(node, ast.Subscript):
            owner = _dotted_name(node.value)
            if owner.endswith("__dict__"):
                key = node.slice
                name = (
                    key.value
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                    else None
                )
                if name is None or name.lower() in DANGEROUS_ATTR_NAMES:
                    findings.append(
                        Finding(
                            Severity.BLOCK,
                            "dangerous_dict_access",
                            f"禁止从 {owner} 用下标取属性(第 {lineno} 行):"
                            f"能绕开 getattr 检查拿到动态执行入口",
                            lineno,
                        )
                    )
```

- [ ] **Step 5: 跑测试确认通过**

Run: `pytest tests/test_code_exec.py -v`
Expected: 全绿，包括新增 6 个用例与既有的 `test_static_check_allows_normal_code`、`test_findings_carry_severity_and_code`（`import os` 仍只 WARN）。

- [ ] **Step 6: 提交**

```bash
git add tools/python_exec.py tests/test_code_exec.py
git commit -m "fix(python_exec): 静态检查拦下 getattr / __dict__ 绕过"
```

---

### Task 3: python_exec 超时后杀掉整棵进程树（Windows）

对应审阅发现 #2 后半（实测 Windows 没有 `os.killpg`，`start_new_session=True` 不建进程组，只 `proc.kill()` 杀不掉孙进程）。

**Files:**
- Modify: `tools/python_exec.py:42-51`（导入区加 `import subprocess`）、`tools/python_exec.py:854-869`（`_kill_process_group`）
- Test: `tests/test_code_exec.py`（追加用例）

**Interfaces:**
- Consumes: 现有 `_kill_process_group(proc)`（`proc` 是 `asyncio.subprocess.Process`）
- Produces: 同名同签名的 `_kill_process_group`，Windows 分支走 `taskkill /F /T /PID`，POSIX 分支行为不变（`killpg`）

- [ ] **Step 1: 写失败的测试**

在 `tests/test_code_exec.py` 末尾追加：

```python
@pytest.mark.asyncio
async def test_kill_process_group_kills_grandchildren(tmp_path):
    """超时清理必须杀掉整棵进程树。

    实测（2026-12-04）：Windows 上没有 os.killpg，start_new_session 也不建进程组，
    只 proc.kill() 时脚本自己拉起的孙进程会变成孤儿继续跑。
    """
    import asyncio
    import sys

    from tools.python_exec import _kill_process_group

    beat = tmp_path / "beat.txt"
    child_code = (
        "import pathlib, time\n"
        f"p = pathlib.Path(r'{beat.as_posix()}')\n"
        "while True:\n"
        "    p.write_text(str(time.time()))\n"
        "    time.sleep(0.1)\n"
    )
    parent_code = (
        "import subprocess, sys, time\n"
        "child = " + repr(child_code) + "\n"
        "subprocess.Popen([sys.executable, '-c', child])\n"
        "time.sleep(60)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", parent_code, start_new_session=True
    )
    for _ in range(100):
        if beat.exists():
            break
        await asyncio.sleep(0.1)
    assert beat.exists(), "孙进程没起来"

    _kill_process_group(proc)
    await asyncio.sleep(1.0)
    mtime1 = beat.stat().st_mtime_ns
    await asyncio.sleep(1.5)
    mtime2 = beat.stat().st_mtime_ns
    assert mtime1 == mtime2, "孙进程在清理后仍然活着（心跳还在写）"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_code_exec.py -k grandchildren -v`
Expected: Windows 上 FAIL —— `assert mtime1 == mtime2`（心跳还在写，说明孙进程活着）；POSIX 上可能已通过（`killpg` 生效），两种结果都继续下一步。

- [ ] **Step 3: 加导入**

`tools/python_exec.py` 的导入区（第 42-47 行）在 `import shutil` 之后加一行：

```python
import subprocess
```

- [ ] **Step 4: 改 _kill_process_group**

把 `tools/python_exec.py:854-869` 整个函数替换为：

```python
def _kill_process_group(proc) -> None:
    """超时后杀掉整棵进程树。

    POSIX：子进程用 `start_new_session=True` 起在独立进程组里，`killpg` 整组杀。
    Windows：**没有进程组**，`start_new_session` 也不生效（实测），只能
    `taskkill /T` 按进程树杀 —— 只 `proc.kill()` 的话，脚本自己拉起的孙进程
    会变成孤儿继续跑（2026-12-04 实测）。
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            downgrade(exc, where="tools/python_exec.py")
        try:
            proc.kill()
        except OSError as exc:
            downgrade(exc, where="tools/python_exec.py")
        return

    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), 9)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError as exc:
            downgrade(exc, where="tools/python_exec.py")
```

- [ ] **Step 5: 跑测试确认通过**

Run: `pytest tests/test_code_exec.py -v`
Expected: 全绿（Windows 与 POSIX 都应通过 —— `killpg` 与 `taskkill /T` 都能杀到孙进程）。

- [ ] **Step 6: 提交**

```bash
git add tools/python_exec.py tests/test_code_exec.py
git commit -m "fix(python_exec): Windows 超时后按进程树清理（taskkill /T）"
```

---

### Task 4: 前端"本轮进行中"标志（切会话不再串台）

对应审阅发现 #3（`busy` 只看 `pendingIndex`，首个 delta 到达前是 false，此时切会话会把旧回答灌进新会话）。

**Files:**
- Modify: `frontend/src/App.vue`（`data` / `computed.busy` / `onSend` / `handleMessageFinal` / `handleError` / `handleDisconnected` / `clearConversation`）

**Interfaces:**
- Consumes: `wsService` 的 `EV.MESSAGE_FINAL` / `EV.ERROR` / `EV.DISCONNECTED` 事件（已有；`DISCONNECTED` 目前是 `initWebSocket` 里的内联箭头回调）
- Produces: `App.vue` 的 data 字段 `turnInFlight: boolean`；`busy` 计算属性变成 `turnInFlight || pendingIndex >= 0`（`selectSession` / `createSession` / `removeSession` 已经在用它做守卫，不用改调用点）

- [ ] **Step 1: 改 data 与 busy**

`frontend/src/App.vue` 的 `data()` 里，在 `pendingIndex: -1,` 之后加：

```js
      // 本轮是否已发出、还没收尾。**不能只靠 pendingIndex**：
      // onSend 会把它置 -1，首个 message_delta 到达前（意图判别 + 规划，
      // 几秒到几十秒）busy 是 false —— 这时切会话，旧轮的 delta 会灌进新会话。
      turnInFlight: false,
```

`computed.busy` 改成：

```js
    busy() {
      return this.turnInFlight || this.pendingIndex >= 0
    },
```

- [ ] **Step 2: 置位与复位**

`onSend(text)` 改成：

```js
    onSend(text) {
      this.messages.push({ role: 'user', content: text })
      this.pendingIndex = -1
      this.turnInFlight = true
      this.startTurn('')
      wsService.chat(text)
    },
```

`handleMessageFinal(payload)` 末尾的 `this.pendingIndex = -1` 之后加一行 `this.turnInFlight = false`：

```js
      this.pendingIndex = -1
      this.turnInFlight = false
      this.endTurn()
```

`handleError(payload)` 同样在 `this.pendingIndex = -1` 之后加 `this.turnInFlight = false`。

把 `wsService.on(EV.DISCONNECTED, () => { this.isConnected = false })` 改成（断线时不能把用户永久锁在"忙"里）：

```js
      wsService.on(EV.DISCONNECTED, () => {
        this.isConnected = false
        // 断线后这一轮收不到 final 了，必须放开，否则再也切不了会话
        this.turnInFlight = false
      })
```

`clearConversation()` 里加 `this.turnInFlight = false`（正常路径下 busy 守卫不会让它在飞行中被调用，这里是兜底）。

- [ ] **Step 3: 构建验证**

Run（在前端目录）：`cd frontend; npm run build`
Expected: 构建成功，无报错。

- [ ] **Step 4: 手动验证（前端没有自动化测试，这是唯一验证手段）**

1. 启动后端 `python backend/main.py` 与前端 `cd frontend; npm run dev`。
2. 发一条需要几秒才回答的消息（例如"帮我规划一个三天的行程"）。
3. **在回答开始出现之前**立刻点侧栏另一条会话。
4. Expected: 侧栏点击被忽略（会话不变），等这条回答完整显示后再点可以正常切换。
5. 反证（改前行为）：去掉 `turnInFlight` 时，第 3 步会把旧回答的尾巴显示在新会话里。

- [ ] **Step 5: 提交**

```bash
git add frontend/src/App.vue
git commit -m "fix(frontend): 本轮进行中标志，堵住切会话串台的窗口"
```

---

### Task 5: 前端事件监听可注销

对应审阅发现 #11（`beforeUnmount` 只注销 3 个 handler，其余用匿名箭头注册，无法按引用 `off`）。

**Files:**
- Modify: `frontend/src/App.vue`（`data` / `initWebSocket` / `beforeUnmount`）

**Interfaces:**
- Consumes: `wsService.on(event, handler)` / `wsService.off(event, handler)`
- Produces: `App.vue` 的 data 字段 `_wsHandlers: Array<[string, Function]>` 与方法 `_on(event, handler)`

- [ ] **Step 1: 加注册辅助与记录**

`data()` 里加：

```js
      // 所有通过 _on 注册的 [event, handler]，卸载时统一 off
      _wsHandlers: [],
```

`methods` 里加：

```js
    _on(event, handler) {
      wsService.on(event, handler)
      this._wsHandlers.push([event, handler])
    },
```

- [ ] **Step 2: initWebSocket 全部改走 _on**

把 `initWebSocket()` 里所有 `wsService.on(EV.XXX, ...)` 调用逐个换成 `this._on(EV.XXX, ...)`（事件名与回调体一字不改，只换接收者）。

- [ ] **Step 3: beforeUnmount 统一注销**

```js
  beforeUnmount() {
    this._wsHandlers.forEach(([event, handler]) => wsService.off(event, handler))
    this._wsHandlers.length = 0
  },
```

- [ ] **Step 4: 构建验证**

Run（在前端目录）：`cd frontend; npm run build`
Expected: 构建成功。

- [ ] **Step 5: 手动验证**

1. `cd frontend; npm run dev`，打开页面，发一条消息确认事件（思考 / 工具 / 回答）正常。
2. 临时在 `App.vue` 的 `mounted()` 末尾加一行 `console.log('[dbg] handlers', this._wsHandlers.length)`，刷新页面。
3. Expected: 控制台打印的条数等于 `initWebSocket` 里注册的事件数（21 条：CONNECTED、DISCONNECTED、THINKING、PLAN、TOOL_CALL、TOOL_RESULT、TOOL_ERROR、MESSAGE_DELTA、MESSAGE_FINAL、SKILL_LEARNED、GOAL_ROUND、GOAL_CONTINUE、GOAL_STOP、GOAL_PREP_ONLY、SUBAGENT_SPAWNED、SUBAGENT_PROGRESS、SUBAGENT_DONE、FEEDBACK_ACK、TEACHING_INTERACTIVE、CLARIFICATION_REQUEST、ERROR）—— 说明每个 `on` 都被登记，卸载时能全部 `off`。
4. 验证完**删掉这行 debug**，再跑一次 `npm run build` 确认构建通过。

- [ ] **Step 6: 提交**

```bash
git add frontend/src/App.vue
git commit -m "fix(frontend): 事件监听统一登记，卸载时全部注销"
```

---

### Task 6: 技能写入原子化 + persist 降级旧版本 + registry 记录多 active 冲突

对应审阅发现 #4（`persist()` 不降级旧版本、`update_skill` 先写新再降级、写文件非原子；registry docstring 声称记录多 active 冲突但代码没有）。

**Files:**
- Modify: `skills/manager.py`（新增模块函数 `_atomic_write_yaml` 与方法 `_demote_other_versions`；改 `persist` 与 `update_skill`）
- Modify: `skills/registry.py`（`_index` / `reload` / 新增 `active_conflicts`）
- Test: `tests/test_m3_04_skill_versioning.py`（追加用例）

**Interfaces:**
- Consumes: 现有 `SkillStore._search_roots()`、`SkillStore._version_files(name, version)`、`SkillRegistry._index/reload`
- Produces:
  - `skills.manager._atomic_write_yaml(path: Path, data: Dict) -> None`
  - `SkillStore._demote_other_versions(skill_name: str, keep_version: str) -> List[str]`（返回被改写的文件路径）
  - `SkillRegistry.active_conflicts() -> Dict[str, List[str]]`（`{技能名: [同时 active 的版本...]}`，无冲突时为空 dict）

- [ ] **Step 1: 写失败的测试**

在 `tests/test_m3_04_skill_versioning.py` 末尾追加：

```python
def test_persist_demotes_other_versions(store):
    """persist 一个同名新版本后，只能有一个 active。"""
    skill_store, skills_dir = store
    from skills.models import Skill

    new_skill = Skill(
        name="demo",
        version="2.0.0",
        capability="a",
        method="brand new",
        patterns=["demo"],
        steps=[],
        source="taught",
    )
    assert skill_store.persist(new_skill) is not None

    actives = []
    for path in skills_dir.rglob("demo@*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if data.get("active"):
            actives.append(path.name)
    assert actives == ["demo@2.0.0.yaml"], f"同时 active 的版本: {actives}"


def test_registry_reports_multiple_active_conflict(tmp_path):
    """磁盘上真出现两个 active 时，registry 必须报出来而不是静默取最后一个。"""
    import skills.manager as mgr
    from skills.registry import SkillRegistry

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    for version in ("1.0.0", "1.0.1"):
        (skills_dir / f"demo@{version}.yaml").write_text(
            f"name: demo\nversion: {version}\ncapability: a\n"
            f"method: m\npatterns: [demo]\nsteps: []\nactive: true\n",
            encoding="utf-8",
        )
    store = mgr.SkillStore(str(skills_dir))
    conflicts = store._registry.active_conflicts()
    assert conflicts.get("demo") == ["1.0.0", "1.0.1"]
    # 冲突时取数值最大的版本，行为确定（不再依赖目录遍历顺序）
    assert store.get_by_name("demo").version == "1.0.1"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_m3_04_skill_versioning.py -k "persist_demotes or multiple_active" -v`
Expected: FAIL —— 第一个用例得到 `['demo@1.0.0.yaml', 'demo@2.0.0.yaml']`；第二个报 `AttributeError: 'SkillRegistry' object has no attribute 'active_conflicts'`。

- [ ] **Step 3: 加原子写与降级方法**

`skills/manager.py` 的 `_bump_version` 之后加模块函数：

```python
def _atomic_write_yaml(path: Path, data: Dict) -> None:
    """先写临时文件再 replace —— 崩溃不会留下半截 YAML。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    tmp.replace(path)
```

在 `SkillStore` 里（`_next_version` 之前）加方法：

```python
    def _demote_other_versions(self, skill_name: str, keep_version: str) -> List[str]:
        """把同名其它版本文件标记 active: false。返回改写过的文件路径。

        顺序很关键：**先降级再写新版本**。反过来（先写新 active）时中途崩溃
        会留下两个 active；先降级时中途崩溃只是暂时没有 active，registry 会
        回落到最大版本号，语义仍然确定。
        """
        written: List[str] = []
        keep_stem = f"{skill_name}@{keep_version}"
        for root in self._search_roots():
            if not root.exists():
                continue
            for path in root.rglob(f"{skill_name}@*.yaml"):
                if path.stem == keep_stem:
                    continue
                try:
                    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                except (OSError, yaml.YAMLError) as exc:
                    self.logger.warning("Skills", f"读取旧版本失败 {path}: {exc}")
                    continue
                if not data.get("active"):
                    continue
                data["active"] = False
                try:
                    _atomic_write_yaml(path, data)
                    written.append(str(path))
                except OSError as exc:
                    self.logger.error("Skills", f"降级旧版本失败 {path}: {exc}")
        return written
```

- [ ] **Step 4: 改 persist**

`skills/manager.py` 的 `persist()` 里，把写文件那段：

```python
            data = skill.to_dict()
            data["active"] = True
            path = target_dir / f"{skill.name}@{skill.version}.yaml"
            path.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
```

替换为：

```python
            data = skill.to_dict()
            data["active"] = True
            path = target_dir / f"{skill.name}@{skill.version}.yaml"
            _atomic_write_yaml(path, data)
```

并在其后（`except` 之前）加一行降级：

```python
        # 同名旧版本必须让位，否则磁盘上会有两个 active（registry 只能猜）
        self._demote_other_versions(skill.name, skill.version)
```

- [ ] **Step 5: 改 update_skill**

`skills/manager.py` 的 `update_skill()` 里，把"写新版本文件 + 逐个降级旧版本"整段（从 `new_path = source_path.parent / ...` 到 `written.append(str(old_path))` 的 for 循环结束）替换为：

```python
        # 先降级旧版本，再原子写新版本（顺序理由见 _demote_other_versions）
        written = self._demote_other_versions(skill_name, new_version)

        new_path = source_path.parent / f"{skill_name}@{new_version}.yaml"
        try:
            _atomic_write_yaml(new_path, data)
        except OSError as exc:
            self.logger.error("Skills", f"update_skill: 写入失败 {new_path}: {exc}")
            return []
        written.append(str(new_path))
```

（`data` 在这一步之前已经 `data.update(updates)` 并设好 `version` / `active` / `updated_at`，保持不动。）

- [ ] **Step 6: registry 记录冲突**

`skills/registry.py`：

`__init__` 里加字段：

```python
        # name -> 同时标记 active 的版本列表（磁盘上出现多个 active 时非空）
        self._active_conflicts: Dict[str, List[str]] = {}
```

`_index()` 里的 active 分支改成：

```python
        # 加载时遇到 active=true 标记
        if getattr(skill, "active", False):
            prev = self._active_versions.get(skill.name)
            if prev is not None and prev != skill.version:
                bucket = self._active_conflicts.setdefault(skill.name, [prev])
                if skill.version not in bucket:
                    bucket.append(skill.version)
                self.logger.warning(
                    "Skills",
                    f"技能 {skill.name} 有多个 active 版本 {bucket}，"
                    f"取数值最大者（不再依赖加载顺序）",
                )
            self._active_versions[skill.name] = skill.version
```

`reload()` 里补 `self._active_conflicts.clear()`，并在末尾的自动选择循环之后加：

```python
        # 冲突时用最大版本号覆盖"最后加载者胜出"，行为确定
        for name, versions in self._active_conflicts.items():
            self._active_versions[name] = _max_version(versions)
```

并新增公开方法：

```python
    def active_conflicts(self) -> Dict[str, List[str]]:
        """磁盘上同时标记 active 的版本（正常应为空）。"""
        return {name: list(versions) for name, versions in self._active_conflicts.items()}
```

- [ ] **Step 7: 跑测试确认通过**

Run: `pytest tests/test_m3_04_skill_versioning.py tests/test_backend.py tests/test_skill_harvest.py -v`
Expected: 全绿（含新增 2 个用例；既有的"旧版本保留可回滚"用例不受影响，因为降级只改 `active` 字段，不删文件）。

- [ ] **Step 8: 提交**

```bash
git add skills/manager.py skills/registry.py tests/test_m3_04_skill_versioning.py
git commit -m "fix(skills): 原子写 + 先降级后写新版本，registry 记录多 active 冲突"
```

---

### Task 7: 补丁审批加锁 + 幂等

对应审阅发现 #5（`_next_version` 无锁、审批接口无锁无幂等：并发批准会撞同一个版本号覆盖文件；重复批准会多产一个版本）。

**Files:**
- Modify: `skills/manager.py`（`SkillStore.__init__` 加 `threading.RLock`；`persist` / `update_skill` 整体加锁）
- Modify: `backend/main.py:905-1012`（`approve_patch` 拆成"加锁外壳 + `_approve_patch_impl`"，并加 409 幂等守卫）
- Test: `tests/test_backend.py`（追加用例）

**Interfaces:**
- Consumes: `core.memory.MemoryStore.add_pending_patch / get_patch / approve_patch`、`skills.manager.SkillStore.update_skill`
- Produces: `backend/main.py` 里的模块级 `asyncio.Lock`（`_patch_approve_lock`）与私有函数 `_approve_patch_impl(patch_id: str)`；`POST /api/patches/{id}/approve` 对已决定的补丁返回 **409**

- [ ] **Step 1: 写失败的测试**

在 `tests/test_backend.py` 末尾追加：

```python
def test_approve_patch_twice_returns_conflict(client, tmp_path, monkeypatch):
    """同一个补丁批准两次：第二次必须 409，不能再产一个技能版本。"""
    import core.memory as memory_mod
    import skills.manager as mgr
    from core.memory import MemoryStore, SkillPatch

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\n"
        "method: old\npatterns: [demo]\nsteps: []\n",
        encoding="utf-8",
    )
    memory_store = MemoryStore(base_path=tmp_path / "memory")
    memory_store.add_pending_patch(
        SkillPatch(
            id="patch_twice",
            trace_id="t1",
            timestamp="2026-12-04T10:00:00",
            target_skill="demo",
            patch_type="improve_skill",
            diagnosis="d",
            suggestion={"method": "new"},
            confidence=0.9,
        )
    )

    original_store = mgr._store
    mgr._store = mgr.SkillStore(str(skills_dir))
    monkeypatch.setattr(memory_mod, "_memory_store", memory_store)
    monkeypatch.setattr("backend.main.config.self_evolution_enabled", True)
    try:
        first = client.post("/api/patches/patch_twice/approve")
        assert first.status_code == 200
        second = client.post("/api/patches/patch_twice/approve")
        assert second.status_code == 409
        versions = sorted(p.name for p in skills_dir.glob("demo@*.yaml"))
        assert versions == ["demo@1.0.0.yaml", "demo@1.0.1.yaml"], versions
    finally:
        mgr._store = original_store
```

（`tests/test_backend.py` 里 `import core.memory as memory_mod` 原本写在别的用例函数内部，所以这里在用例里自己导入。）

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_backend.py -k approve_patch_twice -v`
Expected: FAIL —— 第二次返回 200，且多出 `demo@1.0.2.yaml`。

- [ ] **Step 3: SkillStore 写入加锁**

`skills/manager.py` 顶部导入区加：

```python
import threading
```

`SkillStore.__init__` 里（`self.path.mkdir(...)` 之后）加：

```python
        # 版本号分配 + 写文件 + 降级旧版本必须是一个临界区：
        # 并发调用（审批接口 / CLI）会算出同一个新版本号互相覆盖。
        self._write_lock = threading.RLock()
```

把 `persist()` 与 `update_skill()` 的方法体各自包进 `with self._write_lock:`（只缩进方法体，不改逻辑；`persist` 的 `return None` / `return path` 与 `update_skill` 的 `return []` / `return written` 保持在锁内）。

- [ ] **Step 4: 审批接口加锁 + 幂等**

`backend/main.py`：

在 `@app.post("/api/patches/{patch_id}/approve")` 之前加模块级锁：

```python
#: 补丁审批串行闸门：版本号分配与写盘不能并发（见 skills/manager.py 的 _write_lock）
_patch_approve_lock = asyncio.Lock()
```

把原来的 `async def approve_patch(patch_id: str):` 改名为 `async def _approve_patch_impl(patch_id: str):`（函数体一字不改），并在它上面新增路由外壳：

```python
@app.post("/api/patches/{patch_id}/approve")
@require_auth
async def approve_patch(patch_id: str):
    """人工审批补丁：串行 + 幂等（已决定的补丁返回 409）。"""
    async with _patch_approve_lock:
        return await _approve_patch_impl(patch_id)
```

在 `_approve_patch_impl` 里，`patch = store.get_patch(patch_id)` 与 `if patch is None: raise 404` 之后加：

```python
    if getattr(patch, "status", "") in ("approved", "rejected"):
        raise HTTPException(
            status_code=409, detail=f"patch already {patch.status}: {patch_id}"
        )
```

- [ ] **Step 5: 跑测试确认通过**

Run: `pytest tests/test_backend.py -v`
Expected: 全绿（新增用例通过；既有审批用例仍 200）。

- [ ] **Step 6: 提交**

```bash
git add backend/main.py skills/manager.py tests/test_backend.py
git commit -m "fix(patches): 审批串行加锁 + 重复审批返回 409"
```

---

### Task 8: 产物列表不再被坏条目打崩

对应审阅发现 #6（`sorted(root.rglob("*"), key=lambda p: p.stat().st_mtime)` 对每个条目 `stat()` 且未捕获异常，一个断链软链或并发删除就让整个列表 500）。

**Files:**
- Modify: `backend/main.py:1131-1160`（`list_artifacts` 的遍历与排序）
- Test: `tests/test_artifact_delivery.py`（追加用例）

**Interfaces:**
- Consumes: 现有 `within(path, root)`、`_ARTIFACT_ROOT`
- Produces: `list_artifacts` 的返回结构不变（`{"artifacts": [...], "count": n}`）；坏条目被跳过并写 warning

- [ ] **Step 1: 写失败的测试**

在 `tests/test_artifact_delivery.py` 末尾追加：

```python
def test_list_artifacts_survives_stat_failure(artifact_client, monkeypatch):
    """某个条目 stat 失败时，列表接口不能 500（改前会在排序 key 的 stat() 上炸）。

    用 monkeypatch 造失败而不是造断链软链：软链在 Windows 上要管理员/开发者模式，
    测试会变成 skip，等于没测。
    """
    from pathlib import Path

    c, ws = artifact_client
    (ws / "good.txt").write_text("ok", encoding="utf-8")
    (ws / "flaky.txt").write_text("x", encoding="utf-8")

    real_stat = Path.stat

    def flaky_stat(self, *args, **kwargs):
        if self.name == "flaky.txt":
            raise OSError("simulated stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)

    resp = c.get("/api/artifacts")
    assert resp.status_code == 200
    names = [item["name"] for item in resp.json()["artifacts"]]
    assert "good.txt" in names
    assert "flaky.txt" not in names
```

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_artifact_delivery.py -k stat_failure -v`
Expected: FAIL —— `assert 500 == 200`（旧代码在 `sorted(..., key=lambda p: p.stat().st_mtime)` 上抛 OSError）。

- [ ] **Step 3: 改 list_artifacts**

把 `backend/main.py:1131-1159` 的遍历段：

```python
    items = []
    for path in sorted(root.rglob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
        if not path.is_file():
            continue
        # `_run` 是 python_exec 的**常驻执行目录**(相对路径要跨调用有效)，
        # 里面的文件会作为产物复制到根目录。列出来会跟根目录重复，所以跳过。
        try:
            if "_run" in path.relative_to(root).parts:
                continue
        except Exception as exc:
            downgrade(exc, where='backend/main.py')
        # 软链指向工作区外的不列 —— 列出来点开就是 400，
        # 「列表里有、下载不了」比不列更让人困惑。
        if not within(path, root):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        rel = str(path.relative_to(root)).replace("\\", "/")
        items.append({
            "name": path.name,
            "path": rel,
            "size": stat.st_size,
            "modified": stat.st_mtime,
            "url": f"/api/artifacts/{rel}",
        })
        if len(items) >= max(1, min(limit, 500)):
            break
```

替换为：

```python
    # 先筛再排序：**每个条目都可能 stat 失败**（断链软链、并发删除、
    # 权限不足），放在排序的 key 里会让整个列表 500（2026-12-04 审阅）。
    candidates = []
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            # `_run` 是 python_exec 的**常驻执行目录**(相对路径要跨调用有效)，
            # 里面的文件会作为产物复制到根目录。列出来会跟根目录重复，所以跳过。
            if "_run" in path.relative_to(root).parts:
                continue
            # 软链指向工作区外的不列 —— 列出来点开就是 400，
            # 「列表里有、下载不了」比不列更让人困惑。
            if not within(path, root):
                continue
            stat = path.stat()
        except (OSError, ValueError) as exc:
            logger.warning("artifacts", f"跳过无法读取的条目 {path}: {exc}")
            continue
        candidates.append((stat.st_mtime, path, stat))

    items = []
    for _, path, stat in sorted(candidates, key=lambda t: t[0], reverse=True):
        rel = str(path.relative_to(root)).replace("\\", "/")
        items.append({
            "name": path.name,
            "path": rel,
            "size": stat.st_size,
            "modified": stat.st_mtime,
            "url": f"/api/artifacts/{rel}",
        })
        if len(items) >= max(1, min(limit, 500)):
            break
```

- [ ] **Step 4: 跑测试确认通过**

Run: `pytest tests/test_artifact_delivery.py -v`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git add backend/main.py tests/test_artifact_delivery.py
git commit -m "fix(artifacts): 列表先筛后排序，坏条目不再打崩接口"
```

---

### Task 9: 软删除与 FTS 清理放进同一事务

对应审阅发现 #7（`soft_delete` 先提交主表、再用另一条连接清 FTS，清失败只 warning → 索引留孤儿行）。

**Files:**
- Modify: `core/memory_db.py:711-727`（`soft_delete`）
- Test: `tests/test_memory_db.py`（追加用例）

**Interfaces:**
- Consumes: 现有 `MemoryDB._connect()`、`memories` / `memories_fts` 表
- Produces: `soft_delete(id) -> bool` 签名不变；主表标记与 FTS 摘除在同一事务里，失败整体回滚

- [ ] **Step 1: 写失败的测试**

在 `tests/test_memory_db.py` 末尾追加：

```python
def test_soft_delete_removes_fts_row(tmp_path):
    """软删除后 FTS 里不能残留这一行（否则索引随时间膨胀）。"""
    from core.memory_db import MemoryDB

    db = MemoryDB(db_path=tmp_path / "memory.db")
    entry = db.add(type="context", content="用户偏好：回答要简短")
    assert db.soft_delete(entry.id) is True

    conn = db._connect()
    try:
        left = conn.execute(
            "SELECT COUNT(*) FROM memories_fts WHERE id = ?", (entry.id,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert left == 0, "FTS 索引里还留着已删除的行"


def test_soft_delete_does_not_use_second_connection(tmp_path, monkeypatch):
    """主表标记与 FTS 摘除必须同一事务：不能再走 _remove_from_fts 的第二条连接。"""
    from core.memory_db import MemoryDB

    db = MemoryDB(db_path=tmp_path / "memory.db")
    entry = db.add(type="context", content="会被同一事务清掉的一条")

    def boom(_id):
        raise AssertionError("soft_delete 仍在用第二条连接清 FTS")

    monkeypatch.setattr(db, "_remove_from_fts", boom)
    assert db.soft_delete(entry.id) is True
```

（`db.add(type=..., content=...)` 返回带 `.id` 的条目对象，`_remove_from_fts` 被 `supersede()` 等其它调用方使用，**保留该方法**，只是 `soft_delete` 不再调它。）

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_memory_db.py -k soft_delete -v`
Expected: 第一个用例可能已通过（当前两步实现正常路径能清掉）；**第二个用例必须 FAIL**，报 `AssertionError: soft_delete 仍在用第二条连接清 FTS` —— 这才是这次要钉住的回归。

- [ ] **Step 3: 改 soft_delete**

把 `core/memory_db.py:711-727` 整个方法替换为：

```python
    def soft_delete(self, id: str) -> bool:
        """软删除:标记 deleted + **同步摘掉全文索引**

        只删主表不删索引的话,被"忘掉"的记忆仍会被检索召回(docs/13 §2.9)。

        主表标记与 FTS 摘除放在**同一事务**里：原来是先 commit 主表、再用另一条
        连接清 FTS（清失败只 warning），会留下孤儿索引行并缓慢膨胀
        （2026-12-04 审阅）。检索侧有 `status = 'active'` 过滤所以不会误召回，
        但索引与主表必须保持一致。
        """
        conn = self._connect()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE memories SET status = 'deleted', updated_at = ? WHERE id = ?",
                (datetime.now().isoformat(), id),
            )
            success = cursor.rowcount > 0
            if success:
                cursor.execute("DELETE FROM memories_fts WHERE id = ?", (id,))
            conn.commit()
        except sqlite3.OperationalError as exc:
            conn.rollback()
            self.logger.warning("MemoryDB", f"软删除失败,已回滚({exc}): {id}")
            return False
        finally:
            conn.close()
        return success
```

- [ ] **Step 4: 跑测试确认通过**

Run: `pytest tests/test_memory_db.py tests/test_memory.py -v`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git add core/memory_db.py tests/test_memory_db.py
git commit -m "fix(memory): 软删除与 FTS 清理放进同一事务"
```

---

### Task 10: 会话关闭清空队列 + 回收孤儿身份

对应审阅发现 #8、#9（`close()` 取消 worker 后未开始的 job 永远不会 `task_done()`，`drain()` 会永久挂起；只 init 不说话的连接，其身份永远不被 gc）。

**Files:**
- Modify: `backend/session.py:130-140`（`Session.close`）、`backend/session.py:251-278`（`SessionManager.gc`）
- Test: `tests/test_session.py`（追加用例）

**Interfaces:**
- Consumes: `Session._queue`、`SessionManager._identities` / `_by_conn` / `_sessions`
- Produces: `Session.close()` 结束后 `_queue` 的 unfinished 计数为 0（`drain()` 不会挂起）；`gc()` 额外回收"没有对应 Session 且已过期"的身份

- [ ] **Step 1: 写失败的测试**

在 `tests/test_session.py` 末尾追加：

```python
@pytest.mark.asyncio
async def test_close_then_drain_does_not_hang():
    """close() 之后 drain() 必须能返回（改前未开始的 job 永远不会 task_done）。"""
    import asyncio

    from backend.session import Session

    session = Session(client_id="cid", agent=None)  # type: ignore[arg-type]

    async def slow_job():
        await asyncio.sleep(10)

    session.submit(slow_job)   # 第一个：被 worker 取走并开始跑
    session.submit(slow_job)   # 第二个：还在队列里
    await asyncio.sleep(0.05)

    await session.close()
    await asyncio.wait_for(session.drain(), timeout=2)


@pytest.mark.asyncio
async def test_gc_reclaims_identity_without_session():
    """只 init 从不说话的身份也要被回收（改前 gc 只遍历 _sessions）。"""
    from backend.session import SessionManager

    mgr = SessionManager(ttl_s=0)
    identity = await mgr.issue_identity("conn-1", resume_session_id="s-1")
    await asyncio.sleep(0.01)

    await mgr.gc()

    assert mgr.get_identity(identity.client_id) is None
    assert mgr.resolve_identity("conn-1") is None
```

（该文件顶部若无 `import asyncio` / `import pytest` 则补上。）

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_session.py -v`
Expected: FAIL —— 第一个用例 `asyncio.TimeoutError`（`drain()` 挂起）；第二个用例 `assert mgr.get_identity(...) is None` 失败。

- [ ] **Step 3: 改 Session.close**

把 `backend/session.py:130-140` 替换为：

```python
    async def close(self) -> None:
        """停掉 worker。未开始的任务直接丢弃（会话已过期）。"""
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        # worker 被取消后，队列里没开始的 job 永远不会走到 task_done()，
        # `_queue.join()` 会永久挂起（drain() 用它）。这里补齐计数。
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._queue.task_done()
```

- [ ] **Step 4: 改 SessionManager.gc**

在 `backend/session.py` 的 `gc()` 里，`async with self._lock:` 块内、`to_dispose` 收集循环之后加：

```python
            # 只 init、从不说话的身份没有对应 Session，上面的遍历看不到它们 ——
            # 不单独回收的话 _identities / _by_conn 会随浏览器重连单调增长。
            stale = [
                cid
                for cid, ident in self._identities.items()
                if cid not in self._sessions and now - ident.last_active > self.ttl_s
            ]
            for cid in stale:
                ident = self._identities.pop(cid, None)
                if ident is not None:
                    self._by_conn.pop(ident.conn_id, None)
```

- [ ] **Step 5: 跑测试确认通过**

Run: `pytest tests/test_session.py tests/test_session_serialization.py -v`
Expected: 全绿。

- [ ] **Step 6: 提交**

```bash
git add backend/session.py tests/test_session.py
git commit -m "fix(session): close 清空队列计数，gc 回收孤儿身份"
```

---

### Task 11: 配置模板修正 + CI 一致性闸门

对应审阅发现 #10（`.env.example` 的 `TOOL_CACHE_ENABLED` 全仓无引用、设了静默无效；27 个真实配置项模板里没有；`MCP_ENABLED` / `SOUL_ENABLED` 重复出现）。

**Files:**
- Modify: `.env.example`（删死键、去重复、补齐缺失项）
- Create: `scripts/check_env_example.py`
- Modify: `.github/workflows/ci.yml`（lint job 加一步）
- Test: `tests/test_env_example_consistency.py`（新建）

**Interfaces:**
- Consumes: `infra.config.Config.model_fields`（含 `validation_alias` 的 `AliasChoices`）
- Produces: `scripts/check_env_example.py`（退出码 0 = 模板所有键都能在 config 找到且无重复；非 0 = 列出问题行）

- [ ] **Step 1: 写失败的测试**

创建 `tests/test_env_example_consistency.py`：

```python
""".env.example 的键必须都能在 infra/config.py 找到。

pydantic-settings 的 extra="ignore" 会静默忽略不认识的键 —— 模板里写一个
不存在的开关，用户照着配了、以为生效，其实什么都没发生。
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_env_example_matches_config():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_env_example.py")],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert result.returncode == 0, result.stdout + result.stderr
```

- [ ] **Step 2: 跑测试确认失败**

Run: `pytest tests/test_env_example_consistency.py -v`
Expected: FAIL —— `scripts/check_env_example.py` 不存在（`returncode != 0`）。

- [ ] **Step 3: 写检查脚本**

创建 `scripts/check_env_example.py`：

```python
"""CI 闸门：.env.example 里的键必须在 infra/config.py 里存在，且不重复。

为什么要这道闸：pydantic-settings 的 `extra="ignore"` 会**静默忽略**不认识的键。
模板里写一个不存在的开关，用户照着配了、以为生效，其实什么都没发生
（2026-12-04 审阅发现 TOOL_CACHE_ENABLED 就是这种）。

反方向（config 有、模板没写）只提示、不失败 —— 模板不必列全。

用法：python scripts/check_env_example.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


def template_keys(path: Path) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        match = KEY_RE.match(line)
        if match:
            out.append((lineno, match.group(1).upper()))
    return out


def config_keys() -> set[str]:
    from infra.config import Config

    keys: set[str] = set()
    for name, field in Config.model_fields.items():
        keys.add(name.upper())
        alias = field.validation_alias
        for choice in getattr(alias, "choices", []) or []:
            keys.add(str(choice).upper())
    return keys


def main() -> int:
    tpl = ROOT / ".env.example"
    entries = template_keys(tpl)
    known = config_keys()

    unknown = [(ln, key) for ln, key in entries if key not in known]

    seen: dict[str, int] = {}
    dupes: list[tuple[int, str, int]] = []
    for ln, key in entries:
        if key in seen:
            dupes.append((ln, key, seen[key]))
        else:
            seen[key] = ln

    failed = False
    if unknown:
        failed = True
        print(".env.example 里这些键在 infra/config.py 中不存在（会被静默忽略）:")
        for ln, key in unknown:
            print(f"  {tpl.name}:{ln}: {key}")
    if dupes:
        failed = True
        print(".env.example 里有重复的键（后者覆盖前者）:")
        for ln, key, first in dupes:
            print(f"  {tpl.name}:{ln}: {key}（首次出现在第 {first} 行）")
    if failed:
        return 1

    print(f"OK: {len(entries)} 个键全部能在 config 里找到，无重复。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: 跑脚本看当前问题**

Run: `python scripts/check_env_example.py`
Expected: 退出码 1，列出 `TOOL_CACHE_ENABLED`（不存在）与 `MCP_ENABLED` / `SOUL_ENABLED`（重复）。

- [ ] **Step 5: 修 .env.example**

1. 删除第 115 行 `TOOL_CACHE_ENABLED=false       # 启用工具结果缓存(实验性)`（全仓无引用）。
2. 删除第 141 行 `SOUL_ENABLED=false`（与第 122 行重复，保留 Feature Flags 段那份）。
3. 删除第 143-145 行的 `# ----- MCP 配置 -----` / `MCP_ENABLED=false` / 注释行（与第 40-56 行重复）。
4. 把第 84-98 行的 `# ----- 目标循环 + 子智能体 -----` 整段替换为：

```
# ----- 目标循环 + 子智能体 -----
#
# 目标循环：一轮没做完就带着已知结果再规划一轮。
# **循环由规划层的 goal_done 驱动**，默认 true ——
# 所以简单问答行为和以前一样（永远只跑一轮）。
GOAL_LOOP_ENABLED=true
# 步数预算（LLM 调用 + 工具执行），防烧钱的底线，别调得太大。
GOAL_MAX_STEPS=120
# cycle 熔断（不是预算）：只在模型死循环时触发。
# 旧键 GOAL_MAX_ROUNDS 仍被兼容读取，等价于 GOAL_MAX_CYCLES。
GOAL_MAX_CYCLES=8
GOAL_TIME_BUDGET_S=300
# 收敛判定与预算续借
CONVERGENCE_POLICY=v2            # v2 = 断言驱动 / legacy = 旧 goal_done 语义
AUTO_GRANT_STEPS=0               # 主链撞预算时自动追加的步数；0 = 不自动批
NO_PROGRESS_K=2                  # 连续几个 cycle 无新证据判为无进展
CONVERGENCE_LLM_JUDGE_ENABLED=false
# 子智能体：主智能体把互不依赖的子目标派出去并行做。
SUBAGENTS_ENABLED=true
SUBAGENT_MAX_CONCURRENT=3
SUBAGENT_TIMEOUT_S=90
SUBAGENT_MAX_DEPTH=3
SUBAGENT_DELEGATE_ENABLED=true   # 关掉即回到两层结构
SUBAGENT_MAX_TREE_NODES=12
SUBAGENT_BUDGET_TREE_ENABLED=true
SUBAGENT_MAX_STEPS=120
SUBAGENT_MAX_CYCLES_FUSE=30
SUBAGENT_LEASE_TTL_S=5.0
SUBAGENT_LEASE_GRACE_S=2.0
SUBAGENT_MAX_REWORK_ATTEMPTS=1
SUBAGENT_REWORK_TOTAL_BUDGET=0
# 委派判据：达到阈值才拆
DELEGATION_SCORE_THRESHOLD=3
DELEGATION_SCORE_MARGIN=0
DELEGATION_MIN_CHILD_STEPS=15
DELEGATION_MAX_FANOUT=4
# 编排落库（跨轮可续跑）
ORCHESTRATION_PERSIST_ENABLED=true
ORCHESTRATION_DB_PATH=           # 空 = <repo>/memory/orchestration.db
ORCHESTRATION_RETENTION_DAYS=14
ORCHESTRATION_OWNER_STALE_S=300.0
```

5. 在 `# ----- 方法论自增长 -----` 段之后加：

```
# ----- 意图分层 / 规划 / 工具自修复 -----
INTENT_L1_ENABLED=true           # L1 闭集判别层（每轮多一次 LLM 调用）
INTENT_L1_THRESHOLD=0.75
INTENT_MODEL=                    # 留空 = 复用主模型
PLANNER_STREAM_ENABLED=true      # L2 规划流式 + 边生成边解析
TOOL_REPAIR_ENABLED=true         # 只修 agent 自己造的工具
```

- [ ] **Step 6: 跑脚本与测试确认通过**

Run: `python scripts/check_env_example.py` → Expected: `OK: N 个键全部能在 config 里找到，无重复。`
Run: `pytest tests/test_env_example_consistency.py -v` → Expected: 1 passed。

- [ ] **Step 7: 接进 CI**

`.github/workflows/ci.yml` 的 `lint` job，在"异常处理棘轮"之后加：

```yaml
      # 模板里写一个 config 里没有的键，用户配了也静默无效
      - name: 配置模板一致性（.env.example 的键必须在 config 里存在）
        run: python scripts/check_env_example.py
```

- [ ] **Step 8: 提交**

```bash
git add .env.example scripts/check_env_example.py .github/workflows/ci.yml tests/test_env_example_consistency.py
git commit -m "fix(config): 清掉模板里的死键与重复键，补齐缺失项并加 CI 闸门"
```

---

## 收尾验证（全部任务完成后执行一次）

- [ ] `ruff check .` → `All checks passed!`
- [ ] `python scripts/gen_events_js.py --check` → 通过（事件契约未被破坏）
- [ ] `python scripts/check_except_baseline.py` → 通过（没有新增 `except Exception`）
- [ ] `python scripts/check_env_example.py` → OK
- [ ] `pytest -q` → 全绿（注意：跑全量前先停掉运行态 worker、清掉 Redis/队列里的幽灵 id，见项目既有约定）
- [ ] `cd frontend; npm run build` → 构建成功

## 已知残留风险（不在本计划范围内）

- **局域网内非浏览器客户端仍可完整驱动 agent**：`Origin` 只挡浏览器自动带上的来源；没有令牌的前提下 curl / 脚本伪造 Origin 不难。要真正收口需要引入共享令牌（`AGENT_ACCESS_TOKEN`）或把服务放到反代后面做鉴权 —— 这是产品决策，本次按用户要求保留局域网访问。
- **`python_exec` 仍是启发式黑名单**：Task 2 堵住了 `getattr` / `__dict__` 两条最直接的路，但静态检查本质上无法穷尽（`operator.attrgetter`、字节码拼接等）。文档已声明"子进程隔离不是安全边界"，多租户对外开放前必须关掉 `CODE_EXEC_ENABLED` 或换容器隔离。
- **本次审阅未覆盖**：`core/agent.py` 轮次管线、`subagents.py` / `delegation.py` / `goal_runner.py` / `convergence.py` / `agentkit/*`、`session_rollup.py`、`memory_writer.py` / `profile_llm.py` / `critic.py` / `correction.py`、`tools/` 里除 `python_exec` / `file_read` 外的实现、`agents/*` 的提示词与规划解析。这些不在这份计划的修复范围内。
