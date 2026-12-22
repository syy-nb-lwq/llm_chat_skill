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
                for handler in children:
                    yield from walk_imports(handler.body, lazy=lazy)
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
    for alias in node.names:
        out.append(f"{name}.{alias.name}" if name else alias.name)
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
                resolved = _resolve(target, mods)
                if not resolved or resolved == mod:
                    continue
                all_[mod].add(resolved)
                if not lazy:
                    top[mod].add(resolved)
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
        for key in KEYS:
            print(f"  {key}: {len(current[key])} 项")
        return 0
    baseline = load_baseline()
    failed = False
    for key in KEYS:
        added = sorted(set(current[key]) - set(baseline[key]))
        removed = sorted(set(baseline[key]) - set(current[key]))
        if added:
            failed = True
            print(f"[{key}] 新增 {len(added)} 项（禁止）:")
            for item in added:
                print(f"   + {item}")
        if removed:
            print(f"[{key}] 已消除 {len(removed)} 项，请运行 --update 下调基线:")
            for item in removed:
                print(f"   - {item}")
    if failed:
        return 1
    print("模块边界校验通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
