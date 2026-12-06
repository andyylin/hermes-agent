"""Guard: fork-owned and KEEP-overlay Python files must not reference undefined globals.

Upstream ``ruff.toml`` leaves ``F821`` disabled, so merge-dropped helpers
(``_BUSY_TIMEOUT_MS`` / ``enabled_default_platforms`` in ``ab2bbde6af``,
``python`` / ``same`` in ``f08dc6d473^``) and undeclared pytest fixtures
(``monkeypatch`` in ``test_process_identity_supervisor.py``) can slip past lint
and fail at runtime with ``NameError``.
"""

from __future__ import annotations

import ast
import builtins
import symtable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_BUILTIN_NAMES = frozenset(dir(builtins)) | frozenset({
    "__annotations__",
    "__builtins__",
    "__cached__",
    "__conditional_annotations__",
    "__doc__",
    "__file__",
    "__loader__",
    "__name__",
    "__package__",
    "__spec__",
})

_GUARDED_PATHS = (
    "agent/secret_sources/bitwarden.py",
    "cron/executions.py",
    "cron/scheduler_delivery.py",
    "cron/session_delivery.py",
    "gateway/outbound/send.py",
    "gateway/session_message_events.py",
    "gateway/status.py",
    "hermes_cli/venv_sync.py",
    "plugins/platforms/email/adapter.py",
    "plugins/platforms/line/adapter.py",
    "plugins/platforms/mattermost/adapter.py",
    "plugins/platforms/mattermost/gateway_env.py",
    "plugins/platforms/mattermost/token_scope.py",
    "tools/mcp_tool_stdio_shutdown.py",
    "tools/skill_manager_tool.py",
    "tests/ci/test_fork_hosted_runners.py",
    "tests/gateway/test_platform_enum_references.py",
    "tests/hermes_cli/test_process_identity_supervisor.py",
    "tests/scripts/test_candidate_deploy_safety.py",
    "tests/scripts/test_fork_overlay_symbols.py",
    "tests/scripts/test_rpi5_deploy.py",
    "tests/tools/test_mcp_stdio_shutdown.py",
)


def undefined_globals(source: str, filename: str = "<string>") -> list[str]:
    """Return sorted global names referenced without any binding in ``source``."""
    tree = ast.parse(source, filename=filename)
    if any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
        for node in ast.walk(tree)
    ):
        return []
    table = symtable.symtable(source, filename, "exec")
    module_bound = {
        sym.get_name()
        for sym in table.get_symbols()
        if sym.is_assigned() or sym.is_imported() or sym.is_parameter()
    }
    missing: set[str] = set()

    def _walk(tbl: symtable.SymbolTable) -> None:
        for sym in tbl.get_symbols():
            name = sym.get_name()
            if (sym.is_referenced() and sym.is_global()
                    and not sym.is_assigned() and not sym.is_imported()
                    and not sym.is_parameter()
                    and name not in module_bound and name not in _BUILTIN_NAMES):
                missing.add(name)
        for child in tbl.get_children():
            _walk(child)

    _walk(table)
    return sorted(missing)


def _guarded_files(root: Path = ROOT) -> list[Path]:
    files = [root / rel for rel in _GUARDED_PATHS]
    files.extend(sorted((root / "docs" / "ops").glob("*.py")))
    return sorted(set(files))


def test_undefined_globals_catches_dropped_helper_and_missing_fixture():
    source = (
        "def run():\n"
        "    return _dropped_helper(1)\n\n"
        "def test_case():\n"
        "    monkeypatch.setattr('x', 'y', 1)\n"
    )
    assert undefined_globals(source) == ["_dropped_helper", "monkeypatch"]


def test_fork_overlay_files_have_no_undefined_globals():
    failures = []
    for path in _guarded_files():
        if not path.exists():
            failures.append(f"{path.relative_to(ROOT)}: guarded file missing (update _GUARDED_PATHS)")
            continue
        missing = undefined_globals(path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))
        if missing:
            failures.append(f"{path.relative_to(ROOT)}: undefined global(s) {missing}")
    assert not failures, (
        "Undefined global name(s) in fork-owned or KEEP-overlay files "
        "(restore the missing import/definition or add the missing pytest fixture parameter):\n"
        + "\n".join(failures)
    )
