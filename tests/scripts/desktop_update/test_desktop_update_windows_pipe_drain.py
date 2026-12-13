"""Regression: Windows Desktop update steps must drain and terminate reliably.

``scripts/desktop-update/windows.ps1`` runs each update step through
``Invoke-HermesStep``, which starts the step with ``RedirectStandardOutput`` /
``RedirectStandardError``. Reading those pipes back has two failure modes, and
this fixture covers both because they pull in opposite directions.

**Waiting for EOF (#90455).** The drain used to collect output with
``ReadToEndAsync().Result``. That task does not return when the *step* exits --
it returns when the *pipe* reaches EOF. On Windows the write end of a redirected
pipe is handed to the child as an inheritable handle, so every descendant
spawned without its own redirection holds a duplicate, and EOF waits for the
last of them to close it. ``hermes update`` deliberately runs build steps with
stdout inherited (the tee-stderr runner in ``hermes_cli/main.py``), so the
process tree under a step is arbitrarily deep and not something the hand-off can
enumerate. When one of those descendants is a resident gateway, the pipe never
closes and ``Invoke-HermesStep`` blocks for the life of the gateway.

Everything the hand-off owes the Desktop is downstream of that call:
``.hermes-update-result.json`` is never written, ``.hermes-update-in-progress``
is never cleared, and the Desktop is never relaunched -- so the app sits on
"Updating Hermes" until the user kills the gateway by hand, and the stale marker
then refuses the next update too.

**Trickling toward EOF.** The fix reads in chunks so an abandoned pipe still
yields what arrived. But a chunked drain that idles after every chunk it reads
is metered at one buffer per tick (16 KiB / 150ms ~ 107 KB/s), and because the
pipe then backs up that is backpressure on the *running* step, not just a slow
read -- a chatty step blocks on ``write()`` waiting for the reader. Measured on
this fixture's own flood arm: 4 MiB took 39.1s metered vs 0.09s unmetered, and a
step writing to both pipes took 18.3s vs 0.29s. ``hermes update`` is exactly this
shape; the Electron/vite build alone is megabytes.

**Live child stall (#95589).** A step can also finish its visible update work
but remain alive and silent in finalization. A post-exit pipe bound cannot help
that case. The hand-off must terminate the silent child so its existing retry
and finally paths can write the result, remove the marker, and relaunch Desktop.

So the contract is: bounded when a descendant holds the pipe open, never slower
than the step can write, and bounded when the step itself remains alive without
observable progress. All arms live in the script's own
``-SelfTestPipeDrain`` fixture, which is ``platforms("windows")`` because Linux CI
cannot execute the PowerShell hand-off.
"""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
WINDOWS_PS1 = REPO_ROOT / "scripts" / "desktop-update" / "windows.ps1"
_VERDICT_MARK = "PIPE-DRAIN SELF-TEST:"
_FLOOD_RUN = "x" * 64


def _is_flood_line(line: str) -> bool:
    """The flood arm's payload: a long run of x, optionally behind a hand-off log prefix."""
    payload = line.strip()
    marker = "| "
    if marker in payload:
        payload = payload.split(marker, 1)[1].strip()
    return len(payload) >= len(_FLOOD_RUN) and payload.strip("x") == ""


def _assertion_line(line: str) -> str | None:
    """Keep a diagnostic line. Drop flood payloads so they cannot enter a comparison."""
    if _is_flood_line(line):
        return None
    stripped = line.strip()
    if not stripped:
        return None
    if _VERDICT_MARK not in stripped and len(stripped) > 500:
        return None
    if _FLOOD_RUN in stripped:
        stripped = stripped.split(_FLOOD_RUN, 1)[0].rstrip("x").rstrip()
    return stripped or None


def _drain_self_test_pipe(stream, log_path: Path, kept: list[str]) -> None:
    """Read a pipe to disk so a full flood cannot block the child or become the failure text."""
    with log_path.open("w", encoding="utf-8", errors="replace") as handle:
        for line in stream:
            handle.write(line)
            kept_line = _assertion_line(line)
            if kept_line is not None:
                kept.append(kept_line)


def test_flood_payload_is_drained_out_of_the_assertion() -> None:
    """A full pipe of x's is not the text the self-test verdict is compared against."""
    flood = "x" * 131071
    assert _assertion_line(flood) is None
    assert _assertion_line(f"2026-01-01T00:00:00Z pipeflood| {flood}") is None
    verdict = (
        "PIPE-DRAIN SELF-TEST: PASS leak: elapsed=1s | flood: 8192KB in 0.2s "
        "bytes=8388608 code=5"
    )
    assert _assertion_line(verdict) == verdict
    embedded = _assertion_line(f"PIPE-DRAIN SELF-TEST: FAIL {flood}")
    assert embedded is not None
    assert embedded.startswith("PIPE-DRAIN SELF-TEST: FAIL")
    assert _FLOOD_RUN not in embedded


@pytest.mark.platforms("windows")
def test_update_step_survives_pipe_leak_flood_and_live_child_stall(
    tmp_path: Path,
) -> None:
    """Execute the real hand-off runner against all three step shapes.

    ``-SelfTestPipeDrain`` runs three steps through the real
    ``Invoke-HermesStep``:

    *leak* -- a step that spawns a grandchild with ``UseShellExecute = $false``
    and no redirection (the shape that makes the grandchild inherit the step's
    stdout/stderr), then exits 7 while the grandchild sleeps on. The fixture
    asserts the grandchild was **still alive** when ``Invoke-HermesStep``
    returned, so a pass cannot be a timing coincidence, and that the exit code
    and the step's output both survived the abandonment.

    *flood* -- a step that writes megabytes and holds nothing, exiting 5. It
    must complete in wall-clock far under what a sleep-per-chunk drain would
    take, and every byte must arrive.

    *stall* -- a step that immediately starts a descendant, emits one progress
    line, and then remains alive and silent. A suspended start must prevent that
    first descendant from predating cancellation-job assignment. Both processes
    block on kernel waits, so incidental PowerShell CPU cannot count as progress. The private job
    must then terminate the whole tree with timeout sentinel (124), preserve
    output, and report quiescence only after both processes are gone. This is the
    invariant that permits retry.

    *logstall* -- a step that is silent on its pipes but appends to the
    progress log (pointed at the fixture's own file) every second, exiting 3.
    This is the shape of every real ``hermes update`` build: output streams to
    ``logs/update.log``, not stdout, for 40+ minutes. The idle watchdog must
    count that growth as progress and let the step run to its natural exit
    instead of killing it at the ceiling with 124.

    The existing leak/flood arms retain their measured Windows 11 / PowerShell
    5.1 budgets; the stall arm uses the same real runner and process table.
    """
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = (
        system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    if not powershell.is_file():
        pytest.skip(f"Windows PowerShell not found at {powershell}")

    env = {
        **os.environ,
        # The fixture writes its child scripts, pid file and hand-off log under
        # TEMP; point that at tmp_path so the test leaves nothing behind.
        "TEMP": str(tmp_path),
        "TMP": str(tmp_path),
        # Keep the test quick. The grace is what the fix bounds; the hold is
        # how long the leaking grandchild lives. hold >> grace is what makes a
        # regression measurable rather than lucky.
        "HERMES_UPDATE_PIPE_DRAIN_SECONDS": "3",
        # Cold PowerShell children can take more than three seconds to emit.
        "HERMES_UPDATE_STEP_IDLE_SECONDS": "15",
        "HERMES_SELFTEST_HOLD_SECONDS": "45",
    }

    proc = subprocess.Popen(
        [
            str(powershell),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS_PS1),
            "-SelfTestPipeDrain",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
        cwd=str(REPO_ROOT),
    )
    stdout_kept: list[str] = []
    stderr_kept: list[str] = []
    readers = (
        threading.Thread(
            target=_drain_self_test_pipe,
            args=(proc.stdout, tmp_path / "pipe-drain.stdout.log", stdout_kept),
        ),
        threading.Thread(
            target=_drain_self_test_pipe,
            args=(proc.stderr, tmp_path / "pipe-drain.stderr.log", stderr_kept),
        ),
    )
    for reader in readers:
        reader.start()
    # Comfortably past both arms' worst cases (the 45s hold, and a metered
    # flood) so a regression fails with the fixture's own diagnosis instead
    # of an opaque timeout. The pipes are drained on the side so a full flood
    # cannot stall the child or land in the assertion below.
    timed_out = False
    try:
        returncode = proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        returncode = proc.returncode if proc.returncode is not None else 124
    finally:
        for reader in readers:
            reader.join(timeout=30)

    verdicts = [line for line in (*stdout_kept, *stderr_kept) if _VERDICT_MARK in line]
    verdict = verdicts[-1] if verdicts else ""
    # The compared text is the verdict line, never the flood payload. A full
    # pipe of x's must not fail this check by being embedded in it, and must
    # not be the failure message either. The step survived only when the
    # self-test says PASS and the process exits 0.
    if timed_out or returncode != 0 or not verdict.startswith(f"{_VERDICT_MARK} PASS"):
        shown = [*(stdout_kept[-20:]), *(stderr_kept[-20:])]
        detail = "\n".join(shown) if shown else "self-test produced no verdict line (flood payload omitted)"
        pytest.fail(f"exit {returncode}\n{detail}", pytrace=False)
