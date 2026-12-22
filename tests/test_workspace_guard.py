"""工作区路径守卫 —— 四条写路径共用一套判据。

对应 `docs/29` §17.5 的 R3：`dest.resolve()` 必须在 workspace 根内。

为什么单独一组用例：这类漏洞**不会报错**。软链把 `~/.ssh/id_rsa` 搬进产物区，
脚本照样 exit 0，产物清单照样好看，问题只在用户点下载那一刻 —— 所以只能靠
测试钉住，不能靠"看代码觉得没问题"。

| 用例 | 钉住的事实 |
|---|---|
| `validate_rel` | 语法层：`..` / 盘符 / 保留设备名 / ADS 冒号 / 尾部点空格 |
| `guard_write` | 语义层：基础设施目录不接收产物；realpath 出圈一律拒 |
| `python_exec` | 产物**来源**与**去向**都过守卫，跳过的要如实上报 |
| `write_script` | 子目录名也是参数，不能只校验文件名 |
| 下载口 | 和写口同一份判据；`_run/` 不对外 |
"""
import os

import pytest

from llm_chat_skill.core.policy.workspace_paths import (
    ERR_RESERVED,
    WorkspacePathError,
    guard_write,
    is_reserved,
    validate_rel,
    within,
)


# ============================================================
# 1. 语法层
# ============================================================

@pytest.mark.parametrize("bad", [
    "",
    "   ",
    "../x.txt",
    "a/../../b.txt",
    "output/../x.txt",
    "/etc/passwd",
    "C:/Windows/x.txt",
    "C:x.txt",
    "a:b.mp4",
    "x.txt:evil",
    "CON",
    "CON.py",
    "nul.txt",
    "abc\x00.txt",
    "trail. ",
    "dir./x.txt",
])
def test_validate_rel_rejects(bad):
    with pytest.raises(WorkspacePathError):
        validate_rel(bad)


@pytest.mark.parametrize("raw,expected", [
    ("a.txt", "a.txt"),
    ("output/样片.mp4", "output/样片.mp4"),
    ("output/a/b/c.csv", "output/a/b/c.csv"),
    ("报告 v2.md", "报告 v2.md"),
    ("./a.txt", "a.txt"),
    ("a//b.txt", "a/b.txt"),
    ("_run_notes.md", "_run_notes.md"),    # 前缀相同但不是保留目录
    ("tools.md", "tools.md"),
])
def test_validate_rel_accepts(raw, expected):
    assert validate_rel(raw).as_posix() == expected


def test_is_reserved_only_matches_top_level_dir():
    assert is_reserved("_run/x") is True
    assert is_reserved("_run") is True
    assert is_reserved("agents/main/a.txt") is True
    assert is_reserved("output/_run/a.txt") is False
    assert is_reserved("_run_notes.md") is False


# ============================================================
# 2. 语义层
# ============================================================

def test_guard_write_allows_normal_target(tmp_path):
    dest = guard_write("output/a.txt", tmp_path, make_parents=True)
    assert dest == tmp_path / "output" / "a.txt"
    assert dest.parent.is_dir()


@pytest.mark.parametrize("rel", ["_run/x.txt", "agents/main/x.txt", "tools/x.py"])
def test_guard_write_rejects_infra_dirs(tmp_path, rel):
    """基础设施目录不接收产物 —— 否则会盖掉执行目录树 / 角色工位。"""
    with pytest.raises(WorkspacePathError) as exc:
        guard_write(rel, tmp_path)
    assert exc.value.code == ERR_RESERVED


def test_guard_write_can_exempt_tools_for_materialize(tmp_path):
    """`proposal.materialize_code` 是 `tools/` 唯一的合法写入方。"""
    dest = guard_write("tools/mytool.py", tmp_path, allow_reserved=("tools",))
    assert dest.parent.name == "tools"


def _symlink_dir(link, target) -> bool:
    """建目录软链；平台不支持就返回 False（由调用方 skip）。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


def test_guard_write_rejects_symlinked_parent(tmp_path):
    """`output/` 被换成指向外面的软链时，字符串合法 ≠ 落点合法。"""
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if not _symlink_dir(root / "output", outside):
        pytest.skip("当前环境不能建目录软链（Windows 需要开发者模式）")

    with pytest.raises(WorkspacePathError) as exc:
        guard_write("output/x.txt", root)
    assert exc.value.code == "escape"


def test_within_handles_symlink_escape(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "out.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "link.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不能建文件软链")

    assert link.is_file(), "前置条件：软链本身是文件"
    assert within(link, root) is False, "软链不能被当成工作区内文件"
    assert within(outside, root) is False


# ============================================================
# 3. python_exec 产物收集
# ============================================================

@pytest.fixture
def workspace(tmp_path, monkeypatch):
    import llm_chat_skill.tools.python_exec as pe
    import llm_chat_skill.tools.script_writer as sw

    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pe, "_workspace_dir", lambda: ws)
    monkeypatch.setattr(sw, "workspace_dir", lambda: ws)
    yield ws


@pytest.mark.asyncio
async def test_artifact_into_infra_dir_is_skipped(workspace):
    """脚本写 `_run/x.txt` 时，产物复制不能盖进执行目录树。"""
    from llm_chat_skill.tools.python_exec import PythonExecTool

    code = (
        "from pathlib import Path\n"
        "Path('_run').mkdir(exist_ok=True)\n"
        "Path('_run/x.txt').write_text('draft', encoding='utf-8')\n"
    )
    r = await PythonExecTool().execute(code=code)
    assert r.success, r.error

    paths = [a["path"] for a in r.data["artifacts"]]
    assert "_run/x.txt" not in paths
    assert not (workspace / "_run" / "x.txt").exists(), "产物盖进了执行目录树"
    skipped = r.data.get("artifacts_skipped") or []
    assert any(s["name"] == "_run/x.txt" for s in skipped), skipped
    assert "基础设施" in skipped[0]["reason"]


@pytest.mark.asyncio
async def test_normal_artifact_still_collected(workspace):
    """守卫不能误伤正常产物。"""
    from llm_chat_skill.tools.python_exec import PythonExecTool

    r = await PythonExecTool().execute(
        code="from pathlib import Path\n"
             "Path('output').mkdir(exist_ok=True)\n"
             "Path('output/ok.txt').write_text('hi', encoding='utf-8')\n"
    )
    assert r.success, r.error
    assert [a["path"] for a in r.data["artifacts"]] == ["output/ok.txt"]
    assert (workspace / "output" / "ok.txt").read_text(encoding="utf-8") == "hi"


@pytest.mark.asyncio
async def test_symlinked_artifact_source_is_skipped(workspace, tmp_path):
    """**回归：脚本借软链把工作区外的文件"送"出去。**

    子进程拿不到 key（env 白名单），但它可以在 cwd 里建一个指向 `id_rsa`
    的软链；产物收集按 mtime 差集复制时，复制的是**链接目标的内容**。
    脚本自己不需要读到它 —— 这条链子就是数据外流通道。
    """
    from llm_chat_skill.tools.python_exec import PythonExecTool

    secret = tmp_path / "id_rsa"
    secret.write_text("PRIVATE-KEY-MATERIAL", encoding="utf-8")

    code = (
        "import os\n"
        f"os.symlink({str(secret)!r}, 'leak.txt')\n"
    )
    r = await PythonExecTool().execute(code=code)
    if not r.success:
        pytest.skip(f"环境不支持 symlink：{r.error}")

    paths = [a["path"] for a in r.data["artifacts"]]
    assert "leak.txt" not in paths, "软链目标被当成产物复制出去了"
    assert not (workspace / "leak.txt").exists()
    skipped = r.data.get("artifacts_skipped") or []
    assert any(s["name"] == "leak.txt" for s in skipped), skipped


# ============================================================
# 4. write_script
# ============================================================

@pytest.mark.asyncio
async def test_write_script_rejects_dirty_run_id(workspace, tmp_path):
    """子目录名是构造函数参数，不能默认调用方传干净的。"""
    from llm_chat_skill.tools.script_writer import WriteScriptTool

    for bad in ["../..", "../../outside", "C:/tmp", "/abs"]:
        r = await WriteScriptTool(run_id=bad).execute(name="a.py", content="x")
        assert not r.success, f"{bad!r} 应该被拒"
        assert "写入位置非法" in r.error
    assert not any(tmp_path.glob("outside/*"))


@pytest.mark.asyncio
async def test_write_script_isolates_agents_in_same_session(workspace):
    """同会话两个 agent 存同名脚本，不能互相覆盖（而且是静默的）。"""
    from llm_chat_skill.core.runtime.exec_context import reset_exec_context, set_exec_context
    from llm_chat_skill.tools.script_writer import WriteScriptTool

    async def _save(agent: str) -> str:
        tokens = set_exec_context(session_id="s1", agent_id=agent)
        try:
            r = await WriteScriptTool().execute(name="analyze.py", content=agent)
            assert r.success, r.error
            return r.data["path"]
        finally:
            reset_exec_context(tokens)

    p_main = await _save("main")
    p_sub = await _save("sub_1")
    assert p_main != p_sub, "两个 agent 的脚本落到同一个文件"
    from pathlib import Path as _P

    assert _P(p_main).read_text(encoding="utf-8") == "main"
    assert _P(p_sub).read_text(encoding="utf-8") == "sub_1"


@pytest.mark.asyncio
async def test_write_script_default_dir_has_agent_level(workspace):
    """默认落点 = `<会话scope>/<agent>`：会话层稳定，agent 层隔离。"""
    from llm_chat_skill.core.runtime.exec_context import reset_exec_context, set_exec_context
    from llm_chat_skill.tools.script_writer import WriteScriptTool

    tokens = set_exec_context(session_id="s1", agent_id="sub_9")
    try:
        r = await WriteScriptTool().execute(name="a.py", content="x")
    finally:
        reset_exec_context(tokens)
    rel = r.data["artifacts"][0]["path"]
    parts = rel.split("/")
    assert parts[-1] == "a.py"
    assert parts[-2] == "sub_9"
    assert len(parts) == 3, rel


# ============================================================
# 5. 下载口
# ============================================================

@pytest.fixture
def artifact_root(tmp_path, monkeypatch):
    import llm_chat_skill.api.routes.artifacts as artifacts_mod

    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(artifacts_mod, "_ARTIFACT_ROOT", ws)
    return artifacts_mod, ws


def test_download_rejects_draft_dir(artifact_root):
    """`_run/` 是草稿区，不对外 —— 但也别报 404 让人以为文件丢了。"""
    from fastapi import HTTPException

    bm, ws = artifact_root
    (ws / "_run" / "x").mkdir(parents=True)
    (ws / "_run" / "x" / "a.txt").write_text("draft", encoding="utf-8")

    with pytest.raises(HTTPException) as exc:
        bm._resolve_artifact("_run/x/a.txt")
    assert exc.value.status_code == 403
    assert "草稿" in exc.value.detail


def test_download_allows_workstation_files(artifact_root):
    """`agents/<role>/` 是用户的资产，能下载。"""
    bm, ws = artifact_root
    (ws / "agents" / "generalist").mkdir(parents=True)
    (ws / "agents" / "generalist" / "a.txt").write_text("ok", encoding="utf-8")

    assert bm._resolve_artifact("agents/generalist/a.txt").is_file()


def test_list_skips_symlink_escape(artifact_root):
    """列表里出现的，必须点得开。"""
    bm, ws = artifact_root
    outside = ws.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        os.symlink(outside, ws / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不能建文件软链")

    from fastapi.testclient import TestClient

    from llm_chat_skill.api.app import app

    with TestClient(app) as c:
        data = c.get("/api/artifacts").json()
    assert "link.txt" not in {a["name"] for a in data["artifacts"]}
