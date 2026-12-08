"""Guard: fork-owned and KEEP-overlay files must only import first-party names that exist.

A tag merge can delete or rename an upstream module or helper that a KEEP
overlay still imports. ``Platform.FEISHU`` (v0.23.6) and the ``tools.mcp``
rewrite in v1.0.0 (``tools.mcp.lifecycle`` / ``server_run`` / ``common``
removed) are that class: the import is lazy, lint passes, and the gateway
fails at the first turn or at shutdown. This test resolves every first-party
``import`` / ``from ... import`` in the guarded files against the checkout.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.scripts.test_fork_overlay_symbols import _guarded_files

ROOT = Path(__file__).resolve().parents[2]


def _first_party_roots(root: Path = ROOT) -> frozenset[str]:
    names = {p.name for p in root.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    names |= {p.stem for p in root.glob("*.py")}
    return frozenset(names)


def _bound_names(tree: ast.Module) -> set[str]:
    bound: set[str] = set()

    def _targets(node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            bound.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                _targets(elt)
        elif isinstance(node, ast.Starred):
            _targets(node.value)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _targets(target)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            _targets(node.target)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.If, ast.Try)):
            # ``try: import x`` / ``if TYPE_CHECKING:`` fallbacks still bind at module level.
            sub = ast.Module(body=list(ast.walk(node))[1:], type_ignores=[])
            sub.body = [n for n in sub.body if isinstance(n, ast.stmt)]
            bound |= _bound_names(sub)
    return bound


def _module_file(module: str, root: Path = ROOT) -> Path | None:
    base = root.joinpath(*module.split("."))
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    if base.is_dir():
        return base  # namespace package
    return None


def unresolved_imports(source: str, root: Path = ROOT, filename: str = "<string>") -> list[str]:
    """Return ``module`` or ``module.name`` strings that do not resolve under ``root``."""
    roots = _first_party_roots(root)
    tree = ast.parse(source, filename=filename)
    missing: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in roots and _module_file(alias.name, root) is None:
                    missing.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] not in roots:
                continue
            path = _module_file(node.module, root)
            if path is None:
                missing.add(node.module)
                continue
            if path.is_dir():
                continue
            names = _bound_names(ast.parse(path.read_text(encoding="utf-8")))
            if "__getattr__" in names:
                continue  # lazy module attributes cannot be checked statically
            for alias in node.names:
                if alias.name == "*" or alias.name in names:
                    continue
                if _module_file(f"{node.module}.{alias.name}", root) is None:
                    missing.add(f"{node.module}.{alias.name}")
    return sorted(missing)


def test_unresolved_imports_catches_removed_module_and_name(tmp_path):
    pkg = tmp_path / "tools" / "mcp"
    pkg.mkdir(parents=True)
    (tmp_path / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "runtime.py").write_text(
        "A, B = 1, 2\n\ndef shutdown_mcp_servers():\n    pass\n", encoding="utf-8")
    source = (
        "def stop():\n"
        "    from tools.mcp.lifecycle import shutdown_mcp_servers\n"
        "    from tools.mcp.runtime import shutdown_mcp_servers, gone_helper, A, B\n"
        "    import tools.mcp.server_run\n"
    )
    assert unresolved_imports(source, tmp_path) == [
        "tools.mcp.lifecycle", "tools.mcp.runtime.gone_helper", "tools.mcp.server_run"]


def test_fork_overlay_files_import_only_existing_first_party_names():
    failures = []
    for path in _guarded_files():
        if not path.exists():
            continue  # test_fork_overlay_symbols reports missing guarded files
        rel = path.relative_to(ROOT)
        missing = unresolved_imports(path.read_text(encoding="utf-8"), ROOT, str(rel))
        if missing:
            failures.append(f"{rel}: {missing}")
    assert not failures, (
        "Fork-owned or KEEP-overlay files import first-party modules/names that no longer exist "
        "(an upstream tag removed or renamed them; port the KEEP patch):\n" + "\n".join(failures))
