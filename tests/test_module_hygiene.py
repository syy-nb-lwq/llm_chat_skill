"""全仓库语法 + 关键模块可导入性。

## 为什么需要这个测试

实机踩过：`core/event_bus.py` 的 `set_emitter` 少了一个 `]`，
是**语法错误**。但没人发现，原因是：

1. 它只在 `agent.handle()` 里被**懒加载**（`try/except` 包着）
2. 懒加载失败被 `except Exception: pass` 吞掉
3. 现有测试全部通过 —— 因为压根没人 import 它

于是子智能体的事件**从来没被推送出去**，而所有测试都是绿的。

教训：**语法错误必须有一个不依赖"谁记得 import"的闸门。**
这里用 `ast.parse` 扫全仓库 —— 纯解析，不执行，快且无副作用。
"""
import ast
from pathlib import Path

import pytest


ROOT = Path(__file__).parent.parent

#: 不参与扫描的目录
_SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".pytest_cache",
    "dist", "build", "memory", "vector_store", ".vscode", ".idea",
}


def _iter_py_files():
    for path in ROOT.rglob("*.py"):
        rel_parts = path.relative_to(ROOT).parts
        # 只按仓库根下的目录名跳过（core/memory 是代码包，不能跳）
        if rel_parts[0] in _SKIP_DIRS or "__pycache__" in rel_parts:
            continue
        yield path


def test_all_python_files_parse():
    """全仓库每个 .py 都必须能解析。

    这条测试的价值在于：它不关心"谁记得 import 谁"。
    """
    broken = []
    for path in _iter_py_files():
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            broken.append(f"{path.relative_to(ROOT)}:{exc.lineno} {exc.msg}")
        except UnicodeDecodeError as exc:
            broken.append(f"{path.relative_to(ROOT)} 编码错误: {exc}")
    assert not broken, "有文件语法错误:\n" + "\n".join(broken)


@pytest.mark.parametrize("module", [
    "llm_chat_skill.core.runtime.event_bus",
    "llm_chat_skill.core.runtime.goal_runner",
    "llm_chat_skill.core.subagents",
    "llm_chat_skill.core.policy.capabilities",
    "llm_chat_skill.core.runtime.correction",
    "llm_chat_skill.core.skills.skill_quality",
    "llm_chat_skill.core.runtime.trace",
    "llm_chat_skill.core.intents.llm_judge",
    "llm_chat_skill.core.intents.intent_labels",
    "llm_chat_skill.tools.proposal",
    "llm_chat_skill.tools.declarative",
    "llm_chat_skill.tools.script_tool",
    "llm_chat_skill.tools.meta_tools",
    "llm_chat_skill.tools.subagent_tool",
    "llm_chat_skill.tools.document",
    "llm_chat_skill.tools.python_exec",
    "llm_chat_skill.tools.script_writer",
    "llm_chat_skill.tools.web_fetch",
    "llm_chat_skill.agents.orchestrator",
    "llm_chat_skill.agents.learning",
])
def test_key_modules_import(module):
    """关键模块必须真的能 import。

    `ast.parse` 只查语法；这条查**导入期**错误（缺依赖、循环 import、
    import 了不存在的名字）。
    """
    import importlib

    importlib.import_module(module)


def test_event_bus_roundtrip():
    """event_bus 真的能用（不只是能 import）。"""
    import asyncio

    from llm_chat_skill.core.runtime.event_bus import clear_emitter, emit, get_emitter, set_emitter

    received = []

    async def on_event(name, payload):
        received.append((name, payload))

    async def run():
        clear_emitter()
        # 没 emitter 时 emit 不能抛
        await emit("x", {"a": 1})
        assert received == []

        set_emitter(on_event)
        assert get_emitter() is on_event
        await emit("y", {"b": 2})

        clear_emitter()
        await emit("z", {})

    asyncio.run(run())
    assert received == [("y", {"b": 2})]


def test_event_bus_swallows_emitter_errors():
    """观测坏了不能拖垮任务 —— emit 失败必须静默。"""
    import asyncio

    from llm_chat_skill.core.runtime.event_bus import clear_emitter, emit, set_emitter

    async def boom(name, payload):
        raise RuntimeError("emitter 炸了")

    async def run():
        set_emitter(boom)
        await emit("x", {})        # 不抛
        clear_emitter()

    asyncio.run(run())


def test_redact_secrets_masks_keys():
    """密钥不能以明文进日志(实机踩过: agent 把用户的 key 写进代码,
    而"执行工具: {params}"会把参数原样打进日志)。

    注意：这里用**明显的假串**，不要拿真实 key 的前缀当测试数据 ——
    那等于把真实凭据的一部分提交进仓库。
    """
    from llm_chat_skill.infra.logger import redact_secrets

    fake_key = "sk-FAKE0000fakefakefake0000"
    assert fake_key not in redact_secrets(
        "{'code': \"KEY = '" + fake_key + "'\"}"
    )
    assert "abcdefghijklmnop123456" not in redact_secrets(
        "Authorization: Bearer abcdefghijklmnop123456"
    )
    assert "SECRETVALUE12345" not in redact_secrets("api_key=SECRETVALUE12345")


def test_no_real_looking_keys_in_repo():
    """**守卫**：**会被提交**的文件里不能出现看起来像真实密钥的长串。

    只看 `git ls-files`（被跟踪的文件）—— 本地 `.env` 本来就该有 key，
    它被 .gitignore 挡着，不会进仓库。要守的是"会进 GitHub 的那批文件"。

    规则：`sk-` 后面跟超过 30 个密钥字符。真实 key 都很长，
    测试用的假串刻意保持很短。
    """
    import re
    import subprocess
    from pathlib import Path

    root = Path(__file__).parent.parent
    try:
        out = subprocess.run(
            ["git", "ls-files"],
            cwd=str(root), capture_output=True, text=True, timeout=30,
        )
    except Exception:
        pytest.skip("拿不到 git ls-files")

    if out.returncode != 0:
        pytest.skip("不是 git 仓库，跳过")

    pattern = re.compile(r"sk-[A-Za-z0-9_\-]{30,}")
    skip_suffix = {".mp4", ".png", ".jpg", ".zip", ".pyc", ".gif", ".webp"}

    offenders = []
    for rel in out.stdout.splitlines():
        path = root / rel.strip()
        if not path.is_file():
            continue
        if path.suffix.lower() in skip_suffix:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for m in pattern.finditer(text):
            offenders.append(f"{rel}: {m.group(0)[:12]}…")

    assert not offenders, "被跟踪的文件里疑似有真实密钥：\n" + "\n".join(offenders)


def test_redact_secrets_leaves_normal_text():
    from llm_chat_skill.infra.logger import redact_secrets

    text = "帮我查一下 Python 3.13 的新特性, 不需要密钥"
    assert redact_secrets(text) == text


def test_redact_never_raises():
    from llm_chat_skill.infra.logger import redact_secrets

    assert redact_secrets(None) == ""
    assert isinstance(redact_secrets({"a": 1}), str)
