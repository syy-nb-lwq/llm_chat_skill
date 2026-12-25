"""代码执行工具 —— 让 agent 能写脚本、跑脚本。

## 这个工具存在的意义

用户说"帮我算一下这 20 个文件的平均值"、"生成一个处理 CSV 的脚本",
agent 需要真的**写代码并执行**。没有这个能力,agent 只能把代码贴给用户,
让用户自己去跑 —— 那就不是 agent 了。

## 安全模型(这是最重要的一节)

**这个工具执行的是 LLM 生成的代码。** 它就是任意代码执行面。
所以隔离必须按"假设代码是恶意的"来做:

| 隔离手段 | 挡住什么 | 局限 |
|---|---|---|
| **独立子进程** | 崩溃不影响主进程;能设超时、能杀进程组 | 不是安全边界 |
| **`-I`(isolated 模式)** | 忽略 `PYTHONPATH`、用户 site-packages、`PYTHONSTARTUP` | 不挡文件访问 |
| **独立 cwd(临时目录)** | 写文件不会污染仓库;产物单独收集 | cwd 逃逸(`..`)仍可达 |
| **env 白名单** | **子进程拿不到 API key / token** | 挡不住网络访问 |
| **超时 + 输出截断** | 无限循环/刷屏不会拖死服务 | — |
| **静态黑名单** | 明显危险的 import(`os.system` 等)提前拦 | 是启发式,不是保证 |

### 明确的局限(必须让使用方知道)

> **子进程隔离 = 崩溃隔离,不是安全边界。**
> 一个足够刁钻的脚本仍可能读到当前用户能读到的文件、发起网络请求。
> 它防的是"LLM 写错代码"和"LLM 被诱导写坏代码",**不防"有组织的攻击"**。

**多租户产品的正解是容器/微虚机**(Docker / gVisor / Firecracker)。
本模块是 v1:够内部和单机使用;**对外开放给不可信用户前必须换成容器隔离**。

### 为什么还留一个静态黑名单

因为它能把**绝大多数误用**挡在执行之前,并且给出可读的拒绝理由。
LLM 写出 `import os; os.system("rm -rf /")` 的概率不低 —— 与其执行到一半
才发现,不如直接拒绝并让模型重新写。

黑名单是**纵深防御的一层**,不是唯一一层。
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.tools.base import Tool, ToolParam, ToolResult, ToolSchema
from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.core.policy.workspace_paths import WorkspacePathError, guard_write, real, within
from llm_chat_skill.infra.paths import MEMORY_DIR, REPO_ROOT


# ===== 默认限制 =====

DEFAULT_TIMEOUT_S = 30
MAX_TIMEOUT_S = 300
MAX_OUTPUT_CHARS = 20000
MAX_CODE_CHARS = 100_000
#: 单次执行保留的产物大小上限(总字节)
MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
#: 最多回传几个产物文件
MAX_ARTIFACT_FILES = 20


#: 危险模块黑名单 —— 静态检查用
BLOCKED_MODULES: Set[str] = {
    "ctypes", "fcntl", "multiprocessing", "pty", "signal",
    "socket", "socketserver", "subprocess", "sys", "webbrowser",
}
#: 这些模块允许,但要提醒一句 —— 它们能访问系统资源
RESTRICTED_MODULES: Set[str] = {
    "os", "shutil", "tempfile", "glob",
}


class SecurityError(Exception):
    """代码被静态检查拦下。"""


class Severity(str, Enum):
    """检查结果的严重级别。

    **拦截判断只能看这个字段，不能看提示文案。** 历史实现是
    `p.startswith(("禁止", "语法错误"))` —— 谁把"禁止 import sys"改成
    "不建议 import sys"，就会把硬拦截静默降级成提示，而这类改动看起来
    完全无害。
    """

    BLOCK = "block"
    WARN = "warn"


@dataclass(frozen=True)
class Finding:
    """一条静态检查结果。"""

    severity: Severity
    code: str          # 稳定的机器可读标识，如 blocked_import
    message: str       # 给人/模型看的说明
    lineno: int = 0

    def __str__(self) -> str:
        return self.message


def blocking_findings(findings: List[Finding]) -> List[Finding]:
    """只要该拦截的那部分。"""
    return [f for f in findings if f.severity is Severity.BLOCK]


def format_findings(findings: List[Finding]) -> str:
    """拼成多行文本（给错误信息 / 日志用）。"""
    return "\n".join(f.message for f in findings)


def _workspace_dir() -> Path:
    """agent 的可写工作区(产物落这里)。"""
    root = MEMORY_DIR / "workspace"
    root.mkdir(parents=True, exist_ok=True)
    return root


#: 缩进自动修复最多迭代几次（防止死循环 / 越修越坏）
_MAX_INDENT_FIXES = 8


def _indent_of(line: str) -> int:
    """行首空白的字符数（tab 算 1，够用）。"""
    return len(line) - len(line.lstrip(" \t"))


def try_repair_indentation(code: str) -> tuple:
    """保守修复 LLM 生成代码里**孤立的缩进错误**。

    ## 为什么需要

    规划层把整段 Python 塞进 JSON 的 `code` 字符串字段。JSON 字符串里没有
    编辑器的缩进对齐，模型偶发会让某一行行首多出一个空格，例如：

        print("日期列:", date_col)   # 顶层，无缩进
        # 2. 定位合计行
         total = None                # <-- 行首多一个空格

    第 2 行是注释（不参与缩进判定），于是 Python 看到顶层代码后面突然出现
    缩进语句 → `IndentationError: unexpected indent`，整段代码一行都不执行。
    实机踩过（2026-11-20 报销表加行那次，第 34 行）。

    ## 修复判据（宁可少修，不可误伤）

    只处理一种情况：出错行 `cur` 的缩进 ** > ** 前一个"有效代码行" `prev` 的缩进，
    且 `prev` **没有开启代码块**（不以 `:` 结尾）。这说明 cur 是孤立冒出来的，
    不是合法的块内缩进。此时把 cur 的缩进拉回 prev 级别。

    合法的 for/if/def 块内缩进不会被误伤 —— 它们的上一行必然以 `:` 结尾。

    注释行与空行不参与判定（Python 缩进规则里它们不占层级）。

    Returns:
        `(修复后的 code, 修复说明列表)`。修不动就原样返回，说明列表为空。
    """
    lines = code.split("\n")
    fixes: List[str] = []

    for _ in range(_MAX_INDENT_FIXES):
        try:
            ast.parse("\n".join(lines))
            break  # 已经能解析
        except IndentationError as exc:
            # 只修 "unexpected indent"；其它缩进错误（如 unindent 不匹配）不碰
            if "unexpected indent" not in str(exc.msg):
                break
            lineno = exc.lineno or 0
            if not (1 <= lineno <= len(lines)):
                break
            cur = lines[lineno - 1]
            cur_indent = _indent_of(cur)
            stripped = cur.strip()

            # 找前一个有效代码行（跳过空行和纯注释）
            prev_idx = lineno - 2
            while prev_idx >= 0:
                prev_line = lines[prev_idx]
                if prev_line.strip() and not prev_line.lstrip().startswith("#"):
                    break
                prev_idx -= 1
            if prev_idx < 0:
                break
            prev = lines[prev_idx]
            prev_indent = _indent_of(prev)

            # 核心判据：prev 没开启块，cur 却比它缩进更深 → cur 是孤立错误
            if prev.rstrip().endswith(":"):
                break  # 前面开了块，cur 的缩进可能是合法的
            if cur_indent <= prev_indent:
                break
            if not stripped:
                break

            lines[lineno - 1] = " " * prev_indent + stripped
            fixes.append(f"第 {lineno} 行：行首多余空格已校正（{cur_indent} → {prev_indent}）")
        except SyntaxError:
            # 其它语法错误不归缩进修复管
            break

    return "\n".join(lines), fixes


def check_code(code: str) -> List[Finding]:
    """静态检查:返回**结构化问题列表**(空 = 通过)。

    用 `ast` 解析而不是正则 —— 正则能绕过的写法太多了
    (`getattr(os, "system")`、`__import__("os")`)。
    AST 至少能可靠地看到 import 了什么、调了哪些名字。

    拦截与否请看 `Finding.severity`，不要解析 `message`。
    """
    findings: List[Finding] = []

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [
            Finding(
                severity=Severity.BLOCK,
                code="syntax_error",
                message=f"语法错误(第 {exc.lineno} 行): {exc.msg}",
                lineno=exc.lineno or 0,
            )
        ]

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        # --- import ---
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in BLOCKED_MODULES:
                    findings.append(
                        Finding(
                            Severity.BLOCK,
                            "blocked_import",
                            f"禁止 import {root}(第 {lineno} 行)",
                            lineno,
                        )
                    )
                elif root in RESTRICTED_MODULES:
                    findings.append(
                        Finding(
                            Severity.WARN,
                            "restricted_import",
                            f"注意 import {root}(第 {lineno} 行):"
                            f"它能访问系统资源 —— "
                            f"只需要读写文件的话用 open() 就行",
                            lineno,
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in BLOCKED_MODULES:
                findings.append(
                    Finding(
                        Severity.BLOCK,
                        "blocked_import",
                        f"禁止 from {root} import ...(第 {lineno} 行)",
                        lineno,
                    )
                )
            elif root in RESTRICTED_MODULES:
                findings.append(
                    Finding(
                        Severity.WARN,
                        "restricted_import",
                        f"注意 from {root} import ...(第 {lineno} 行):"
                        f"它能访问系统资源 —— "
                        f"只需要读写文件的话用 open() 就行",
                        lineno,
                    )
                )

        # --- 危险调用 ---
        if isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)

            # 裸调用 eval/exec/compile/__import__ → 拦
            if isinstance(node.func, ast.Name) and dotted in DANGEROUS_BARE_CALLS:
                findings.append(
                    Finding(
                        Severity.BLOCK,
                        "dangerous_call",
                        f"禁止调用 {dotted}()(第 {lineno} 行):"
                        f"它是动态执行入口,静态检查无法保证安全",
                        lineno,
                    )
                )
            # 带模块前缀的危险调用(os.system / builtins.compile …) → 拦
            elif dotted in DANGEROUS_QUALIFIED_CALLS:
                findings.append(
                    Finding(
                        Severity.BLOCK,
                        "dangerous_call",
                        f"禁止调用 {dotted}()(第 {lineno} 行):"
                        f"它能执行命令或动态代码,静态检查无法保证安全",
                        lineno,
                    )
                )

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

    return findings


def static_check(code: str) -> List[str]:
    """**已弃用** —— 只返回提示文案的兼容壳。

    新代码请用 `check_code()` 拿结构化结果；需要判断"是否拦截"时用
    `blocking_findings()`，不要对中文文案做 `startswith`。
    """
    return [f.message for f in check_code(code)]


#: **裸调用**就危险的内建函数（不带任何模块前缀）
DANGEROUS_BARE_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "breakpoint",
}

#: 需要**带模块前缀**才算危险的调用：`re.compile` 安全，`builtins.compile` 不安全
DANGEROUS_QUALIFIED_CALLS = {
    "builtins.eval",
    "builtins.exec",
    "builtins.compile",
    "builtins.__import__",
    "importlib.__import__",
    "importlib.import_module",
    "os.system",
    "os.popen",
    "os.execv",
    "os.execve",
    "os.execl",
    "os.execle",
    "os.execlp",
    "os.execvp",
    "os.spawnl",
    "os.spawnv",
    "os.startfile",
    "ctypes.CDLL",
    "ctypes.cdll",
}

#: 通过 getattr/setattr 间接取到的危险属性名（大小写不敏感匹配）。
#: 只列"能执行命令 / 动态执行代码 / 起子进程"的入口 —— 数据处理常用的
#: `getattr(row, col)` 不受影响（见 DANGEROUS_ATTR_OWNERS 的窄化规则）。
DANGEROUS_ATTR_NAMES: Set[str] = {
    "eval", "exec", "compile", "__import__", "import_module",
    "system", "popen", "startfile",
    "execv", "execve", "execl", "execle", "execlp", "execvp",
    "spawnl", "spawnv", "spawnve", "posix_spawn", "posix_spawnp",
    "fork", "forkpty", "CDLL", "cdll",
}

#: 属性名**不是字面量**时，只有第一参数是这些模块/对象才拦。
#: 窄化是为了不误伤 `getattr(obj, dynamic_name)` 这类正常写法。
DANGEROUS_ATTR_OWNERS: Set[str] = {
    "os", "sys", "builtins", "importlib", "ctypes", "subprocess", "shutil", "pty",
}


def _dotted_name(func: ast.AST) -> str:
    """把调用目标还原成点号全名，如 `re.compile` / `os.path.join` / `eval`。

    **为什么必须看全名**：只取最后一段会把
    `re.compile`(编译正则)、`pandas.DataFrame.eval`(表达式求值)
    这类完全合法的调用误判成动态执行入口。
    实机踩过：agent 写了一段用 `re.compile` 的校验脚本，被拦两次，
    它只能绕开正则、改用别的方式，白折腾。
    """
    parts = []
    node = func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif isinstance(node, ast.Call):
        # 形如 foo().bar  —— 取不到稳定全名，返回空表示"判断不了"
        return ""
    else:
        return ""
    return ".".join(reversed(parts))


def _build_env() -> Dict[str, str]:
    """子进程环境变量白名单。

    **最重要的作用**:不让子进程拿到 API key / token。
    进程环境里通常有 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、
    `OWNER_TOKEN`、`SESSION_SECRET` —— 这些绝不能流给 LLM 生成的代码。
    """
    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE",
            "LANG", "LC_ALL", "PYTHONIOENCODING", "PYTHONUTF8",
            "PYTHONHASHSEED", "TZ")
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 确定性:同一份代码两次跑结果一致
    env["PYTHONHASHSEED"] = "0"
    # 不要让 sitecustomize 之类的东西影响行为
    env["PYTHONNOUSERSITE"] = "1"
    # 工作区根目录的绝对路径：子进程 cwd 是临时沙箱，相对路径看不到
    # workspace 里的文件（docs/40 P1-2）。这里只给路径，不含任何密钥。
    try:
        env["WORKSPACE_DIR"] = str(_workspace_dir())
    except OSError:
        pass
    # 只读的代码仓库根（与 WORKSPACE_DIR 分开）：需要读项目源码时直接用这个路径，
    # 不要沿 WORKSPACE_DIR 向上盲猜父目录（2026-12-24 实测会找到 memory 而非仓库根）。
    env["REPO_DIR"] = str(REPO_ROOT)
    return env


class PythonExecTool(Tool):
    """执行一段 Python 代码并返回结果。

    典型用法:
        python_exec(code="print(sum(range(10)))")
        python_exec(code="...", files=[{"name": "a.csv", "content": "..."}])
    """

    name = "python_exec"
    #: 安全开关:只有 CODE_EXEC_ENABLED=true 才能用
    required_flag = "code_exec_enabled"
    description = (
        "执行一段 Python 代码并返回 stdout/stderr。"
        "可以先写文件(files 参数)再在代码里读它。"
        "适合:数据计算、格式转换、批量处理、生成产物文件、"
        "**调用外部 HTTP API**(requests / httpx / urllib 都可用)。"
        "不可以:启动子进程、动态执行(eval/exec/__import__)、装包、"
        "读进程环境变量里的密钥(密钥不在环境里,要用请显式传入)。"
        # 这句是给模型的**路径直觉**用的：它老把 cwd 当成仓库根，
        # 写 `llm_chat_workspace/workspace/x` 然后 `os.path.exists` 判 False，
        # 却不知道是被解析到了执行目录里（实机日志 2026-12-02）。
        "注意: 工作目录是**执行沙箱**(不是你的项目根)，"
        "读写用户工程里的文件请用**绝对路径**; 相对路径只对本次产物有意义。"
        "工作区根目录在环境变量 `WORKSPACE_DIR` 里"
        "(用 `import os; os.environ['WORKSPACE_DIR']` 拼绝对路径访问工作区已有文件)。"
        "生成的文件会作为产物返回,路径在 artifacts 里。"
        "**产物放到当前目录就行**(例如 `output/a.mp4` 或 `a.mp4`),"
        "不要再套一层 `workspace/` 前缀 —— 否则会变成 workspace/workspace/… 的套娃路径。"
    )

    def __init__(
        self,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        max_output_chars: int = MAX_OUTPUT_CHARS,
        allowed_modules: Optional[Set[str]] = None,
    ):
        self.logger = get_logger()
        self.timeout_s = max(1, min(int(timeout_s), MAX_TIMEOUT_S))
        self.max_output_chars = max_output_chars
        # 额外允许的模块(在黑名单之外再开一点口子)
        self.extra_allowed: Set[str] = allowed_modules or set()

    # ===== schema =====

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            params=[
                ToolParam(
                    name="code",
                    type="string",
                    description="要执行的 Python 代码",
                    required=False,
                    default=None,
                ),
                ToolParam(
                    name="script_path",
                    type="string",
                    description=(
                        "直接运行已保存的脚本(用 write_script 存的)。"
                        "只能指向 agent 工作区里的文件。"
                    ),
                    required=False,
                    default=None,
                ),
                ToolParam(
                    name="script_args",
                    type="array",
                    description=(
                        "运行 script_path 时传给脚本的命令行参数（字符串数组，如 "
                        '["--month", "2026-11", "--tax-rate", "6"]）。'
                    ),
                    required=False,
                    default=None,
                ),
                ToolParam(
                    name="files",
                    type="array",
                    description=(
                        "运行前先写好的文件列表。"
                        "[{'name': 'data.csv', 'content': '...'}]"
                    ),
                    required=False,
                    default=None,
                ),
                ToolParam(
                    name="timeout_s",
                    type="integer",
                    description=f"超时秒数(上限 {MAX_TIMEOUT_S})",
                    required=False,
                    default=None,
                ),
            ],
            returns={
                "success": "是否执行成功",
                "stdout": "标准输出",
                "stderr": "标准错误",
                "returncode": "退出码",
                "artifacts": "生成的文件列表[{name, path, size}]",
            },
        )

    # ===== 执行 =====

    def _record_facts(self, code: str) -> None:
        """把这一轮用到的接口地址/模型记进会话事实账本。

        记账失败绝不能影响执行 —— 整个 try/except 吞掉。
        """
        if not code:
            return
        try:
            from llm_chat_skill.core.runtime.exec_context import get_exec_context
            from llm_chat_skill.core.memory.session_facts import record_from_code

            session_id = get_exec_context().session_id
            if session_id:
                record_from_code(code, session_id)
        except (ImportError, OSError, ValueError):
            return

    async def execute(self, **kwargs) -> ToolResult:
        code = kwargs.get("code") or ""
        script_path = str(kwargs.get("script_path") or "").strip()

        # 两种入口:直接给代码,或运行已保存的脚本
        resolved = None
        if script_path:
            resolved = _resolve_workspace_script(script_path)
            if resolved is None:
                return ToolResult(
                    success=False,
                    error=f"脚本不存在或不在工作区内: {script_path}",
                )
            code = ""
        elif not isinstance(code, str) or not code.strip():
            return ToolResult(success=False, error="code 或 script_path 至少给一个")

        if len(code) > MAX_CODE_CHARS:
            return ToolResult(
                success=False,
                error=f"代码过长({len(code)} 字符,上限 {MAX_CODE_CHARS})",
            )

        script_args = kwargs.get("script_args") or []
        if isinstance(script_args, str):
            import shlex
            try:
                script_args = shlex.split(script_args)
            except ValueError:
                return ToolResult(success=False, error="script_args 解析失败: 引号不配对")
        if not isinstance(script_args, list) or not all(
            isinstance(a, (str, int, float)) for a in script_args
        ):
            return ToolResult(success=False, error="script_args 必须是字符串数组")
        script_args = [str(a) for a in script_args]
        if script_args and not script_path:
            return ToolResult(success=False, error="script_args 只能配合 script_path 使用")

        timeout_s = kwargs.get("timeout_s") or self.timeout_s
        try:
            timeout_s = max(1, min(int(timeout_s), MAX_TIMEOUT_S))
        except Exception:
            timeout_s = self.timeout_s

        # --- 缩进自动修复（在静态检查之前）---
        #
        # 模型把代码塞进 JSON 字符串时偶发行首多空格 → IndentationError，
        # 整段不执行。能确定性修复的先修掉，修不了再交给下面的 check_code 阻断。
        indent_fixes: List[str] = []
        if code:
            code, indent_fixes = try_repair_indentation(code)
            if indent_fixes:
                self.logger.info("PythonExec", f"缩进自动修复: {indent_fixes}")

        # --- 记一笔"本会话用到的接口" ---
        #
        # 为什么：接口地址与模型名如果只活在对话历史里，历史一被裁剪
        # agent 就会失忆重问（2026-12-04 实机：给了 base_url + key，
        # 下一轮又说"需要你提供 base_url"）。事实落到磁盘，随提示词注入。
        self._record_facts(code)

        # --- 静态检查 ---
        #
        # 拦截判断只看 severity。历史实现按中文文案前缀筛（"禁止"/"语法错误"），
        # 改一句提示语就可能把硬拦截降级成提示。
        findings = check_code(code) if code else []
        hard = blocking_findings(findings)
        if hard:
            return ToolResult(
                success=False,
                error=(
                    "代码被安全检查拦截:\n"
                    + format_findings(hard)
                    + "\n\n**这不是「什么都做不了」** —— 请改写成下面这些等价做法:\n"
                    "- 需要 HTTP 请求 → 用 `import requests` 或 `import httpx`(允许)\n"
                    "- 需要读写文件 → 用 `open()` / `pathlib`(允许)\n"
                    "- 需要算数据 → 直接写 Python(允许)\n"
                    "- 需要装包/起子进程 → 做不到,改用已有工具或请用户提供\n"
                    "- 需要读密钥 → 密钥不在子进程环境里,请显式作为参数传入\n"
                ),
                meta={
                    "blocked": True,
                    "problems": [f.message for f in findings],
                    "codes": [f.code for f in findings],
                },
            )
        if findings:
            # 只是"不建议",放行但提示
            self.logger.info("PythonExec", f"代码有建议项: {[f.message for f in findings]}")

        # --- 准备工作目录（**持久**，不是一次性的临时目录）---
        #
        # 实机踩过：agent 第一轮用相对路径建了
        # `ai_drama_project/04_分镜/分镜表.csv`，第二轮再读同一个相对路径
        # → FileNotFoundError，因为临时目录跑完就被 rmtree 了。
        # 多步文件任务因此根本做不下去，agent 只能被迫改成绝对路径硬编码，
        # 又依赖它自己记住写到哪了 —— 非常脆。
        #
        # 现在用 workspace 下的 `_run` 作为常驻执行目录：
        #   - 相对路径跨调用保持有效（符合"在一个工作区里做事"的直觉）
        #   - 与产物根目录分离，workspace 根目录仍然只放交付物
        workdir = _run_dir()
        before = _snapshot(workdir)
        run_cwd = workdir
        try:
            files = kwargs.get("files") or []
            if not isinstance(files, list):
                return ToolResult(success=False, error="files 必须是数组")
            for item in files:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                # 防目录穿越:文件名不能带路径分隔符或 ..
                if "/" in name or "\\" in name or ".." in name:
                    return ToolResult(
                        success=False, error=f"非法文件名: {name!r}(不允许路径分隔符)"
                    )
                content = item.get("content")
                if content is None:
                    continue
                if not isinstance(content, str):
                    content = str(content)
                (workdir / name).write_text(content, encoding="utf-8")

            if resolved is not None:
                # 直接执行工作区里的原脚本，cwd 设为脚本所在目录：
                # 1) `__file__` 与同目录数据（sales.csv 等）能对得上；
                # 2) 不再复制到 _run/main，避免"改动写了但跑的是旧副本"
                #    （2026-12-24 实测）。
                script = resolved
                run_cwd = resolved.parent
                before = _snapshot(run_cwd)
                try:
                    script_text = resolved.read_text(encoding="utf-8")
                except Exception as exc:
                    return ToolResult(success=False, error=f"读取脚本失败: {exc}")

                # script_path 分支前面把 code 清空了，跳过了上面的 check_code ——
                # 这里必须对**脚本实际内容**补做同样的静态检查，否则先 write_script
                # 写入含 os.system/subprocess 的脚本、再用 script_path 执行，
                # 就能绕过整个 AST 黑名单。纵深防御的这一层不能留缺口。
                script_findings = blocking_findings(check_code(script_text))
                if script_findings:
                    return ToolResult(
                        success=False,
                        error="脚本被安全检查拦截:\n" + format_findings(script_findings),
                        meta={"blocked": True, "codes": [f.code for f in script_findings]},
                    )
            else:
                script = workdir / _script_name()
                script.write_text(code, encoding="utf-8")

            # --- 执行 ---
            env = _build_env()
            # 脚本不允许 `import sys`，所以同一份参数也以 JSON 数组放进环境变量，
            # 供脚本用 `json.loads(os.environ["SCRIPT_ARGS"])` 读取（不碰黑名单）。
            env["SCRIPT_ARGS"] = json.dumps(script_args, ensure_ascii=False)
            started = time.perf_counter()
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-X", "utf8",     # UTF-8 模式:输出不依赖控制台代码页
                    "-I",              # 隔离模式:忽略 PYTHONPATH / 用户 site
                    "-B",              # 不写 .pyc(省磁盘,也不污染)
                    str(script),
                    *script_args,
                    cwd=str(run_cwd),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,   # 独立进程组,超时时能整组杀
                )
            except Exception as exc:
                return ToolResult(success=False, error=f"无法启动解释器: {exc}")

            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout_s
                )
                timed_out = False
            except asyncio.CancelledError:
                await asyncio.to_thread(_kill_process_group, proc)
                try:
                    await asyncio.wait_for(proc.communicate(), timeout=5)
                except (asyncio.TimeoutError, OSError) as exc:
                    downgrade(exc, where="python_exec.cancel")
                raise
            except asyncio.TimeoutError:
                timed_out = True
                await asyncio.to_thread(_kill_process_group, proc)
                try:
                    stdout_b, stderr_b = await asyncio.wait_for(
                        proc.communicate(), timeout=5
                    )
                except Exception:
                    stdout_b, stderr_b = b"", b""
                stdout_b = (stdout_b or b"") + f"\n[超时] 执行超过 {timeout_s} 秒,已终止".encode()
                stderr_b = stderr_b or b""

            duration_ms = int((time.perf_counter() - started) * 1000)
            stdout = self._decode(stdout_b)
            stderr = self._decode(stderr_b)

            artifacts, skipped = (
                self._collect_script_artifacts(run_cwd, before)
                if resolved is not None
                else self._collect_artifacts(workdir, before)
            )

            data = {
                "success": not timed_out and proc.returncode == 0,
                "stdout": stdout[: self.max_output_chars],
                "stderr": stderr[: self.max_output_chars],
                "returncode": proc.returncode,
                "duration_ms": duration_ms,
                "timed_out": timed_out,
                "artifacts": artifacts,
            }
            if skipped:
                # 产物没被收走，agent 必须知道 —— 否则它以为"文件生成了"，
                # 用户却在界面上找不到。拒绝理由要能指导它改写入位置。
                data["artifacts_skipped"] = skipped
            if stdout and len(stdout) > self.max_output_chars:
                data["stdout_truncated"] = True
            if stderr and len(stderr) > self.max_output_chars:
                data["stderr_truncated"] = True

            return ToolResult(
                success=data["success"],
                data=data,
                error=(
                    f"执行超时({timeout_s}s，退出码 {proc.returncode})" if timed_out
                    else (
                        f"脚本退出码 {proc.returncode}"
                        + (f"；stderr: {stderr.strip()[:2000]}" if stderr.strip() else "")
                        if proc.returncode != 0 else ""
                    )
                ),
                meta={
                    "duration_ms": duration_ms,
                    "workdir": str(workdir),
                    "indent_fixed": indent_fixes,
                },
            )
        except Exception as exc:
            # 执行环境本身出错（建目录、写脚本、起进程……）—— 返回结构化失败，
            # 不要让异常冒泡成 500，那样 agent 只看到"工具崩了"，查不出原因。
            self.logger.warning("PythonExec", f"执行环境异常: {exc}")
            return ToolResult(success=False, error=f"执行环境异常: {exc}")
        # 注意：**不要删 workdir**。
        # 它是常驻执行目录，删了就等于让相对路径再次失效（就是上面那个 bug）。

    # ===== 内部 =====

    def _decode(self, raw: bytes) -> str:
        if not raw:
            return ""
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            text = repr(raw)
        # Windows 的 \r\n 对 LLM 是噪声,统一成 \n
        return text.replace("\r\n", "\n").replace("\r", "\n")

    #: 执行器自己写的文件，永远不算产物
    _INFRA_FILES = {"main.py", "input.json"}

    @classmethod
    def _is_infra_file(cls, name: str) -> bool:
        """执行器自己写的脚本不算产物。

        脚本名带 execution 后缀（`run_xxxxxxxx.py`），所以不能只比对
        固定文件名 —— 要同时挡住这一类。
        """
        if name in cls._INFRA_FILES:
            return True
        return name.startswith("run_") and name.endswith(".py")

    def _collect_script_artifacts(self, base_dir: Path,
                                  before: Optional[Dict[str, int]] = None) -> tuple:
        """已保存脚本在其原目录运行：只列出本次新增/修改的文件（不复制）。

        文件本来就在工作区里，不需要再复制到根目录；这里只是把"本轮动了哪些"
        回报给回答层。跳过 `_run` 等基础设施目录，避免把运行快照当产物。
        """
        out: List[Dict[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        ws = _workspace_dir().resolve()
        skip_dirs = {"_run", "_state", ".git", "node_modules", "__pycache__", ".venv", "venv"}
        for dirpath, dirnames, filenames in os.walk(base_dir):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for fname in filenames:
                path = Path(dirpath) / fname
                if self._is_infra_file(fname):
                    continue
                try:
                    if not path.is_file():
                        continue
                    st = path.stat()
                    if before is not None and before.get(str(path)) == st.st_mtime_ns:
                        continue
                    rel = path.resolve().relative_to(ws)
                except (OSError, ValueError):
                    skipped.append({"name": fname, "reason": "路径不在工作区内"})
                    continue
                out.append({
                    "name": fname,
                    "path": str(rel).replace("\\", "/"),
                    "abs_path": str(path),
                    "size": st.st_size,
                })
                if len(out) >= MAX_ARTIFACT_FILES:
                    return out, skipped
        return out, skipped

    def _collect_artifacts(self, workdir: Path,
                           before: Optional[Dict[str, int]] = None) -> tuple:
        """把**本次执行新产生/改动过**的文件复制到 workspace，并返回清单。

        为什么要 `before` 快照：执行目录现在是常驻的（相对路径要跨调用有效），
        所以直接遍历会把**上一次甚至上上一次**产生的文件也当成本次产物。
        用 mtime 快照做差集，只报这次真正动过的。

        ## 两处必须过守卫（`core/workspace_paths.py`）

        1. **来源**：`path.is_file()` 对软链也返回真。脚本只要在 cwd 里建一个
           指向 `~/.ssh/id_rsa` 的软链，`copy2` 就会把**链接目标的内容**搬进
           workspace —— 脚本自己读不到 key（env 白名单），但它不需要读到，
           借执行器的复制动作就能把文件送出去。所以来源要走 realpath，
           出圈的直接跳过并如实上报。
        2. **去向**：脚本写 `_run/x` 或 `agents/<role>/x` 时，复制动作会盖到
           基础设施目录里（执行目录树 / 角色工位），下次执行"莫名读到自己没写过
           的东西"，且不报错。

        Returns:
            `(artifacts, skipped)` —— `skipped` 是没被收走的文件及原因，
            会进 `data["artifacts_skipped"]` 让 agent 知道该换地方写。
        """
        out: List[Dict[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        ws = _workspace_dir()
        real_workdir = real(workdir)
        total = 0
        for path in sorted(workdir.rglob("*")):
            if not path.is_file():
                continue
            if self._is_infra_file(path.name):
                continue  # 我们自己写的脚本/输入文件,不算产物
            if before is not None:
                try:
                    if before.get(str(path)) == path.stat().st_mtime_ns:
                        continue      # 这次没动过 → 不是本次产物
                except OSError:
                    continue
            if len(out) >= MAX_ARTIFACT_FILES:
                break

            # --- 来源守卫：软链解析后必须仍在执行目录里 ---
            src = real(path)
            if not within(src, real_workdir):
                skipped.append({
                    "name": path.name,
                    "reason": "符号链接指向执行目录之外，拒绝收集",
                })
                self.logger.warning(
                    "PythonExec", f"产物跳过（软链出圈）: {path} → {src}"
                )
                continue
            try:
                rel = src.relative_to(real_workdir)
            except ValueError:
                skipped.append({
                    "name": path.name,
                    "reason": "路径无法换算成执行目录内的相对路径",
                })
                continue

            try:
                size = src.stat().st_size
            except OSError:
                continue
            if total + size > MAX_ARTIFACT_BYTES:
                break

            # **剥掉多套的一层 `workspace/`。**
            #
            # 执行目录现在常驻在 `memory/workspace/_run`。如果脚本按老习惯写
            # `workspace/output/x.mp4`（以为 cwd 是上级目录），就会落到
            # `_run/workspace/output/x.mp4`，产物路径变成 workspace/workspace/…
            # 实机踩过：成片落在 `_run/workspace/output/` 里，用户在界面上
            # 根本下载不到 —— 明明文件是好的。
            rel_parts = list(rel.parts)
            if len(rel_parts) > 1 and rel_parts[0] == "workspace":
                rel = Path(*rel_parts[1:])

            # --- 去向守卫：目标必须在 workspace 内、且不在基础设施目录 ---
            try:
                dest = guard_write(rel, ws, make_parents=True)
            except WorkspacePathError as exc:
                skipped.append({"name": str(rel).replace("\\", "/"),
                                "reason": str(exc)})
                self.logger.warning("PythonExec", f"产物跳过（{exc.code}）: {rel}")
                continue
            try:
                if real(src) != real(dest):
                    shutil.copy2(src, dest)
            except (OSError, shutil.Error) as exc:
                self.logger.warning("PythonExec", f"复制产物失败 {rel}: {exc}")
                continue
            total += size
            out.append({
                "name": str(rel).replace("\\", "/"),
                # **相对工作区的路径** —— 下载接口按这个取文件。
                # 早先这里给的是绝对路径(`D:\...\workspace\a.txt`),
                # 拼成下载 URL 会得到 `/api/artifacts/D:/...`,
                # 前端点开就是 404。
                "path": str(rel).replace("\\", "/"),
                "abs_path": str(dest),
                "size": size,
            })
        return out, skipped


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


def _run_dir() -> Path:
    """常驻执行目录（相对路径跨调用的前提）。

    放在 workspace 下的 `_run/<作用域>/<agent>`，和交付物根目录分开 ——
    根目录只放用户能下载的东西。

    **作用域 = 会话 + agent**（见 `core/exec_context.py`）：

    - 同一会话、同一个 agent → 目录不变 → 相对路径跨调用仍然有效（这是这个目录
      存在的理由）；
    - 不同会话 / 不同 agent → 目录不同 → **并发执行不会互相覆盖**。

    实机踩过（docs/17 P0-2）：原来是全局单例 `_run`，两个用户并发跑代码
    时，A 的脚本被 B 的覆盖，A 实际执行了 B 的代码 —— 是数据正确性事故，
    不是"输出串了"。

    agent 这一层是 `docs/29` 分层委派之后补的。旧口径说"agent 隔离由脚本名
    execution_id 后缀承担"，那只护住了**脚本文件本身**：脚本里写
    `Path("output/x.mp4")` 时，main 和三个子智能体仍会落在同一个目录里互相覆盖。
    脚本名不撞了，产物照样撞 —— 而且按 mtime 差集收集，用户只看到最后一份。
    """
    from llm_chat_skill.core.runtime.exec_context import agent_dir_name, current_agent_id, current_scope_key

    d = _workspace_dir() / "_run" / current_scope_key() / agent_dir_name(current_agent_id())
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        downgrade(exc, where='tools/python_exec.py')
    return d


def run_dir() -> Path:
    """当前执行目录（`_run/<会话>/<agent>`），给别的工具解析相对路径用。

    公开出来是因为 `read_file` 必须和这里保持**同一个答案**：脚本在
    `python_exec` 里写了 `output/x.csv`，`read_file("output/x.csv")` 就得能读到。
    两边各算一次路径，迟早算岔 —— 所以只留一个实现。
    """
    return _run_dir()


def _script_name() -> str:
    """本次执行的脚本文件名。

    **带 execution 后缀** —— 同一会话内的两次并发执行也不会抢同一个文件。
    （workdir 是会话级的，相对路径跨调用有效；脚本文件是一次性的。）
    """
    from llm_chat_skill.core.runtime.exec_context import get_exec_context

    ctx = get_exec_context()
    if not ctx.execution_id:
        return "main.py"
    return f"run_{ctx.execution_id[-8:]}.py"



def _snapshot(root: Path, *, max_files: int = 20000) -> Dict[str, int]:
    """记录目录下所有文件的 mtime，用来算"这次改了什么"。"""
    snap: Dict[str, int] = {}
    try:
        for i, path in enumerate(root.rglob("*")):
            if i >= max_files:
                break
            try:
                if path.is_file():
                    snap[str(path)] = path.stat().st_mtime_ns
            except OSError:
                continue
    except Exception as exc:
        downgrade(exc, where='tools/python_exec.py')
    return snap


def _resolve_workspace_script(script_path: str) -> Optional[Path]:
    """把脚本路径解析成 workspace 内的真实文件。

    **只允许工作区内的文件** —— 拿到绝对路径也必须重新校验,
    否则 `../../etc/passwd` 这种就能读工作区外的东西。
    """
    ws = _workspace_dir().resolve()
    raw = Path(script_path)
    candidates = [raw] if raw.is_absolute() else [ws / raw]
    # 与 MCP filesystem 的路径口径对齐：MCP 把 `workspace/probe_sum.py` 解析为
    # `memory/workspace/probe_sum.py`，而 python_exec 的基准已经是 workspace 根，
    # 直接拼会变成 `memory/workspace/workspace/probe_sum.py`（实机探查 2026-12-23）。
    if not raw.is_absolute():
        parts = raw.parts
        if parts and parts[0].lower() == "workspace" and len(parts) > 1:
            candidates.append(ws / Path(*parts[1:]))
        # `write_script` 把脚本落在 `<session_scope>/<agent>/` 子目录里（按会话/agent 隔离），
        # 而 `script_path` 只给裸文件名 —— 这里补上同一个作用域目录的候选
        # （2026-12-24 实测：write_script 后 python_exec(script_path=name) 报"脚本不存在"）
        if len(parts) == 1:
            from llm_chat_skill.core.runtime.exec_context import (
                agent_dir_name,
                current_agent_id,
                current_scope_key,
            )

            candidates.append(
                ws / current_scope_key() / agent_dir_name(current_agent_id()) / raw
            )
    found: List[Path] = []
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except Exception:
            continue
        # 必须在 workspace 内
        try:
            resolved.relative_to(ws)
        except ValueError:
            continue
        if resolved.is_file():
            found.append(resolved)
    if not found:
        return None
    # 同名脚本可能在多个位置（write_file 写根目录、write_script 写会话作用域目录，
    # 或历史遗留副本）。**选最近修改的那份**，否则改完新脚本仍会跑到旧版
    # （2026-12-24 实测：write_script 写入的 313B 新脚本没被执行，跑到了根目录 509B 旧版）。
    try:
        found.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        pass
    return found[0]
