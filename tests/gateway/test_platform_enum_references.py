"""Guard: every ``Platform.X`` referenced under gateway/ must exist on the Platform enum.

A fork patch that names a platform the tag no longer defines (``Platform.FEISHU`` after v0.23.6 moved
Feishu out of core) raises AttributeError on every turn, not at import time.
"""

from __future__ import annotations

import ast
from pathlib import Path

from gateway.config import Platform

ROOT = Path(__file__).resolve().parents[2]


def _enum_members() -> set[str]:
    members = set(Platform.__members__)
    return members


def test_every_platform_attribute_under_gateway_exists():
    members = _enum_members()
    missing = []
    for path in sorted((ROOT / "gateway").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "Platform" and not node.attr.startswith("_")
                    and node.attr not in members and not hasattr(Platform, node.attr)):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno} Platform.{node.attr}")
    assert not missing, "Platform members missing from gateway/config.py:\n" + "\n".join(missing)
