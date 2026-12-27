"""AST architecture guard for KVSeam: enforces acyclic layered imports."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "kvseam"

ALLOWED_LAYER_DEPS: dict[str, set[str]] = {
    "models": set(),
    "store": {"models"},
    "analyzer": {"models", "store"},
    "proxy": {"models", "store"},
    "report": {"models", "analyzer", "store"},
    "cli": {"models", "store", "analyzer", "proxy", "report"},
}


def module_name_for(path: Path) -> str:
    rel = path.relative_to(SRC_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["kvseam", *parts]) if parts else "kvseam"


def layer_for(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) < 2:
        return None
    return parts[1] if parts[1] in ALLOWED_LAYER_DEPS else None


def resolve_internal_imports(path: Path, module: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    is_pkg = path.name == "__init__.py"
    pkg_parts = module.split(".") if is_pkg else module.split(".")[:-1]
    deps: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "kvseam" or alias.name.startswith("kvseam."):
                    deps.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                target = (
                    ".".join([*base_parts, node.module]) if node.module else ".".join(base_parts)
                )
            else:
                target = node.module or ""
            if target == "kvseam" or target.startswith("kvseam."):
                deps.add(target)
                for alias in node.names:
                    candidate = f"{target}.{alias.name}"
                    if layer_for(candidate) is not None:
                        deps.add(candidate)
    return deps


def find_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    visited: set[str] = set()
    stack: list[str] = []
    in_stack: set[str] = set()
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        visited.add(node)
        stack.append(node)
        in_stack.add(node)
        for nxt in sorted(graph.get(node, set())):
            if nxt in in_stack:
                cycles.append([*stack[stack.index(nxt) :], nxt])
            elif nxt not in visited:
                dfs(nxt)
        stack.pop()
        in_stack.remove(node)

    for node in sorted(graph):
        if node not in visited:
            dfs(node)
    return cycles


def main() -> int:
    graph: dict[str, set[str]] = {}
    violations: list[str] = []

    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        mod = module_name_for(py_file)
        deps = resolve_internal_imports(py_file, mod)
        graph[mod] = deps
        src_layer = layer_for(mod)
        if src_layer is None:
            continue
        for dep in sorted(deps):
            dst_layer = layer_for(dep)
            if dst_layer is None or dst_layer == src_layer:
                continue
            if dst_layer not in ALLOWED_LAYER_DEPS[src_layer]:
                violations.append(f"{mod} ({src_layer}) -> {dep} ({dst_layer}) is forbidden")

    for cycle in find_cycles(graph):
        violations.append("Import cycle detected: " + " -> ".join(cycle))

    if violations:
        for err in violations:
            print(f"ARCH ERROR: {err}", file=sys.stderr)
        return 1

    print(f"check_arch: OK ({len(graph)} modules, 0 cycles, 0 layer violations)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
