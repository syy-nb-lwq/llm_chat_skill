# 架构重整（对标 octop）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `llm_chat_skill` 名义上的四层分层收敛成可被测试强制的真实分层：接入层变薄（`api/`）、存储与路径锚点收口（`infra/`）、`core/` 子包化并清除全部循环依赖、最后整体迁入 `src/llm_chat_skill/` 单包。

**Architecture:** 分 5 期顺序推进，每期独立可验证、独立提交：Phase 0 加边界棘轮测试 → Phase 1 拆 `backend/` 为 `api/` + `launch.py` → Phase 2 路径锚点与 sqlite 存储收口 → Phase 3 `core/` 子包化 + 消循环 → Phase 4 包根化（src layout）。每期结束必须 `pytest` 全绿、ruff 0 错、事件契约/异常棘轮/边界棘轮三个检查通过。

**Tech Stack:** Python 3.10–3.12（CI matrix），FastAPI + fastapi-websocket-pubsub，pytest + pytest-asyncio，ruff 0.17.6，SQLite（stdlib sqlite3），前端 Vue（不动）。

---

## Global Constraints

- **对外协议不变**：所有 `/api/*` 路径、WebSocket 主题（`init/` `chat/` `reset/` `ping/` `events/` `log/`）、`frontend/src/events.js` 的事件名与集合**一律不改**。
- **行为不变**：每个任务只搬位置/换导入，不改业务语义；改行为的需求不进本计划。
- **每期结束必须全绿**：`python -m pytest -q`、`python -m ruff check .`、`python scripts/gen_events_js.py --check`、`python scripts/check_except_baseline.py`、`python -m pip check`。
- **测试只增不减**：当前收集 1647 条；每期结束时收集数 ≥ 1647，一条都不许 skip 掉来"变绿"。
- **不引入新依赖**；不升级依赖版本。
- **Python 3.10 兼容**（CI matrix 3.10/3.11/3.12）：不用 3.11+ 语法（`ExceptionGroup`、`typing.Self` 等）。
- **统一绝对导入**（不用 `from . import x`）；每个期内的机械改写单独成一个 commit，不夹带业务修改。
- **每期一个合并点**，阶段内小步 commit，提交前缀 `refactor(arch): ...`。
- **数据目录位置不变**：仓库根的 `memory/`、`soul/SOUL.md`、`.env` 运行期路径与内容不变。
- **不新增 `except Exception`**（棘轮基线只降不升）。
- 中文注释/文档；沿用现有 `docs/` 与 `scripts/` 约定。

---

## 0. 起点基线（2026-12-22 实测）

| 项 | 数值 | 来源命令 |
|---|---|---|
| 模块数（core/agents/tools/skills/backend/infra） | 133 | AST 扫描 |
| core 规模 | 75 文件 / 21562 行 | `Get-ChildItem core -Recurse` |
| 最大文件 | `core/subagents.py` 1291 行；`backend/main.py` 1438 行 / 63.7KB | — |
| `backend/main.py` 路由 | 48 个 `@app.*`（含 `/pubsub`） | 见 §5 映射表 |
| pytest 收集数 | 1647 | `python -m pytest --collect-only -q` |
| 模块级循环依赖团（运行时真循环） | **0 个**（`tools.builtin → tools.hub` 只出现在 `if TYPE_CHECKING:` 里，边界脚本忽略纯类型导入） | 只算模块顶层 import 的 SCC |
| 全量循环依赖团（含函数内延迟 import） | **4 个**：12 / 4 / 3 / 3 个模块 | 见 §4.3 |
| 异常棘轮 | 基线 352 → 实测 363（历史提交漏更基线 11 处；Phase 0 用 `--update` 吸收为 363） | `python scripts/check_except_baseline.py` |
| 跨层依赖计数 | `core→infra 61`、`tools→core 40`、`agents→core 31`、`tools→infra 21`、`backend→core 16`、`core→tools 13`、`core→agents 11`、`core→skills 8`、`agents→skills 7`、`infra→core 1`（违规） | AST 扫描 |
| `sys.path.insert` 注入点 | 23 处（`backend/main.py:16`、`tests/conftest.py:11`、10 个 `scripts/*`、其余测试） | grep |
| `Path(__file__)...parent.parent` 数据锚点 | 25 个文件（见 §4.2 清单） | grep |
| 引用旧顶层包的 `from/import` 行 | 1482 行（含 tests/scripts）；测试里字符串形式的 monkeypatch 目标 118 处（core 71 / infra 21 / tools 14 / agents 8 / backend 4） | grep |
| 硬性违规（按 §2 规则） | 仅 1 处：`infra/logger.py:9 → core.exception_policy` | AST 扫描 |
| sqlite 文件 | `memory/sessions.db`（sessions / session_messages / session_summaries）、`memory/semantic_memory.db`（memories / memories_fts / memory_proposals / experience） | sqlite_master |

---

## 1. 目标结构（Phase 4 完成后）

```
llm_chat_skill/
├─ pyproject.toml                     # Phase 0 加元数据，Phase 4 加 src 包发现
├─ pytest.ini + ruff.toml             # 保留；Phase 4 在 pytest.ini 加 pythonpath = src
├─ frontend/                          # 不动
├─ soul/  memory/  docs/  scripts/  tests/   # 数据/文档/脚本/测试留在仓库根
└─ src/llm_chat_skill/
   ├─ __init__.py
   ├─ __main__.py                     # python -m llm_chat_skill
   ├─ launch.py                       # 组合根：uvicorn + create_app，唯一同时 import api 和 infra
   ├─ api/                            # 接入层：薄；只有路由/校验/协议映射
   │  ├─ app.py                       # create_app() 工厂 + CORS + include_router + lifespan
   │  ├─ deps.py                      # _session_id_from_request 等请求侧身份解析
   │  ├─ middleware/origin_guard.py   # ← backend/origin_guard.py
   │  ├─ routes/{health,sessions,memories,skills,tools,artifacts,traces,reflections}.py
   │  └─ websocket.py                 # ← backend/websocket_handler.py（endpoint/push_event/DeltaCoalescer/dispatcher）
   ├─ infra/                          # 基础设施：只被依赖，不反向依赖
   │  ├─ config.py  auth.py  logger.py  embedding.py  errors.py  paths.py  server.py
   │  ├─ llm.py + providers/          # ← infra/llm.py + infra/providers/
   │  └─ db/{pool.py, repos/{sessions,memories,experience,orchestration}.py}
   ├─ agents/                         # 编排层：manager/learning/orchestrator/prompts/...（13 文件，位置基本不动）
   ├─ core/                           # 领域层：分子包
   │  ├─ runtime/                     # agent*.py turn_context goal_runner step_ledger convergence context identity ...
   │  ├─ memory/                      # memory*.py semantic_memory session_memory session_facts profile_* memorykit/
   │  ├─ intents/                     # intent_detector intent_labels llm_judge clarifier
   │  ├─ subagents/                   # subagents.py(→__init__) + agentkit/
   │  ├─ skills/                      # skill_harvest skill_ledger skill_quality patch_maintenance
   │  └─ policy/                      # exception_policy audit path_resolver workspace_paths workspace_view tool_health tool_repair mcp_config capabilities
   ├─ tools/                          # 能力层：现有 23 文件（hub/base/builtin/validation/...）
   └─ skills/                         # 技能加载注册：loader/manager/models/registry/validator/user/
```

### 依赖方向规则（Phase 0 写进脚本与测试）

| 源 | 禁止依赖 |
|---|---|
| `infra` | `api`、`core`、`agents`、`tools`、`skills` |
| `core` | `api` |
| `agents` | `api` |
| `tools` | `api`、`agents` |
| `skills` | `api`、`agents` |

另加两条不变量：
- **模块顶层 import 不得构成任何循环**（SCC 为空）。
- **含函数内延迟 import 的循环团只减不增**（起点 4 个，Phase 3 清零）。

---

## 2. 任务总览

| 期 | 目标 | 估算 | 主要风险 |
|---|---|---|---|
| Phase 0 | 边界棘轮 + pyproject 元数据 | 0.5 天 | 无 |
| Phase 1 | `backend/` → `api/` + `launch.py` + `infra/server.py` + `core/session.py` | 1–1.5 天 | 测试/脚本引用旧路径 |
| Phase 2 | `infra/paths.py` 锚点 + sqlite 收口到 `infra/db/` + 去掉 `infra→core` | 1.5–2 天 | `SessionMemoryStore`/`MemoryDB` 直连测试与 `sqlite_util.connect` monkeypatch |
| Phase 3 | `core/` 子包化 + 破 4 个循环团 | 2–3 天 | 1482 处 import 机械改写 |
| Phase 4 | `src/llm_chat_skill/` 包根化 + 打包/CI/Docker | 1–1.5 天 | 路径锚点、字符串 patch 目标、CI 脚本 |
| **合计** | | **6.5–8.5 人日** | |

---

## Phase 0：护栏（不改目录）

### Task 0.1 记录基线快照

**Files:**
- 无（只读确认）

- [ ] 在仓库根执行并记下输出：

```powershell
git status --short          # 期望：空（干净）
python -m pytest --collect-only -q 2>&1 | Select-Object -Last 1      # 期望：1647 tests collected
python -m ruff check .      # 期望：0 error
python scripts/gen_events_js.py --check
python scripts/check_except_baseline.py
```

期望：全部通过；收集数为 1647。若与上述不同，先把差异记在本计划 §0 表里再继续。

### Task 0.2 边界棘轮脚本 + pytest 入口

**Files:**
- Create: `scripts/check_import_boundaries.py`
- Create: `tests/test_import_boundaries.py`
- Create: `.import_boundary_baseline.json`（由 `--update` 生成）

**Interfaces:**
- Produces: `check_import_boundaries.scan() -> dict[str, list[str]]`（键 `banned_edges` / `module_cycles` / `all_cycles`）；`load_baseline() -> dict[str, list[str]]`；CLI `python scripts/check_import_boundaries.py [--update]`。

- [ ] **Step 1: 写扫描脚本** `scripts/check_import_boundaries.py`：

```python
"""模块边界棘轮：依赖只能向内流，且不得出现新的循环依赖团。

对标 octop `AGENTS.md §5 Module boundaries`。三类断言写进
`.import_boundary_baseline.json`，与当前扫描结果严格比较。

1. banned_edges  —— 跨层反向依赖（含函数内延迟 import）
   infra  ✗→ api / core / agents / tools / skills
   core   ✗→ api
   agents ✗→ api
   tools  ✗→ api / agents
   skills ✗→ api / agents
2. module_cycles —— **模块顶层** import 构成的强连通分量（运行时真会循环）
3. all_cycles    —— 含函数内延迟 import 的强连通分量（架构层面缠绕）

用法：
    python scripts/check_import_boundaries.py            # 校验；出现新增项返回 1
    python scripts/check_import_boundaries.py --update   # 有意改善后下调基线
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_FILE = ROOT / ".import_boundary_baseline.json"

SUBPACKAGES = ("api", "core", "agents", "tools", "skills", "infra")

BANS: dict[str, set[str]] = {
    "infra": {"api", "core", "agents", "tools", "skills"},
    "core": {"api"},
    "agents": {"api"},
    "tools": {"api", "agents"},
    "skills": {"api", "agents"},
}

KEYS = ("banned_edges", "module_cycles", "all_cycles")


def package_root() -> Path:
    """Phase 4 之前扫描仓库根，之后扫描 src/llm_chat_skill。"""
    src_pkg = ROOT / "src" / "llm_chat_skill"
    return src_pkg if src_pkg.exists() else ROOT


def module_paths() -> dict[str, Path]:
    base = package_root()
    mods: dict[str, Path] = {}
    for sub in SUBPACKAGES:
        d = base / sub
        if not d.exists():
            continue
        for path in d.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(base).with_suffix("").as_posix().replace("/", ".")
            if rel.endswith(".__init__"):
                rel = rel[: -len(".__init__")]
            mods[rel] = path
    return mods


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def walk_imports(stmts, *, lazy: bool = False):
    """产出 (import 节点, 是否函数体内)。跳过 `if TYPE_CHECKING:` 块。"""
    for node in stmts:
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from walk_imports(node.body, lazy=True)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node, lazy
            continue
        for field in ("body", "orelse", "finalbody", "handlers"):
            children = getattr(node, field, None) or []
            if field == "handlers":
                for h in children:
                    yield from walk_imports(h.body, lazy=lazy)
            else:
                yield from walk_imports(children, lazy=lazy)


def _resolve(name: str, mods: dict[str, Path]) -> str | None:
    parts = name.split(".")
    while parts:
        cand = ".".join(parts)
        if cand in mods:
            return cand
        parts.pop()
    return None


def _import_targets(node, mod: str, is_pkg: bool) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    base_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
    if node.level:
        up = base_parts[: len(base_parts) - (node.level - 1)]
        name = ".".join(up + ([node.module] if node.module else []))
    else:
        name = node.module or ""
    out = [name] if name else []
    for a in node.names:
        out.append(f"{name}.{a.name}" if name else a.name)
    return out


def build_graphs(mods: dict[str, Path]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    top: dict[str, set[str]] = {m: set() for m in mods}
    all_: dict[str, set[str]] = {m: set() for m in mods}
    for mod, path in mods.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        is_pkg = path.name == "__init__.py"
        for node, lazy in walk_imports(tree.body):
            for target in _import_targets(node, mod, is_pkg):
                r = _resolve(target, mods)
                if not r or r == mod:
                    continue
                all_[mod].add(r)
                if not lazy:
                    top[mod].add(r)
    return top, all_


def scc_signatures(graph: dict[str, set[str]]) -> list[str]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    comps: list[list[str]] = []
    counter = [0]
    sys.setrecursionlimit(10000)

    def strong(v: str) -> None:
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph.get(v, ()):
            if w not in index:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                comps.append(sorted(comp))

    for v in graph:
        if v not in index:
            strong(v)
    return sorted(",".join(c) for c in comps)


def scan() -> dict[str, list[str]]:
    mods = module_paths()
    top, all_ = build_graphs(mods)
    banned: set[str] = set()
    for mod, deps in all_.items():
        forbidden = BANS.get(mod.split(".")[0], set())
        for dep in deps:
            if dep.split(".")[0] in forbidden:
                banned.add(f"{mod} -> {dep}")
    return {
        "banned_edges": sorted(banned),
        "module_cycles": scc_signatures(top),
        "all_cycles": scc_signatures(all_),
    }


def load_baseline() -> dict[str, list[str]]:
    if BASELINE_FILE.exists():
        data = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
        return {k: data.get(k, []) for k in KEYS}
    return {k: [] for k in KEYS}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--update", action="store_true", help="把当前结果写成新基线")
    args = parser.parse_args()
    current = scan()
    if args.update:
        BASELINE_FILE.write_text(
            json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"基线已更新：{BASELINE_FILE.name}")
        for k in KEYS:
            print(f"  {k}: {len(current[k])} 项")
        return 0
    baseline = load_baseline()
    failed = False
    for k in KEYS:
        added = sorted(set(current[k]) - set(baseline[k]))
        removed = sorted(set(baseline[k]) - set(current[k]))
        if added:
            failed = True
            print(f"[{k}] 新增 {len(added)} 项（禁止）:")
            for item in added:
                print(f"   + {item}")
        if removed:
            print(f"[{k}] 已消除 {len(removed)} 项，请运行 --update 下调基线:")
            for item in removed:
                print(f"   - {item}")
    if failed:
        return 1
    print("模块边界校验通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 2: 写 pytest 入口** `tests/test_import_boundaries.py`：

```python
"""模块边界的 pytest 入口 —— 与 CI 的 check_import_boundaries.py 同源。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import check_import_boundaries
    finally:
        sys.path.pop(0)
    return check_import_boundaries


def test_no_new_boundary_violations():
    mod = _load()
    current = mod.scan()
    baseline = mod.load_baseline()
    added = {k: sorted(set(current[k]) - set(baseline[k])) for k in mod.KEYS}
    assert not any(added.values()), (
        "出现新的跨层依赖或循环依赖；有意改善后请运行 "
        "`python scripts/check_import_boundaries.py --update`：\n" + repr(added)
    )
```

- [ ] **Step 3: 生成基线并核对期望值**

```powershell
python scripts/check_import_boundaries.py --update
python scripts/check_import_boundaries.py
python -m pytest tests/test_import_boundaries.py -q
```

期望：`banned_edges` 1 项（`infra.logger -> core.exception_policy`）；`module_cycles` **0 项**（`tools.builtin → tools.hub` 的反向边在 `if TYPE_CHECKING:` 里，脚本按纯类型导入忽略）；`all_cycles` 4 项：`agents.learning,agents.manager,agents.manager_planning,core.agentkit.sources,core.skill_harvest,core.subagents,core.tool_repair,skills.manager,tools.builtin,tools.hub,tools.meta_tools,tools.subagent_tool`（12 模块）、`core.memory_writer,core.profile_digest,core.profile_llm`、`core.path_resolver,core.workspace_view,tools.sources.mcp_source`、`tools.base,tools.search,tools.validation,tools.weather`。`--check` 与 pytest 通过。

- [ ] **Step 4: CI 挂上** `.github/workflows/ci.yml` 的 `lint` job 追加一步（放在"事件契约"同组）：

```yaml
      - name: 模块边界棘轮
        run: python scripts/check_import_boundaries.py
```

- [ ] **Step 5: Commit**

```powershell
git add scripts/check_import_boundaries.py tests/test_import_boundaries.py .import_boundary_baseline.json .github/workflows/ci.yml
git commit -m "refactor(arch): 模块边界棘轮（跨层禁令 + 循环依赖基线）"
```

### Task 0.3 新增 pyproject.toml（只加元数据）

**Files:**
- Create: `pyproject.toml`

**Interfaces:**
- Produces: 仓库根标记文件（Phase 2 `infra/paths.py` 用它找仓库根，Docker 镜像内也保留）；Phase 4 在同一个文件补 `[tool.setuptools]` 配置。

- [ ] **Step 1: 写文件**

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "llm-chat-skill"
version = "0.1.0"
requires-python = ">=3.10"
description = "本地单用户中文助手 + 自演化技能系统"
# 运行依赖以 requirements.txt 为唯一事实源（带上下界 + requirements.lock），
# 此处不重复声明，避免两处漂移。Phase 4 完成后安装方式：pip install -e . --no-deps
dependencies = []
```

- [ ] **Step 2: 确认不破坏现有检查**

```powershell
python -m pytest -q
python -m ruff check .
```

期望：全绿（本任务只加一个文件）。

- [ ] **Step 3: Commit**

```powershell
git add pyproject.toml
git commit -m "refactor(arch): 新增 pyproject.toml（元数据 + 仓库根标记）"
```

---

## Phase 1：接入层拆分（backend/ → api/ + launch.py）

**Phase 1 结束态**：`backend/` 目录消失；`api/`（`app.py` / `deps.py` / `lifecycle.py` / `middleware/origin_guard.py` / `routes/*.py` / `websocket.py`）出现；`launch.py` 是唯一启动入口；**启动/关闭编排放在 `api/lifecycle.py`**（原计划写 `infra/server.py`；执行时发现它要 import `core.session`/`tools.*`/`api.websocket`，会直接触犯 Phase 0 的 `infra ✗→ core/tools/skills/api` 硬性禁令，所以放进允许向外依赖的 `api` 包——和 `launch.py` 一起构成组合根）；`backend/session.py` 迁到 `core/session.py`。

### Task 1.1 拆 `api/` 骨架与路由

**Files:**
- Create: `api/__init__.py`, `api/app.py`, `api/deps.py`, `api/middleware/__init__.py`, `api/middleware/origin_guard.py`, `api/routes/__init__.py`, `api/routes/{health,sessions,memories,skills,tools,artifacts,traces,reflections}.py`
- Modify: `backend/main.py`（逐块搬出，最后删）、`backend/origin_guard.py`（迁走）

**Interfaces:**
- Produces: `api.app.create_app() -> FastAPI`；模块级 `api.app.app = create_app()`（`uvicorn api.app:app` 与测试 `from api.app import app` 兼容）。
- Produces: 各路由模块暴露 `router = APIRouter()`，由 `create_app()` 统一 `app.include_router(router)`。
- Consumes: 现有 `backend/main.py` 全部路由函数与辅助函数（逐字搬运，不改逻辑）。

**路由与函数归属映射**（行号 = 迁移前 `backend/main.py` 的行号）：

| 目标文件 | 端点（行号） | 同时搬入的辅助符号 |
|---|---|---|
| `api/routes/health.py` | `GET /`(266)、`GET /api/health`(271)、`GET /api/features`(314)、`POST /api/features/self-evolution`(498) | `FeatureFlagUpdate`(65) |
| `api/routes/sessions.py` | `GET /api/sessions`(326)、`GET /api/session/messages`(352)、`GET /api/sessions/{session_id}/messages`(396)、`DELETE /api/sessions/{session_id}`(418) | `_session_id_from_request`(1457) → 放 `api/deps.py` |
| `api/routes/traces.py` | `GET /api/traces`(485) | — |
| `api/routes/memories.py` | `GET /api/memories`(441)、`DELETE /api/memories/{memory_id}`(469)、`GET /api/memory/stats`(1060)、`GET /api/memory/overview`(1482)、`GET /api/memory/profile`(1615)、`DELETE /api/memory/profile/{entry_id}`(1657)、`DELETE /api/memory/profile`(1683) | `_recent_brief`(1462) |
| `api/routes/reflections.py` | `GET /api/reflections`(1704)、`POST /api/reflections/request`(1729) | — |
| `api/routes/skills.py` | `GET /api/skills`(513)、`GET /api/skills/quality`(554)、`DELETE /api/skills/{name}`(567)、`DELETE /api/skills/{name}/{version}`(579)、`POST /api/skills/reload`(591)、`GET /api/teachings`(603)、`POST /api/teachings/cancel`(624)、`POST /api/teachings/choose`(633)、`POST /api/teachings/confirm`(657)、`GET /api/skill-drafts`(824)、`POST /api/skill-drafts/{draft_id}/approve`(833)、`DELETE /api/skill-drafts/{draft_id}`(845) | — |
| `api/routes/tools.py` | `GET /api/tools`(677)、`GET /api/tool-proposals`(696)、`POST /api/tool-proposals/{proposal_id}/approve`(727)、`POST /api/tool-proposals/{proposal_id}/reject`(740)、`DELETE /api/tool-proposals/{proposal_id}`(752)、`GET /api/competences`(777)、`DELETE /api/competences/{key}`(813)、`GET /api/tool-health`(858)、`GET /api/capability-gaps`(872)、`POST /api/tool-repair/{tool_name}`(881)、`GET /api/patches`(893)、`POST /api/patches/{patch_id}/approve`(925)、`POST /api/patches/{patch_id}/reject`(1046) | `_approve_patch_impl`(933) |
| `api/routes/artifacts.py` | `GET /api/artifacts`(1154)、`GET /api/artifacts/{name:path}`(1198)、`POST /api/upload`(1314)、`GET /api/uploads/{session_id}/{name}`(1405) | `MAX_IMAGE_BYTES`(1262)、`_resolve_artifact`(1102)、`_resolve_artifact_user`(1149)、`_safe_upload_name`(1265)、`_safe_upload_folder`(1283)、`_purge_upload_dir`(1289) |

（合计 48 个端点：health 4 + sessions 4 + traces 1 + memories 7 + reflections 2 + skills 12 + tools 13 + artifacts 4 + ws 1。）

**接口模块骨架**（`api/routes/health.py` 示范，其他同构）：

```python
"""健康检查、功能开关等系统级端点。"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from infra.config import config

router = APIRouter()


class FeatureFlagUpdate(BaseModel):
    enabled: bool
    persist: bool = True


@router.get("/")
async def root():
    return {"status": "ok", "service": "Skill Agent", "version": "1.0"}


@router.get("/api/health")
async def health():
    ...  # 原 backend/main.py:271-313 的函体原样搬入
```

**`api/app.py` 骨架**（执行时 `infra/server.py` 改名为 `api/lifecycle.py`，见 Phase 1 开头说明；实际落地代码在 `api/app.py`）：

```python
"""FastAPI 应用工厂。

启动/关闭编排在 api/lifecycle.py；HTTP 负责路由注册与中间件。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api import lifecycle, websocket
from api.middleware.origin_guard import allowed_origins
from api.routes import (
    artifacts, health, memories, reflections, sessions, skills, tools, traces,
)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    await lifecycle.startup(app)
    await websocket.register_handlers()
    try:
        yield
    finally:
        await lifecycle.shutdown(app)


def create_app() -> FastAPI:
    app = FastAPI(title="Skill Agent API", lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins(),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    for module in (health, sessions, traces, memories, reflections, skills, tools, artifacts):
        app.include_router(module.router)
    app.include_router(websocket.router)
    return app


app = create_app()
```

（注意：`allow_origins` 的说明注释从 `backend/main.py:32-37` 原样带上。）

**`api/deps.py`**：

```python
"""请求侧身份解析（本地单用户，无令牌）。"""
from __future__ import annotations

from fastapi import Request


def session_id_from_request(request: Request) -> str:
    """从查询参数 / 头里解析会话 id（原 backend/main.py::_session_id_from_request）。"""
    ...  # 原实现原样搬入；路由里的调用点同步改名
```

**测试对符号的引用不变**：测试 `from backend.main import health as health_endpoint` / `from backend.main import app` 等在 Task 1.4 统一改成新路径（见 Task 1.4 清单），本任务内先把旧路径删掉之前同步改掉，保证 `pytest` 通过。

- [ ] **Step 1: 先写 `api/__init__.py`、`api/middleware/__init__.py`、`api/routes/__init__.py`、`api/deps.py` 与 8 个路由文件**（WebSocket 在 Task 1.3 做，`api/app.py` 此时先不 include ws）。
- [ ] **Step 2: 逐块搬运**：每搬一个路由文件，把对应函数与装饰器从 `backend/main.py` 剪切过来，`@app.get`/`@app.post`/`@app.delete` 改为 `@router.get`/`@router.post`/`@router.delete`；函数体一字不改。
- [ ] **Step 3: 写 `api/app.py`**（用上面的骨架），把 `backend/main.py` 里的 `app = FastAPI(...)` 与 `app.add_middleware(...)` 删除。
- [ ] **Step 4: 运行验证**

```powershell
python -c "from api.app import app; print(len([r for r in app.routes]))"
python -m pytest tests/test_backend.py tests/test_memory_profile_api.py tests/test_m0_06_tool_hub_observability.py tests/test_image_upload.py tests/test_c01_auth.py -q
```

期望：import 成功；上述测试通过（此时测试里的 `from backend.main import ...` 需同步改到 `api.app` / `api.routes.health.health` / `api.routes.artifacts.MAX_IMAGE_BYTES`——test_m0_06 的 `health as health_endpoint` → `from api.routes.health import health`；test_artifact_delivery 的 `_resolve_artifact` → `from api.routes.artifacts import _resolve_artifact`；test_backend/test_c01_auth/test_memory_profile_api/test_image_upload 的 `from backend.main import app` → `from api.app import app`，`monkeypatch.setattr("backend.main.config...")` → `"api.routes.health.config..."` 或按实际所在模块修正）。

### Task 1.2 启动/关闭编排迁到 `api/lifecycle.py`

**Files:**
- Create: `api/lifecycle.py`（原计划写 `infra/server.py`；因 `infra` 不得 import `api/core/tools`，改放 `api` 包）
- Modify: `backend/main.py`（删除 `_gc_loop` / `_start_reflect_loop` / `_stop_reflect_loop` / `_startup` / `_shutdown` / `_register_mcp_sources` / `_init_long_term_memory`）

**Interfaces:**
- Produces: `api.lifecycle.startup(app) -> None`、`api.lifecycle.shutdown(app) -> None`、`start_reflect_loop(app)`、`stop_reflect_loop(app)`。`startup` 承接原 `_startup` 全部逻辑；`shutdown` 承接原 `_shutdown`；`register_handlers()` 的调用移到 `api/app.py` 的 lifespan 里（`api/lifecycle.py` 不依赖 api.websocket 之外的东西——实际上它 import `from api.websocket import register_handlers` 也可以，因为同在 api 包）。
- 原 `app.state.reflect_loop` / `app.state.gc_task` 挂载方式**保持不变**（`/api/reflections/request` 改用 `request.app.state.reflect_loop`；`/api/features/self-evolution` 用 `request.app` 传给 `start_reflect_loop(request.app)`）。

- [ ] **Step 1: 新建 `infra/server.py`**，把 7 个函数原样搬入，签名改为 `async def startup(app)` / `async def shutdown(app)`，内部用参数 `app` 而不是模块全局 `app`（`_gc_loop` / `_start_reflect_loop(app)` / `_stop_reflect_loop(app)` 相应接参数）。
- [ ] **Step 2: 把 `tools` 目录路径的 `Path(__file__).parent.parent / "tools"`（原 main.py:118）改成 `REPO_ROOT / "tools"` 并 import `from infra.paths import REPO_ROOT`——**等等**：`infra/paths.py` 在 Phase 2 才建，本任务先写成 `Path(__file__).resolve().parents[1] / "tools"`，并在 `infra/server.py` 文件头写 `# Phase 2 改走 infra.paths.REPO_ROOT`。
- [ ] **Step 3: `api/app.py` 的 lifespan 调 `infra.server.startup(app)` / `shutdown(app)`**（Task 1.1 骨架里已写好）。
- [ ] **Step 4: 验证**

```powershell
python -m pytest tests/test_backend.py tests/test_memory_profile_api.py -q
python -c "import fastapi, api.app; print('ok')"
```

期望：通过。

### Task 1.3 WebSocket 模块迁到 `api/websocket.py`

**Files:**
- Move: `backend/websocket_handler.py` → `api/websocket.py`（`git mv`）
- Modify: `api/websocket.py`（增加 `router = APIRouter()` 与 `@router.websocket("/pubsub")`，原 `pubsub_route` 从 `backend/main.py:49-63` 搬入）

**Interfaces:**
- Produces: `api.websocket` 保留原模块全部公开名：`endpoint`、`push_event`、`push_log`、`DeltaCoalescer`、`dispatcher`、`register_handlers`、`PUSH_TIMEOUT`、`DELTA_MAX_CHARS`、`DELTA_MAX_INTERVAL`（测试 `test_artifact_delivery.py`、`test_backend.py`、`test_intent_l3_clarify.py` 引用）。
- Consumes: `core.events`、`core.image_payload`、`infra.logger`、`core.session.sessions`（Task 1.4 之后）。

- [ ] **Step 1: `git mv backend/websocket_handler.py api/websocket.py`**，文件头加 `router = APIRouter()`；把 `backend/main.py:49-63` 的 `pubsub_route` 搬入并改成：

```python
@router.websocket("/pubsub")
async def pubsub_route(websocket: WebSocket):
    """（原文档字符串保留）"""
    origin = websocket.headers.get("origin")
    if not origin_allowed(origin):
        logger.warning("ws", f"拒绝来源 {origin} 的 WebSocket 握手")
        await websocket.close(code=1008)
        return
    await endpoint.main_loop(websocket)
```

（`origin_allowed` 从 `api.middleware.origin_guard` 导入。）

- [ ] **Step 2: 同步改 import 点**：`api/app.py` 增加 `from api import websocket` 与 `app.include_router(websocket.router)`；`backend/session.py` 及任何 `from backend.websocket_handler import ...` 的代码改 `from api.websocket import ...`（含测试）。
- [ ] **Step 3: 验证**

```powershell
python -m pytest tests/test_artifact_delivery.py tests/test_backend.py tests/test_intent_l3_clarify.py tests/test_image_payload.py -q
```

期望：通过。

### Task 1.4 `backend/session.py` → `core/session.py`，删除 `backend/`

**Files:**
- Move: `backend/session.py` → `core/session.py`（`git mv`）
- Move: `backend/origin_guard.py` → `api/middleware/origin_guard.py`（`git mv`）
- Modify: 所有 `from backend.session import ...`、`from backend.origin_guard import ...`、`from backend import ...` 的引用（代码 + 测试 + scripts）

**Interfaces:**
- Produces: `core.session` 公开名不变：`sessions`、`Session`、`SessionManager`、`ClientIdentity`、`Job`、`DisposeCallback`；`SessionManager` 方法不变。
- 为什么放 core 而不是 api：`Session` 持有 `Agent` 与串行队列/worker/GC，是领域运行时而不是 HTTP 传输；不依赖任何 FastAPI 对象。

- [ ] **Step 1: 两条 `git mv`**。
- [ ] **Step 2: 改引用**（用下面的 grep 找全）：

```powershell
Get-ChildItem core,agents,tools,skills,api,infra,tests,scripts -Recurse -File -Filter *.py |
  Select-String -Pattern 'backend\.session|backend\.origin_guard|from backend |import backend\b'
```

清单（迁移前已知）：
- `tests/test_backend.py:291-292` → `from api.websocket import dispatcher` / `from core.session import sessions`
- `tests/test_c01_session_identity.py:21,36,47,61,69,86,108,127,144` → `from core.session import sessions`
- `tests/test_intent_l3_clarify.py:398-400` → 同上
- `tests/test_artifact_delivery.py:219,233,249,267,280,292,304` → `from api.websocket import DeltaCoalescer`
- `tests/test_backend.py:298,422` → `from api import websocket as wsh`
- `tests/conftest.py:288` 的 `backend/skills` 清理路径改为 `api/skills`（该目录已不存在；保留无害，或直接删掉这段清理——二选一，删掉更干净）
- `tests/test_image_payload.py:8` 文档字符串里的 `backend/websocket_handler.py` → `api/websocket.py`
- `backend/main.py` 自身（此时应已删除；其 import `from backend.session import sessions` 已在 Task 1.1/1.3 迁到对应文件）
- `api/app.py` / `api/routes/*.py` 里 `from backend.session import ...` → `from core.session import sessions`（Task 1.1 搬运时直接写成新路径）

- [ ] **Step 3: 删除空目录 `backend/`**（`git status` 确认无残留文件）。
- [ ] **Step 4: 写 `launch.py`**（启动入口，见 Task 1.5）。
- [ ] **Step 5: Commit（初版通过后）**

```powershell
git add -A
git commit -m "refactor(arch): backend/ 拆为 api/ + launch.py；session 迁 core.session；启动编排迁 infra.server"
```

### Task 1.5 `launch.py` + 启动脚本 + CI/文档引用

**Files:**
- Create: `launch.py`
- Modify: `Dockerfile`、`README.md`（启动命令）、`docker-compose.yml`（如有引用）、`tests/test_event_contract.py`（`BACKEND_DIRS`）、`scripts/check_except_baseline.py`（`DIRS`）

**Interfaces:**
- Produces: `launch.main() -> None`（等价于原 `if __name__ == "__main__": uvicorn.run(app, host="0.0.0.0", port=8000)`）。

- [ ] **Step 1: 写 `launch.py`**：

```python
"""唯一启动入口：组合 api 与 infra，交给 uvicorn。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> None:
    import uvicorn

    from api.app import app

    uvicorn.run(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
```

（Phase 4 会把 `sys.path.insert` 删掉并把 `launch.py` 移进包内。）

- [ ] **Step 2: 更新 `Dockerfile`** `CMD ["python", "launch.py"]`；`README.md` 启动命令 `python launch.py`。
- [ ] **Step 3: 更新扫描配置**：
  - `tests/test_event_contract.py:26`：`BACKEND_DIRS = ["core", "agents", "tools", "skills", "api", "infra"]`（原来漏了 skills/infra，现在补齐；如果扫描出不懂的事件名按实际修）
  - `scripts/check_except_baseline.py:26`：`DIRS = ["api", "core", "agents", "tools", "skills", "infra"]`
  - 重新跑 `python scripts/check_except_baseline.py`，若计数因目录补齐发生合法变化，按脚本提示 `--update` 并记录原因；否则不变。
- [ ] **Step 4: 全量验证**

```powershell
python -m pytest -q
python -m ruff check .
python scripts/gen_events_js.py --check
python scripts/check_except_baseline.py
python scripts/check_import_boundaries.py
python -c "import launch, api.app; print('import ok')"
# 启动冒烟（另开一个终端，或后台跑 5 秒后 Ctrl+C）：
#   python launch.py   然后用浏览器/curl 访问 http://127.0.0.1:8000/api/health
```

期望：pytest 全绿（≥1647）；ruff 0；三个脚本通过或只出现预期的基线更新；`/api/health` 返回 JSON。
注意：Task 1.1 把 `backend` 换成了 `api`，边界基线里若出现 `tools -> api` 等新增项即失败——说明搬代码时不小心让 core/tools 引了 api，必须退回去改成经 infra/core 走。

- [ ] **Step 5: Commit**

```powershell
git add -A
git commit -m "refactor(arch): 启动入口迁到 launch.py，更新 CI/文档/扫描目录"
```

---

## Phase 2：路径锚点 + 存储收口（infra/db）

### Task 2.1 `infra/paths.py`（唯一路径锚点）

**Files:**
- Create: `infra/paths.py`
- Create: `tests/test_paths.py`

**Interfaces:**
- Produces: `infra.paths.REPO_ROOT: Path`、`DATA_ROOT: Path`、`MEMORY_DIR: Path`、`SOUL_PATH: Path`、`find_repo_root(start: Path | None = None) -> Path`。

- [ ] **Step 1: 写 `infra/paths.py`**：

```python
"""仓库根与数据目录的唯一锚点。

此前 25 个文件各自写 `Path(__file__).parent.parent / "memory" / ...`。
Phase 4 把代码挪进 `src/llm_chat_skill/` 后 `parent.parent` 会从仓库根变成 `src/`，
所有数据路径会静默指到错误目录。改成"向上找 pyproject.toml / .git"后，
源码在哪一层都不影响解析结果（Docker 镜像里 .git 被 .dockerignore 排除，
但 pyproject.toml 会随 `COPY . .` 进镜像，所以两个标记都认）。
"""
from __future__ import annotations

import os
from pathlib import Path

_MARKERS = ("pyproject.toml", ".git")


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path(__file__)).resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if any((candidate / marker).exists() for marker in _MARKERS):
            return candidate
    return cur


REPO_ROOT: Path = find_repo_root()

#: 数据根：默认仓库根；可用环境变量挪走（测试 / 多实例隔离）
DATA_ROOT: Path = Path(os.environ.get("LLM_CHAT_SKILL_DATA_DIR") or REPO_ROOT).resolve()
MEMORY_DIR: Path = DATA_ROOT / "memory"
SOUL_PATH: Path = DATA_ROOT / "soul" / "SOUL.md"
```

- [ ] **Step 2: 写 `tests/test_paths.py`**：

```python
"""路径锚点契约：数据目录必须来自 infra.paths，不再依赖 __file__ 的层数。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_repo_root_has_markers():
    from infra.paths import REPO_ROOT

    assert (REPO_ROOT / "pyproject.toml").exists()
    assert REPO_ROOT == ROOT


def test_memory_dir_points_at_repo_memory():
    from infra.paths import MEMORY_DIR, REPO_ROOT

    assert MEMORY_DIR == REPO_ROOT / "memory"


def test_no_raw_data_path_anchors():
    """除 infra/paths.py 外，业务代码不得再写 `parent.parent / "memory"` 之类。"""
    import re

    pattern = re.compile(r'parent\.parent\s*/\s*["\'](memory|soul|\.env)')
    allowed = {ROOT / "infra" / "paths.py"}
    hits = []
    for sub in ("api", "core", "agents", "tools", "skills", "infra"):
        for path in (ROOT / sub).rglob("*.py"):
            if path in allowed or "__pycache__" in path.parts:
                continue
            if pattern.search(path.read_text(encoding="utf-8")):
                hits.append(str(path.relative_to(ROOT)))
    assert not hits, f"仍有直接写死数据路径锚点的文件（改用 infra.paths）: {hits}"
```

- [ ] **Step 3: 跑测试确认当前会红**（`test_no_raw_data_path_anchors` 应列出 §4.2 清单里的文件）。这就是本任务收口的清单。

### Task 2.2 把 25 处 `__file__` 锚点改走 `infra.paths`

**Files:**
- Modify: 下列 25 个文件（行号为迁移前 / 新路径对应）

| 文件 | 原锚点 | 改为 |
|---|---|---|
| `core/audit.py:75` | `parent.parent / "memory" / "audit"` | `MEMORY_DIR / "audit"` |
| `core/memory_db.py:152` | `... / "memory" / "semantic_memory.db"` | `MEMORY_DIR / "semantic_memory.db"` |
| `core/memory.py:165` | `... / "memory"` | `MEMORY_DIR` |
| `core/agentkit/store.py:35` | 见原文件 | `MEMORY_DIR / ...` |
| `core/memorykit/working.py:209` | 见原文件 | `MEMORY_DIR / ...` |
| `core/path_resolver.py:81` | `app_root = parent.parent` | `REPO_ROOT` |
| `core/reflect.py:268` | `... / "memory" / "reflections"` | `MEMORY_DIR / "reflections"` |
| `core/session_facts.py:61` | `... / "memory" / "workspace"` | `MEMORY_DIR / "workspace"` |
| `core/session_memory.py:233` | `... / "memory" / "sessions.db"` | `MEMORY_DIR / "sessions.db"` |
| `core/skill_harvest.py:266` | `... / "memory" / "skills" / "drafts"` | `MEMORY_DIR / "skills" / "drafts"` |
| `core/skill_ledger.py:75` | `... / "memory" / "skills" / "ledger.json"` | `MEMORY_DIR / "skills" / "ledger.json"` |
| `core/skill_quality.py:250` | `root = parent.parent` | `REPO_ROOT` |
| `core/soul.py:90` | `... / "soul" / "SOUL.md"` | `SOUL_PATH` |
| `core/tool_health.py:114` | `... / "memory" / "tools"` | `MEMORY_DIR / "tools"` |
| `core/trace.py:90` | `... / "memory" / "audit" / "traces.jsonl"` | `MEMORY_DIR / "audit" / "traces.jsonl"` |
| `core/workspace_view.py:63` | `_APP_ROOT = parent.parent` | `REPO_ROOT` |
| `infra/config.py:17` | `env_file=parent.parent/".env"` | `env_file=str(REPO_ROOT / ".env")` |
| `skills/manager.py:41` | 见原文件 | 改走 `REPO_ROOT` / `MEMORY_DIR` |
| `tools/artifact_publish.py:65`、`tools/proposal.py:494`、`tools/python_exec.py:124`、`tools/script_writer.py:46` | 见原文件 | 改走 `REPO_ROOT` / `MEMORY_DIR` |
| `agents/teaching_session.py:90` | 见原文件 | 改走 `MEMORY_DIR` |
| `api/lifecycle.py`（Phase 1 新增，原定 `infra/server.py`） | `parents[1] / "tools"` | `REPO_ROOT / "tools"` |

- [ ] **Step 1: 逐个文件改**：加 `from infra.paths import MEMORY_DIR, REPO_ROOT, SOUL_PATH`（按需），替换锚点；`infra/config.py` 注意 `pydantic-settings` 的 `env_file` 在类定义时求值——`REPO_ROOT` 是模块级常量，可直接用。
- [ ] **Step 2: 验证**

```powershell
python -m pytest tests/test_paths.py -q
python -m pytest -q
```

期望：`test_no_raw_data_path_anchors` 绿；全量全绿（数据路径与迁移前完全等价：仓库根/memory 等）。

- [ ] **Step 3: Commit**

```powershell
git add -A
git commit -m "refactor(arch): 新增 infra.paths 路径锚点，替换 25 处 __file__ 数据路径"
```

### Task 2.3 `core/sqlite_util.py` → `infra/db/pool.py`（含兼容 shim）

**Files:**
- Create: `infra/db/__init__.py`, `infra/db/pool.py`, `infra/db/repos/__init__.py`
- Modify: `core/sqlite_util.py`（变成薄 shim）

**Interfaces:**
- Produces: `infra.db.pool.connect(db_path, *, row_factory=None, busy_timeout_ms=BUSY_TIMEOUT_MS)`、`BUSY_TIMEOUT_MS`。
- **陷阱**：`tests/test_context_regression.py:307-316` 用 `import core.sqlite_util as sqlite_util; monkeypatch.setattr(sqlite_util, "connect", counting)`。所以 `core/sqlite_util.py` **必须保留为 shim** 且 store 模块继续用 `sqlite_util.connect(...)`（属性访问，而不是 `from ... import connect`），否则该测试的替身失效。

- [ ] **Step 1: `git mv core/sqlite_util.py infra/db/pool.py`**，把模块 docstring 保留。
- [ ] **Step 2: 新建 `core/sqlite_util.py` 作为 shim**：

```python
"""兼容 shim：实现已迁到 infra.db.pool。

保留本模块是因为测试通过 `monkeypatch.setattr(core.sqlite_util, "connect", ...)`
替换连接工厂；store 层继续以 `sqlite_util.connect(...)` 属性调用，
patch 本模块的属性仍然生效。新代码请直接写 `from infra.db import pool`。
"""
from __future__ import annotations

from infra.db.pool import BUSY_TIMEOUT_MS, connect

__all__ = ["BUSY_TIMEOUT_MS", "connect"]
```

- [ ] **Step 3: 确认 store 侧仍是属性调用**：

```powershell
Select-String -Path core\memory_db.py,core\memory.py,core\session_memory.py,core\agentkit\store.py -Pattern 'sqlite_util\.|from core.sqlite_util|from infra.db'
```

期望：全部是 `import core.sqlite_util as sqlite_util` / `from core import sqlite_util` 后 `sqlite_util.connect(...)`；若某处是 `from core.sqlite_util import connect`，改成属性调用形式。

- [ ] **Step 4: 验证**

```powershell
python -m pytest tests/test_context_regression.py tests/test_arch_fixes.py tests/test_memory_db.py tests/test_experience_store.py -q
python -m pytest -q
```

- [ ] **Step 5: Commit**

```powershell
git add -A
git commit -m "refactor(arch): sqlite 连接工厂迁 infra/db/pool.py，core.sqlite_util 留兼容 shim"
```

### Task 2.4 存储 SQL 收口到 `infra/db/repos/`（一表一 repo）

**Files:**
- Create: `infra/db/repos/sessions.py`、`infra/db/repos/memories.py`、`infra/db/repos/experience.py`、`infra/db/repos/orchestration.py`
- Modify: `core/session_memory.py`、`core/memory_db.py`、`core/memory.py`、`core/agentkit/store.py`（store 类保留公共 API，内部改为调 repo 函数）
- 不动：`skill_quality.py`（JSONL）、`skill_ledger.py`（JSON）——不是 sqlite，不进 repo

**表 → repo → 来源模块映射**：

| repo 文件 | 表（DDL + SQL 全搬过去） | 来源 |
|---|---|---|
| `infra/db/repos/sessions.py` | `sessions`(session_memory.py:308)、`session_messages`(:317)、`session_summaries`(:346) | `core/session_memory.py` |
| `infra/db/repos/memories.py` | `memories`(memory_db.py:173)、`memory_proposals`(:200)、`memories_fts*` | `core/memory_db.py` |
| `infra/db/repos/experience.py` | `experience`(memory.py:114) | `core/memory.py` |
| `infra/db/repos/orchestration.py` | `orchestration_run`(agentkit/store.py:57)、`orchestration_task`(:70) | `core/agentkit/store.py` |

**repo 接口约定**（仅 SQL，无业务判断）：

```python
# infra/db/repos/experience.py 示范
"""experience 表：长期记忆·经验（纯 SQL，不做业务判断）。"""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS experience (
    ...  # 原 core/memory.py:114 的 DDL 原样搬入
)
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM experience").fetchone()[0]

# ... 其余查询按 store 里当前用到的 SQL 逐条搬成函数，返回 sqlite3.Row 列表或 dict 列表
```

规则：
- repo 模块只 import `sqlite3` / `typing` / `__future__`，**不得 import core/agents/tools/skills**（Phase 0 的边界脚本会检查）。
- 每个 repo 函数第一参数都是 `conn: sqlite3.Connection`；事务边界留在调用方（store/业务）。
- store 类（`MemoryDB`、`SessionMemoryStore`、`MemoryStore`、`OrchestrationStore`）的公共方法与签名**一字不变**——测试直接建 `MemoryDB(...)` / `SessionMemoryStore(conn)` 的地方（`tests/test_memory_db.py`、`tests/test_context_regression.py`、`tests/conftest.py:62,76` 等）必须零改动通过。

- [ ] **Step 1: 先搬 `experience.py`**：把 `core/memory.py` 的 DDL 与每条 SQL 提到 repo，`MemoryStore` 方法体改为 `return repos.experience.xxx(self._conn(), ...)`。每搬一个跑 `python -m pytest tests/test_experience_store.py -q`。
- [ ] **Step 2: 搬 `memories.py`**（含 FTS 建表 + 增删查 + 软删除事务——注意 docs/19 已修的"软删除与 FTS 清理放同一事务"必须保持在同一事务里，不能拆成两次 repo 调用各开事务）。验证：`tests/test_memory_db.py tests/test_arch_fixes.py -q`。
- [ ] **Step 3: 搬 `sessions.py`**。验证：`tests/test_context_regression.py tests/test_session_serialization.py tests/test_memory_profile_api.py -q`。
- [ ] **Step 4: 搬 `orchestration.py`**。验证：`tests/test_agentkit_contracts.py tests/test_f0_isolation.py -q`（按实际引用 orchestration store 的测试补齐）。
- [ ] **Step 5: 全量验证**

```powershell
python -m pytest -q
python scripts/check_import_boundaries.py
```

- [ ] **Step 6: Commit**

```powershell
git add -A
git commit -m "refactor(arch): sqlite 表 SQL 收口到 infra/db/repos（一表一 repo）"
```

### Task 2.5 去掉唯一一处 `infra → core` 反向依赖

**Files:**
- Modify: `infra/logger.py:9`（`from core.exception_policy import downgrade`）
- Create: `infra/errors.py`（放 `downgrade`，并 re-export）
- Modify: `core/exception_policy.py`（改为从 `infra.errors` 导入并 re-export，保持所有 `from core.exception_policy import downgrade` 调用点不变）

**Interfaces:**
- Produces: `infra.errors.downgrade(exc: BaseException, *, where: str = "", detail: str = "") -> None`（原实现原样搬，`_logger = logging.getLogger("skill_agent.degraded")` 不变）。
- `core.exception_policy` 保留为一个兼容门面：`from infra.errors import downgrade`，其余 docstring 留着。

- [ ] **Step 1: 把 `downgrade` 实现搬到 `infra/errors.py`**（`infra/errors.py` 只 import `logging` 和 `__future__`）。
- [ ] **Step 2: `core/exception_policy.py` 改成门面**：

```python
"""异常降级策略 —— 实现已下沉到 infra.errors，此处保留文档与门面。

（原 docstring 全文保留）
"""
from __future__ import annotations

from infra.errors import downgrade

__all__ = ["downgrade"]
```

- [ ] **Step 3: `infra/logger.py` 改 `from infra.errors import downgrade`**。
- [ ] **Step 4: 验证**

```powershell
python scripts/check_import_boundaries.py --update   # 期望 banned_edges 变 0 项
python scripts/check_import_boundaries.py
python -m pytest tests/test_exception_policy.py -q   # 如无该文件则跑 tests/test_arch_fixes.py 中相关用例
python -m pytest -q
```

期望：`banned_edges` 为空；全绿。

- [ ] **Step 5: Commit**

```powershell
git add -A
git commit -m "refactor(arch): downgrade 下沉 infra.errors，清掉 infra→core 反向依赖"
```

### Task 2.6（可选，先评估不强行）`get_xxx_store()` 单例改组合根注入

**Files（仅在评估确认可行后做）:**
- Modify: `core/runtime`、`api/routes/*` 等调用点

说明：octop 用 `SharedServices` 组合根注入替代全局单例。本项目现有 `get_session_memory_store()` / `get_memory_db()` / `get_semantic_memory()` / `get_skill_quality_store()` / `get_ledger()` / `get_health_store()` 等 6+ 个全局 getter，且测试大量 `monkeypatch.setattr(module, "get_xxx", fake)`（conftest.py:245,248,249 等）。改成注入会动几十处调用和测试替身，**收益不确定**。本任务只做决定：若要做，另起一份详细设计（`docs/superpowers/plans/` 新文件），不在本期实施。判断标准：`get_xxx` 的调用点数量 > 100 或测试替身 > 30 处，就先不动。

- [ ] **Step 1: 统计并记录结论**（写下结论与理由，如决定不做就此关闭本任务）。

**结论（2026-12-22 实测）：本期不做，关闭本任务。**

- `get_*_store()` / `get_memory_db()` / `get_semantic_memory()` / `get_ledger()` /
  `get_health_store()` 等 10 个全局 getter 在源码内共 **151 处**调用点（阈值 > 100）；
  测试侧引用 65 处、其中 19 处是 `monkeypatch`/`patch` 替身。
- 改成组合根注入需要同时改 151 处调用 + 19 处替身，收益（可测性/可替换性）不确定，
  风险面覆盖全仓热路径。
- 后续：若真要改，另起一份详细设计（`docs/superpowers/plans/` 新文件）并分批迁移，
  不在本次架构重整内实施。

---

## Phase 3：`core/` 子包化 + 清除循环依赖

### Task 3.1 断开 12 模块循环团的第一条边：`tools.hub → tools.builtin`（顶层导入）

**为什么不是两条边**：`tools/builtin.py` 对 `tools.hub` 的依赖已经在 `if TYPE_CHECKING:` 里（注释写着"避免与 tools.hub 循环 import"），边界脚本按纯类型导入忽略。所以当前**运行时没有**模块级循环（`module_cycles = []`）；12 模块团的回路是
`tools.hub →(顶层) tools.builtin →(延迟) core.subagents → … → skills.manager →(延迟) tools.hub`。
断开 `hub → builtin` 这条顶层导入即可拆掉整团。

**Files:**
- Modify: `tools/hub.py`（删第 13 行 `from tools.builtin import ensure_builtin_tools`）
- Modify: `api/lifecycle.py`（在 `startup` 里创建 hub 后调用 `ensure_builtin_tools(hub)`）
- Modify: `tools/__init__.py`（如需把 `ensure_builtin_tools` 调用点从 hub 里挪出来，先在 hub 里找到调用处）

- [ ] **Step 1: 定位调用点**

```powershell
Select-String -Path tools\hub.py -Pattern 'ensure_builtin_tools|def get_tool_hub|class ToolHub' -Context 2,2
```

- [ ] **Step 2: 把"注册内置工具"的调用从 `ToolHub.__init__`（或 hub 模块导入时）挪到 `infra/server.py::startup(app)`**——即 `hub = get_tool_hub()` 之后显式 `ensure_builtin_tools(hub)`，与 `_register_mcp_sources(hub)` 同一处。`hub.py` 顶部删掉对 builtin 的 import。
  - 注意：如果 `get_tool_hub()` 在没有 startup 的测试里也被用（单测直接调 `hub.call_tool("weather_query")` 之类），需要让 `ensure_builtin_tools` 幂等，并在 `tools/hub.py::get_tool_hub` 首次创建 hub 时不注册内置工具——检查测试里是否依赖 `get_tool_hub()` 默认带内置工具。搜：

```powershell
Get-ChildItem tests -Recurse -File -Filter *.py | Select-String -Pattern 'get_tool_hub\(\)|ensure_builtin_tools'
```

若测试依赖"拿到 hub 即有内置工具"，则在 `tools/__init__.py` 或测试 conftest 的 fixture 里注册；**不允许** hub 再 import builtin。

- [ ] **Step 3: 验证**

```powershell
python scripts/check_import_boundaries.py --update   # 期望 module_cycles 变 0 项
python scripts/check_import_boundaries.py
python -m pytest -q
```

期望：`module_cycles: []`；全绿。

- [ ] **Step 4: Commit**

```powershell
git add -A
git commit -m "refactor(arch): 内置工具注册移到 infra.server startup，消除 tools.hub↔tools.builtin 循环"
```

### Task 3.2 `core/` 子包化（映射表 + codemod 改写）

**Files:**
- Create: `core/{runtime,memory,intents,subagents,skills,policy}/__init__.py`
- Move: `core/` 下 60 个模块文件（`git mv`，保留历史）
- Modify: 全仓 import 与字符串 patch 目标（codemod）

**core 文件归属映射（完整；`core/__init__.py` 保留，`agentkit` / `memorykit` 迁入子包）**：

| 目标子包 | 文件 |
|---|---|
| `core/runtime/` | `agent.py` `agent_base.py` `agent_turn.py` `agent_intents.py` `agent_memory.py` `agent_feedback.py` `turn_context.py` `exec_context.py` `identity.py` `context.py` `goal_runner.py` `step_ledger.py` `budget_tree.py` `convergence.py` `dag.py` `delegation.py` `critic.py` `reflect.py` `answer_filter.py` `deliverable_check.py` `result_validator.py` `correction.py` `image_payload.py` `stream_json.py` `event_bus.py` `events.py` `trace.py` `session_config.py` `soul.py` `session.py`（Phase 1 新迁入） |
| `core/memory/` | `memory.py` `memory_db.py` `memory_writer.py` `semantic_memory.py` `session_memory.py` `session_facts.py` `session_rollup.py` `profile_digest.py` `profile_llm.py` `profile_selfquery.py` `digest_window.py` `text_match.py` + `memorykit/`（整体 → `core/memory/memorykit/`） |
| `core/intents/` | `intent_detector.py` `intent_labels.py` `llm_judge.py` `clarifier.py` |
| `core/subagents/` | `subagents.py` → `core/subagents/__init__.py`（**内容原样**，这样 `from core.subagents import get_subagent_pool` 等既有导入路径不变）；`agentkit/` 整体 → `core/subagents/agentkit/` |
| `core/skills/` | `skill_harvest.py` `skill_ledger.py` `skill_quality.py` `patch_maintenance.py` |
| `core/policy/` | `exception_policy.py` `audit.py` `path_resolver.py` `workspace_paths.py` `workspace_view.py` `tool_health.py` `tool_repair.py` `capabilities.py`（+ Task 3.3 新增 `mcp_config.py`） |

**注意事项**：
1. `core/events.py` 迁到 `core/runtime/events.py` 后，`frontend/src/events.js` 头部注释、`scripts/gen_events_js.py` 的 import 与 `tests/test_event_contract.py` 的 `from core import events as ev_mod` 都要跟着改（codemod 处理 import；注释文本在 T3.5 顺手改）。
2. 同名的 `core/skills` 子包与仓库根 `skills/` 包不冲突（一个是 `core.skills`，一个是 `skills`）；**不要**顺手把它们合并，合并另算。
3. `sqlite_util.py` 在 Phase 2 已是 shim：按映射放回 `core/policy/sqlite_util.py`？**不**——shim 放 `core/` 根下即可（不需要进子包；`docs` 里说明"Phase 3 结束可删"。测试 `from core import sqlite_util` 仍可用，如果移动则需要改 test_context_regression.py 的 patch 目标——把它们改成 `infra.db.pool` 更干净，列入本任务）。决定：Task 3.2 中把 `tests/test_context_regression.py` 的 patch 目标改为 `infra.db.pool.connect`，然后删除 shim，store 改为 `from infra.db import pool`；相应调整 `tests/test_arch_fixes.py:442`。
4. `core/session.py`（Phase 1 迁入）按表进 `core/runtime/session.py`。

- [ ] **Step 1: 写 codemod 脚本** `scripts/_codemod_rewrite_imports.py`（见附录 A，用完删除不提交；先在 `tests/test_codemod_rewrite_imports.py` 用临时目录写映射样例测一遍）。
- [ ] **Step 2: 生成映射文件 `docs/tmp_phase3_mapping.json`**（Phase 3 专用；如放 docs 嫌脏可放 `.gitignore` 忽略的 `scripts/_phase3_mapping.json`）：

```json
{
  "core.agent": "core.runtime.agent",
  "core.agent_base": "core.runtime.agent_base",
  "core.agent_turn": "core.runtime.agent_turn",
  "core.agent_intents": "core.runtime.agent_intents",
  "core.agent_memory": "core.runtime.agent_memory",
  "core.agent_feedback": "core.runtime.agent_feedback",
  "core.turn_context": "core.runtime.turn_context",
  "core.exec_context": "core.runtime.exec_context",
  "core.identity": "core.runtime.identity",
  "core.context": "core.runtime.context",
  "core.goal_runner": "core.runtime.goal_runner",
  "core.step_ledger": "core.runtime.step_ledger",
  "core.budget_tree": "core.runtime.budget_tree",
  "core.convergence": "core.runtime.convergence",
  "core.dag": "core.runtime.dag",
  "core.delegation": "core.runtime.delegation",
  "core.critic": "core.runtime.critic",
  "core.reflect": "core.runtime.reflect",
  "core.answer_filter": "core.runtime.answer_filter",
  "core.deliverable_check": "core.runtime.deliverable_check",
  "core.result_validator": "core.runtime.result_validator",
  "core.correction": "core.runtime.correction",
  "core.image_payload": "core.runtime.image_payload",
  "core.stream_json": "core.runtime.stream_json",
  "core.event_bus": "core.runtime.event_bus",
  "core.events": "core.runtime.events",
  "core.trace": "core.runtime.trace",
  "core.session_config": "core.runtime.session_config",
  "core.soul": "core.runtime.soul",
  "core.session": "core.runtime.session",
  "core.memory": "core.memory.memory",
  "core.memory_db": "core.memory.memory_db",
  "core.memory_writer": "core.memory.memory_writer",
  "core.semantic_memory": "core.memory.semantic_memory",
  "core.session_memory": "core.memory.session_memory",
  "core.session_facts": "core.memory.session_facts",
  "core.session_rollup": "core.memory.session_rollup",
  "core.profile_digest": "core.memory.profile_digest",
  "core.profile_llm": "core.memory.profile_llm",
  "core.profile_selfquery": "core.memory.profile_selfquery",
  "core.digest_window": "core.memory.digest_window",
  "core.text_match": "core.memory.text_match",
  "core.memorykit": "core.memory.memorykit",
  "core.memorykit.working": "core.memory.memorykit.working",
  "core.memorykit.short_term": "core.memory.memorykit.short_term",
  "core.memorykit.long_term": "core.memory.memorykit.long_term",
  "core.intent_detector": "core.intents.intent_detector",
  "core.intent_labels": "core.intents.intent_labels",
  "core.llm_judge": "core.intents.llm_judge",
  "core.clarifier": "core.intents.clarifier",
  "core.agentkit": "core.subagents.agentkit",
  "core.skill_harvest": "core.skills.skill_harvest",
  "core.skill_ledger": "core.skills.skill_ledger",
  "core.skill_quality": "core.skills.skill_quality",
  "core.patch_maintenance": "core.skills.patch_maintenance",
  "core.exception_policy": "core.policy.exception_policy",
  "core.audit": "core.policy.audit",
  "core.path_resolver": "core.policy.path_resolver",
  "core.workspace_paths": "core.policy.workspace_paths",
  "core.workspace_view": "core.policy.workspace_view",
  "core.tool_health": "core.policy.tool_health",
  "core.tool_repair": "core.policy.tool_repair",
  "core.capabilities": "core.policy.capabilities"
}
```

（说明：`core.subagents` 保持原名不变——因为它从 `subagents.py` 变成 `subagents/__init__.py`；所以映射里没有它。`core.sqlite_util` 在本任务中删除 shim，映射里也不列。）

- [ ] **Step 3: 先干跑，看改写面**

```powershell
python scripts/_codemod_rewrite_imports.py --mapping scripts/_phase3_mapping.json --strings
```

期望：输出待改写文件数（估算 100+ 文件、1000+ 处）。脚本自动覆盖：`from core.x.y import ...`、`import core.x as m`、多行 `from core.x import (`（模块路径在同一行）、`from core import <name>`（`pkg.name` 在映射表时改父包）、带点的字符串 patch 目标。
漏网情况手工补：`from core import (a, b)` 这种括号里列多个子模块的——改完后用下面的 grep 复查残留并逐个改：

```powershell
Get-ChildItem core,agents,tools,skills,api,infra,scripts,tests -Recurse -File -Filter *.py |
  Select-String -Pattern '^\s*(from|import)\s+(core|agents|tools|skills|infra)\b' |
  Where-Object { $_.Line -match 'from (core|agents|tools|skills|infra) import|import (core|agents|tools|skills|infra)\b' }
```

（预期只剩 `from core import X` 之类合法形式：X 未被移动时无需改。）

- [ ] **Step 4: `git mv` 文件到子包**（先建 6 个 `__init__.py`，每个写一行职责 docstring），再 `--apply` 改写。

```powershell
# 示例（实际按映射表逐批执行）
git mv core/agent.py core/runtime/agent.py
...
git mv core/agentkit core/subagents/agentkit
git mv core/memorykit core/memory/memorykit
# subagents.py → 包入口
git mv core/subagents.py core/subagents/__init__.py   # 注意先建好目录
```

- [ ] **Step 5: 删除 `core/sqlite_util.py` shim + 改 store 与测试**（`from infra.db import pool`），把 `tests/test_context_regression.py:307`、`tests/test_arch_fixes.py:442` 的 patch 目标改为 `infra.db.pool`。
- [ ] **Step 6: 验证**

```powershell
python -m ruff check .            # 会抓出漏改的 import（F401/未定义）
python -m pytest -q               # 全绿
```

期望：1647+ 通过、0 失败。

- [ ] **Step 7: Commit（纯搬迁 + 改写，不夹带业务逻辑）**

```powershell
git add -A
git commit -m "refactor(core): core 拆为 runtime/memory/intents/subagents/skills/policy 子包"
```

### Task 3.3 破循环团：`path_resolver ↔ workspace_view ↔ mcp_source`

**Files:**
- Create: `core/policy/mcp_config.py`（从 `workspace_view._mcp_dirs` 和 `tools/sources/mcp_source.parse_mcp_servers` 提纯出来的叶子）
- Modify: `core/policy/path_resolver.py:93`、`core/policy/workspace_view.py:130`、`tools/sources/mcp_source.py:102`

**Interfaces:**
- Produces: `core.policy.mcp_config.parse_mcp_servers(raw) -> list[dict]`、`mcp_dirs() -> list[Path]`（纯函数，只依赖 `infra.config.config`/stdlib，**不 import 任何 core/tools 模块**）。

- [ ] **Step 1: 把 `parse_mcp_servers` 与 `_mcp_dirs` 复制到 `mcp_config.py`**（两个函数本体一起搬），原模块改为从 `core.policy.mcp_config` 导入（保留原名做 re-export 或改调用点）。
- [ ] **Step 2: 验证环已断开**

```powershell
python scripts/check_import_boundaries.py --update
python scripts/check_import_boundaries.py
python -m pytest tests/test_mcp_source.py -q
python -m pytest -q
```

期望：`all_cycles` 里该 3 项消失（剩余 3 项：14 团 + 4 团 + profile 3 团——14/4 团在 3.1、3.4 任务里再消——重新观察：3.1 完成后 14 团与 4 团应已自然消失？见 Task 3.5 说明）。

### Task 3.4 破循环团：`memory_writer ↔ profile_digest ↔ profile_llm`

**Files:**
- Create: `core/memory/candidate.py`（放 `MemoryCandidate`）
- Modify: `core/memory/memory_writer.py`、`core/memory/profile_digest.py`、`core/memory/profile_llm.py`（各自改为 `from core.memory.candidate import MemoryCandidate`）

- [ ] **Step 1: 定位 `MemoryCandidate` 定义与引用**：

```powershell
Select-String -Path core\memory\memory_writer.py,core\memory\profile_digest.py,core\memory\profile_llm.py -Pattern 'class MemoryCandidate|MemoryCandidate'
```

- [ ] **Step 2: 抽到 `core/memory/candidate.py`**（纯 dataclass + 需要的类型，叶子），三个模块改为导入它；`memory_writer.py` 仍可 `from core.memory.candidate import MemoryCandidate` 并 re-export（若外部还在 `from core.memory.memory_writer import MemoryCandidate`，保留 re-export 避免破测试）。
- [ ] **Step 3: 验证**：

```powershell
python scripts/check_import_boundaries.py --update
python scripts/check_import_boundaries.py
python -m pytest -q
```

### Task 3.5 收口循环基线 + 更新契约测试与服务边界断言

**Files:**
- Modify: `.import_boundary_baseline.json`（期望 `module_cycles: []`、`all_cycles: []`、`banned_edges: []`）
- Modify: `scripts/check_import_boundaries.py`（如需要，增加 `--strict`：基线必须全空——其实基线为空后任何新环都会红，不需要额外开关；若仍有残留项则在 `tests/test_import_boundaries.py` 断言基线为空）
- Modify: `tests/test_event_contract.py`（`from core import events as ev_mod` 随 Task 3.2 映射迁到 `from core.runtime import events` 或 `from core.runtime import events as ev_mod`）
- Modify: `scripts/gen_events_js.py`（import 与注释里的 `core/events.py` → `core/runtime/events.py`）
- Modify: `tests/test_event_contract.py` 顶部注释/断言文本中的路径引用（可选）
- Create: `tests/test_module_layers.py`（可选补充：显式断言 4 个旧环都已消失，失败信息指向本文档）

- [ ] **Step 1: 检查剩余环**

```powershell
python scripts/check_import_boundaries.py --update
Get-Content .import_boundary_baseline.json
```

期望：

```json
{
  "banned_edges": [],
  "module_cycles": [],
  "all_cycles": []
}
```

若 `all_cycles` 还残留（如 3.1 后 `agents.manager ↔ core.subagents` 之间还有延迟边形成新团），逐一列出并在对应模块做"抽共享叶子 / 改为参数注入"：

- 若 `core.subagents` ↔ `agents.manager`/`agents.learning` 仍成环：在 `core/subagents/__init__.py` 里把这几个延迟 import 改成"由调用方传入 callback/factory"（如 `get_subagent_pool(agent_factory=...)`），或把 `agents.learning` 的 `from tools.hub import get_tool_hub` 改成函数参数注入。每次改完重跑 `--update` 与全量 pytest。

- [ ] **Step 2: 事件契约与生成脚本路径同步**

```powershell
python scripts/gen_events_js.py --check
python scripts/gen_events_js.py      # 若脚本内 TARGET/import 改了，重生成 events.js 应无变化
git diff --stat frontend/src/events.js   # 期望：无改动
```

- [ ] **Step 3: 全量验收**

```powershell
python -m pytest -q
python -m ruff check .
python scripts/gen_events_js.py --check
python scripts/check_except_baseline.py
python scripts/check_import_boundaries.py
```

- [ ] **Step 4: 删除临时 codemod 与映射文件**（`scripts/_codemod_rewrite_imports.py`、`scripts/_phase3_mapping.json`、`tests/test_codemod_rewrite_imports.py`——或保留测试脚本？按仓库习惯临时脚本不留，删）。
- [ ] **Step 5: Commit**

```powershell
git add -A
git commit -m "refactor(core): 循环依赖清零（基线全空），事件契约/生成脚本路径同步"
```

---

## Phase 4：包根化（src layout，可选但计划内）

> 前置条件：Phase 1–3 已完成（依赖规则已成立、路径锚点已收口、循环为零）。

### Task 4.1 移动目录到 `src/llm_chat_skill/`

**Files:**
- Move: `api/ core/ agents/ tools/ skills/ infra/ launch.py` → `src/llm_chat_skill/...`
- Create: `src/llm_chat_skill/__init__.py`、`src/llm_chat_skill/__main__.py`
- Move: `infra/config.py` 保留在 `src/llm_chat_skill/infra/config.py`（`config.py` 作为叶子放 `infra/` 也可以，本计划不强行提到包根）

- [ ] **Step 1: `git mv` 全部**：

```powershell
mkdir src/llm_chat_skill
git mv api src/llm_chat_skill/api
git mv core src/llm_chat_skill/core
git mv agents src/llm_chat_skill/agents
git mv tools src/llm_chat_skill/tools
git mv skills src/llm_chat_skill/skills
git mv infra src/llm_chat_skill/infra
git mv launch.py src/llm_chat_skill/launch.py
```

- [ ] **Step 2: 写 `src/llm_chat_skill/__init__.py`**（`"""llm_chat_skill —— 本地单用户中文助手。"""`）与 `__main__.py`：

```python
from llm_chat_skill.launch import main

if __name__ == "__main__":
    main()
```

- [ ] **Step 3: `launch.py` 去掉 `sys.path.insert`，改绝对导入**：

```python
"""唯一启动入口：组合 api 与 infra，交给 uvicorn。"""
from __future__ import annotations


def main() -> None:
    import uvicorn

    from llm_chat_skill.api.app import app

    uvicorn.run(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
```

### Task 4.2 全仓 import 改写

**Files:**
- Modify: 所有 `.py`（含 `tests/`、`scripts/`）

- [ ] **Step 1: 生成映射 `scripts/_phase4_mapping.json`**：

```json
{
  "api": "llm_chat_skill.api",
  "core": "llm_chat_skill.core",
  "agents": "llm_chat_skill.agents",
  "tools": "llm_chat_skill.tools",
  "skills": "llm_chat_skill.skills",
  "infra": "llm_chat_skill.infra",
  "launch": "llm_chat_skill.launch"
}
```

- [ ] **Step 2: 干跑 + 改写（只改 import 语句 + 带点的字符串 patch 目标）**。Phase 4 特有的风险：`"core"` / `"api"` 这类**裸字符串是目录名**（`ROOT / "core"`、`BACKEND_DIRS = ["core", ...]`），codemod 的 `--strings` 模式**只改含点的模块路径**（如 `"core.session.session"` → `"llm_chat_skill.core.runtime.session"` 其实 Phase 3 后已是 `"core.runtime.session"` → `"llm_chat_skill.core.runtime.session"`），不碰裸目录名。
- [ ] **Step 3: 手工处理目录名字符串与扫描根**（清单）：

| 文件 | 改动 |
|---|---|
| `pytest.ini` | 加一行 `pythonpath = src`（测试直接 `import llm_chat_skill.*`，本地无需安装） |
| `tests/conftest.py` | `from llm_chat_skill.core...` 等 import；`Path(__file__).parent.parent / "memory"` 等数据路径不变（tests 仍在仓库根） |
| `tests/test_event_contract.py` | `PKG = ROOT / "src" / "llm_chat_skill"`；`BACKEND_DIRS` 改为 `PKG` 下的 `["core","agents","tools","skills","api","infra"]`（改为绝对路径列表或改扫描函数）；`from llm_chat_skill.core.runtime import events as ev_mod` |
| `scripts/gen_events_js.py` | `sys.path.insert(0, str(ROOT / "src"))`；`from llm_chat_skill.core.runtime import events`；`TARGET` 不变（`frontend/src/events.js`） |
| `scripts/check_except_baseline.py` | `DIRS` 改为 `ROOT/"src"/"llm_chat_skill"` 下的六个子包；计数应保持 365（与基线一致），若变则用 `--update` 并核对差异仅来自扫描范围 |
| `scripts/check_import_boundaries.py` | 已内置 `package_root()`：`src/llm_chat_skill` 存在即自动切换，**模块 id 保持 `core.x` 不变，基线文件无需改**；跑一次校验确认 |
| `scripts/*.py`（10 个旧的 `sys.path.insert(0, parent.parent)`） | 改成 `sys.path.insert(0, str(ROOT / "src"))` |
| `tests/conftest.py:11` 等测试内 `sys.path.insert` | `pytest.ini` 加了 `pythonpath = src` 后可删除测试里的 `sys.path.insert`（改完确认 `pytest` 在全新 shell 下也能导入） |
| `scripts/{trace_report,intent_eval_nightly,...}.py` 的 `ROOT` 仍指仓库根 | 不变（它们读写的是 `memory/`、`docs/` 等仓库根目录） |
| `ruff.toml` | 无需改（扫描根仍是仓库根） |

- [ ] **Step 4: 验证**

```powershell
python -m pytest -q
python -m ruff check .
python scripts/check_import_boundaries.py
python scripts/gen_events_js.py --check
python scripts/check_except_baseline.py
python -m pip install -e . --no-deps   # 如网络受限可跳过，改用 PYTHONPATH=src
python -c "import llm_chat_skill; from llm_chat_skill.api.app import app; print('ok')"
```

期望：全绿；1647+ 测试通过；边界基线仍为全空。

### Task 4.3 打包、CI、Docker、文档

**Files:**
- Modify: `pyproject.toml`（补 setuptools 配置）
- Modify: `.github/workflows/ci.yml`
- Modify: `Dockerfile`
- Modify: `README.md`、`ARCHITECTURE.md`、`docs/01-架构设计.md`（或新建 `docs/37-架构重整-2026-12.md`）

- [ ] **Step 1: `pyproject.toml` 补全**：

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "llm-chat-skill"
version = "0.1.0"
requires-python = ">=3.10"
description = "本地单用户中文助手 + 自演化技能系统"
dependencies = []

[tool.setuptools]
package-dir = {"" = "src"}

[tool.setuptools.packages.find]
where = ["src"]
```

- [ ] **Step 2: `.github/workflows/ci.yml`**：
  - `test` job 在 `Run pytest` 前加：`pip install -e . --no-deps`（或依赖 `pytest.ini` 的 `pythonpath = src`，二选一，选了 pythonpath 后安装步骤可省略；**两种都要**本地能跑：明确在 README 写清 `pytest` 直接可用，因为 `pythonpath = src`）。
  - `lint` job 里（gen_events_js / 异常棘轮 / 边界棘轮）这些脚本现在靠 `sys.path.insert(ROOT/"src")` 自给自足，无需额外 env。
- [ ] **Step 3: `Dockerfile`**：不依赖联网装包，用 `ENV PYTHONPATH=/app/src` + `CMD ["python", "-m", "llm_chat_skill"]`；健康检查 URL 不变。
- [ ] **Step 4: 文档**：更新 `README.md` 启动命令（`python -m llm_chat_skill` / `pip install -e .`）、`ARCHITECTURE.md` 与 `docs/01-架构设计.md` 的目录树；新增 `docs/37-架构重整-2026-12.md` 记录本次四期改造（前后对照、边界规则、基线）。
- [ ] **Step 5: 验证 + Commit**

```powershell
python -m pytest -q
python -m ruff check .
git add -A
git commit -m "refactor(arch): 迁入 src/llm_chat_skill 单包（src layout）+ 打包/CI/Docker/文档"
```

### Task 4.4 最终验收（DoD）

- [ ] `python -m pytest -q` 全绿，收集数 ≥ 1647
- [ ] `python -m ruff check .` 0 错
- [ ] `python scripts/check_import_boundaries.py` 通过且基线三键全空
- [ ] `python scripts/gen_events_js.py --check` 通过；`git diff frontend/` 为空
- [ ] `python scripts/check_except_baseline.py` 通过
- [ ] `python -m pip check` 通过
- [ ] 启动冒烟：`python -m llm_chat_skill` → `GET /api/health` 200 → WebSocket `/pubsub` 握手 → 发一条 `chat` 有流式 `message_delta` 回落 → `/api/sessions` 能看到该会话
- [ ] `frontend/` 下 `npm run build` 通过（只验证前端未受影响）
- [ ] 数据目录回归：仓库根 `memory/sessions.db`、`memory/semantic_memory.db` 的读取路径与改造前一致（`python -c "from llm_chat_skill.infra.paths import MEMORY_DIR; print(MEMORY_DIR)"`）

---

## 风险与回滚

| 风险 | 触发信号 | 应对 |
|---|---|---|
| 机械 import 改写漏改/long-string 误伤 | `pytest` 报 `ModuleNotFoundError` 或 ruff F401 | 每期一个 commit，`git revert <commit>` 即可回到上期；改写后必须先 `pytest -q` 再提交 |
| 测试里字符串形式 patch 目标失效（118 处，如 `"core.memory.semantic_memory.xxx"`） | 测试挂在 monkeypatch 的 `AttributeError` | codemod 必须支持 `--strings` 改带点的字符串；跑全量 pytest 兜底 |
| `sqlite_util.connect` 的 monkeypatch 替身失效 | `test_context_regression.py` 失败 | Phase 2 保留 shim 并用属性访问；Phase 3 明确改 patch 目标为 `infra.db.pool` |
| 循环依赖"看似断开、实际仍能 import"（延迟 import） | 边界脚本 `all_cycles` 不为空 | 以脚本为准，不用"能跑就行"判断 |
| 移动后数据路径静默错位 | 新目录 `memory/` 出现或找不到数据 | Phase 2 的 `tests/test_paths.py` 是硬闸；Docker 用 `pyproject.toml` 当标记 |
| `backend/` 删除初期漏改引用（scripts 里动态 import） | `python scripts/*.py` 冒烟 | Task 1.5 用全仓 `Select-String -Pattern 'backend'` 收尾 |
| octop 式的"大爆炸重构"破坏已修的运行时正确性 | 回归失败 | 本计划每步只搬不改逻辑；`docs/19` 已修 18 条作为回归关注点（串行化、事件契约、棘轮） |

回滚粒度：每个 Task 一个 commit；每期结束打一个 tag 方便 `git reset`。

---

## 附录 A：一次性 import 改写脚本（`scripts/_codemod_rewrite_imports.py`）

```python
"""按映射表改写整仓模块路径引用（Phase 1/3/4 复用，用完删除）。

支持四种写法：
  1. `from <old> import ...` / `import <old>`（行首）
  2. `from <pkg> import <name>`：若 `pkg.name` 在映射表里，改父包后按名重组
  3. `--strings`：改带点的字符串字面量（monkeypatch 目标，如 `"core.x.y"`）
  4. 跳过 `docs/`、`frontend/`、`node_modules/`、缓存目录

用法：
    python scripts/_codemod_rewrite_imports.py --mapping scripts/_phase3_mapping.json [--apply] [--strings]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_PARTS = {".git", "frontend", "docs", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".ruff_cache"}
SCAN_ROOTS = ("src", "core", "agents", "tools", "skills", "api", "infra", "backend", "scripts", "tests")
SINGLE_FILES = ("launch.py",)

_FROM = re.compile(r"^(\s*from\s+)([A-Za-z_][\w.]*)(\s+import\b)(.*)$")
_IMPORT = re.compile(r"^(\s*import\s+)(.+)$")


def _iter_files() -> list[Path]:
    files: list[Path] = []
    for name in SCAN_ROOTS:
        p = ROOT / name
        if p.is_dir():
            files.extend(f for f in p.rglob("*.py") if not (set(f.parts) & SKIP_PARTS))
    for name in SINGLE_FILES:
        p = ROOT / name
        if p.is_file():
            files.append(p)
    return sorted(set(files))


def _rewrite_from(line: str, mapping: dict[str, str]) -> str:
    m = _FROM.match(line)
    if not m:
        return line
    pkg, rest = m.group(2), m.group(4)
    # 1) `from <pkg> import ...` 直接命中模块路径（多行 `import (` 也走这里，模块路径在同一行）
    new = mapping.get(pkg)
    if new:
        return m.group(1) + new + m.group(3) + rest
    # 2) `from <pkg> import <name>`：pkg.name 被移动时改父包
    if any(ch in rest for ch in "(),"):
        return line
    item = rest.strip()
    name, _, suffix = item.partition(" as ")
    name = name.strip()
    new_full = mapping.get(f"{pkg}.{name}")
    if not new_full:
        return line
    parent, _, leaf = new_full.rpartition(".")
    if not parent:
        return line
    if leaf == name:
        tail = f" as {suffix.strip()}" if suffix else ""
        return f"{m.group(1)}{parent}{m.group(3)} {name}{tail}\n"
    # 叶子名变了（如 websocket_handler → websocket）：保留原别名，否则默认用旧名做别名
    alias = suffix.strip() if suffix else name
    return f"{m.group(1)}{parent}{m.group(3)} {leaf} as {alias}\n"


def _rewrite_import(line: str, mapping: dict[str, str]) -> str:
    m = _IMPORT.match(line)
    if not m:
        return line
    parts = [p.strip() for p in m.group(2).split(",")]
    changed = False
    out = []
    for part in parts:
        head, _, tail = part.partition(" as ")
        new = mapping.get(head.strip())
        if new:
            changed = True
            out.append(f"{new} as {tail.strip()}" if tail else new)
        else:
            out.append(part)
    if changed:
        return m.group(1) + ", ".join(out) + "\n"
    return line


def _rewrite_line(line: str, mapping: dict[str, str]) -> str:
    if line.lstrip().startswith("from "):
        return _rewrite_from(line, mapping)
    if line.lstrip().startswith("import "):
        return _rewrite_import(line, mapping)
    return line


def _string_patterns(mapping: dict[str, str]) -> list[tuple[re.Pattern, str]]:
    """带点的模块路径字符串（monkeypatch 目标），按最长优先。"""
    dotted = {k: v for k, v in mapping.items() if "." in k}
    return [
        (
            re.compile(r"(?P<q>[\"'])" + re.escape(old) + r"(?![\w])"),
            lambda m, new=new: m.group("q") + new,
        )
        for old, new in sorted(dotted.items(), key=lambda kv: -len(kv[0]))
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mapping", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--strings", action="store_true", help="同时改带点的字符串字面量（monkeypatch 目标）")
    args = ap.parse_args()

    mapping: dict[str, str] = json.loads(Path(args.mapping).read_text(encoding="utf-8"))
    string_re = _string_patterns(mapping) if args.strings else []

    touched = 0
    for path in _iter_files():
        text = path.read_text(encoding="utf-8")
        new_text = "".join(_rewrite_line(line, mapping) for line in text.splitlines(keepends=True))
        for pat, rep in string_re:
            new_text = pat.sub(rep, new_text)
        if new_text != text:
            touched += 1
            if args.apply:
                path.write_text(new_text, encoding="utf-8")
            print(("已改写 " if args.apply else "待改写 ") + str(path.relative_to(ROOT)))
    print(f"{'已改写' if args.apply else '将改写'} {touched} 个文件")
    print("记得用 grep 复查残留：Select-String -Path 目标目录 -Pattern '^\\s*(from|import)\\s+(core|api|agents|tools|skills|infra)\\b'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

（使用注意：`--strings` 只在 Phase 3 用它改 monkeypatch 目标字符串；Phase 4 由于 `"core"` 这类裸目录名不能改，`--strings` 用的是带点映射所以安全，但**仍需在干跑输出里逐条核对** `ROOT / "core"` 这类写法有没有被波及。）
