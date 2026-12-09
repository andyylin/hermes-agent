"""The hardline floor's command-position groups stay linear on blank-line runs.

Each probe runs in a subprocess with a timeout: a regressed pattern holds the GIL in C (``re``) for
tens of seconds, so an in-process timing assertion would hang pytest.
"""
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.mark.parametrize("build, n", [
    # A busybox run after a blank-line run: every newline re-split the `busybox ` repeats.
    (r'lambda n: "echo hi" + "\n" * n + "busybox " * max(1, n // 8) + "x"', 400),
    # Directory runs between blank lines: every newline re-split the path components.
    (r'lambda n: ("\n" * 20 + "a/" * 20) * n', 300),
    (r'lambda n: "echo hi" + "\n" * n + "a/" * max(1, n // 2) + "x"', 400),
])
def test_command_position_groups_finish_on_blank_line_runs(build, n):
    # Growth rate, not a wall-clock budget: see tests/fixtures/linear_time.py.
    code = (
        "from tests.fixtures.linear_time import assert_linear\n"
        "from approval.detection.patterns import detect_dangerous_command, detect_hardline_command\n"
        "detect_hardline_command('ls')\n"
        f"build = {build}\n"
        "def scan(command):\n"
        "    hard = detect_hardline_command(command)\n"
        "    detect_dangerous_command(command)\n"
        "    return hard\n"
        f"assert assert_linear(scan, build, {n}) == (False, None)\n"
    )
    # Pin the checkout under test: a bare `python -c` resolves `tools` through the venv's editable
    # install (the primary clone), not through the worktree pytest is running in.
    env = {**os.environ, "PYTHONPATH": REPO_ROOT}
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60, cwd=REPO_ROOT, env=env)
