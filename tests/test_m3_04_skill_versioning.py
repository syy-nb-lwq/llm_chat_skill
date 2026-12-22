"""M3-04 技能版本演进测试。

覆盖:
- `update_skill()` 生成新版本文件并切 active,旧版本保留可回滚
- 新旧版本可同时存在,内容互不覆盖
- 版本号冲突时自动顺延
- 不修改已有文件名的前缀重叠场景(demo vs demo2)
"""
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@pytest.fixture
def store(tmp_path):
    """隔离的 SkillStore,内置一个 demo@1.0.0 技能。"""
    import llm_chat_skill.skills.manager as mgr

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\n"
        "version: 1.0.0\n"
        "capability: a\n"
        "method: old method\n"
        "patterns: [demo]\n"
        "steps: []\n",
        encoding="utf-8",
    )
    original = mgr._store
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        yield mgr._store, skills_dir
    finally:
        mgr._store = original


def test_update_skill_creates_new_version(store):
    skill_store, skills_dir = store

    written = skill_store.update_skill("demo", {"method": "new method"})

    new_path = skills_dir / "demo@1.0.1.yaml"
    assert new_path.exists()
    assert str(new_path) in written

    data = yaml.safe_load(new_path.read_text(encoding="utf-8"))
    assert data["method"] == "new method"
    assert data["version"] == "1.0.1"
    assert data["active"] is True


def test_update_skill_keeps_old_version(store):
    skill_store, skills_dir = store
    old_path = skills_dir / "demo@1.0.0.yaml"

    skill_store.update_skill("demo", {"method": "new method"})

    # 旧版本文件仍在,内容没有被覆盖
    assert old_path.exists()
    old_data = yaml.safe_load(old_path.read_text(encoding="utf-8"))
    assert old_data["method"] == "old method"
    assert old_data["active"] is False


def test_update_skill_switches_active_pointer(store):
    skill_store, _ = store

    skill_store.update_skill("demo", {"method": "new method"})

    active = skill_store.get_by_name("demo")
    assert active is not None
    assert active.version == "1.0.1"
    assert active.method == "new method"

    # 旧版本仍可按版本号取回(可回滚)
    old = skill_store._registry.get_version("demo", "1.0.0")
    assert old is not None
    assert old.method == "old method"


def test_update_skill_bumps_over_existing_version(store):
    skill_store, skills_dir = store

    # 预置一个已存在的 1.0.1,验证不会覆盖它
    (skills_dir / "demo@1.0.1.yaml").write_text(
        "name: demo\nversion: 1.0.1\ncapability: a\nmethod: v101\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )

    skill_store.update_skill("demo", {"method": "new method"})

    new_path = skills_dir / "demo@1.0.2.yaml"
    assert new_path.exists()
    data = yaml.safe_load(new_path.read_text(encoding="utf-8"))
    assert data["method"] == "new method"
    assert data["version"] == "1.0.2"

    # 已存在的 1.0.1 没被动过
    untouched = yaml.safe_load((skills_dir / "demo@1.0.1.yaml").read_text(encoding="utf-8"))
    assert untouched["method"] == "v101"


def test_update_skill_does_not_touch_similar_names(tmp_path):
    """demo 的更新不能误伤 demo2(前缀重叠)。"""
    import llm_chat_skill.skills.manager as mgr

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\nmethod: old\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )
    (skills_dir / "demo2@1.0.0.yaml").write_text(
        "name: demo2\nversion: 1.0.0\ncapability: b\nmethod: other\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )

    original = mgr._store
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        mgr._store.update_skill("demo", {"method": "new"})
    finally:
        mgr._store = original

    demo2 = yaml.safe_load((skills_dir / "demo2@1.0.0.yaml").read_text(encoding="utf-8"))
    assert demo2["method"] == "other"
    assert (skills_dir / "demo2@1.0.0.yaml").exists()


def test_update_skill_missing_skill_is_noop(tmp_path):
    import llm_chat_skill.skills.manager as mgr

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)

    original = mgr._store
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        assert mgr._store.update_skill("__missing__", {"method": "x"}) == []
    finally:
        mgr._store = original


def test_delete_by_name_does_not_touch_similar_names(tmp_path):
    """删除 demo 不能误删 demo2(前缀重叠导致的数据丢失)。"""
    import llm_chat_skill.skills.manager as mgr

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\nmethod: m\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )
    (skills_dir / "demo@1.0.1.yaml").write_text(
        "name: demo\nversion: 1.0.1\ncapability: a\nmethod: m2\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )
    (skills_dir / "demo2@1.0.0.yaml").write_text(
        "name: demo2\nversion: 1.0.0\ncapability: b\nmethod: other\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )

    original = mgr._store
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        removed = mgr._store.delete_by_name("demo")
    finally:
        mgr._store = original

    names = {Path(p).name for p in removed}
    assert names == {"demo@1.0.0.yaml", "demo@1.0.1.yaml"}
    assert not (skills_dir / "demo@1.0.0.yaml").exists()
    assert not (skills_dir / "demo@1.0.1.yaml").exists()
    # demo2 必须毫发无损
    assert (skills_dir / "demo2@1.0.0.yaml").exists()


def test_delete_version_does_not_touch_other_versions(tmp_path):
    import llm_chat_skill.skills.manager as mgr

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\nmethod: m\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )
    (skills_dir / "demo@1.0.1.yaml").write_text(
        "name: demo\nversion: 1.0.1\ncapability: a\nmethod: m2\npatterns: []\nsteps: []\n",
        encoding="utf-8",
    )

    original = mgr._store
    mgr._store = mgr.SkillStore(str(skills_dir))
    try:
        mgr._store.delete_version("demo", "1.0.0")
    finally:
        mgr._store = original

    assert not (skills_dir / "demo@1.0.0.yaml").exists()
    assert (skills_dir / "demo@1.0.1.yaml").exists()


# ============================================================
# active 指针必须唯一（2026-12-04 审阅）
# ============================================================


def test_persist_demotes_other_versions(store):
    """persist 一个同名新版本后，只能有一个 active。

    夹具里的 demo@1.0.0.yaml 没有 active 字段，所以要先把它写成
    "之前 persist 过"的样子（persist 落盘时一定会写 active: true），
    否则测不到"旧 active 没被降级"这个真问题。
    """
    skill_store, skills_dir = store
    from llm_chat_skill.skills.models import Skill

    (skills_dir / "demo@1.0.0.yaml").write_text(
        "name: demo\nversion: 1.0.0\ncapability: a\n"
        "method: old method\npatterns: [demo]\nsteps: []\nactive: true\n",
        encoding="utf-8",
    )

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
    import llm_chat_skill.skills.manager as mgr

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
