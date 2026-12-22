"""工作区布局契约 —— 钉住"agent 只能写在 memory/workspace/ 里面"。

## 为什么值得单独一组测试

`RoleProfile.workspace` 原本写成 `workspace/generalist`，读起来像"仓库下的
workspace/"，但当时没有任何代码 mkdir 它，所以没人发现。一旦下一个接入方
照着这个值建目录，就会在**仓库根**造出第二套 `workspace/`：

- 和 `memory/workspace/` 并存，两套目录语义重叠；
- 用户的代码目录被 agent 的草稿污染；
- 前端下载口只认 `memory/workspace/`，那边的产物"生成了但看不见"。

这类问题不会报错，只会慢慢长出来 —— 所以用测试把前缀钉死。
"""
import pytest

from llm_chat_skill.core.subagents.agentkit.roles import default_roles


def _roles():
    return list(default_roles())


def test_every_role_workspace_is_under_agents_prefix():
    """工位必须写成 `agents/<role>`（相对 `memory/workspace/`）。"""
    bad = [r for r in _roles() if not r.workspace.startswith("agents/")]
    assert not bad, (
        "这些角色的 workspace 不在 agents/ 下："
        + ", ".join(f"{r.role_id}={r.workspace!r}" for r in bad)
    )


def test_role_workspace_never_looks_like_repo_relative_path():
    """不允许再出现 `workspace/xxx` 这种"看着像仓库根"的写法。"""
    offenders = [r for r in _roles() if r.workspace.startswith("workspace/")]
    assert not offenders, (
        "这些角色会把目录建到仓库根（第二套 workspace）："
        + ", ".join(f"{r.role_id}={r.workspace!r}" for r in offenders)
    )


def test_role_workspace_is_safe_relative_name():
    """不能是绝对路径，也不能带 `..` 或反斜杠。"""
    for role in _roles():
        ws = role.workspace
        assert not ws.startswith(("/", "\\")), f"{role.role_id} 不能是绝对路径：{ws}"
        assert ".." not in ws, f"{role.role_id} 不能含 ..：{ws}"
        assert "\\" not in ws, f"{role.role_id} 应使用正斜杠：{ws}"


def test_role_workspaces_are_distinct():
    """每个岗位一个工位 —— 共用目录等于没有隔离。"""
    dirs = [r.workspace for r in _roles()]
    assert len(dirs) == len(set(dirs)), f"有角色共用工位：{dirs}"


def test_workspace_root_is_memory_workspace():
    """唯一的可写根是 `memory/workspace/`（且已被 .gitignore 排除）。

    两个工具各有一份实现（`script_writer.workspace_dir` 与
    `python_exec._workspace_dir`），必须指向同一处 —— 否则 agent 在不同工具
    里看到的"工作区"不是同一个。
    """
    from pathlib import Path

    from llm_chat_skill.tools.python_exec import _workspace_dir
    from llm_chat_skill.tools.script_writer import workspace_dir

    pe_root = Path(_workspace_dir()).resolve()
    sw_root = Path(workspace_dir()).resolve()
    assert pe_root == sw_root, f"两个工作区根不一致：{pe_root} vs {sw_root}"
    assert pe_root.name == "workspace"
    assert pe_root.parent.name == "memory", f"工作区必须落在 memory/ 下：{pe_root}"


@pytest.mark.parametrize("role_id", ["coordinator", "generalist"])
def test_delegating_roles_have_own_workspace(role_id):
    """能派活的角色也要有自己的工位（它自己也要写规划产物）。"""
    roles = {r.role_id: r for r in _roles()}
    role = roles[role_id]
    assert role.workspace == f"agents/{role_id}"
