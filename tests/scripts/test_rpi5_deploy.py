"""Behaviour of the rpi5 push-to-deploy listener.

Git is real: an origin repository and a live clone under ``tmp_path``. systemd,
``/health``, the Hermes-side probe and the clock are a fake host whose gateway
activity is a function of time and drain state.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "docs" / "ops"))

import rpi5_deploy as rd
import rpi5_deploy_engine as eng

KEY = b"k" * 64
REPOSITORY = "andyylin/hermes-agent"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "init.defaultBranch=main", *args],
        cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _commit(origin: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        path = origin / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "change")
    return _git(origin, "rev-parse", "HEAD")


class FakeHost(eng.Host):
    """systemd, health, the probe and time. ``activity(host)`` is the gateway's active work count."""

    def __init__(self, config: eng.DeployConfig):
        super().__init__(config)
        self.clock = 0.0
        self.live = True
        self.draining = False
        self.drain_count = 0
        self.running_sha = self.git("rev-parse", "HEAD")
        self.activity: Callable[[FakeHost], int] = lambda host: 0
        self.stale: Callable[[FakeHost], bool] = lambda host: False
        self.bad_health: set[str] = set()
        self.events: list[tuple] = []
        self.last_active = 0
        self.interrupted = False
        self.stopped_at: Optional[float] = None
        self.on_sleep: Optional[Callable[[FakeHost], None]] = None
        self.listed_units: set[str] = set()
        self.active_units: set[str] = {"hermes-gateway.service"}
        self.enablement: dict[str, str] = {}
        self.force_inactive: set[str] = set()
        self.unit_enter_monotonic: dict[str, float] = {"hermes-gateway.service": 0.0}
        self.restart_failures: set[str] = set()
        self.inactive_after_restart: set[str] = set()
        self.failing_launcher_probes: set[str] = set()
        self.gateway_pid = 1000
        self.gateway_state = "running"
        self.pin_code_sha: Optional[str] = None
        self.main_pids = {"hermes-gateway.service": 1000}
        self.extra_gateways: list[dict] = []
        self.runtime_sha_pin = self.running_sha

    def frontend_status(self):
        return {"ok": True, "web_stale": False, "webapp_stale": False}

    def rebuild_frontends(self, products):
        return {"ok": True, "web_stale": False, "webapp_stale": False}

    def dashboard_runtime_sha(self):
        return self.runtime_sha_pin

    def write_dashboard_runtime_sha(self, sha):
        self.runtime_sha_pin = sha
        return True

    def daemon_reload(self):
        return True

    def dashboard_is_active(self):
        return False

    def restart_dashboard(self):
        return True

    def _is_gateway(self, unit: eng.Unit) -> bool:
        return unit.name == "hermes-gateway.service"

    def probe(self, python, checkout, command, *args, home=None):
        self.events.append(("probe", command, *args))
        if command == "venv-python":
            return {"ok": True, "python": "pm-python"}
        if command == "homes":
            homes = [str(self.config.home), *[gateway["home"] for gateway in self.extra_gateways]]
            return {"ok": True, "homes": homes}
        if command == "idle":
            self.last_active = self.activity(self) if self.live else 0
            state = "draining" if self.draining else self.gateway_state
            homes = [{
                "home": str(self.config.home), "live": self.live, "state": state,
                "active_agents": self.last_active, "stale": self.stale(self),
                "code_sha": self.running_sha, "pid": self.gateway_pid,
                "argv": ["hermes", "gateway", "run"],
            }, *self.extra_gateways]
            return {"ok": True, "homes": homes}
        if command == "drain":
            self.draining = args[0] == "on"
            self.drain_count += self.draining
        return {"ok": True}

    def launcher_probe(self, checkout, command, *args, home=None):
        self.events.append(("launcher", command, *args))
        if command in self.failing_launcher_probes:
            raise eng.DeployError(f"probe {command} failed: secrets:{self.config.home}:internal")
        return {"ok": True}

    def systemctl(self, action, unit):
        self.events.append(("systemctl", action, unit.name))
        if action == "stop":
            if self._is_gateway(unit):
                self.interrupted |= self.last_active > 0
                self.stopped_at = self.clock if self.stopped_at is None else self.stopped_at
                self.live = False
            self.active_units.discard(unit.name)
        elif action == "start":
            self.active_units.add(unit.name)
            self.unit_enter_monotonic[unit.name] = self.clock
            if self._is_gateway(unit):
                self.live = True
                self.running_sha = self.pin_code_sha or self.git("rev-parse", "HEAD")
                if eng.DEFAULT_FOLLOWER_UNIT in self.listed_units:
                    self.active_units.add(eng.DEFAULT_FOLLOWER_UNIT)
                    self.unit_enter_monotonic[eng.DEFAULT_FOLLOWER_UNIT] = self.clock
        elif action == "restart":
            if unit.name in self.restart_failures:
                return False
            self.active_units.add(unit.name)
            self.unit_enter_monotonic[unit.name] = self.clock
            if unit.name in self.inactive_after_restart:
                self.active_units.discard(unit.name)
        if action == "is-active":
            if unit.name in self.force_inactive:
                return False
            if self.enablement.get(unit.name) in eng.NOT_REQUIRED_ENABLEMENT:
                return False
            if self._is_gateway(unit):
                return self.live
            return unit.name in self.active_units
        return True

    def timeout_stop_seconds(self, unit):
        return None

    def active_state(self, unit):
        if unit.name in self.force_inactive:
            return "inactive"
        if self._is_gateway(unit):
            return "active" if self.live else "inactive"
        if unit.name in self.active_units:
            return "active"
        return "inactive"

    def unit_enablement(self, unit):
        self.events.append(("systemctl", "is-enabled", unit.name))
        return self.enablement.get(unit.name, "enabled")

    def unit_listed(self, unit):
        return unit.name in self.listed_units

    def unit_main_pid(self, unit):
        self.events.append(("systemctl", "show", unit.name, "MainPID"))
        if unit.name in self.force_inactive:
            return None
        return self.main_pids.get(unit.name)

    def restart_unit(self, unit):
        return self.systemctl("restart", unit)

    def unit_active_enter_time(self, unit):
        entered = self.unit_enter_monotonic.get(unit.name)
        if entered is None:
            return None
        return datetime.fromtimestamp(entered, UTC)

    def health(self, url):
        return self.running_sha not in self.bad_health

    def sleep(self, seconds):
        self.clock += seconds
        if self.on_sleep:
            self.on_sleep(self)

    def monotonic(self):
        return self.clock

    def actions(self) -> list[tuple]:
        return [e for e in self.events if e[0] == "systemctl" and e[1] != "is-active"]


@pytest.fixture
def site(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    base = _commit(origin, {
        "gateway/app.py": "VALUE = 1\n", "docs/notes.md": "notes\n",
        "skills/demo/SKILL.md": "---\nname: demo\n---\n", "pyproject.toml": "[project]\nname='x'\n"})
    home = tmp_path / "home"
    home.mkdir()
    checkout = home / "hermes-agent"
    _git(tmp_path, "clone", "-q", str(origin), str(checkout))
    config = eng.DeployConfig(checkout=checkout, home=home, repository=REPOSITORY, idle_settle_seconds=20,
                              drain_confirm_seconds=30, health_timeout_seconds=30, idle_poll_seconds=5)
    host = FakeHost(config)
    store = eng.StateStore(config.deploy_dir)
    store.update(deployed_sha=base, runtime_sha=base)
    deployer = eng.Deployer(config, host, store)

    class Site:
        pass

    s = Site()
    s.origin, s.base, s.config, s.host, s.store, s.deployer = origin, base, config, host, store, deployer
    s.head = lambda: _git(checkout, "rev-parse", "HEAD")
    return s


@pytest.fixture
def site_with_webui(site):
    site.host.listed_units.add(eng.DEFAULT_FOLLOWER_UNIT)
    site.host.active_units.add(eng.DEFAULT_FOLLOWER_UNIT)
    site.host.unit_enter_monotonic[eng.DEFAULT_FOLLOWER_UNIT] = 0.0
    return site


def _deploy(site, sha: str) -> eng.Result:
    assert site.deployer.request(sha)[0] == 202
    return site.deployer.run_pending()


def test_restart_waits_for_every_gateway_to_go_idle_before_stopping(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.activity = lambda host: 2 if host.clock < 60 else 0

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert not site.host.interrupted
    stop_at = site.host.events.index(("systemctl", "stop", "hermes-gateway.service"))
    drain_on = site.host.events.index(("probe", "drain", "on", "--home", str(site.config.home)))
    assert drain_on < stop_at
    assert site.host.clock >= 60 + site.config.idle_settle_seconds
    assert ("probe", "drain", "off", "--home", str(site.config.home)) in site.host.events[stop_at:]
    assert site.head() == target
    state = site.store.load()
    assert (state.deployed_sha, state.runtime_sha, state.previous_sha) == (target, target, site.base)
    assert (site.config.releases_dir / target).is_dir()


def test_work_that_starts_during_the_drain_is_never_interrupted(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.activity = lambda host: 1 if host.draining and host.drain_count == 1 else 0

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert not site.host.interrupted
    assert site.host.drain_count == 2


def test_a_stale_heartbeat_counts_as_busy(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.stale = lambda host: host.clock < 100

    assert _deploy(site, target).outcome == "deployed"

    assert site.host.stopped_at >= 100 + site.config.idle_settle_seconds


def test_stamp_names_only_the_deploy_target(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 3\n"})

    assert _deploy(site, target).outcome == "deployed"

    stamps = [event for event in site.host.events if event[:2] == ("probe", "stamp")]
    assert stamps == [("probe", "stamp", "--home", str(site.config.home))]


def test_stamp_exit_24_rolls_the_checkout_back(site):
    """A non-zero stamp (24 included) is a failed deploy even when /health would pass."""
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 4\n"})
    real = site.host.probe

    def probe(python, checkout, command, *args, home=None):
        # The forward stamp is the one that migrates. The rollback stamp has no
        # --home, so a tree from the previous release can still answer it.
        if command == "stamp" and "--home" in args:
            raise eng.DeployError("probe stamp failed: exit 24")
        return real(python, checkout, command, *args, home=home)

    site.host.probe = probe
    result = _deploy(site, target)

    assert result.outcome == "rolled_back"
    assert site.head() == site.base
    assert target in site.store.load().failed_shas


@pytest.mark.parametrize("code", [1, 24])
def test_rollback_trap_covers_every_nonzero_exit(site, monkeypatch, code):
    target = _commit(site.origin, {"gateway/app.py": f"VALUE = exit-{code}\n"})

    def boom(sha):
        site.host.git("fetch", "origin", "main")
        site.host.git("merge", "--ff-only", sha)
        raise SystemExit(code)

    monkeypatch.setattr(site.deployer, "deploy", boom)
    result = _deploy(site, target)

    assert result.outcome == "rolled_back"
    assert site.head() == site.base


def test_probe_exit_24_is_not_success():
    done = subprocess.CompletedProcess(
        args=["stamp"], returncode=24, stdout='{"ok": true}\n', stderr="")
    with pytest.raises(eng.DeployError, match="exit 24|stamp"):
        eng._probe_payload("stamp", done)


def test_failed_health_rolls_back_and_refuses_the_same_sha_again(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.bad_health = {target}

    result = _deploy(site, target)

    assert result.outcome == "rolled_back"
    assert site.head() == site.base
    assert site.host.running_sha == site.base
    state = site.store.load()
    assert state.deployed_sha == site.base
    assert target in state.failed_shas
    assert site.deployer.request(target)[0] == 409
    starts = [a for a in site.host.actions() if a[1] == "start"]
    assert len(starts) == 2


def test_a_rollback_that_also_fails_health_is_a_drift_alert(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.bad_health = {target, site.base}

    assert _deploy(site, target).outcome == "rollback_failed"
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1


def test_a_skills_only_change_is_applied_without_a_restart(site):
    target = _commit(site.origin, {"skills/demo/SKILL.md": "---\nname: demo\ndescription: not this\n---\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed" and result.plan_kind == "hot"
    assert site.host.actions() == []
    assert ("probe", "skills-sync") in site.host.events
    state = site.store.load()
    assert (state.deployed_sha, state.runtime_sha) == (target, site.base)
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0


def test_a_dependency_change_is_never_applied_unattended(site):
    target = _commit(site.origin, {"pyproject.toml": "[project]\nname='y'\n", "gateway/app.py": "VALUE = 3\n"})

    result = _deploy(site, target)

    assert result.outcome == "needs_manual"
    assert site.head() == site.base
    assert site.host.actions() == []


def test_the_preflight_covers_every_home_and_a_failure_stops_the_deploy_before_any_unit_stops(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.failing_launcher_probes.add("preflight")

    assert _deploy(site, target).outcome != "deployed"

    assert ("launcher", "preflight", "--home", str(site.config.home)) in site.host.events
    assert site.host.actions() == []
    assert not site.host.drain_count
    assert site.head() == site.base


def test_a_newer_merge_supersedes_one_still_waiting_for_idle(site):
    first = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    second = _commit(site.origin, {"gateway/app.py": "VALUE = 3\n"})
    site.host.activity = lambda host: 1 if host.clock < 50 else 0

    def push_second(host):
        if host.clock == 25:
            site.deployer.request(second)

    site.host.on_sleep = push_second
    assert site.deployer.request(first)[0] == 202
    assert site.deployer.run_pending().outcome == "superseded"
    assert site.head() == site.base
    assert site.deployer.run_pending().outcome == "deployed"
    assert site.head() == second
    assert site.deployer.request(first)[0] == 409


def test_drift_reports_modified_live_files(site):
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0
    (site.config.checkout / "gateway" / "app.py").write_text("VALUE = 99\n", encoding="utf-8")

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1
    report = json.loads((site.config.deploy_dir / "drift.json").read_text(encoding="utf-8"))
    assert any("gateway/app.py" in p for p in report["problems"])


@pytest.mark.parametrize(
    ("path", "sidecar"),
    [
        ("install-stamp.external-claim.json", True),
        ("install-stamp.json.external-backup", True),
        ("subdir/install-stamp.external-claim.json", True),
        ("install-stamp.json", False),
        ("gateway/app.py", False),
    ],
)
def test_install_stamp_external_sidecar_paths(path, sidecar):
    assert eng._install_stamp_external_sidecar(path) is sidecar


def test_drift_ignores_install_stamp_external_claim_sidecars(site):
    checkout = site.config.checkout
    (checkout / "install-stamp.external-claim.json").write_text("{}\n", encoding="utf-8")
    (checkout / "install-stamp.json.external-backup").write_text("{}\n", encoding="utf-8")

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0


def test_drift_reports_a_merge_that_never_deployed(site):
    _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0
    assert rd.cmd_drift(site.config, fetch=True, host=site.host) == 1


@pytest.fixture
def server(site):
    srv = rd.make_server(site.deployer, KEY, port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield site, f"http://127.0.0.1:{srv.server_address[1]}/deploy"
    srv.shutdown()
    srv.server_close()


def _post(url: str, body: bytes, headers: dict) -> int:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _body(sha: str, repository: str = REPOSITORY) -> bytes:
    return json.dumps({"repository": repository, "ref": "refs/heads/main", "sha": sha}).encode()


@pytest.mark.parametrize("case", ["unsigned", "wrong-key", "expired", "tampered"])
def test_unauthenticated_requests_are_rejected_and_never_queued(server, case):
    site, url = server
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    body = _body(target)
    stamp = str(int(time.time()) - (rd.MAX_SKEW_SECONDS + 60 if case == "expired" else 0))
    signature = rd.sign(b"x" * 64 if case == "wrong-key" else KEY, stamp, body)
    headers = {} if case == "unsigned" else {rd.TIMESTAMP_HEADER: stamp, rd.SIGNATURE_HEADER: signature}
    if case == "tampered":
        body = _body(site.base)

    assert _post(url, body, headers) == 401
    assert site.store.load().pending_sha is None


def test_a_signed_request_for_another_repository_is_refused(server):
    site, url = server
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    body = _body(target, repository="someone/else")
    stamp = str(int(time.time()))

    assert _post(url, body, {rd.TIMESTAMP_HEADER: stamp, rd.SIGNATURE_HEADER: rd.sign(KEY, stamp, body)}) == 403
    assert site.store.load().pending_sha is None


def test_the_ci_notifier_is_accepted_by_the_listener(server, capsys):
    site, url = server
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    assert rd.notify(url, sha=target, repository=REPOSITORY, ref="refs/heads/main", key=KEY) == 0
    assert site.store.load().pending_sha == target
    assert "queued" in capsys.readouterr().out


def test_a_replayed_request_for_the_deployed_sha_changes_nothing(server):
    site, url = server
    body = _body(site.base)
    stamp = str(int(time.time()))

    assert _post(url, body, {rd.TIMESTAMP_HEADER: stamp, rd.SIGNATURE_HEADER: rd.sign(KEY, stamp, body)}) == 200
    assert site.store.load().pending_sha is None


@pytest.mark.parametrize(("paths", "kind"), [
    (["docs/ops/README.md", "website/docs/x.md", "README.md", "gateway/AGENTS.md"], "noop"),
    (["skills/a/SKILL.md", "docs/x.md"], "hot"),
    (["skills/a/SKILL.md", "agent/prompt_builder.py"], "restart"),
    (["SOUL.md"], "restart"),
    (["uv.lock", "gateway/run.py"], "manual"),
])
def test_changes_are_applied_the_least_disruptive_safe_way(paths, kind):
    assert eng.classify(paths).kind == kind


def test_the_unattended_gate_covers_every_file_pm_resyncs_on():
    from pm.environments import ACTIVATION_INPUTS

    assert set(eng.DEPENDENCY_INPUTS) == set(ACTIVATION_INPUTS)


def test_sudoers_refuses_a_unit_name_that_could_widen_the_grant(tmp_path):
    config = eng.DeployConfig(checkout=tmp_path, home=tmp_path, units=(eng.Unit("x.service, ALL"),))
    with pytest.raises(eng.DeployError):
        rd.sudoers_text(config, "pi")


def test_the_listener_refuses_a_key_others_can_read(tmp_path):
    config = eng.DeployConfig(checkout=tmp_path, home=tmp_path)
    config.deploy_dir.mkdir()
    key = config.deploy_dir / "hmac.key"
    key.write_bytes(KEY)
    key.chmod(0o644)
    with pytest.raises(eng.DeployError):
        rd.load_key(config)
    key.chmod(0o600)
    assert rd.load_key(config) == KEY


def _probe(tmp_path: Path, *args: str) -> dict:
    done = subprocess.run(
        [sys.executable, str(eng.PROBE), "--checkout", str(REPO_ROOT), *args],
        capture_output=True, text=True, env={**os.environ, "HERMES_HOME": str(tmp_path)}, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_probe_reads_gateway_work_through_hermes_own_status_contract(tmp_path):
    from gateway.status import get_process_start_time

    record = {"pid": os.getpid(), "start_time": get_process_start_time(os.getpid()), "kind": "hermes-gateway",
              "argv": ["hermes", "gateway", "run"], "gateway_state": "running", "active_agents": 2,
              "updated_at": datetime.now(UTC).isoformat()}
    (tmp_path / "gateway_state.json").write_text(json.dumps(record), encoding="utf-8")

    (home,) = _probe(tmp_path, "idle", "--home", str(tmp_path))["homes"]

    assert home["live"] is True
    assert home["active_agents"] == 2
    assert home["pid"] == os.getpid()
    assert home["argv"] == ["hermes", "gateway", "run"]
    assert eng._busy(home, strict=True)


def test_the_probe_drain_marker_suppresses_the_shutdown_broadcast(tmp_path):
    from gateway.drain_control import drain_notification_suppressed, drain_requested

    _probe(tmp_path, "drain", "on", "--home", str(tmp_path))
    assert drain_requested(home=tmp_path)
    assert drain_notification_suppressed(home=tmp_path)

    _probe(tmp_path, "drain", "off", "--home", str(tmp_path))
    assert not drain_requested(home=tmp_path)


def test_noop_deploy_restarts_followers_without_waiting_for_idle(site_with_webui):
    target = _commit(site_with_webui.origin, {"docs/notes.md": "more notes\n"})
    site_with_webui.host.activity = lambda host: 3

    result = _deploy(site_with_webui, target)

    assert result.outcome == "deployed" and result.plan_kind == "noop"
    assert result.follower_restarts == {eng.DEFAULT_FOLLOWER_UNIT: "ok"}
    assert not any(e[1] in {"stop", "start"} for e in site_with_webui.host.actions())
    assert ("systemctl", "restart", eng.DEFAULT_FOLLOWER_UNIT) in site_with_webui.host.events
    assert site_with_webui.host.clock < site_with_webui.config.idle_settle_seconds


def test_noop_deploy_records_runtime_sha_when_live_matches_deployed(site):
    target = _commit(site.origin, {"docs/notes.md": "noop runtime\n"})
    site.host.running_sha = target

    assert _deploy(site, target).plan_kind == "noop"
    assert site.store.load().runtime_sha == target


def test_hot_deploy_restarts_followers_immediately(site_with_webui):
    target = _commit(site_with_webui.origin, {
        "skills/demo/SKILL.md": "---\nname: demo\ndescription: hot\n---\n"})

    result = _deploy(site_with_webui, target)

    assert result.plan_kind == "hot"
    assert result.follower_restarts == {eng.DEFAULT_FOLLOWER_UNIT: "ok"}
    assert ("systemctl", "restart", eng.DEFAULT_FOLLOWER_UNIT) in site_with_webui.host.events


def test_failed_follower_restart_is_recorded_without_rollback(site_with_webui):
    target = _commit(site_with_webui.origin, {"docs/notes.md": "x\n"})
    site_with_webui.host.restart_failures.add(eng.DEFAULT_FOLLOWER_UNIT)

    result = _deploy(site_with_webui, target)

    assert result.outcome == "deployed"
    assert result.follower_restarts[eng.DEFAULT_FOLLOWER_UNIT] == "restart failed"
    assert site_with_webui.head() == target
    assert rd.cmd_drift(site_with_webui.config, fetch=False, host=site_with_webui.host) == 1


def test_restart_deploy_does_not_restart_webui_when_drop_in_did(site_with_webui):
    target = _commit(site_with_webui.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site_with_webui, target)

    assert result.outcome == "deployed" and result.plan_kind == "restart"
    restarts = [e for e in site_with_webui.host.events if e[:2] == ("systemctl", "restart")]
    assert restarts == []


def test_deploy_config_defaults_webui_follower_only_when_unit_exists(site):
    assert site.deployer.resolved_follower_units() == ()
    site.host.listed_units.add(eng.DEFAULT_FOLLOWER_UNIT)
    assert site.deployer.resolved_follower_units() == (eng.Unit(eng.DEFAULT_FOLLOWER_UNIT),)


def test_deploy_config_follower_units_from_json(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    checkout = home / "hermes-agent"
    checkout.mkdir()
    config_path = home / "deploy" / "config.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps({
        "checkout": str(checkout),
        "follower_units": [{"name": "hermes-webui.service", "scope": "user"}],
    }), encoding="utf-8")
    loaded = eng.DeployConfig.load(home)
    assert loaded.follower_units_configured
    assert loaded.follower_units == (eng.Unit("hermes-webui.service", "user"),)


def test_drift_restarts_webui_when_it_booted_before_deployed_commit(site_with_webui):
    target = _commit(site_with_webui.origin, {"docs/notes.md": "sync\n"})
    assert _deploy(site_with_webui, target).follower_restarts[eng.DEFAULT_FOLLOWER_UNIT] == "ok"
    site_with_webui.host.events.clear()
    site_with_webui.host.unit_enter_monotonic[eng.DEFAULT_FOLLOWER_UNIT] = 0.0

    assert rd.cmd_drift(site_with_webui.config, fetch=False, host=site_with_webui.host) == 0
    assert ("systemctl", "restart", eng.DEFAULT_FOLLOWER_UNIT) in site_with_webui.host.events


def test_sudoers_includes_follower_restart(tmp_path):
    config = eng.DeployConfig(
        checkout=tmp_path, home=tmp_path, follower_units=(eng.Unit("hermes-webui.service"),),
        follower_units_configured=True)
    host = eng.Host(config)
    text = rd.sudoers_text(config, "pi", host)
    assert "/usr/bin/systemctl restart hermes-webui.service" in text


def test_drift_reconciles_stale_runtime_when_live_matches_deployed(site):
    target = _commit(site.origin, {"docs/notes.md": "sync\n"})
    _deploy(site, target)
    site.store.update(runtime_sha=site.base)
    site.host.running_sha = target

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0
    assert site.store.load().runtime_sha == target


def test_reconcile_records_runtime_when_live_matches_deployed(site):
    target = _commit(site.origin, {"docs/notes.md": "sync\n"})
    site.store.update(deployed_sha=target, runtime_sha=site.base)
    site.host.running_sha = target

    assert rd.cmd_reconcile(site.config, host=site.host) == 0
    assert site.store.load().runtime_sha == target


def test_reconcile_refuses_when_live_does_not_match_deployed(site):
    target = _commit(site.origin, {"docs/notes.md": "sync\n"})
    site.store.update(deployed_sha=target, runtime_sha=site.base)
    site.host.running_sha = site.base

    assert rd.cmd_reconcile(site.config, host=site.host) == 1
    assert site.store.load().runtime_sha == site.base


def test_the_probe_lists_every_profile_home_hermes_knows(tmp_path):
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    wife = tmp_path / "profiles" / "wife"
    wife.mkdir(parents=True)
    (wife / "config.yaml").write_text("{}\n", encoding="utf-8")

    homes = _probe(tmp_path, "homes")["homes"]

    assert [Path(h).resolve() for h in homes] == [tmp_path.resolve(), wife.resolve()]


def _hand_deploy(site) -> str:
    """Fast-forward the live checkout outside the listener, as a manual redeploy does."""
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    _git(site.config.checkout, "pull", "-q", "--ff-only")
    site.host.running_sha = target
    site.store.update(previous_sha="p" * 40, failed_shas=["f" * 40], reinstall_needed=True,
                      last_result={"outcome": "rolled_back", "sha": "f" * 40})
    return target


def _backups(site) -> list[Path]:
    return sorted(site.config.deploy_dir.glob("state.json.bak-*"))


def test_record_writes_the_live_healthy_sha_after_a_backup(site, capsys):
    target = _hand_deploy(site)
    before = site.store.path.read_text(encoding="utf-8")

    assert rd.cmd_record(site.config, sha=target, host=site.host) == 0

    (backup,) = _backups(site)
    assert backup.read_text(encoding="utf-8") == before
    state = site.store.load()
    assert (state.deployed_sha, state.runtime_sha, state.last_result) == (target, target, {})
    assert (state.previous_sha, state.failed_shas, state.reinstall_needed) == ("p" * 40, ["f" * 40], True)
    assert (state.phase, state.pending_sha) == ("idle", None)
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1  # reinstall_needed is kept
    assert "recorded" in capsys.readouterr().out


def test_record_refuses_when_live_head_is_not_the_sha(site):
    target = _hand_deploy(site)
    _git(site.config.checkout, "reset", "-q", "--hard", site.base)
    before = site.store.path.read_bytes()

    assert rd.cmd_record(site.config, sha=target, host=site.host) == 1
    assert site.store.path.read_bytes() == before
    assert _backups(site) == []


def test_record_refuses_a_dirty_live_tree(site):
    target = _hand_deploy(site)
    (site.config.checkout / "gateway" / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
    before = site.store.path.read_bytes()

    assert rd.cmd_record(site.config, sha=target, host=site.host) == 1
    assert site.store.path.read_bytes() == before


def test_record_refuses_when_health_fails(site):
    target = _hand_deploy(site)
    site.host.bad_health = {target}
    before = site.store.path.read_bytes()

    assert rd.cmd_record(site.config, sha=target, host=site.host) == 1
    assert site.store.path.read_bytes() == before
    assert _backups(site) == []


@pytest.mark.parametrize("fields", [{"phase": "draining"}, {"pending_sha": "a" * 40}])
def test_record_refuses_while_a_deploy_is_in_flight(site, fields):
    target = _hand_deploy(site)
    site.store.update(**fields)
    before = site.store.path.read_bytes()

    assert rd.cmd_record(site.config, sha=target, host=site.host) == 2
    assert site.store.path.read_bytes() == before
    assert _backups(site) == []


def test_record_dry_run_checks_but_changes_nothing(site):
    target = _hand_deploy(site)
    before = site.store.path.read_bytes()

    assert rd.cmd_record(site.config, sha=target, dry_run=True, host=site.host) == 0
    assert site.store.path.read_bytes() == before
    assert _backups(site) == []
    site.host.bad_health = {target}
    assert rd.cmd_record(site.config, sha=target, dry_run=True, host=site.host) == 1


def _tracked_follower(site, enablement: str) -> None:
    """Put hermes-webui in the unit list and report *enablement* from is-enabled."""
    name = eng.DEFAULT_FOLLOWER_UNIT
    if all(unit.name != name for unit in site.config.units):
        site.config.units = (*site.config.units, eng.Unit(name))
    site.host.listed_units.add(name)
    site.host.enablement[name] = enablement
    site.host.active_units.discard(name)


def _gateway_stops(site) -> list[tuple]:
    return [event for event in site.host.events
            if event[:3] == ("systemctl", "stop", "hermes-gateway.service")]


@pytest.mark.parametrize("enablement", ["masked", "masked-runtime", "disabled", "not-found"])
def test_masked_or_disabled_follower_is_ignored_in_deploy_health(site, enablement):
    _tracked_follower(site, enablement)
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.head() == target
    assert site.store.load().failed_shas == []
    assert site.store.load().deployed_sha == target
    assert len(_gateway_stops(site)) == 1
    assert ("systemctl", "is-enabled", eng.DEFAULT_FOLLOWER_UNIT) in site.host.events


@pytest.mark.parametrize("enablement", ["masked", "disabled"])
def test_masked_or_disabled_follower_is_ignored_in_rollback_health(site, enablement):
    _tracked_follower(site, enablement)
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.bad_health = {target}

    result = _deploy(site, target)

    assert result.outcome == "rolled_back"
    assert site.head() == site.base
    assert "restored" in result.detail
    assert target in site.store.load().failed_shas


def test_required_unit_failure_still_fails_health_and_rolls_back(site):
    _tracked_follower(site, "masked")
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.force_inactive.add("hermes-gateway.service")

    result = _deploy(site, target)

    assert result.outcome == "rollback_failed"
    assert site.head() == site.base
    assert target in site.store.load().failed_shas
    assert len(_gateway_stops(site)) == 2


def test_rollback_that_does_not_move_the_checkout_does_not_claim_it_did(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.bad_health = {target}
    real = site.host.systemctl
    stops = {"n": 0}

    def systemctl(action, unit):
        if action == "stop" and unit.name == "hermes-gateway.service":
            stops["n"] += 1
            if stops["n"] > 1:
                site.host.events.append(("systemctl", action, unit.name))
                return False
        return real(action, unit)

    site.host.systemctl = systemctl
    result = _deploy(site, target)

    assert result.outcome == "rollback_failed"
    assert site.head() == target
    assert "did not move" in result.detail
    assert "restored" not in result.detail
    state = site.store.load()
    assert state.deployed_sha == site.base
    assert state.runtime_sha == site.base
    assert target in state.failed_shas


def test_unit_enablement_reads_is_enabled_without_sudo(tmp_path):
    config = eng.DeployConfig(checkout=tmp_path, home=tmp_path)
    host = eng.Host(config)
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        stdout = "masked\n" if "--user" not in argv else ""
        stderr = "" if stdout else "Failed to get unit file state for hermes-webui.service: No such file or directory"
        return subprocess.CompletedProcess(argv, 1, stdout=stdout, stderr=stderr)

    host.run = run
    assert host.unit_enablement(eng.Unit("hermes-webui.service")) == "masked"
    assert host.unit_enablement(eng.Unit("hermes-webui.service", "user")) == "not-found"
    assert seen[0] == ["/usr/bin/systemctl", "is-enabled", "hermes-webui.service"]
    assert seen[1] == ["/usr/bin/systemctl", "--user", "is-enabled", "hermes-webui.service"]
    assert all("sudo" not in argv for argv in seen)


def test_record_deployed_refuses_on_head_mismatch(site):
    target = _hand_deploy(site)
    _git(site.config.checkout, "reset", "-q", "--hard", site.base)
    site.store.update(failed_shas=[target])
    before = site.store.path.read_bytes()

    assert rd.cmd_record_deployed(site.config, sha=target, host=site.host) == 1

    assert site.store.path.read_bytes() == before
    assert _backups(site) == []
    assert site.head() == site.base


def test_record_deployed_refuses_on_code_sha_mismatch(site):
    target = _hand_deploy(site)
    site.host.running_sha = site.base
    site.store.update(failed_shas=[target], deployed_sha=site.base, runtime_sha=site.base)
    before = site.store.path.read_bytes()

    assert rd.cmd_record_deployed(site.config, sha=target, host=site.host) == 1

    assert site.store.path.read_bytes() == before
    assert _backups(site) == []
    assert not any(event[1] in {"stop", "start", "restart"} for event in site.host.events)


def test_record_deployed_dry_run_writes_nothing(site, capsys):
    target = _hand_deploy(site)
    other = "ab" * 20
    site.store.update(
        deployed_sha=site.base, runtime_sha=site.base, failed_shas=[target, other],
        last_result={"outcome": "rollback_failed", "sha": target, "detail": "claimed restored"},
    )
    before = site.store.path.read_bytes()

    assert rd.cmd_record_deployed(site.config, sha=target, dry_run=True, host=site.host) == 0

    assert site.store.path.read_bytes() == before
    assert _backups(site) == []
    assert site.head() == target
    out = capsys.readouterr().out
    assert f"deployed_sha {site.base} -> {target}" in out
    assert f"runtime_sha {site.base} -> {target}" in out
    assert "failed_shas" in out and target in out and other in out
    assert "last_result cleared" in out
    assert not any(event[1] in {"stop", "start", "restart"} for event in site.host.events)


def test_record_deployed_clears_failed_shas_and_records_the_running_sha(site):
    target = _hand_deploy(site)
    other = "ab" * 20
    site.store.update(
        deployed_sha=site.base, runtime_sha=site.base, reinstall_needed=False,
        failed_shas=[target, other],
        last_result={"outcome": "rollback_failed", "sha": target, "detail": "claimed restored"},
    )
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1

    assert rd.cmd_record_deployed(site.config, sha=target, host=site.host) == 0

    state = site.store.load()
    assert (state.deployed_sha, state.runtime_sha) == (target, target)
    assert state.failed_shas == [other]
    assert state.last_result == {}
    assert site.head() == target
    assert not any(event[1] in {"stop", "start", "restart"} for event in site.host.events)
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0


STRAY_PID = 697694
STRAY_SHA = "69114060" + "a" * 32


def _stray(site, *, code_sha: str, state: str = "degraded", argv=None, pid: int = STRAY_PID) -> dict:
    """A live gateway that is not one of the deploy's units."""
    gateway = {
        "home": str(site.config.home / "profiles" / "utility-agent"),
        "live": True,
        "state": state,
        "active_agents": 0,
        "stale": False,
        "code_sha": code_sha,
        "pid": pid,
        "argv": ["hermes", "gateway", "run", "--idle-exit"] if argv is None else list(argv),
    }
    site.host.extra_gateways.append(gateway)
    return gateway


def _no_stray_signal(site) -> None:
    assert not any(str(STRAY_PID) in str(event) for event in site.host.events)
    signalled = {"stop", "start", "restart", "kill", "drain"}
    assert not any(
        "utility-agent" in str(event) and event[1] in signalled for event in site.host.events
    )


def test_idle_exit_gateway_on_old_sha_does_not_block_record_deployed(site, caplog):
    caplog.set_level(logging.INFO, logger="rpi5-deploy")
    target = _hand_deploy(site)
    _stray(site, code_sha=site.base, state="degraded")
    site.store.update(deployed_sha=site.base, runtime_sha=site.base, failed_shas=[target])
    before = site.store.path.read_bytes()

    assert rd.cmd_record_deployed(site.config, sha=target, dry_run=True, host=site.host) == 0

    assert site.store.path.read_bytes() == before
    assert rd.cmd_record_deployed(site.config, sha=target, host=site.host) == 0
    state = site.store.load()
    assert (state.deployed_sha, state.runtime_sha) == (target, target)
    assert target not in state.failed_shas
    assert not any(event[1] in {"stop", "start", "restart"} for event in site.host.events)
    _no_stray_signal(site)
    assert f"ignoring gateway pid={STRAY_PID} profile=utility-agent reason=idle-exit" in caplog.text


def test_degraded_non_unit_gateway_does_not_fail_health_or_roll_back(site, caplog):
    caplog.set_level(logging.INFO, logger="rpi5-deploy")
    _stray(site, code_sha=STRAY_SHA, state="degraded", argv=["hermes", "gateway", "run"])
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.head() == target
    assert site.store.load().failed_shas == []
    assert site.store.load().deployed_sha == target
    assert len(_gateway_stops(site)) == 1
    _no_stray_signal(site)
    assert f"ignoring gateway pid={STRAY_PID} profile=utility-agent reason=not a managed unit" in caplog.text


def test_drift_ignores_a_stray_gateway(site, caplog):
    caplog.set_level(logging.INFO, logger="rpi5-deploy")
    _stray(site, code_sha=STRAY_SHA, state="degraded")

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0

    assert f"ignoring gateway pid={STRAY_PID} profile=utility-agent reason=idle-exit" in caplog.text
    _no_stray_signal(site)


def test_required_gateway_on_wrong_sha_still_refuses_record_deployed(site, capsys):
    target = _hand_deploy(site)
    _stray(site, code_sha="b" * 40, state="running")
    site.host.running_sha = site.base
    before = site.store.path.read_bytes()

    assert rd.cmd_record_deployed(site.config, sha=target, host=site.host) == 1

    err = capsys.readouterr().err
    assert "utility-agent" not in err
    assert "hermes-gateway.service" in err
    assert site.base in err
    assert site.store.path.read_bytes() == before
    assert not any(event[1] in {"stop", "start", "restart"} for event in site.host.events)
    _no_stray_signal(site)


def test_required_gateway_on_wrong_sha_still_fails_health(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.pin_code_sha = site.base
    _stray(site, code_sha=target, state="running", argv=["hermes", "gateway", "run"])

    result = _deploy(site, target)

    assert result.outcome == "rolled_back"
    assert "restored" in result.detail
    assert site.head() == site.base
    assert target in site.store.load().failed_shas
    _no_stray_signal(site)


def test_degraded_required_gateway_still_fails_health(site):
    site.host.gateway_state = "degraded"
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "rollback_failed"
    assert site.head() == site.base
    assert target in site.store.load().failed_shas
    assert site.store.load().deployed_sha == site.base
    assert len(_gateway_stops(site)) == 2
    assert eng.record_deployed_problems(site.deployer, site.base)


def test_health_record_deployed_and_drift_use_the_same_gateway_set(site, monkeypatch):
    stray = _stray(site, code_sha=STRAY_SHA, state="degraded")
    python = site.deployer._pm_python()
    head = site.head()
    gateways = site.deployer.gateway_set(python)

    assert [home["home"] for home in gateways.managed] == [str(site.config.home)]
    assert [home["pid"] for home in gateways.ignored] == [STRAY_PID]
    assert site.deployer._health_once(python, head) is True
    assert eng.record_deployed_problems(site.deployer, head) == []
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0

    def only_stray(self, _python):
        return eng.GatewaySet(managed=(stray,), ignored=())

    monkeypatch.setattr(eng.Deployer, "gateway_set", only_stray)

    assert site.deployer._health_once(python, head) is False
    assert eng.record_deployed_problems(site.deployer, head)
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1


# The live listener gave up here while hermes-gateway was still shutting down.
_OLD_STOP_WAIT_SECONDS = 7.0
_CLEAN_SHUTDOWN_SECONDS = 17.0


def _hold_gateway_stop(site, *, release_after: Optional[float]) -> dict:
    """``systemctl stop`` returns before the unit is inactive.

    ``release_after`` is how many fake seconds until ``inactive``. None means
    the unit stays ``deactivating`` for the whole wait.
    """
    real = site.host.systemctl
    issued: dict[str, Optional[float]] = {"at": None}
    release_at: dict[str, Optional[float]] = {"at": None}

    def systemctl(action, unit):
        if action == "stop" and unit.name == "hermes-gateway.service":
            site.host.events.append(("systemctl", action, unit.name))
            issued["at"] = site.host.clock
            if release_after is not None:
                release_at["at"] = site.host.clock + release_after
            return False
        return real(action, unit)

    def active_state(unit):
        if unit.name != "hermes-gateway.service":
            if unit.name in site.host.active_units:
                return "active"
            return "inactive"
        entered = site.host.unit_enter_monotonic.get(unit.name, 0.0)
        if issued["at"] is not None and entered > issued["at"]:
            return "active"
        due = release_at["at"]
        if due is not None and site.host.clock >= due:
            site.host.live = False
            site.host.active_units.discard(unit.name)
            return "inactive"
        if issued["at"] is not None:
            return "deactivating"
        return "active" if site.host.live else "inactive"

    site.host.systemctl = systemctl
    site.host.active_state = active_state
    return issued


def test_gateway_verdict_covers_masked_followers_strays_and_a_slow_stop():
    """One verdict: not ours, still changing, or settled. The three old exceptions are this."""
    assert eng.gateway_verdict(follower=True, enablement="masked", active_state="inactive") == "not-ours"
    assert eng.gateway_verdict(follower=True, enablement="disabled", active_state="active") == "not-ours"
    assert eng.gateway_verdict(
        follower=False, enablement="enabled", active_state="active",
        main_pid=1000, process_pid=STRAY_PID, argv=["hermes", "gateway", "run"],
    ) == "not-ours"
    assert eng.gateway_verdict(
        follower=False, enablement="enabled", active_state="active",
        main_pid=1000, process_pid=1000, argv=["hermes", "gateway", "run", "--idle-exit"],
    ) == "not-ours"
    assert eng.gateway_verdict(follower=False, enablement="enabled", active_state="deactivating") == "unsettled"
    assert eng.gateway_verdict(follower=False, enablement="enabled", active_state="inactive") == "stopped"
    assert eng.gateway_verdict(
        follower=False, enablement="enabled", active_state="active",
        main_pid=1000, process_pid=1000, argv=["hermes", "gateway", "run"],
    ) == "serving"


def test_masked_follower_stray_gateway_and_slow_stop_still_deploy(site, monkeypatch):
    """A masked follower, a standalone gateway, and a stop that returns early still deploy.

    The deploy owns a unit only when it starts it, and a process only when it is
    that unit's MainPID. A unit that is still shutting down is not a failure.
    """
    monkeypatch.delenv("RPI5_DEPLOY_STOP_TIMEOUT", raising=False)
    _tracked_follower(site, "masked")
    _stray(site, code_sha=STRAY_SHA, state="degraded", argv=["hermes", "gateway", "run"])
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    issued = _hold_gateway_stop(site, release_after=_CLEAN_SHUTDOWN_SECONDS)

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert result.ok
    assert site.head() == target
    assert site.store.load().failed_shas == []
    assert site.store.load().deployed_sha == target
    assert ("systemctl", "is-enabled", eng.DEFAULT_FOLLOWER_UNIT) in site.host.events
    assert not any(
        event[:3] == ("systemctl", "stop", eng.DEFAULT_FOLLOWER_UNIT) for event in site.host.events
    )
    assert not any(
        event[:3] == ("systemctl", "start", eng.DEFAULT_FOLLOWER_UNIT) for event in site.host.events
    )
    _no_stray_signal(site)
    stop_at = issued["at"]
    started = site.host.unit_enter_monotonic["hermes-gateway.service"]
    assert stop_at is not None
    assert started >= stop_at + _CLEAN_SHUTDOWN_SECONDS
    assert started > stop_at + _OLD_STOP_WAIT_SECONDS


def test_restart_proceeds_when_stop_outlasts_the_old_seven_second_wait(site, monkeypatch):
    """A unit that stops at 17s must deploy. The old ~7s wait aborted and restarted old code."""
    monkeypatch.delenv(eng.STOP_TIMEOUT_ENV, raising=False)
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    issued = _hold_gateway_stop(site, release_after=_CLEAN_SHUTDOWN_SECONDS)

    result = _deploy(site, target)

    assert result.ok
    assert result.outcome == "deployed"
    stop_at = issued["at"]
    started = site.host.unit_enter_monotonic["hermes-gateway.service"]
    assert stop_at is not None
    assert started >= stop_at + _CLEAN_SHUTDOWN_SECONDS
    assert started > stop_at + _OLD_STOP_WAIT_SECONDS
    assert site.head() == target
    state = site.store.load()
    assert (state.deployed_sha, state.runtime_sha) == (target, target)
    assert state.last_result["outcome"] == "deployed"


def test_a_unit_that_never_stops_is_not_restarted_on_the_old_checkout(site, caplog, monkeypatch):
    """Stop timeout records aborted and does not start the old checkout."""
    monkeypatch.delenv(eng.STOP_TIMEOUT_ENV, raising=False)
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    issued = _hold_gateway_stop(site, release_after=None)
    caplog.set_level(logging.ERROR, logger="rpi5-deploy")

    result = _deploy(site, target)

    assert result.outcome == "aborted"
    assert not result.ok
    assert "not started" in result.detail
    assert site.head() == site.base
    assert not any(event[1] == "start" for event in site.host.events)
    state = site.store.load()
    assert state.deployed_sha == site.base
    assert state.runtime_sha == site.base
    assert state.pending_sha is None
    assert state.last_result["outcome"] == "aborted"
    assert state.last_result["sha"] == target
    assert target not in state.failed_shas
    assert any("aborted" in problem for problem in eng.result_problems(state))
    stop_at = issued["at"]
    assert stop_at is not None
    assert site.host.clock >= stop_at + eng.DEFAULT_STOP_TIMEOUT_SECONDS
    assert site.host.clock > stop_at + _OLD_STOP_WAIT_SECONDS
    assert any(
        rec.levelno >= logging.ERROR and "not started" in rec.getMessage()
        for rec in caplog.records
    )


def test_stop_budget_follows_timeout_stop_usec_and_explicit_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv(eng.STOP_TIMEOUT_ENV, raising=False)
    config = eng.DeployConfig(checkout=tmp_path, home=tmp_path)
    host = eng.Host(config)
    shown = {"text": "90s\n"}
    seen: list[list[str]] = []
    timeouts: list = []

    def run(argv, **kwargs):
        seen.append(argv)
        timeouts.append(kwargs.get("timeout"))
        code = 0 if shown["text"] else 1
        return subprocess.CompletedProcess(argv, code, stdout=shown["text"], stderr="")

    host.run = run
    unit = eng.Unit("hermes-gateway.service")
    assert host.stop_budget(unit) == 90 + eng.STOP_TIMEOUT_MARGIN_SECONDS
    assert host.systemctl("stop", unit) is True
    assert any(
        "stop" in argv and kwargs_timeout == 90 + eng.STOP_TIMEOUT_MARGIN_SECONDS
        for argv, kwargs_timeout in zip(seen, timeouts)
    )
    assert seen[0][0] == eng.SYSTEMCTL
    assert "sudo" not in seen[0]
    assert any("TimeoutStopUSec" in arg for arg in seen[0])
    shown["text"] = "10s\n"
    assert host.stop_budget(unit) == eng.DEFAULT_STOP_TIMEOUT_SECONDS
    shown["text"] = "infinity\n"
    assert host.stop_budget(unit) == eng.DEFAULT_STOP_TIMEOUT_SECONDS
    shown["text"] = ""
    assert host.stop_budget(unit) == eng.DEFAULT_STOP_TIMEOUT_SECONDS
    assert eng.parse_timeout_stop_usec("90000000") == 90
    assert eng.parse_timeout_stop_usec("1min 30s") == 90
    assert eng.DEFAULT_STOP_TIMEOUT_SECONDS >= 45
    config.stop_timeout_seconds = 50
    assert host.stop_budget(unit) == 50
    monkeypatch.setenv(eng.STOP_TIMEOUT_ENV, "40")
    config.stop_timeout_seconds = None
    assert eng.configured_stop_timeout(config) == 40
    rd.apply_stop_timeout_override(config, 60)
    assert config.stop_timeout_seconds == 60
    assert eng.configured_stop_timeout(config) == 60
    args = rd.build_parser().parse_args(["serve", "--home", str(tmp_path), "--stop-timeout", "55"])
    assert args.stop_timeout == 55
    with pytest.raises(eng.DeployError):
        rd.apply_stop_timeout_override(config, 0)
    monkeypatch.setenv(eng.STOP_TIMEOUT_ENV, "nope")
    config.stop_timeout_seconds = None
    with pytest.raises(eng.DeployError):
        eng.configured_stop_timeout(config)
