"""Deploy and drift keep dashboard/webapp bundles and the dashboard runtime SHA current.

Git is real. systemd, frontend freshness, the runtime-SHA drop-in, and the
Hermes-side probe are a fake host.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "docs" / "ops"))

import rpi5_deploy as rd
import rpi5_deploy_engine as eng
import rpi5_deploy_probe as probe

REPOSITORY = "andyylin/hermes-agent"
STALE_PIN = "095be2d6"
DROPIN_TEXT = (
    "[Service]\n"
    "# keep this comment\n"
    "Environment=HERMES_HOME=/home/pi/.hermes\n"
    f"Environment=HERMES_RUNTIME_SHA={STALE_PIN}\n"
    "Environment=FOO=bar\n"
)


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
    """systemd, health, probes, frontend freshness, and the dashboard drop-in."""

    def __init__(self, config: eng.DeployConfig):
        super().__init__(config)
        self.clock = 0.0
        self.live = True
        self.draining = False
        self.running_sha = self.git("rev-parse", "HEAD")
        self.events: list[tuple] = []
        self.listed_units: set[str] = set()
        self.active_units: set[str] = {"hermes-gateway.service"}
        self.enablement: dict[str, str] = {}
        self.force_inactive: set[str] = set()
        self.unit_enter_monotonic: dict[str, float] = {"hermes-gateway.service": 0.0}
        self.gateway_pid = 1000
        self.main_pids = {"hermes-gateway.service": 1000}
        self.web_stale = False
        self.webapp_stale = False
        self.rebuilds: list[tuple[str, ...]] = []
        self.rebuild_ok = True
        self.runtime_sha_pin = self.running_sha
        self.dropin_text = DROPIN_TEXT.replace(STALE_PIN, self.running_sha)
        self.pin_writes: list[str] = []
        self.daemon_reloads = 0
        self.dashboard_active = False
        self.dashboard_restarts = 0

    def probe(self, python, checkout, command, *args, home=None):
        self.events.append(("probe", command, *args))
        if command == "venv-python":
            return {"ok": True, "python": "pm-python"}
        if command == "homes":
            return {"ok": True, "homes": [str(self.config.home)]}
        if command == "idle":
            state = "draining" if self.draining else "running"
            return {"ok": True, "homes": [{
                "home": str(self.config.home), "live": self.live, "state": state,
                "active_agents": 0, "stale": False, "code_sha": self.running_sha,
                "pid": self.gateway_pid, "argv": ["hermes", "gateway", "run"],
            }]}
        if command == "drain":
            self.draining = args[0] == "on"
        return {"ok": True}

    def launcher_probe(self, checkout, command, *args, home=None):
        self.events.append(("launcher", command, *args))
        if command == "frontend-status":
            return {
                "ok": True,
                "web_stale": self.web_stale,
                "webapp_stale": self.webapp_stale,
            }
        if command == "frontend-rebuild":
            wanted = tuple(args) or ("web", "webapp")
            self.rebuilds.append(wanted)
            if not self.rebuild_ok:
                raise eng.DeployError("frontend rebuild failed")
            if "web" in wanted or not args:
                self.web_stale = False
            if "webapp" in wanted or not args:
                self.webapp_stale = False
            return {"ok": True, "web_stale": self.web_stale, "webapp_stale": self.webapp_stale}
        return {"ok": True}

    def systemctl(self, action, unit):
        self.events.append(("systemctl", action, unit.name))
        if action == "stop":
            if unit.name == "hermes-gateway.service":
                self.live = False
            self.active_units.discard(unit.name)
        elif action in {"start", "restart"}:
            self.active_units.add(unit.name)
            self.unit_enter_monotonic[unit.name] = self.clock
            if unit.name == "hermes-gateway.service":
                self.live = True
                self.running_sha = self.git("rev-parse", "HEAD")
            if unit.name == "hermes-dashboard.service" and action == "restart":
                self.dashboard_restarts += 1
                self.dashboard_active = True
        if action == "is-active":
            if unit.name == "hermes-dashboard.service":
                return self.dashboard_active
            if unit.name == "hermes-gateway.service":
                return self.live
            return unit.name in self.active_units
        return True

    def timeout_stop_seconds(self, unit):
        return None

    def active_state(self, unit):
        if unit.name == "hermes-dashboard.service":
            return "active" if self.dashboard_active else "inactive"
        if unit.name == "hermes-gateway.service":
            return "active" if self.live else "inactive"
        return "active" if unit.name in self.active_units else "inactive"

    def unit_enablement(self, unit):
        return self.enablement.get(unit.name, "enabled")

    def unit_listed(self, unit):
        return unit.name in self.listed_units

    def unit_main_pid(self, unit):
        if unit.name == "hermes-gateway.service":
            return self.gateway_pid if self.live else None
        return self.main_pids.get(unit.name)

    def health(self, url):
        return True

    def sleep(self, seconds):
        self.clock += seconds

    def monotonic(self):
        return self.clock

    def frontend_status(self):
        return self.launcher_probe(self.config.checkout, "frontend-status")

    def rebuild_frontends(self, products: tuple[str, ...]):
        return self.launcher_probe(self.config.checkout, "frontend-rebuild", *products)

    def dashboard_runtime_sha(self):
        return eng.parse_dashboard_runtime_sha(self.dropin_text)

    def write_dashboard_runtime_sha(self, sha: str) -> bool:
        self.pin_writes.append(sha)
        self.dropin_text = eng.render_dashboard_runtime_dropin(self.dropin_text, sha)
        self.runtime_sha_pin = sha
        return True

    def daemon_reload(self) -> bool:
        self.daemon_reloads += 1
        self.events.append(("systemctl", "daemon-reload"))
        return True

    def dashboard_is_active(self) -> bool:
        return self.dashboard_active

    def restart_dashboard(self) -> bool:
        if not self.dashboard_active:
            return True
        self.dashboard_restarts += 1
        self.events.append(("systemctl", "restart", "hermes-dashboard.service"))
        return True


@pytest.fixture
def site(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    base = _commit(origin, {
        "gateway/app.py": "VALUE = 1\n", "docs/notes.md": "notes\n",
        "web/package.json": "{}\n",
        "apps/desktop/scripts/build-webapp.mjs": "export {}\n",
    })
    home = tmp_path / "home"
    home.mkdir()
    checkout = home / "hermes-agent"
    _git(tmp_path, "clone", "-q", str(origin), str(checkout))
    config = eng.DeployConfig(
        checkout=checkout, home=home, repository=REPOSITORY, idle_settle_seconds=20,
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


def _deploy(site, sha: str) -> eng.Result:
    assert site.deployer.request(sha)[0] == 202
    return site.deployer.run_pending()


def test_deploy_rebuilds_stale_dashboard_and_webapp(site):
    site.host.web_stale = True
    site.host.webapp_stale = True
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.host.rebuilds, "stale dashboard and webapp bundles must rebuild on deploy"
    rebuilt = {product for call in site.host.rebuilds for product in call}
    assert "web" in rebuilt and "webapp" in rebuilt
    assert site.host.web_stale is False
    assert site.host.webapp_stale is False


def test_deploy_rebuilds_only_the_stale_product(site):
    site.host.web_stale = False
    site.host.webapp_stale = True
    target = _commit(site.origin, {"docs/notes.md": "changed\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    rebuilt = {product for call in site.host.rebuilds for product in call}
    assert rebuilt == {"webapp"}
    assert site.host.webapp_stale is False


def test_deploy_skips_rebuild_when_frontends_are_fresh(site):
    site.host.web_stale = False
    site.host.webapp_stale = False
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.host.rebuilds == []


def test_deploy_updates_runtime_sha_pin_and_daemon_reloads(site):
    site.host.dropin_text = DROPIN_TEXT
    site.host.runtime_sha_pin = STALE_PIN
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.host.runtime_sha_pin == target
    assert f"HERMES_RUNTIME_SHA={target}" in site.host.dropin_text
    assert "Environment=HERMES_HOME=/home/pi/.hermes" in site.host.dropin_text
    assert "Environment=FOO=bar" in site.host.dropin_text
    assert "# keep this comment" in site.host.dropin_text
    assert site.host.daemon_reloads >= 1
    assert site.host.pin_writes == [target]


def test_deploy_runtime_sha_pin_is_idempotent_when_already_current(site):
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})
    site.host.dropin_text = DROPIN_TEXT.replace(STALE_PIN, target)
    site.host.runtime_sha_pin = target

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.host.pin_writes == []
    assert site.host.daemon_reloads == 0
    assert site.host.runtime_sha_pin == target


def test_deploy_restarts_dashboard_when_it_is_active(site):
    site.host.dashboard_active = True
    site.host.dropin_text = DROPIN_TEXT
    site.host.runtime_sha_pin = STALE_PIN
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.host.dashboard_restarts == 1


def test_deploy_does_not_restart_dashboard_when_inactive(site):
    site.host.dashboard_active = False
    site.host.dropin_text = DROPIN_TEXT
    site.host.runtime_sha_pin = STALE_PIN
    target = _commit(site.origin, {"gateway/app.py": "VALUE = 2\n"})

    result = _deploy(site, target)

    assert result.outcome == "deployed"
    assert site.host.dashboard_restarts == 0
    assert ("systemctl", "restart", "hermes-dashboard.service") not in site.host.events
    assert ("systemctl", "start", "hermes-dashboard.service") not in site.host.events


def test_drift_repair_rebuilds_stale_frontends(site):
    site.host.web_stale = True
    site.host.webapp_stale = True

    rd.cmd_drift(site.config, fetch=False, host=site.host)

    assert site.host.rebuilds, "drift repair must rebuild stale frontend/webapp bundles"
    rebuilt = {product for call in site.host.rebuilds for product in call}
    assert "web" in rebuilt and "webapp" in rebuilt
    assert site.host.web_stale is False
    assert site.host.webapp_stale is False


def test_drift_repair_skips_rebuild_when_frontends_are_fresh(site):
    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0
    assert site.host.rebuilds == []


def test_drift_reports_stale_frontends_when_rebuild_fails(site):
    site.host.web_stale = True
    site.host.webapp_stale = True
    site.host.rebuild_ok = False

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1
    report = json.loads((site.config.deploy_dir / "drift.json").read_text(encoding="utf-8"))
    joined = " ".join(report["problems"])
    assert "hermes_cli/web_dist" in joined
    assert "apps/desktop/dist-webapp" in joined


def test_drift_reports_stale_dashboard_runtime_sha_pin(site):
    site.host.dropin_text = DROPIN_TEXT
    site.host.runtime_sha_pin = STALE_PIN
    site.host.write_dashboard_runtime_sha = lambda sha: False  # repair cannot write

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 1
    report = json.loads((site.config.deploy_dir / "drift.json").read_text(encoding="utf-8"))
    joined = " ".join(report["problems"])
    assert "HERMES_RUNTIME_SHA" in joined
    assert STALE_PIN in joined or site.base in joined


def test_drift_is_clean_when_frontends_and_pin_are_current(site):
    site.host.web_stale = False
    site.host.webapp_stale = False
    site.host.runtime_sha_pin = site.base
    site.host.dropin_text = DROPIN_TEXT.replace(STALE_PIN, site.base)

    assert rd.cmd_drift(site.config, fetch=False, host=site.host) == 0
    report = json.loads((site.config.deploy_dir / "drift.json").read_text(encoding="utf-8"))
    assert report["problems"] == []


def test_drift_repair_updates_runtime_sha_pin_and_restarts_active_dashboard(site):
    site.host.dropin_text = DROPIN_TEXT
    site.host.runtime_sha_pin = STALE_PIN
    site.host.dashboard_active = True

    rd.cmd_drift(site.config, fetch=False, host=site.host)

    assert site.host.runtime_sha_pin == site.base
    assert site.host.daemon_reloads >= 1
    assert site.host.dashboard_restarts == 1


def test_drift_repair_does_not_restart_inactive_dashboard(site):
    site.host.dropin_text = DROPIN_TEXT
    site.host.runtime_sha_pin = STALE_PIN
    site.host.dashboard_active = False

    rd.cmd_drift(site.config, fetch=False, host=site.host)

    assert site.host.dashboard_restarts == 0


def test_probe_rebuilds_stale_products_with_hermes_helpers(tmp_path, monkeypatch, capsys):
    checkout = tmp_path / "checkout"
    (checkout / "web").mkdir(parents=True)
    (checkout / "web" / "package.json").write_text("{}\n", encoding="utf-8")
    (checkout / "apps" / "desktop" / "scripts").mkdir(parents=True)
    (checkout / "apps" / "desktop" / "scripts" / "build-webapp.mjs").write_text("export {}\n", encoding="utf-8")
    built: list[str] = []

    monkeypatch.setattr("hermes_cli.main_web_build._web_ui_build_needed", lambda web_dir: "web" not in built)
    monkeypatch.setattr(
        "hermes_cli.main_web_build._build_web_ui",
        lambda web_dir, fatal=False: built.append("web") or True,
    )
    monkeypatch.setattr("hermes_cli.webapp.webapp_bundle_stale", lambda dist: "webapp" not in built)
    monkeypatch.setattr("hermes_cli.source_build.source_product_current", lambda root, product, out: product != "webapp" or "webapp" in built)
    monkeypatch.setattr("hermes_cli.webapp.webapp_dist_dir", lambda root: root / "apps" / "desktop" / "dist-webapp")
    monkeypatch.setattr(
        "hermes_cli.webapp.prepare_webapp_renderer",
        lambda project_root, explicit=False: built.append("webapp") or (project_root / "apps" / "desktop" / "dist-webapp"),
    )

    args = probe.build_parser().parse_args(["--checkout", str(checkout), "frontend-rebuild", "web", "webapp"])
    assert probe.cmd_frontend_rebuild(args) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert built == ["web", "webapp"]
    assert payload["ok"] is True
    assert payload["web_stale"] is False
    assert payload["webapp_stale"] is False


def test_probe_skips_rebuild_when_hermes_helpers_report_fresh(tmp_path, monkeypatch, capsys):
    checkout = tmp_path / "checkout"
    (checkout / "web").mkdir(parents=True)
    (checkout / "web" / "package.json").write_text("{}\n", encoding="utf-8")
    (checkout / "apps" / "desktop" / "scripts").mkdir(parents=True)
    (checkout / "apps" / "desktop" / "scripts" / "build-webapp.mjs").write_text("export {}\n", encoding="utf-8")
    built: list[str] = []

    monkeypatch.setattr("hermes_cli.main_web_build._web_ui_build_needed", lambda web_dir: False)
    monkeypatch.setattr(
        "hermes_cli.main_web_build._build_web_ui",
        lambda web_dir, fatal=False: built.append("web") or True,
    )
    monkeypatch.setattr("hermes_cli.webapp.webapp_bundle_stale", lambda dist: False)
    monkeypatch.setattr("hermes_cli.source_build.source_product_current", lambda root, product, out: True)
    monkeypatch.setattr("hermes_cli.webapp.webapp_dist_dir", lambda root: root / "apps" / "desktop" / "dist-webapp")
    monkeypatch.setattr(
        "hermes_cli.webapp.prepare_webapp_renderer",
        lambda project_root, explicit=False: built.append("webapp"),
    )

    status_args = probe.build_parser().parse_args(["--checkout", str(checkout), "frontend-status"])
    assert probe.cmd_frontend_status(status_args) == 0
    status = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert status["web_stale"] is False and status["webapp_stale"] is False
    assert built == []


def test_host_writes_runtime_sha_dropin_atomically(tmp_path, monkeypatch):
    dropin = tmp_path / "92-canonical-runtime.conf"
    dropin.write_text(DROPIN_TEXT, encoding="utf-8")
    monkeypatch.setattr(eng, "DASHBOARD_DROPIN", dropin)
    config = eng.DeployConfig(checkout=tmp_path, home=tmp_path)
    host = eng.Host(config)
    seen: list[list[str]] = []

    def run(argv, **kwargs):
        seen.append(argv)
        if argv[:3] == ["sudo", "-n", "/usr/bin/install"]:
            Path(argv[-1]).write_text(Path(argv[-2]).read_text(encoding="utf-8"), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    host.run = run
    sha = "d" * 40
    assert host.write_dashboard_runtime_sha(sha) is True
    text = dropin.read_text(encoding="utf-8")
    assert f"HERMES_RUNTIME_SHA={sha}" in text
    assert "Environment=FOO=bar" in text
    assert host.dashboard_runtime_sha() == sha
    assert any(argv[:3] == ["sudo", "-n", "/bin/mkdir"] for argv in seen)
    assert host.write_dashboard_runtime_sha(sha) is True
    assert sum(1 for argv in seen if argv[:3] == ["sudo", "-n", "/usr/bin/install"]) == 1


def test_runtime_sha_dropin_render_preserves_other_lines_and_creates_when_missing():
    updated = eng.render_dashboard_runtime_dropin(DROPIN_TEXT, "a" * 40)
    assert f"Environment=HERMES_RUNTIME_SHA={'a' * 40}" in updated
    assert "Environment=HERMES_HOME=/home/pi/.hermes" in updated
    assert "Environment=FOO=bar" in updated
    assert "# keep this comment" in updated
    created = eng.render_dashboard_runtime_dropin("", "b" * 40)
    assert "[Service]" in created
    assert f"HERMES_RUNTIME_SHA={'b' * 40}" in created
    quoted = eng.render_dashboard_runtime_dropin(
        '[Service]\nEnvironment="HERMES_RUNTIME_SHA=095be2d6"\n', "c" * 40)
    assert "c" * 40 in quoted
    assert eng.parse_dashboard_runtime_sha(updated) == "a" * 40
