"""工作区写路径守卫 —— 所有把文件写进 `memory/workspace` 的地方，走这一个裁决点。

## 为什么需要

往 workspace 写文件的地方本来有**四份实现**：

| 位置 | 做什么 | 当时的校验 |
|---|---|---|
| `tools/python_exec.py::_collect_artifacts` | 把执行目录里的产物复制进 workspace | 无（只靠 `relative_to(workdir)`） |
| `tools/script_writer.py` | 脚本落盘 | 只校验文件名，不校验子目录 |
| `tools/artifact_publish.py` | 把外部文件登记成产物 | 只校验 `..` 与盘符 |
| `backend/main.py::_resolve_artifact` | 下载口 | `..` + `resolve()` 后比对 |

四份实现不是问题本身，**判据不一致**才是：加一处新的写路径时，没人知道该抄
哪一份，也没人知道漏了什么。

## 三类真实风险（都不是假想）

1. **符号链接把工作区外的文件"借"出来。** 子进程拿不到 API key（env 白名单），
   但**文件读**没有挡。脚本只要在 cwd 里建一个指向 `~/.ssh/id_rsa` 的软链，
   产物收集按 mtime 差集就会把**链接目标的内容**复制进 workspace —— 用户点下载
   就拿到了。脚本自己根本不需要读到它。
2. **产物盖到基础设施目录。** 脚本写 `_run/x` 或 `agents/generalist/x`，
   复制动作会覆盖执行目录树 / 角色工位里的文件；下一次执行"莫名其妙"读到自己
   没写过的内容，而且不报错。
3. **脚本目录被子目录名带出根。** `WriteScriptTool(run_id="../../")` 能写到
   工作区外。今天没有调用方传脏值，但参数就摆在构造函数上。

## 规则（三条，全部强制）

1. 目标 **realpath 之后**必须仍在 workspace 根内 —— 这一条挡符号链接。
2. 相对路径不许含 `..`、不许是绝对路径 / 盘符、不许 Windows 保留设备名、
   不许 `:`（Windows 上它能开备用数据流 `a.txt:evil`）、不许以点或空格结尾
   （Windows 会静默改文件名，写到的名字和记下来的名字不一致）。
3. `_run` / `agents` / `tools` 是基础设施目录，**不接收产物**。
   `tools/` 只有 `proposal.materialize_code` 显式放行（它就是在造工具）。

## 不做

- 不判断"这个文件该不该被用户下载" —— 那是 `publish_artifact` 的敏感名清单。
- 不负责建目录：只有 `guard_write(make_parents=True)` 才建，其余时候只算路径。
- **不定义 workspace 根**：根由调用方传入。这里再定义一次就会和
  `script_writer.workspace_dir()` / 测试里的 monkeypatch 出现第三个真相。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, Tuple

#: 基础设施目录 —— 顶层名字在这个集合里的，不接收产物
RESERVED_TOP = frozenset({"_run", "agents", "tools"})

#: Windows 不允许出现在文件名里的字符（`:` 额外挡备用数据流）
_ILLEGAL_CHARS = frozenset('<>:"|?*')

#: Windows 保留设备名
_RESERVED_NAMES = re.compile(r"^(CON|PRN|AUX|NUL|COM\d|LPT\d)(\.|$)", re.I)

#: 错误分类 —— 调用方按 code 分流（下载口：reserved 是 403，bad_rel 是 400），
#: 不要对 message 做字符串判断。
ERR_BAD_REL = "bad_rel"
ERR_RESERVED = "reserved"
ERR_ESCAPE = "escape"


class WorkspacePathError(ValueError):
    """写入目标越界、格式非法，或落在基础设施目录。"""

    def __init__(self, message: str, *, code: str = ERR_BAD_REL):
        super().__init__(message)
        self.code = code


def real(path: "str | Path") -> Path:
    """解析成真实路径（追符号链接），**不要求存在**。

    `Path.resolve()` 在 Windows 上对不存在的尾段也可能抛 `OSError`
    （权限、坏盘符），所以这里兜一层：解析失败就退回字面路径，
    由后面的 `within()` 判断是否越界 —— 判断失败一律按越界处理，不放行。
    """
    try:
        return Path(os.path.realpath(str(path)))
    except (OSError, ValueError):
        return Path(str(path))


def within(path: "str | Path", root: "str | Path") -> bool:
    """`path` 是否在 `root` 里（都先 realpath，大小写不敏感）。"""
    p = os.path.normcase(str(real(path)))
    r = os.path.normcase(str(real(root)))
    try:
        return os.path.commonpath([p, r]) == r
    except ValueError:
        # 不同盘符 / 一绝对一相对 —— commonpath 会抛 ValueError
        return False


def is_reserved(rel: "str | Path") -> bool:
    """这段相对路径是否落在基础设施目录下（不做格式校验）。"""
    text = str(rel or "").strip().replace("\\", "/")
    first = text.split("/")[0]
    return first in RESERVED_TOP


def validate_rel(rel: "str | Path") -> Path:
    """校验并归一化一段**相对**路径；非法抛 `WorkspacePathError`。

    纯语法检查，不碰磁盘 —— 所以可以在建任何文件之前就拒绝。
    """
    text = str(rel or "").strip().replace("\\", "/")
    if not text:
        raise WorkspacePathError("路径为空")

    # 绝对路径：`/x`、`C:/x`、`C:x`（Windows 上 `C:x` 是"当前盘相对"，同样越界）
    if text.startswith("/"):
        raise WorkspacePathError(f"不允许绝对路径：{text}")
    if len(text) > 1 and text[1] == ":":
        raise WorkspacePathError(f"不允许盘符：{text}")

    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise WorkspacePathError(f"不允许 .. 穿越：{text}")
        if any(ord(ch) < 32 for ch in part):
            raise WorkspacePathError(f"路径含控制字符：{part!r}")
        bad = [ch for ch in part if ch in _ILLEGAL_CHARS]
        if bad:
            raise WorkspacePathError(f"路径含非法字符 {bad[0]!r}：{part}")
        if part != part.rstrip(" ."):
            # Windows 会静默去掉结尾的点和空格 → 写到的名字和记下来的不一致
            raise WorkspacePathError(f"文件名不能以点或空格结尾：{part!r}")
        if _RESERVED_NAMES.match(part):
            raise WorkspacePathError(f"Windows 保留设备名：{part}")
        parts.append(part)

    if not parts:
        raise WorkspacePathError(f"路径为空：{rel}")
    return Path(*parts)


def guard_write(
    rel: "str | Path",
    root: "str | Path",
    *,
    allow_reserved: Iterable[str] = (),
    make_parents: bool = False,
) -> Path:
    """裁决一个写目标，返回可写的绝对路径；不允许就抛 `WorkspacePathError`。

    Args:
        rel: 相对 `root` 的路径（产物名、脚本名、下载口解析的名字）。
        root: 工作区根。
        allow_reserved: 例外放行的基础设施目录名（如 `("tools",)`）。
        make_parents: 是否顺手建父目录。

    Raises:
        WorkspacePathError: `code` 为 `bad_rel` / `reserved` / `escape`。
    """
    root_path = Path(root)
    relative = validate_rel(rel)

    top = relative.parts[0]
    allowed = set(allow_reserved or ())
    if top in RESERVED_TOP and top not in allowed:
        raise WorkspacePathError(
            f"{top}/ 是基础设施目录，不接收产物：{relative.as_posix()}"
            "（产物请放 output/ 或根目录）",
            code=ERR_RESERVED,
        )

    target = root_path / relative
    if not within(target, root_path):
        # 语法上没毛病但仍出圈 → 只可能是符号链接/junction 指到了外面
        raise WorkspacePathError(
            f"目标解析后越出工作区：{target} → {real(target)}",
            code=ERR_ESCAPE,
        )

    if make_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def split_reason(exc: "WorkspacePathError") -> Tuple[str, str]:
    """把异常拆成 `(code, message)`，给需要结构化上报的调用方用。"""
    return getattr(exc, "code", ERR_BAD_REL), str(exc)
