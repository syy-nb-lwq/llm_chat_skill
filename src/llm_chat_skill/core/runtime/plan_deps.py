"""规划结果的任务依赖补全 —— 纯规则兜底，不靠模型自觉。

## 为什么需要（docs/40 P1-1，第三轮真实对话）

同一次规划里模型经常把「写文件」和「运行它」并列给出：

    {"id":"t1","type":"write_file","params":{"path":"bmi.py","content":"..."}}
    {"id":"t2","type":"python_exec","params":{"script_path":"bmi.py"}}

两条都没有 `depends_on` → 执行器并行启动 → `python_exec` 在写入完成前
就去解析脚本，报「脚本不存在或不在工作区内」。模型并非每次都会记得声明
依赖，但这件事是**确定性的**：运行某脚本必须等写出它的任务结束。

所以这里在 `execute_dag` 之前做一次纯规则补全：

- 只补「先写后运行」这一条边（`python_exec.script_path` ← 写同名文件的任务）；
- 只依赖**排在前面**的任务，因此不可能引入环；
- 已经直接/间接依赖该写入任务的跳过（不重复补）；
- 带 `${...}` 占位符的路径跳过（那是上游结果引用，依赖应由模型显式声明）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

#: 写类工具名里会出现的关键词
_WRITE_TOOL_HINTS = ("write", "edit", "create", "save", "append", "update")
#: 写类工具声明「写到哪个文件」时可能用的参数名
_FILE_PATH_KEYS = ("path", "file_path", "filename", "file")
#: 运行已保存脚本的工具及它的参数名
_RUN_TOOL = "python_exec"
_RUN_SCRIPT_KEY = "script_path"


def _norm_target(value: Any) -> str:
    """把文件路径归一化成可比较的 workspace 相对路径（小写、正斜杠）。"""
    if not isinstance(value, str):
        return ""
    raw = value.strip().strip('"').strip("'")
    if not raw or "${" in raw:
        return ""
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    low = norm.lower()
    # 绝对路径落在工作区内时，截成相对 workspace 路径
    marker = "memory/workspace/"
    if marker in low:
        norm = norm[low.index(marker) + len(marker):]
    elif low.startswith("workspace/"):
        norm = norm[len("workspace/"):]
    return norm.lstrip("/").lower()


def _written_targets(task: Any) -> List[str]:
    """任务若是写类工具，返回它声明写入的文件（归一化路径）。"""
    ttype = str(getattr(task, "type", "") or "").lower()
    if not any(h in ttype for h in _WRITE_TOOL_HINTS):
        return []
    params = getattr(task, "params", None) or {}
    if not isinstance(params, dict):
        return []
    keys = list(_FILE_PATH_KEYS)
    # write_script 用 `name` 表示文件名
    if ttype == "write_script" or ttype.endswith("_script"):
        keys.append("name")
    out: List[str] = []
    for key in keys:
        target = _norm_target(params.get(key))
        if target and target not in out:
            out.append(target)
    return out


def _script_target(task: Any) -> str:
    """任务若是 __name__ 为 python_exec 的运行脚本任务，返回它要跑的脚本。"""
    if str(getattr(task, "type", "") or "").lower() != _RUN_TOOL:
        return ""
    params = getattr(task, "params", None) or {}
    if not isinstance(params, dict):
        return ""
    return _norm_target(params.get(_RUN_SCRIPT_KEY))


def _is_transitive_dep(dep_id: str, task_deps: List[str], deps_by_id: Dict[str, List[str]]) -> bool:
    """dep_id 是否已经在 task 的直接 / 间接依赖里。"""
    stack = list(task_deps)
    seen = set()
    while stack:
        current = stack.pop()
        if current == dep_id:
            return True
        if current in seen:
            continue
        seen.add(current)
        stack.extend(deps_by_id.get(current, []))
    return False


def fill_script_dependencies(tasks: List[Any]) -> List[Tuple[str, str]]:
    """就地为 `python_exec(script_path=X)` 补上「写 X 的任务」作为前置依赖。

    Args:
        tasks: 已转成 `ToolTask` 的计划任务（按规划顺序）。

    Returns:
        本次补上的边 `(运行任务 id, 写入任务 id)`；没有补则返回空列表。
    """
    added: List[Tuple[str, str]] = []
    writers_by_target: Dict[str, str] = {}
    deps_by_id: Dict[str, List[str]] = {}

    for task in tasks:
        tid = str(getattr(task, "id", "") or "")
        if not tid:
            continue
        deps = list(getattr(task, "depends_on", None) or [])
        deps_by_id[tid] = deps

        target = _script_target(task)
        writer_id = writers_by_target.get(target) if target else None
        if (
            writer_id
            and writer_id != tid
            and writer_id not in deps
            and not _is_transitive_dep(writer_id, deps, deps_by_id)
        ):
            deps.append(writer_id)
            task.depends_on = deps
            added.append((tid, writer_id))

        for written in _written_targets(task):
            writers_by_target[written] = tid

    return added
