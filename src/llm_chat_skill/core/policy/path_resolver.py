"""输入路径解析 —— 把 agent 给的「相对路径」判成一个真实文件。

## 为什么需要

实机日志（2026-12-02 20:44）：

```
read_document: {'path': 'llm_chat_workspace/workspace/agent_engineering/docs/DEVELOPMENT_PLAN.md'}
→ 文件不存在: D:\\pythonProject\\llm_chat_skill\\llm_chat_workspace\\workspace\\agent_engineering\\docs\\DEVELOPMENT_PLAN.md
```

文件**真的存在**，在 `D:\\llm_chat_workspace\\workspace\\agent_engineering\\docs\\DEVELOPMENT_PLAN.md`。
错的不是模型：`read_document` 用 `Path.cwd()` 当唯一基准，而后端进程的 cwd 是仓库根。
用户在 MCP 里授权的目录是 `D:\\llm_chat_workspace`，那条授权**只在模型写绝对路径时才生效**。

于是同一个相对路径，`read_file` 能找到（它试了多个根），`read_document` 找不到
（它只试一个），MCP filesystem 又按自己的 cwd 找（第三个答案）。三套语义，
模型只能靠猜，猜错就换着工具再猜一遍 —— 日志里三轮勘察就是这么来的。

## 规则

1. 绝对路径：原样判断存在。
2. 相对路径：依次在 `cwd` → 工作区 → MCP 授权目录下找。
3. **前缀即根名**：`llm_chat_workspace/workspace/x` 的第一段如果正好是某个
   授权目录的名字，就把它当根、去掉这一段再拼 —— 也就是
   `D:\\llm_chat_workspace` + `workspace/x`。模型爱写「带盘目录名」的相对路径，
   这条规则把那种写法救回来，而不是让它绕三轮。
4. 找不到就返回**试过的全部位置**，让模型自己改，而不是只回一句"不存在"。

## 不做

- 不做全文搜索（按 basename 全盘 rglob）：一个大工程的目录树能扫几十秒，
  而且会把「打错字」变成「猜到别的同名文件」。宁可明确报错。
- 不判断能不能写：这是读侧。写侧在 `core/workspace_paths.py`。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from llm_chat_skill.core.policy.exception_policy import downgrade
from llm_chat_skill.infra.paths import REPO_ROOT


@dataclass
class Resolution:
    """一次解析的结果。"""

    path: Optional[Path] = None
    tried: List[str] = field(default_factory=list)
    #: 命中的是哪个根（`cwd` / `workspace` / 授权目录名），报错时用得上
    root: str = ""

    @property
    def ok(self) -> bool:
        return self.path is not None

    def explain(self, raw: str) -> str:
        """拼一条「找不到 + 试过哪」的错误信息。"""
        head = f"文件不存在：{raw}"
        if not self.tried:
            return head
        lines = "\n".join(f"  - {p}" for p in self.tried[:8])
        tail = ""
        if len(self.tried) > 8:
            tail = f"\n  …还有 {len(self.tried) - 8} 个位置"
        hint = (
            "\n提示：相对路径会依次在「进程当前目录 / 工作区 / 授权目录」下找；"
            "都不对就给绝对路径。"
        )
        return f"{head}\n试过：\n{lines}{tail}{hint}"


def authorized_roots() -> List[Path]:
    """可读的根目录：工作区 + MCP filesystem 授权目录（排除应用自身目录）。

    **不缓存**：配置改了、MCP 重连了都要立刻反映出来；这里只在路径解析失败
    或首次解析时调用，开销可以忽略。
    """
    roots: List[Path] = []
    app_root = REPO_ROOT

    try:
        from llm_chat_skill.tools.script_writer import workspace_dir

        ws = Path(workspace_dir())
        if ws.is_dir():
            roots.append(ws)
    except (ImportError, OSError, RuntimeError) as exc:
        downgrade(exc, where="core/path_resolver.py")

    try:
        from llm_chat_skill.core.policy.mcp_config import mcp_dirs

        for d in mcp_dirs():
            try:
                resolved = d.resolve()
            except OSError:
                continue
            if resolved == app_root:
                continue
            if all(resolved != r.resolve() for r in roots):
                roots.append(resolved)
    except (ImportError, OSError, RuntimeError) as exc:
        downgrade(exc, where="core/path_resolver.py")

    return roots


def _search_roots() -> List[tuple]:
    """`(标签, 路径)` 的有序候选，cwd 排第一（历史行为不变）。"""
    out: List[tuple] = []
    try:
        out.append(("cwd", Path.cwd()))
    except OSError:
        pass
    for root in authorized_roots():
        out.append((root.name or str(root), root))
    return out


def resolve_input(raw: str) -> Resolution:
    """把用户/模型给的路径解析成真实存在的路径。"""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return Resolution(tried=[])

    p = Path(text).expanduser()
    if p.is_absolute():
        res = Resolution(tried=[str(p)])
        if p.exists():
            res.path, res.root = p, "absolute"
        return res

    res = Resolution()
    roots = _search_roots()

    # 1) 常规：每个根下拼一遍
    for label, root in roots:
        cand = root / p
        res.tried.append(str(cand))
        if cand.exists():
            res.path, res.root = cand, label
            return res

    # 2) 前缀即根名 —— `llm_chat_workspace/workspace/x` → `<LLM_CHAT_WORKSPACE>/workspace/x`
    parts = p.parts
    if len(parts) > 1:
        head = parts[0].lower()
        for label, root in roots:
            if head in (root.name.lower(), label.lower()):
                cand = root.joinpath(*parts[1:])
                res.tried.append(f"{cand}  （把前缀 {parts[0]}/ 当作根目录）")
                if cand.exists():
                    res.path, res.root = cand, label
                    return res

    return res


def resolve_existing(raw: str) -> Optional[Path]:
    """只要结果、不要解释的简写。"""
    return resolve_input(raw).path


def resolve_target(raw: str) -> Optional[Path]:
    """解析一个**还不存在**的写目标（新建文件）。

    读侧可以"找不到就报错"，写侧不行：写一个不存在的文件是常态。如果放任
    MCP 服务器按自己的 cwd 拼，`workspace/x.py` 会落进**仓库根** —— 那正是
    把源码目录和工作区混成一堆的来源。

    顺序：已存在就返回 → 第一段是根目录名就挂到该根下 →
    父目录在某个根里存在就挂过去 → 都判不出来返回 `None`（调用方保持原样）。
    """
    hit = resolve_input(raw)
    if hit.ok:
        return hit.path

    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None
    p = Path(text).expanduser()
    if p.is_absolute():
        return p

    parts = p.parts

    # 裸文件名（没有目录段）默认落到工作区根：用户说「保存到工作区，文件名 x」时，
    # 产物应该进 memory/workspace，而不是仓库根（2026-12-24 实测：写到了
    # D:\pythonProject\llm_chat_skill\hangzhou_trip.md）。
    if len(parts) == 1:
        try:
            from llm_chat_skill.tools.script_writer import workspace_dir

            ws = Path(workspace_dir())
            if ws.is_dir():
                return ws / p
        except (ImportError, OSError, RuntimeError) as exc:
            downgrade(exc, where="core/policy/path_resolver.py")

    roots = _search_roots()
    if len(parts) > 1:
        head = parts[0].lower()
        for label, root in roots:
            if head in (root.name.lower(), label.lower()):
                return root.joinpath(*parts[1:])

    # 父目录存在就挂过去：**先工作区/授权目录，再 cwd** —— 写产物默认不应该落在仓库根
    ordered: List[Path] = list(authorized_roots())
    ordered.append(Path.cwd())
    for root in ordered:
        try:
            if (root / p.parent).is_dir():
                return root / p
        except OSError:
            continue
    return None
