"""Deploy one merged SHA onto the rpi5 checkout without interrupting a turn.

The live tree stays at its canonical path. ``pm.environments.install_key``
hashes the resolved checkout path, so a symlink swap between release
directories would orphan the committed PM environment on every deploy.
A release is staged as a detached ``git worktree`` under
``<home>/deploy/releases/<sha>`` and import-checked there. The swap is a
fast-forward of the live branch to that SHA. Rollback resets it to the
previous SHA, whose worktree is kept.

Order of a restart deploy:

0. Stage and import-check the release, then run the probe's ``preflight``
   through the live checkout's launcher. A failure ends the deploy before
   anything is drained or stopped.
1. Wait until every managed gateway reports ``active_agents == 0`` while
   serving, continuously for ``idle_settle_seconds``. Standalone gateways are
   not waited on. Nothing is drained yet.
2. Write the drain marker (``suppress_notification``) on managed gateways
   only. New turns are refused, and in-flight work finishes. If work is still
   active after ``drain_confirm_seconds``, clear the marker and go back to
   step 1. No turn is interrupted. A standalone gateway is not drained.
3. Stop the units this deploy starts and wait until each one has settled
   inactive (``gateway_verdict`` is ``stopped``). The wait is the configured
   stop budget, or the unit's ``TimeoutStopSec`` plus margin and at least
   45 s. A unit that is still unsettled is an aborted deploy: the checkout
   stays put and the units are not started, so a queued start cannot boot the
   old tree. Otherwise clear the marker (a same-epoch marker would park the
   fresh gateway in ``draining``), fast-forward, re-stamp, start.
4. Health uses the same verdict: every unit this deploy starts is ``serving``,
   ``/health`` is ok, and that unit's MainPID is ``running`` with ``code_sha``
   equal to the target. Anything ``not-ours`` is logged and left alone. On a
   serving-unit, ``/health``, or MainPID failure, the same gate runs again and
   the previous SHA goes back. If that reset does not move the checkout, the
   outcome says so.
"""

from __future__ import annotations

import fcntl
import fnmatch
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional

log = logging.getLogger("rpi5-deploy")

PROBE = Path(__file__).resolve().with_name("rpi5_deploy_probe.py")
PROBE_MODULE = "docs.ops.rpi5_deploy_probe"
SYSTEMCTL = "/usr/bin/systemctl"
DASHBOARD_DROPIN = Path(
    "/etc/systemd/system/hermes-dashboard.service.d/92-canonical-runtime.conf"
)
FRONTEND_REBUILD_TIMEOUT = 1800.0
_RUNTIME_SHA = re.compile(r"HERMES_RUNTIME_SHA=([^\s\"]+)")

# The multiplexed gateway's clean shutdown is about 17s. A systemctl client that
# returned in about 7s used to count as "refused to stop", and the listener then
# started the units again on the old checkout.
DEFAULT_STOP_TIMEOUT_SECONDS = 45.0
STOP_TIMEOUT_MARGIN_SECONDS = 15.0
STOP_POLL_SECONDS = 1.0
STOP_TIMEOUT_ENV = "RPI5_DEPLOY_STOP_TIMEOUT"
_STOPPED_STATES = frozenset({"inactive", "failed"})
# Longer suffixes first so "ms" wins over "s" and "month" over "h".
_DURATION_SUFFIXES = (
    ("month", 2_629_800.0),
    ("min", 60.0),
    ("sec", 1.0),
    ("ms", 1e-3),
    ("us", 1e-6),
    ("hr", 3600.0),
    ("d", 86400.0),
    ("w", 604_800.0),
    ("h", 3600.0),
    ("y", 31_557_600.0),
    ("s", 1.0),
)

# Same files as pm.environments.ACTIVATION_INPUTS. A change to any of them is
# the exceptional lane in ANDY_RUNTIME_PATCHES.md: never applied unattended.
DEPENDENCY_INPUTS = ("uv.lock", "pyproject.toml", "setup.py", "pm/lock.json")
# Never imported by a running gateway.
NOOP_PREFIXES = ("docs/", "website/", "tests/", "tests-js/", ".github/", "contributors/", "plugin-catalog/")
NOOP_ROOT_SUFFIXES = (".md",)
NOOP_NAMES = ("AGENTS.md", "LICENSE", ".gitignore")
# A running gateway re-reads skill files for new sessions: the skills prompt
# cache keys on the skill-file manifest (agent/prompt_builder.py, #92313), and
# open sessions keep their cached prompt.
HOT_PREFIXES = ("skills/", "optional-skills/")
DEPLOYER_FILES = (
    "docs/ops/rpi5_deploy.py",
    "docs/ops/rpi5_deploy_engine.py",
    "docs/ops/rpi5_deploy_probe.py",
)
UNIT_TEMPLATE_PREFIX = "docs/ops/systemd/"
# Idle treats degraded as serving so a degraded stray does not hold the idle gate.
# Health does not: a required gateway has to be running.
SERVING_STATES = frozenset({"running", "degraded"})
_KIND_RANK = {"noop": 0, "hot": 1, "restart": 2, "manual": 3}


class DeployError(RuntimeError):
    pass


def _positive_seconds(value: Any, label: str) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise DeployError(f"{label} must be a positive number of seconds") from None
    if seconds <= 0 or seconds != seconds or seconds == float("inf"):
        raise DeployError(f"{label} must be a positive number of seconds")
    return seconds


def _duration_token_seconds(part: str) -> Optional[float]:
    for suffix, scale in _DURATION_SUFFIXES:
        if part.endswith(suffix) and len(part) > len(suffix):
            try:
                return float(part[: -len(suffix)]) * scale
            except ValueError:
                return None
    return None


def parse_timeout_stop_usec(raw: str) -> Optional[float]:
    """Seconds from ``systemctl show -p TimeoutStopUSec --value``.

    A bare integer is microseconds. A suffixed duration (``90s``, ``1min 30s``)
    is summed. ``infinity``, ``0``, and anything unparseable are None so the
    stop budget falls back to ``DEFAULT_STOP_TIMEOUT_SECONDS``.
    """
    text = (raw or "").strip().lower()
    if not text or text in {"infinity", "n/a"}:
        return None
    if text.isdigit():
        usec = int(text)
        return usec / 1_000_000 if usec > 0 else None
    total = 0.0
    for part in text.split():
        seconds = _duration_token_seconds(part)
        if seconds is None:
            return None
        total += seconds
    return total if total > 0 else None


def stop_budget_seconds(timeout_stop: Optional[float], explicit: Optional[float]) -> float:
    """How long to wait for a unit to reach inactive.

    An explicit budget is used as given. Otherwise the wait is the unit's
    ``TimeoutStopSec`` plus ``STOP_TIMEOUT_MARGIN_SECONDS``, and never below
    ``DEFAULT_STOP_TIMEOUT_SECONDS``. A missing or infinite unit limit falls
    back to that default.
    """
    if explicit is not None:
        return explicit
    if timeout_stop is None or timeout_stop <= 0:
        return DEFAULT_STOP_TIMEOUT_SECONDS
    return max(DEFAULT_STOP_TIMEOUT_SECONDS, timeout_stop + STOP_TIMEOUT_MARGIN_SECONDS)


@dataclass(frozen=True)
class Unit:
    name: str
    scope: str = "system"


DASHBOARD_UNIT = Unit("hermes-dashboard.service")
DEFAULT_FOLLOWER_UNIT = "hermes-webui.service"
# Enablement values that mean this deploy does not start the unit.
# ``gateway_verdict`` is the only reader; gateway units are not followers.
NOT_REQUIRED_ENABLEMENT = frozenset({"masked", "masked-runtime", "disabled", "not-found"})


@dataclass
class DeployConfig:
    checkout: Path
    home: Path
    repository: str = "andyylin/hermes-agent"
    branch: str = "main"
    remote: str = "origin"
    units: tuple[Unit, ...] = (Unit("hermes-gateway.service"),)
    follower_units: tuple[Unit, ...] = ()
    follower_units_configured: bool = False
    health_url: str = "http://127.0.0.1:8642/health"
    listen: str = "127.0.0.1"
    port: int = 9180
    https_port: int = 8443
    idle_poll_seconds: float = 5.0
    idle_settle_seconds: float = 20.0
    idle_report_seconds: float = 600.0
    drain_confirm_seconds: float = 120.0
    health_timeout_seconds: float = 120.0
    # None derives the stop wait from TimeoutStopUSec plus margin, at least
    # DEFAULT_STOP_TIMEOUT_SECONDS. config.json, serve --stop-timeout, or
    # RPI5_DEPLOY_STOP_TIMEOUT sets it.
    stop_timeout_seconds: Optional[float] = None
    system_python: str = "/usr/bin/python3"

    @property
    def deploy_dir(self) -> Path:
        return self.home / "deploy"

    @property
    def releases_dir(self) -> Path:
        return self.deploy_dir / "releases"

    @classmethod
    def load(cls, home: Path, checkout: Optional[Path] = None) -> DeployConfig:
        path = home / "deploy" / "config.json"
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        raw.pop("home", None)
        units = tuple(Unit(**u) for u in raw.pop("units", [])) or cls.units
        follower_configured = "follower_units" in raw
        follower_units = tuple(Unit(**u) for u in raw.pop("follower_units", []))
        resolved = Path(raw.pop("checkout", None) or checkout or home / "hermes-agent")
        known = set(cls.__dataclass_fields__) - {"follower_units_configured"}
        unknown = sorted(set(raw) - set(known))
        if unknown:
            raise DeployError(f"unknown config keys in {path}: {', '.join(unknown)}")
        return cls(
            checkout=resolved, home=home, units=units, follower_units=follower_units,
            follower_units_configured=follower_configured, **raw,
        )


def configured_stop_timeout(config: DeployConfig) -> Optional[float]:
    """Explicit stop budget, or None when the listener should derive one.

    Precedence: ``stop_timeout_seconds`` (config.json or ``serve --stop-timeout``),
    then ``RPI5_DEPLOY_STOP_TIMEOUT``.
    """
    if config.stop_timeout_seconds is not None:
        return _positive_seconds(config.stop_timeout_seconds, "stop_timeout_seconds")
    raw = os.environ.get(STOP_TIMEOUT_ENV, "").strip()
    if not raw:
        return None
    return _positive_seconds(raw, STOP_TIMEOUT_ENV)


def apply_stop_timeout_override(config: DeployConfig, seconds: float) -> None:
    """``serve --stop-timeout`` wins over config.json and the env var."""
    config.stop_timeout_seconds = _positive_seconds(seconds, "--stop-timeout")


@dataclass(frozen=True)
class Plan:
    kind: str
    paths: tuple[str, ...]
    reasons: tuple[str, ...] = ()
    sync_skills: bool = False
    self_update: bool = False
    reinstall: bool = False


def _path_kind(path: str) -> str:
    if path in DEPENDENCY_INPUTS:
        return "manual"
    pure = PurePosixPath(path)
    if path.startswith(HOT_PREFIXES):
        return "hot"
    if path.startswith(NOOP_PREFIXES) or pure.name in NOOP_NAMES:
        return "noop"
    if len(pure.parts) == 1 and pure.suffix in NOOP_ROOT_SUFFIXES and pure.name != "SOUL.md":
        return "noop"
    return "restart"


def classify(paths: list[str]) -> Plan:
    """The least disruptive way to apply a diff. ``manual`` beats ``restart`` beats ``hot`` beats ``noop``."""
    kinds = {p: _path_kind(p) for p in paths}
    kind = max(kinds.values(), key=_KIND_RANK.__getitem__, default="noop")
    reasons = tuple(p for p, k in kinds.items() if k == "manual")
    return Plan(
        kind=kind,
        paths=tuple(paths),
        reasons=tuple(f"dependency input changed: {p}" for p in reasons),
        sync_skills=any(k == "hot" for k in kinds.values()),
        self_update=any(p in DEPLOYER_FILES for p in paths),
        reinstall=any(p.startswith(UNIT_TEMPLATE_PREFIX) for p in paths),
    )


@dataclass
class DeployState:
    deployed_sha: Optional[str] = None
    runtime_sha: Optional[str] = None
    previous_sha: Optional[str] = None
    pending_sha: Optional[str] = None
    phase: str = "idle"
    last_result: dict[str, Any] = field(default_factory=dict)
    failed_shas: list[str] = field(default_factory=list)
    reinstall_needed: bool = False
    updated_at: Optional[str] = None


class StateStore:
    """``state.json`` under the deploy dir. Writes are atomic; the HTTP thread and the worker share one lock."""

    def __init__(self, deploy_dir: Path):
        self.path = deploy_dir / "state.json"
        self._lock = threading.Lock()

    def load(self) -> DeployState:
        if not self.path.is_file():
            return DeployState()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return DeployState(**{k: v for k, v in raw.items() if k in DeployState.__dataclass_fields__})

    def update(self, **fields: Any) -> DeployState:
        with self._lock:
            state = self.load()
            for key, value in fields.items():
                setattr(state, key, value)
            state.updated_at = datetime.now(UTC).isoformat()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(asdict(state), handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, self.path)
            return state


@contextmanager
def deploy_lock(deploy_dir: Path, *, wait: bool) -> Iterator[bool]:
    """Cross-process lock: the drift check skips while a deploy holds it."""
    deploy_dir.mkdir(parents=True, exist_ok=True)
    with (deploy_dir / "deploy.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _probe_env(home: Optional[Path]) -> dict[str, str]:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
           "HOME": os.environ.get("HOME", str(Path.home()))}
    if home is not None:
        env["HERMES_HOME"] = str(home)
    return env


def _probe_payload(command: str, done: subprocess.CompletedProcess) -> dict[str, Any]:
    try:
        payload = json.loads(done.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        payload = {"ok": False}
    if done.returncode != 0 or not payload.get("ok", False):
        raise DeployError(f"probe {command} failed: {payload or done.stderr.strip()[-400:]}")
    return payload


class Host:
    """Every side effect outside git. Tests replace systemctl, active_state, health, probe, sleep and the clock."""

    def __init__(self, config: DeployConfig):
        self.config = config

    def run(self, argv: list[str], *, cwd: Optional[Path] = None, env: Optional[dict] = None,
            timeout: float = 600) -> subprocess.CompletedProcess:
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=False)

    def git(self, *args: str, cwd: Optional[Path] = None) -> str:
        done = self.run(["git", *args], cwd=cwd or self.config.checkout)
        if done.returncode != 0:
            raise DeployError(f"git {args[0]} failed: {done.stderr.strip()[:400]}")
        return done.stdout.strip()

    def probe(self, python: str, checkout: Path, command: str, *args: str,
              home: Optional[Path] = None) -> dict[str, Any]:
        done = self.run([python, "-I", str(PROBE), "--checkout", str(checkout), command, *args],
                        env=_probe_env(home))
        return _probe_payload(command, done)

    def launcher_probe(self, checkout: Path, command: str, *args: str,
                       home: Optional[Path] = None, timeout: float = 600) -> dict[str, Any]:
        """Run the probe through the checkout's own launcher: the runtime a restarted unit gets."""
        launcher = checkout / ".hermes" / "bin" / "hermes"
        done = self.run([str(launcher), "--run-module", PROBE_MODULE, "--checkout", str(checkout), command, *args],
                        env=_probe_env(home), timeout=timeout)
        return _probe_payload(command, done)

    def frontend_status(self) -> dict[str, Any]:
        return self.launcher_probe(self.config.checkout, "frontend-status", timeout=120)

    def rebuild_frontends(self, products: tuple[str, ...]) -> dict[str, Any]:
        return self.launcher_probe(
            self.config.checkout, "frontend-rebuild", *products, timeout=FRONTEND_REBUILD_TIMEOUT,
        )

    def dashboard_runtime_sha(self) -> Optional[str]:
        try:
            text = DASHBOARD_DROPIN.read_text(encoding="utf-8")
        except OSError:
            return None
        return parse_dashboard_runtime_sha(text)

    def write_dashboard_runtime_sha(self, sha: str) -> bool:
        try:
            existing = DASHBOARD_DROPIN.read_text(encoding="utf-8") if DASHBOARD_DROPIN.is_file() else ""
        except OSError:
            existing = ""
        updated = render_dashboard_runtime_dropin(existing, sha)
        if updated == existing and parse_dashboard_runtime_sha(existing) == sha:
            return True
        self.config.deploy_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config.deploy_dir / "92-canonical-runtime.conf.tmp"
        tmp.write_text(updated, encoding="utf-8")
        mkdir = self.run(["sudo", "-n", "/bin/mkdir", "-p", str(DASHBOARD_DROPIN.parent)], timeout=60)
        installed = self.run(
            ["sudo", "-n", "/usr/bin/install", "-m", "0644", str(tmp), str(DASHBOARD_DROPIN)],
            timeout=60,
        )
        tmp.unlink(missing_ok=True)
        return mkdir.returncode == 0 and installed.returncode == 0

    def daemon_reload(self) -> bool:
        done = self.run(["sudo", "-n", SYSTEMCTL, "daemon-reload"], timeout=60)
        return done.returncode == 0

    def dashboard_is_active(self) -> bool:
        return self.systemctl("is-active", DASHBOARD_UNIT)

    def restart_dashboard(self) -> bool:
        return self.restart_unit(DASHBOARD_UNIT)

    def _systemctl_argv(self, action: str, unit: Unit) -> list[str]:
        if unit.scope == "user":
            return [SYSTEMCTL, "--user", action, unit.name]
        # Reads stay off sudo: sudoers only allows stop/start/restart.
        if action in {"is-active", "is-enabled"}:
            return [SYSTEMCTL, action, unit.name]
        return ["sudo", "-n", SYSTEMCTL, action, unit.name]

    def systemctl(self, action: str, unit: Unit) -> bool:
        # Stop uses the inactive-wait budget so a client hang is not a 900s stall.
        # An early return is not the decision; the caller polls ActiveState.
        timeout = self.stop_budget(unit) if action == "stop" else 900
        try:
            done = self.run(self._systemctl_argv(action, unit), timeout=timeout)
        except subprocess.TimeoutExpired:
            log.error("systemctl %s %s exceeded %.0fs", action, unit.name, timeout)
            return False
        return done.returncode == 0

    def stop_budget(self, unit: Unit) -> float:
        explicit = configured_stop_timeout(self.config)
        if explicit is not None:
            return explicit
        return stop_budget_seconds(self.timeout_stop_seconds(unit), None)

    def timeout_stop_seconds(self, unit: Unit) -> Optional[float]:
        """The unit's ``TimeoutStopSec`` in seconds, or None when it cannot be used."""
        return parse_timeout_stop_usec(self.unit_show(unit, "TimeoutStopUSec"))

    def active_state(self, unit: Unit) -> str:
        """``systemctl show -p ActiveState`` (``active``, ``deactivating``, ``inactive``, ...)."""
        return self.unit_show(unit, "ActiveState").strip().lower()

    def unit_enablement(self, unit: Unit) -> str:
        """The ``systemctl is-enabled`` state (``masked``, ``disabled``, ``not-found``, ...)."""
        done = self.run(self._systemctl_argv("is-enabled", unit), timeout=60)
        line = ""
        for raw in (done.stdout or "").splitlines():
            text = raw.strip().lower()
            if text:
                line = text.split()[0]
        if line:
            return line
        err = (done.stderr or "").lower()
        if done.returncode != 0 and ("not-found" in err or "no such file" in err or "not found" in err):
            return "not-found"
        return "unknown"

    def unit_listed(self, unit: Unit) -> bool:
        if unit.scope == "user":
            argv = [SYSTEMCTL, "--user", "list-unit-files", unit.name, "--no-legend", "--no-pager"]
        else:
            argv = [SYSTEMCTL, "list-unit-files", unit.name, "--no-legend", "--no-pager"]
        done = self.run(argv, timeout=60)
        return done.returncode == 0 and unit.name in done.stdout

    def unit_show(self, unit: Unit, property_name: str) -> str:
        if unit.scope == "user":
            argv = [SYSTEMCTL, "--user", "show", unit.name, f"-p{property_name}", "--value"]
        else:
            argv = [SYSTEMCTL, "show", unit.name, f"-p{property_name}", "--value"]
        done = self.run(argv, timeout=60)
        if done.returncode != 0:
            return ""
        return done.stdout.strip()

    def unit_main_pid(self, unit: Unit) -> Optional[int]:
        """The unit's MainPID, or None when systemd has no process for it."""
        return _as_pid(self.unit_show(unit, "MainPID"))

    def unit_active_enter_time(self, unit: Unit) -> Optional[datetime]:
        raw = self.unit_show(unit, "ActiveEnterTimestamp")
        if not raw or raw == "n/a":
            return None
        try:
            return datetime.strptime(raw, "%a %Y-%m-%d %H:%M:%S %Z").replace(tzinfo=UTC)
        except ValueError:
            try:
                return datetime.fromisoformat(raw)
            except ValueError:
                return None

    def restart_unit(self, unit: Unit) -> bool:
        return self.systemctl("restart", unit)

    def git_commit_time(self, sha: str) -> datetime:
        stamp = self.git("show", "-s", "--format=%cI", sha)
        return datetime.fromisoformat(stamp)

    def health(self, url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                body = json.loads(response.read(65536) or b"{}")
        except (urllib.error.URLError, OSError, ValueError):
            return False
        return response.status == 200 and body.get("status") == "ok"

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def monotonic(self) -> float:
        return time.monotonic()


@dataclass
class Result:
    outcome: str
    sha: str
    detail: str = ""
    plan_kind: str = ""
    self_update: bool = False
    follower_restarts: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome in {"deployed", "already_deployed", "superseded"}


@dataclass(frozen=True)
class GatewaySet:
    """Live gateways the deploy judges, and live ones it leaves alone."""

    managed: tuple[dict, ...]
    ignored: tuple[dict, ...]


def _busy(home: dict[str, Any], *, strict: bool) -> bool:
    """Strict (before a deploy) fails closed: a live gateway is idle only when it is serving, fresh,
    and has no work. Lenient (before a rollback) only waits for real work: the release being
    rolled back may never reach ``running`` or may leave a parked ``draining`` state."""
    if not home.get("live"):
        return False
    if int(home.get("active_agents") or 0) > 0:
        return True
    return strict and (bool(home.get("stale")) or home.get("state") not in SERVING_STATES)


def _as_pid(value: Any) -> Optional[int]:
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid or None


def gateway_verdict(
    *,
    follower: bool,
    enablement: str,
    active_state: str,
    main_pid: Optional[int] = None,
    process_pid: Optional[int] = None,
    argv: Optional[list] = None,
) -> str:
    """The only verdict for whether a unit or process is the gateway this deploy owns.

    ``not-ours`` — a follower systemd will not start (masked, masked-runtime,
    disabled, not-found), or a process that is not the MainPID of a unit this
    deploy starts. ``--idle-exit`` is not that MainPID's serving process.
    Health, stop, and record-deployed leave these alone.

    ``serving`` / ``stopped`` — systemd has settled a unit this deploy starts:
    ActiveState ``active``, or ``inactive`` / ``failed``. Health needs serving
    and that MainPID's code_sha. Stop is finished only at stopped.

    ``unsettled`` — the unit is still changing (activating, deactivating, ...).
    ``systemctl`` returning is not a verdict; the deploy keeps waiting.
    """
    if follower and (enablement or "").strip().lower() in NOT_REQUIRED_ENABLEMENT:
        return "not-ours"
    if process_pid is not None or argv is not None:
        pid = _as_pid(process_pid)
        parts = argv.split() if isinstance(argv, str) else list(argv or [])
        idle_exit = any(str(part) == "--idle-exit" for part in parts)
        if pid is None or main_pid is None or pid != main_pid or idle_exit:
            return "not-ours"
    text = (active_state or "").strip().lower()
    if text == "active":
        return "serving"
    if text in _STOPPED_STATES:
        return "stopped"
    return "unsettled"


def gateway_ignore_reason(home: dict, owned_pids: set[int]) -> Optional[str]:
    """Why a live gateway is outside the deploy's managed set, else None.

    The decision is ``gateway_verdict``. The returned text is only the log line.
    """
    argv = home.get("argv") or []
    if isinstance(argv, str):
        argv = argv.split()
    pid = _as_pid(home.get("pid"))
    for owned in owned_pids:
        if gateway_verdict(
            follower=False, enablement="enabled", active_state="active",
            main_pid=owned, process_pid=pid, argv=list(argv),
        ) == "serving":
            return None
    if any(str(part) == "--idle-exit" for part in argv):
        return "idle-exit"
    return "not a managed unit"


def _gateway_profile(home: str, default_home: Path) -> str:
    path = Path(home)
    try:
        if path.resolve() == Path(default_home).resolve():
            return "default"
    except OSError:
        pass
    return path.name or home


def _managed_home_problems(label: str, home: dict, sha: str) -> list[str]:
    problems = []
    state = home.get("state")
    if state != "running":
        problems.append(f"managed gateway {label} is {state}")
    got = home.get("code_sha")
    if got != sha:
        problems.append(f"managed gateway {label} runs {got}, not {sha}")
    return problems


class Deployer:
    def __init__(self, config: DeployConfig, host: Host, store: StateStore):
        self.config = config
        self.host = host
        self.store = store
        self.wake = threading.Event()
        self._last_swap_error: Optional[BaseException] = None
        self._stop_timed_out = False
        self._skip_logged: set[str] = set()
        self._ignored_logged: set[tuple] = set()

    def request(self, sha: str) -> tuple[int, str]:
        """Queue *sha*; the newest request wins. Older, already-deployed and failed SHAs are refused."""
        state = self.store.load()
        if sha in state.failed_shas:
            return 409, f"{sha} failed health before and was rolled back"
        current = state.deployed_sha
        if current == sha:
            return 200, "already deployed"
        if current and self._is_ancestor(sha, current):
            return 409, f"{sha} is older than deployed {current}"
        if state.pending_sha and state.pending_sha != sha and self._is_ancestor(sha, state.pending_sha):
            return 409, f"{sha} is older than pending {state.pending_sha}"
        self.store.update(pending_sha=sha)
        self.wake.set()
        return 202, "queued"

    def run_pending(self) -> Optional[Result]:
        """Deploy whatever is pending; called by the worker thread and by tests."""
        state = self.store.load()
        sha = state.pending_sha
        if not sha:
            return None
        previous = state.deployed_sha
        with deploy_lock(self.config.deploy_dir, wait=True):
            try:
                result = self.deploy(sha)
            except DeployError as exc:
                log.error("deploy %s failed: %s", sha, exc)
                result = self._rollback_if_moved(previous, sha, str(exc))
            except SystemExit as exc:
                code = exc.code
                if code in (0, None):
                    raise
                numeric = code if isinstance(code, int) else 1
                log.error("deploy %s exited %s", sha, numeric)
                result = self._rollback_if_moved(previous, sha, f"exit {numeric}")
        state = self.store.load()
        pending = None if state.pending_sha == sha else state.pending_sha
        self.store.update(pending_sha=pending, phase="idle", last_result=asdict(result))
        return result

    def deploy(self, target: str) -> Result:
        current = self._current_sha()
        if target == current:
            return Result("already_deployed", target)
        self._phase("validating")
        self._fetch_and_verify(current, target)
        plan = classify(self._changed_paths(current, target))
        log.info("deploy %s -> %s: %s (%d paths)", current[:12], target[:12], plan.kind, len(plan.paths))
        if plan.kind == "manual":
            return Result("needs_manual", target, "; ".join(plan.reasons), plan.kind)
        python = self._pm_python()
        if plan.kind != "restart":
            self._fast_forward(target, python)
            if plan.sync_skills:
                self._sync_skills(python)
            self._record_deployed(target, current, plan, restarted=False, python=python)
            refresh_frontends_and_dashboard(self, target)
            followers = self._restart_followers()
            return Result(
                "deployed", target, "applied without restart", plan.kind, plan.self_update, followers,
            )
        self._stage_release(target, plan, python)
        return self._restart_deploy(current, target, plan, python)

    def _restart_deploy(self, current: str, target: str, plan: Plan, python: str) -> Result:
        drained = self._quiesce(python, target=target)
        if drained is None:
            return Result("superseded", target, "a newer SHA arrived while waiting for idle", plan.kind)
        self._phase("swapping")
        if not self._swap(target, python, drained):
            return self._swap_failed(current, target, python)
        if plan.sync_skills:
            self._sync_skills(python)
        if self._healthy(python, target):
            self._record_deployed(target, current, plan, restarted=True, python=python)
            refresh_frontends_and_dashboard(self, target)
            skip = self._followers_restarted_with_gateway()
            followers = self._restart_followers(skip=skip)
            return Result("deployed", target, "restarted", plan.kind, plan.self_update, followers)
        return self._rollback(current, target, python)

    def _rollback(self, previous: str, failed: str, python: str) -> Result:
        log.error("deploy of %s failed; rolling back to %s", failed, previous)
        self._phase("rolling_back")
        state = self.store.load()
        self.store.update(failed_shas=[*state.failed_shas, failed][-20:])
        drained = self._quiesce(python, target=None, strict=False) or []
        moved = self._swap(previous, python, drained, reset=True)
        head = self._head_sha()
        if head != previous:
            return Result(
                "rollback_failed", failed,
                f"deploy failed for {failed}; rollback did not move the checkout (HEAD {head or 'unknown'})",
            )
        if moved and self._healthy(python, previous):
            self.store.update(runtime_sha=previous)
            refresh_frontends_and_dashboard(self, previous)
            return Result("rolled_back", failed, f"deploy failed; {previous} restored")
        if not moved:
            return Result(
                "rollback_failed", failed,
                f"deploy failed for {failed}; checkout is at {previous} but the rollback swap did not finish",
            )
        return Result(
            "rollback_failed", failed,
            f"deploy failed for {failed}; checkout is at {previous} but health check failed",
        )

    def _current_sha(self) -> str:
        return self.store.load().deployed_sha or self.host.git("rev-parse", "HEAD")

    def _is_ancestor(self, older: str, newer: str) -> bool:
        done = self.host.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=self.config.checkout)
        return done.returncode == 0

    def _fetch_and_verify(self, current: str, target: str) -> None:
        cfg = self.config
        tracking = f"refs/remotes/{cfg.remote}/{cfg.branch}"
        self.host.git("fetch", "--no-tags", cfg.remote, f"+refs/heads/{cfg.branch}:{tracking}")
        self.host.git("cat-file", "-e", f"{target}^{{commit}}")
        if not self._is_ancestor(target, tracking):
            raise DeployError(f"{target} is not on {cfg.remote}/{cfg.branch}")
        if not self._is_ancestor(current, target):
            raise DeployError(f"{target} does not fast-forward from deployed {current}")
        problems = live_tree_problems(self.host, cfg, current)
        if problems:
            raise DeployError("live checkout drifted: " + "; ".join(problems))

    def _changed_paths(self, current: str, target: str) -> list[str]:
        out = self.host.git("diff", "--name-only", "--no-renames", current, target)
        return [line for line in out.splitlines() if line]

    def _pm_python(self) -> str:
        payload = self.host.probe(self.config.system_python, self.config.checkout, "venv-python")
        return str(payload["python"])

    def _stage_release(self, target: str, plan: Plan, python: str) -> Path:
        release = self.config.releases_dir / target
        if not release.is_dir():
            release.parent.mkdir(parents=True, exist_ok=True)
            self.host.git("worktree", "add", "--detach", str(release), target)
        compiled = [p for p in plan.paths if p.endswith(".py") and (release / p).is_file()]
        with tempfile.TemporaryDirectory(prefix="rpi5-deploy-home.") as scratch:
            args = [arg for path in compiled for arg in ("--compile", str(release / path))]
            self.host.probe(python, release, "imports", *args, home=Path(scratch))
        # Before any unit stops: the launcher's runtime imports the served stack and every home's
        # Bitwarden secrets resolve (a BWS outage or 429 at startup leaves a gateway without them).
        homes = self.hermes_homes(python)
        self.host.launcher_probe(self.config.checkout, "preflight", *_homes_args(homes), home=self.config.home)
        return release

    def _quiesce(self, python: str, *, target: Optional[str], strict: bool = True) -> Optional[list[Path]]:
        """Block until no live gateway has work, then hold new turns off with the drain marker.

        Returns the drained homes, or None when *target* was superseded while waiting."""
        while True:
            self._phase("waiting_idle")
            homes = self._wait_idle(python, target, strict)
            if homes is None:
                return None
            live = [Path(h["home"]) for h in homes if h.get("live")]
            if not live:
                return []
            self._phase("draining")
            self.host.probe(python, self.config.checkout, "drain", "on", *_homes_args(live))
            if self._drain_settles(python, live):
                return live
            log.info("work started during drain; releasing the drain marker and waiting again")
            self.host.probe(python, self.config.checkout, "drain", "off", *_homes_args(live))

    def _wait_idle(self, python: str, target: Optional[str], strict: bool) -> Optional[list[dict]]:
        cfg = self.config
        idle_since: Optional[float] = None
        started = last_report = self.host.monotonic()
        while True:
            if target is not None and self._superseded(target):
                return None
            # Same set as health, record-deployed and drift. Draining a stray
            # would signal a process this deploy does not own.
            gateways = self.gateway_set(python)
            managed = list(gateways.managed) if gateways is not None else None
            now = self.host.monotonic()
            busy = managed is None or any(_busy(h, strict=strict) for h in managed)
            if busy:
                idle_since = None
                if now - last_report >= cfg.idle_report_seconds:
                    log.info("still waiting for idle gateways after %.0fs", now - started)
                    last_report = now
            elif idle_since is None:
                idle_since = now
            if idle_since is not None and now - idle_since >= cfg.idle_settle_seconds:
                return managed
            self.host.sleep(cfg.idle_poll_seconds)

    def _drain_settles(self, python: str, live: list[Path]) -> bool:
        deadline = self.host.monotonic() + self.config.drain_confirm_seconds
        wanted = {str(p) for p in live}
        while self.host.monotonic() < deadline:
            homes = self._probe_homes(python) or []
            ready = [h for h in homes if h["home"] in wanted
                     and (not h.get("live") or (h.get("state") == "draining" and not h.get("active_agents")))]
            if homes and len(ready) == len(wanted):
                return True
            self.host.sleep(self.config.idle_poll_seconds)
        return False

    def hermes_homes(self, python: str) -> list[str]:
        """The default home plus every named profile, as ``hermes profile list`` sees them."""
        payload = self.host.probe(python, self.config.checkout, "homes", home=self.config.home)
        return [str(home) for home in payload.get("homes") or [self.config.home]]

    def _probe_homes(self, python: str) -> Optional[list[dict]]:
        try:
            homes = self.hermes_homes(python)
            payload = self.host.probe(python, self.config.checkout, "idle", *_homes_args(homes))
        except DeployError as exc:
            log.warning("idle probe failed, treating as busy: %s", exc)
            return None
        return list(payload.get("homes") or [])

    def _superseded(self, target: str) -> bool:
        pending = self.store.load().pending_sha
        return bool(pending) and pending != target

    def _swap_failed(self, current: str, target: str, python: str) -> Result:
        """The checkout did not finish moving. A stop timeout is not a deploy."""
        if self._last_swap_error is not None and self._head_sha() not in (None, current):
            return self._rollback(current, target, python)
        # A stop that never finished did not move the checkout. A later error
        # (clearing the drain marker) must not hide that, or look like a deploy.
        if self._stop_timed_out and self._head_sha() in (None, current):
            detail = (
                "stop timed out before a unit was inactive; "
                "checkout unchanged; units were not started"
            )
            if self._last_swap_error is not None:
                detail = f"{detail}; {self._last_swap_error}"
            log.error("deploy %s aborted: %s", target, detail)
            return Result("aborted", target, detail)
        detail = str(self._last_swap_error) if self._last_swap_error is not None else "swap failed"
        log.error("deploy %s failed: %s", target, detail)
        return Result("error", target, detail)

    def _unit_verdict(self, unit: Unit) -> str:
        """``gateway_verdict`` for one configured unit. A follower this deploy does not start is ``not-ours``."""
        follower = unit.name in self._follower_names()
        enablement = self.host.unit_enablement(unit) if follower else "enabled"
        if gateway_verdict(follower=follower, enablement=enablement, active_state="inactive") == "not-ours":
            if unit.name not in self._skip_logged:
                log.info(
                    "skipping %s: not required, systemctl is-enabled reports %s",
                    unit.name, enablement,
                )
                self._skip_logged.add(unit.name)
            return "not-ours"
        return gateway_verdict(
            follower=False, enablement="enabled", active_state=self.host.active_state(unit),
        )

    def _unit_stopped(self, unit: Unit) -> bool:
        return self._unit_verdict(unit) == "stopped"

    def _stop_unit(self, unit: Unit) -> bool:
        """Issue stop, then wait until ``gateway_verdict`` is ``stopped`` or the budget is spent.

        A unit this deploy does not start is not stopped. ``systemctl stop``
        returning early is not a verdict; only ``stopped`` is.
        """
        if self._unit_verdict(unit) == "not-ours":
            return True
        budget = self.host.stop_budget(unit)
        deadline = self.host.monotonic() + budget
        try:
            self.host.systemctl("stop", unit)
        except subprocess.TimeoutExpired:
            log.error(
                "systemctl stop %s exceeded %.0fs; still waiting for inactive",
                unit.name, budget,
            )
        if self._unit_stopped(unit):
            return True
        while self.host.monotonic() < deadline:
            remaining = deadline - self.host.monotonic()
            self.host.sleep(min(STOP_POLL_SECONDS, remaining))
            if self._unit_stopped(unit):
                return True
        return False

    def _stop_units(self, units: tuple[Unit, ...]) -> bool:
        for unit in reversed(units):
            if self._stop_unit(unit):
                continue
            state = self.host.active_state(unit).strip().lower() or "unknown"
            log.error(
                "stop %s still %s after %.0fs; checkout unchanged, units not started",
                unit.name, state, self.host.stop_budget(unit),
            )
            return False
        return True

    def _swap(self, sha: str, python: str, drained: list[Path], *, reset: bool = False) -> bool:
        """Stop, move the checkout, re-stamp, start.

        False when a unit is still not inactive after the stop budget, or when
        git or stamp exited non-zero (every code, including 24). Units start
        again only after every one reached inactive or failed. A stop that
        times out does not start them: a start queued behind that job boots
        the old checkout. A non-zero exit after the checkout moved is a
        rollback, not a health pass.
        """
        units = tuple(unit for unit in self.config.units if self._unit_verdict(unit) != "not-ours")
        self._last_swap_error = None
        stopped = self._stop_units(units)
        self._stop_timed_out = not stopped
        try:
            if drained:
                self.host.probe(python, self.config.checkout, "drain", "off", *_homes_args(drained))
            if stopped:
                self.host.git(*(("reset", "--keep", sha) if reset else ("merge", "--ff-only", sha)))
                # Rollback resets onto a tree whose probe may not accept --home.
                # Migrating there is the forward deploy's job, and only for one profile.
                self._stamp(python, migrate=not reset)
        except DeployError as exc:
            self._last_swap_error = exc
            log.error("swap to %s incomplete: %s", sha, exc)
        finally:
            if stopped:
                started = [self.host.systemctl("start", unit) for unit in units]
                if not all(started):
                    log.error("a unit failed to start on %s", sha)
        if self._last_swap_error is not None:
            return False
        return stopped

    def _stamp(self, python: str, *, migrate: bool) -> None:
        """Publish code identity. ``migrate`` updates the targeted profile and no sibling."""
        args = ["stamp"]
        if migrate:
            args += ["--home", str(self.config.home)]
        self.host.probe(python, self.config.checkout, *args, home=self.config.home if migrate else None)

    def _fast_forward(self, target: str, python: str) -> None:
        self.host.git("merge", "--ff-only", target)
        self._stamp(python, migrate=True)

    def _head_sha(self) -> Optional[str]:
        try:
            return self.host.git("rev-parse", "HEAD")
        except DeployError:
            return None

    def _rollback_if_moved(self, previous: Optional[str], failed: str, detail: str) -> Result:
        """Any non-zero exit after the checkout moved rolls back, including exit 24."""
        head = self._head_sha()
        if previous and head and head != previous:
            try:
                return self._rollback(previous, failed, self._pm_python())
            except DeployError as exc:
                return Result("rollback_failed", failed, str(exc))
        return Result("error", failed, detail)

    def _sync_skills(self, python: str) -> None:
        for home in self.hermes_homes(python):
            self.host.probe(python, self.config.checkout, "skills-sync", home=Path(home))

    def _healthy(self, python: str, sha: str) -> bool:
        self._phase("health")
        deadline = self.host.monotonic() + self.config.health_timeout_seconds
        while self.host.monotonic() < deadline:
            if self._health_once(python, sha):
                return True
            self.host.sleep(self.config.idle_poll_seconds)
        return False

    def _health_once(self, python: str, sha: str) -> bool:
        for unit in self.config.units:
            verdict = self._unit_verdict(unit)
            if verdict == "not-ours":
                continue
            if verdict != "serving":
                log.info("health: %s is %s, not serving", unit.name, verdict)
                return False
        if not self.host.health(self.config.health_url):
            return False
        gateways = self.gateway_set(python)
        if gateways is None:
            return False
        problems = self._managed_gateway_problems(sha, gateways)
        for problem in problems:
            log.info("health: %s", problem)
        return not problems

    def _follower_names(self) -> set[str]:
        return {unit.name for unit in self.resolved_follower_units()}

    def _follower_enablement_skip(self, unit: Unit) -> Optional[str]:
        """Enablement when ``gateway_verdict`` says this follower is not ours, else None."""
        if unit.name not in self._follower_names():
            return None
        if self._unit_verdict(unit) != "not-ours":
            return None
        return self.host.unit_enablement(unit)

    def required_units(self) -> tuple[Unit, ...]:
        """Units this deploy starts. ``gateway_verdict`` of ``not-ours`` is omitted."""
        return tuple(unit for unit in self.config.units if self._unit_verdict(unit) != "not-ours")

    def _gateway_units(self) -> tuple[Unit, ...]:
        """Required units this deploy restarts as gateways. Followers are not gateways."""
        followers = self._follower_names()
        return tuple(unit for unit in self.required_units() if unit.name not in followers)

    def _log_ignored_gateway(self, home: dict, reason: str) -> None:
        pid = _as_pid(home.get("pid"))
        profile = _gateway_profile(str(home.get("home") or ""), self.config.home)
        key = (pid, profile, reason)
        if key in self._ignored_logged:
            return
        self._ignored_logged.add(key)
        log.info(
            "ignoring gateway pid=%s profile=%s reason=%s",
            pid if pid is not None else "unknown", profile, reason,
        )

    def gateway_set(self, python: str) -> Optional[GatewaySet]:
        """The live gateways health, record-deployed and drift judge.

        A live gateway counts only when its pid is the MainPID of a required
        gateway unit and its argv is not ``--idle-exit``. Every other live
        gateway is logged with pid, profile and reason and left running.
        None when the probe failed.
        """
        homes = self._probe_homes(python)
        if homes is None:
            return None
        owned: set[int] = set()
        for unit in self._gateway_units():
            pid = self.host.unit_main_pid(unit)
            if pid is not None:
                owned.add(pid)
        managed: list[dict] = []
        ignored: list[dict] = []
        for home in homes:
            if not home.get("live"):
                continue
            reason = gateway_ignore_reason(home, owned)
            if reason is None:
                managed.append(home)
                continue
            ignored.append(home)
            self._log_ignored_gateway(home, reason)
        return GatewaySet(tuple(managed), tuple(ignored))

    def _managed_gateway_problems(self, sha: str, gateways: GatewaySet) -> list[str]:
        """Failures of the managed set. Ignored gateways are not judged."""
        units = self._gateway_units()
        pid_unit: dict[int, Unit] = {}
        for unit in units:
            pid = self.host.unit_main_pid(unit)
            if pid is not None:
                pid_unit[pid] = unit
        problems: list[str] = []
        seen: set[int] = set()
        for home in gateways.managed:
            pid = _as_pid(home.get("pid"))
            unit = pid_unit.get(pid) if pid is not None else None
            if pid is not None:
                seen.add(pid)
            profile = _gateway_profile(str(home.get("home") or ""), self.config.home)
            label = f"{profile} ({unit.name})" if unit is not None else profile
            problems.extend(_managed_home_problems(label, home, sha))
        if not units:
            problems.append("no required gateway unit is configured")
        for unit in units:
            pid = self.host.unit_main_pid(unit)
            if pid is None or pid not in seen:
                problems.append(f"required gateway {unit.name} is not running")
        return problems

    def _record_deployed(self, target: str, current: str, plan: Plan, *, restarted: bool, python: str) -> None:
        state = self.store.load()
        if restarted or (plan.kind == "noop" and self._health_once(python, target)):
            runtime = target
        else:
            runtime = state.runtime_sha or current
        self.store.update(
            deployed_sha=target, previous_sha=current, runtime_sha=runtime,
            reinstall_needed=state.reinstall_needed or plan.reinstall,
        )
        self._prune_releases(keep={target, current})

    def _prune_releases(self, keep: set[str]) -> None:
        root = self.config.releases_dir
        if not root.is_dir():
            return
        for release in root.iterdir():
            if release.name in keep:
                continue
            try:
                self.host.git("worktree", "remove", "--force", str(release))
            except DeployError as exc:
                log.warning("could not prune release %s: %s", release.name, exc)
        self.host.run(["git", "worktree", "prune"], cwd=self.config.checkout)

    def _phase(self, phase: str) -> None:
        self.store.update(phase=phase)

    def resolved_follower_units(self) -> tuple[Unit, ...]:
        if self.config.follower_units_configured:
            return self.config.follower_units
        unit = Unit(DEFAULT_FOLLOWER_UNIT)
        return (unit,) if self.host.unit_listed(unit) else ()

    def _restart_followers(self, *, skip: frozenset[str] = frozenset()) -> dict[str, str]:
        results: dict[str, str] = {}
        followers = [unit for unit in self.resolved_follower_units() if unit.name not in skip]
        if not followers:
            return results
        for unit in followers:
            if self._follower_enablement_skip(unit):
                continue
            if not self.host.restart_unit(unit):
                log.error("follower restart failed for %s", unit.name)
                results[unit.name] = "restart failed"
                continue
            if not self.host.systemctl("is-active", unit):
                log.error("follower %s is not active after restart", unit.name)
                results[unit.name] = "not active after restart"
                continue
            results[unit.name] = "ok"
        return results

    def _followers_restarted_with_gateway(self) -> frozenset[str]:
        """Follower units whose start time matches a recent gateway restart (e.g. drop-in 97-restart-webui)."""
        if not self.config.units:
            return frozenset()
        gateway_enter = self.host.unit_active_enter_time(self.config.units[0])
        if gateway_enter is None:
            return frozenset()
        restarted = set()
        for unit in self.resolved_follower_units():
            entered = self.host.unit_active_enter_time(unit)
            if entered is not None and entered >= gateway_enter:
                restarted.add(unit.name)
        return frozenset(restarted)


def _homes_args(homes: list) -> list[str]:
    return [arg for home in homes for arg in ("--home", str(home))]


_INSTALL_STAMP_EXTERNAL_SIDECAR = "install-stamp*.external*"


def _install_stamp_external_sidecar(path: str) -> bool:
    """Claim sidecars from external→self re-stamp; not deploy drift."""
    return fnmatch.fnmatch(PurePosixPath(path.strip()).name, _INSTALL_STAMP_EXTERNAL_SIDECAR)


def live_tree_problems(host: Host, cfg: DeployConfig, deployed: Optional[str]) -> list[str]:
    """Ways the live checkout differs from the deployed SHA. Paths only, never file content."""
    problems = []
    branch = host.git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != cfg.branch:
        problems.append(f"checkout is on {branch}, expected {cfg.branch}")
    head = host.git("rev-parse", "HEAD")
    if deployed and head != deployed:
        problems.append(f"HEAD is {head}, deployed is {deployed}")
    status = host.run(["git", "status", "--porcelain", "-z", "--untracked-files=normal"], cwd=cfg.checkout)
    if status.returncode != 0:
        return [*problems, f"git status failed: {status.stderr.strip()[:400]}"]
    dirty = [
        path for entry in status.stdout.split("\0") if len(entry) > 3
        for path in [entry[3:]]
        if not _install_stamp_external_sidecar(path)
    ]
    if dirty:
        shown = ", ".join(dirty[:20]) + (" ..." if len(dirty) > 20 else "")
        problems.append(f"{len(dirty)} modified or untracked path(s): {shown}")
    return problems


def record_deployed_problems(deployer: Deployer, sha: str) -> list[str]:
    """Why *sha* cannot be recorded as the SHA already running. Reads only."""
    problems = []
    head = deployer.host.git("rev-parse", "HEAD")
    if head != sha:
        problems.append(f"HEAD is {head}, not {sha}")
    for unit in deployer.config.units:
        verdict = deployer._unit_verdict(unit)
        if verdict == "not-ours":
            continue
        if verdict != "serving":
            problems.append(f"required unit {unit.name} is not active")
    gateways = deployer.gateway_set(deployer._pm_python())
    if gateways is None:
        return [*problems, "could not read gateway code_sha"]
    return [*problems, *deployer._managed_gateway_problems(sha, gateways)]


def reconcile_runtime_sha(deployer: Deployer) -> tuple[bool, str]:
    """Record ``runtime_sha`` when every live gateway serves ``deployed_sha``."""
    state = deployer.store.load()
    if not state.deployed_sha:
        return False, "state.json has no deployed_sha"
    python = deployer._pm_python()
    if not deployer._health_once(python, state.deployed_sha):
        return False, f"gateways are not verifiably serving {state.deployed_sha}"
    if state.runtime_sha == state.deployed_sha:
        return True, "runtime_sha already matches deployed_sha"
    deployer.store.update(runtime_sha=state.deployed_sha)
    log.info("reconciled runtime_sha to %s", state.deployed_sha)
    return True, f"recorded runtime_sha {state.deployed_sha}"


def runtime_problems(deployer: Deployer, state: DeployState) -> list[str]:
    """The running gateways against ``runtime_sha``, and whether the deployed diff still owes a restart."""
    problems = []
    if state.runtime_sha and state.deployed_sha and state.runtime_sha != state.deployed_sha:
        owed = classify(deployer._changed_paths(state.runtime_sha, state.deployed_sha))
        if owed.kind == "restart":
            problems.append(f"deployed {state.deployed_sha} needs a restart; gateways run {state.runtime_sha}")
    python = deployer._pm_python()
    gateways = deployer.gateway_set(python)
    if gateways is None:
        return [*problems, "could not read gateway state"]
    for home in gateways.managed:
        running = home.get("code_sha")
        if running and running != state.runtime_sha:
            problems.append(f"gateway in {home['home']} runs {running}, expected {state.runtime_sha}")
    return problems


def result_problems(state: DeployState) -> list[str]:
    problems = []
    outcome = state.last_result.get("outcome")
    if outcome in {"rolled_back", "rollback_failed", "needs_manual", "error", "aborted"}:
        problems.append(f"last deploy {outcome}: {state.last_result.get('sha')} {state.last_result.get('detail', '')}")
    followers = state.last_result.get("follower_restarts") or {}
    failed = [f"{name}: {detail}" for name, detail in sorted(followers.items()) if detail != "ok"]
    if failed:
        problems.append("follower restarts failed: " + "; ".join(failed))
    if state.reinstall_needed:
        problems.append("unit templates changed; re-run rpi5-vanilla-migration.sh --install-deploy-listener")
    return problems


def stale_follower_units(host: Host, deployed_sha: str, followers: tuple[Unit, ...]) -> list[Unit]:
    """Followers that started before the deployed commit (stale agent runtime in-process)."""
    try:
        commit_at = host.git_commit_time(deployed_sha)
    except DeployError:
        return list(followers)
    stale = []
    for unit in followers:
        entered = host.unit_active_enter_time(unit)
        if entered is None or entered < commit_at:
            stale.append(unit)
    return stale


def parse_dashboard_runtime_sha(text: str) -> Optional[str]:
    match = _RUNTIME_SHA.search(text or "")
    return match.group(1) if match else None


def render_dashboard_runtime_dropin(existing: str, sha: str) -> str:
    """Set ``HERMES_RUNTIME_SHA`` while keeping every other line and the file's formatting."""
    if not (existing or "").strip():
        return f"[Service]\nEnvironment=HERMES_RUNTIME_SHA={sha}\n"
    if _RUNTIME_SHA.search(existing):
        return _RUNTIME_SHA.sub(f"HERMES_RUNTIME_SHA={sha}", existing, count=1)
    text = existing if existing.endswith("\n") else existing + "\n"
    if "[Service]" not in text:
        text += "[Service]\n"
    return text + f"Environment=HERMES_RUNTIME_SHA={sha}\n"


def _stale_frontend_products(status: dict[str, Any]) -> tuple[str, ...]:
    stale = []
    if status.get("web_stale"):
        stale.append("web")
    if status.get("webapp_stale"):
        stale.append("webapp")
    return tuple(stale)


def refresh_frontends_and_dashboard(deployer: Deployer, sha: str) -> None:
    """Rebuild stale UI bundles, pin the dashboard runtime SHA, restart dashboard if it is up."""
    host = deployer.host
    rebuilt = False
    pin_changed = False
    try:
        status = host.frontend_status()
    except DeployError as exc:
        log.error("frontend freshness check failed: %s", exc)
        status = {}
    stale = _stale_frontend_products(status)
    if stale:
        try:
            host.rebuild_frontends(stale)
            rebuilt = True
        except DeployError as exc:
            log.error("frontend rebuild failed: %s", exc)
    current = host.dashboard_runtime_sha()
    if current != sha:
        if host.write_dashboard_runtime_sha(sha):
            pin_changed = True
            if not host.daemon_reload():
                log.error("systemctl daemon-reload failed after updating HERMES_RUNTIME_SHA")
        else:
            log.error("could not update dashboard HERMES_RUNTIME_SHA to %s", sha)
    if (rebuilt or pin_changed) and host.dashboard_is_active():
        if not host.restart_dashboard():
            log.error("hermes-dashboard.service restart failed")
        else:
            log.info("restarted active hermes-dashboard.service after frontend/runtime refresh")


def frontend_and_dashboard_problems(deployer: Deployer, sha: str) -> list[str]:
    """Stale dashboard/webapp builds and a dashboard runtime-SHA pin that is not *sha*."""
    problems: list[str] = []
    try:
        status = deployer.host.frontend_status()
    except DeployError as exc:
        problems.append(f"could not read frontend freshness: {exc}")
        status = {}
    if status.get("web_stale"):
        problems.append("stale dashboard build: hermes_cli/web_dist")
    if status.get("webapp_stale"):
        problems.append("stale webapp build: apps/desktop/dist-webapp")
    pin = deployer.host.dashboard_runtime_sha()
    if pin != sha:
        problems.append(
            f"dashboard HERMES_RUNTIME_SHA is {pin or 'unset'}, deployed is {sha}"
        )
    return problems


def remediate_stale_followers(deployer: Deployer) -> dict[str, str]:
    """Restart followers that booted before the live checkout's deployed SHA (manual pull recovery)."""
    state = deployer.store.load()
    if not state.deployed_sha:
        return {}
    head = deployer.host.git("rev-parse", "HEAD")
    if head != state.deployed_sha:
        return {}
    if live_tree_problems(deployer.host, deployer.config, state.deployed_sha):
        return {}
    followers = deployer.resolved_follower_units()
    stale = stale_follower_units(deployer.host, state.deployed_sha, followers)
    results: dict[str, str] = {}
    for unit in stale:
        if deployer._follower_enablement_skip(unit):
            continue
        if not deployer.host.restart_unit(unit):
            log.error("drift: follower restart failed for %s", unit.name)
            results[unit.name] = "restart failed"
            continue
        if not deployer.host.systemctl("is-active", unit):
            log.error("drift: follower %s is not active after restart", unit.name)
            results[unit.name] = "not active after restart"
            continue
        results[unit.name] = "ok"
        log.info("drift: restarted stale follower %s", unit.name)
    return results
