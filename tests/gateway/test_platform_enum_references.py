"""Guard: every ``Platform.X`` referenced in fork-touched trees must exist on Platform.

A fork patch that names a platform an upstream release moved out of core
(e.g. ``Platform.FEISHU`` after v0.23.6) raises AttributeError at runtime, not
at import time.
"""

from __future__ import annotations

import ast
from pathlib import Path

from gateway.config import Platform

ROOT = Path(__file__).resolve().parents[2]
_SCANNED_DIRS = ("gateway", "cron", "plugins/platforms", "tools", "docs/ops")


def _enum_members() -> set[str]:
    return set(Platform.__members__)


def find_invalid_platform_references(root: Path = ROOT) -> list[str]:
    members = _enum_members()
    missing = []
    for subdir in _SCANNED_DIRS:
        base = root / subdir
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                        and node.value.id == "Platform" and not node.attr.startswith("_")
                        and node.attr not in members and not hasattr(Platform, node.attr)):
                    missing.append(f"{path.relative_to(root)}:{node.lineno} Platform.{node.attr}")
    return missing


def test_every_platform_attribute_in_fork_trees_exists():
    missing = find_invalid_platform_references()
    assert not missing, (
        "Platform attributes missing from gateway/config.py (replace with a valid Platform "
        "member or plugin platform string):\n" + "\n".join(missing)
    )
