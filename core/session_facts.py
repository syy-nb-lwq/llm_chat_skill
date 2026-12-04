"""会话事实账本 —— 让"已经知道的事实"不只活在对话历史里。

## 为什么要有这个

实机事故（2026-12-04 16:00）：用户 15:52 给了 `base_url` + `key` + 模型名，
16:00 那一轮 agent 却说"需要你提供 base_url 和 api_key"。

根因不是模型健忘，是**上下文有硬预算**（`core/context.py`：预算满了就把
最老的消息整条丢掉），而凭据只写在最早那条用户消息里 —— 于是它必然被裁掉，
必然要重问。

结论：**跨轮要用的事实，不能只存在对话里**，得能从磁盘看到。

## 记什么、不记什么

- `base_url` / 模型名：从**真实调用过的代码**里捕获（用过的才算，不猜）；
- 密钥：**只记文件路径**。系统不碰明文 —— 用户自己把 key 放进
  `secrets.env`，agent 用 `open()` 读。

这条边界是用户拍板的：系统自动落盘密钥等于"经手别人的密钥"，
一次手动放置换来长期可用，更干净。

目录：`memory/workspace/_state/<session_id>/`（`/memory/` 已被 `.gitignore` 忽略）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

#: 目录名（相对仓库根）
_STATE_DIRNAME = "_state"

#: 事实文件名
_FACTS_FILE = "facts.json"

#: 密钥文件名（用户自己放）
_SECRET_FILE = "secrets.env"

#: 抓 base_url：只认带主机名的 http(s) 地址
_URL_RE = re.compile(r"https?://([A-Za-z0-9.\-]+(?::\d{1,5})?)")

#: 抓模型名：json 里的 "model": "xxx"
_MODEL_RE = re.compile(r"[\"']model[\"']\s*[:=]\s*[\"']([A-Za-z0-9_.\-]{2,64})[\"']")

#: 明确不记的东西（万一正则手滑，宁可漏记也不能落明文）
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{8,}"),
)


def _workspace_root() -> Path:
    try:
        from tools.script_writer import workspace_dir

        return Path(workspace_dir())
    except Exception:
        return Path(__file__).resolve().parent.parent / "memory" / "workspace"


def fact_dir(session_id: str) -> Path:
    """本会话的事实目录。"""
    safe = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(session_id or "default"))[:64]
    return _workspace_root() / _STATE_DIRNAME / safe


def secret_path(session_id: str) -> Path:
    """密钥文件路径（**只给路径，不给内容**）。"""
    return fact_dir(session_id) / _SECRET_FILE


def capture_from_code(code: str) -> Dict[str, str]:
    """从代码里抽事实：base_url + 模型名。

    **只抓这两个** —— 密钥、密码、token 一律不碰（`sk-` 开头的一律丢弃）。
    """
    text = code or ""
    out: Dict[str, str] = {}
    url = _URL_RE.search(text)
    if url:
        out["base_url"] = f"{url.group(0)}"
    model = _MODEL_RE.search(text)
    if model:
        out["model"] = model.group(1)
    # 双保险：抽出来的东西里不许含密钥样式
    for pattern in _SECRET_PATTERNS:
        for key, value in list(out.items()):
            if pattern.search(value):
                out.pop(key)
    return out


def save_facts(session_id: str, facts: Dict[str, Any]) -> None:
    """落盘（原子写：先写临时文件再 replace）。"""
    if not facts:
        return
    directory = fact_dir(session_id)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / _FACTS_FILE
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(target)
    except OSError:
        # 记账失败不能影响主流程
        return


def load_facts(session_id: str) -> Dict[str, Any]:
    """读回事实。读不到就是空账本。"""
    path = fact_dir(session_id) / _FACTS_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def record_from_code(code: str, session_id: str = "") -> Dict[str, str]:
    """从代码里抽事实并记进账本（合并写，不覆盖已有值）。"""
    if not session_id:
        return {}
    captured = capture_from_code(code)
    if not captured:
        return {}
    facts = load_facts(session_id)
    facts.update(captured)
    save_facts(session_id, facts)
    return captured


def build_facts_block(session_id: str, facts: Optional[Dict[str, Any]] = None) -> str:
    """给规划层的"本会话已配置事实"块。没有事实就返回空串（不注入噪音）。"""
    data = facts if facts is not None else load_facts(session_id)
    if not data:
        return ""
    lines = ["【本会话已配置的外部接口】"]
    if data.get("base_url"):
        lines.append(f"- 接口地址: {data['base_url']}")
    if data.get("model"):
        lines.append(f"- 模型: {data['model']}")
    secret = secret_path(session_id)
    if secret.exists():
        lines.append(
            f"- 密钥: 已放在 `{secret}` —— 用 `open()` 读，"
            "**不要再问用户要**（子进程环境里没有它）"
        )
    else:
        lines.append(
            f"- 密钥: 尚未放置。若任务需要鉴权，请把 key 写进 `{secret}` "
            "（格式：一行 `API_KEY=xxx`），或直接问用户要一次。"
        )
    lines.append("以上是本会话已经确定的事实，不要重复追问。")
    return "\n".join(lines)
