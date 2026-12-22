"""Hermes-side probes for the rpi5 deploy listener.

``rpi5_deploy.py`` is stdlib-only and runs on the system Python so a broken
release cannot take the deployer down with it. Anything that has to answer
the way Hermes itself answers runs here instead, as a child process of the
committed PM interpreter with ``sys.path`` pointed at one checkout:

- ``idle``: each home's ``gateway_state.json`` through ``gateway.status``
  (PID-reuse guard, heartbeat staleness, ``active_agents``, which already sums
  chat turns, cron jobs, API runs and deferred workers).
- ``homes``: ``hermes_cli.profiles.list_profiles`` for ``$HERMES_HOME`` (default plus named).
- ``drain``: ``gateway.drain_control`` begin/clear-drain, the same marker the
  dashboard's drain-gated restart writes.
- ``stamp``: ``write_source_stamp``, what ``hermes update`` publishes after a pull.
- ``imports``: import the gateway's entry modules from a staged release.
- ``skills-sync``: ``tools.skills_sync.sync_skills`` for ``$HERMES_HOME``.
- ``venv-python``: the interpreter ``pm.environments`` committed for a checkout.
  This one runs on the system Python, before a PM interpreter is known.
- ``preflight``: run through the checkout's own launcher
  (``.hermes/bin/hermes --run-module docs.ops.rpi5_deploy_probe``), so it gets
  the interpreter and dependency environment a restarted gateway gets. Imports
  aiohttp, httpx2 and mcp, then resolves each ``--home``'s Bitwarden secrets the way gateway startup
  does (fresh cache, live ``bws``, stale encrypted cache on a transport
  failure). Reports counts and error kinds, never values.
- ``frontend-status`` / ``frontend-rebuild``: dashboard ``hermes_cli/web_dist``
  and Desktop ``apps/desktop/dist-webapp`` freshness through Hermes's own
  helpers (``_web_ui_build_needed`` / ``_build_web_ui``,
  ``source_product_current`` / ``prepare_webapp_renderer``).

Output is one JSON object on stdout. Nothing here prints a credential.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import sys
from pathlib import Path

# The modules a gateway process imports before it serves a turn.
RELEASE_IMPORTS = ("hermes_cli.main", "gateway.run", "run_agent", "model_tools", "cron.scheduler")
PREFLIGHT_IMPORTS = ("aiohttp", "httpx2", "mcp")


def _emit(payload: dict) -> int:
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload.get("ok", True) else 1


def cmd_idle(args: argparse.Namespace) -> int:
    from gateway.status import (
        parse_active_agents, read_runtime_status, runtime_status_is_stale, runtime_status_pid_is_live,
    )

    homes = []
    for raw in args.home:
        home = Path(raw)
        record = read_runtime_status(home / "gateway_state.json")
        live = runtime_status_pid_is_live(record)
        record = record or {}
        argv = record.get("argv")
        homes.append({
            "home": str(home),
            "live": live,
            "state": record.get("gateway_state"),
            "active_agents": parse_active_agents(record.get("active_agents")),
            "stale": runtime_status_is_stale(record),
            "code_sha": record.get("code_sha"),
            # pid and argv let the listener match a unit's MainPID and spot
            # ``--idle-exit`` without a second process listing.
            "pid": record.get("pid"),
            "argv": argv if isinstance(argv, list) else [],
        })
    return _emit({"ok": True, "homes": homes})


def cmd_homes(args: argparse.Namespace) -> int:
    from hermes_cli.profiles import list_profiles

    return _emit({"ok": True, "homes": [str(p.path) for p in list_profiles(lazy_skill_count=True)]})


def cmd_drain(args: argparse.Namespace) -> int:
    from gateway.drain_control import clear_drain_request, write_drain_request

    for raw in args.home:
        if args.state == "on":
            write_drain_request(principal="rpi5-deploy", suppress_notification=True, home=Path(raw))
        else:
            clear_drain_request(home=Path(raw))
    return _emit({"ok": True})


def migrate_targeted_home(home: Path) -> dict:
    """Migrate one profile home, and no other.

    A deploy of the default profile used to run the fleet update, which stamped
    every sibling (wife, dad, alice, …) from schema 51 to 52 with no backup.
    The deploy names the one home it is allowed to touch. The config file is
    copied aside before any write; a failed migration puts that copy back.
    """
    # Imports stay inside the command: main() puts the checkout on sys.path first,
    # and the system-python venv-python command must load this module without Hermes.
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli.config import check_config_version, get_config_path, get_env_path, migrate_config
    from hermes_cli.post_update import _backup_existing, _restore_backups

    home = Path(home)
    token = set_hermes_home_override(home)
    try:
        current, latest = check_config_version(raise_on_parse_error=True)
        if current >= latest:
            return {"ok": True, "skipped": "up-to-date", "home": str(home)}
        config_path = get_config_path()
        backups = _backup_existing((config_path, get_env_path()))
        if config_path.is_file() and config_path not in backups:
            raise RuntimeError(f"refusing to migrate {home} without a config backup")
        try:
            migrate_config(interactive=False, quiet=True)
        except Exception:
            _restore_backups(backups)
            raise
        after, _latest = check_config_version(raise_on_parse_error=True)
        if after < latest:
            _restore_backups(backups)
            raise RuntimeError(f"migration of {home} left config at {after}, want {latest}")
        return {
            "ok": True, "home": str(home), "from": current, "to": after,
            "backups": [str(path) for path in backups.values()],
        }
    finally:
        reset_hermes_home_override(token)


def cmd_stamp(args: argparse.Namespace) -> int:
    from hermes_cli.source_stamp import write_source_stamp

    stamp = write_source_stamp(Path(args.checkout))
    commit = (stamp or {}).get("commit")
    # No --home: identity only. An already-running listener from the previous
    # release calls stamp with no arguments; requiring a home would fail that call.
    homes = [Path(raw) for raw in (args.home or [])]
    if len(homes) > 1:
        return _emit({"ok": False, "commit": commit, "error": "stamp migrates exactly one profile"})
    if not homes:
        return _emit({"ok": bool(commit), "commit": commit})
    try:
        migrated = migrate_targeted_home(homes[0])
    except Exception as exc:  # health: allow BLE001 -- the deployer rolls back on any stamp failure
        return _emit({"ok": False, "commit": commit, "error": f"{type(exc).__name__}: {exc}"})
    return _emit({"ok": bool(commit) and migrated.get("ok", False), "commit": commit, "migrated": migrated})


def cmd_imports(args: argparse.Namespace) -> int:
    failed = []
    for raw in args.compile:
        try:
            compile(Path(raw).read_bytes(), raw, "exec", dont_inherit=True)
        except (SyntaxError, ValueError, OSError) as exc:
            failed.append(f"{raw}:{type(exc).__name__}")
    for name in RELEASE_IMPORTS:
        try:
            importlib.import_module(name)
        except Exception as exc:  # health: allow BLE001 -- any import failure rejects the release
            failed.append(f"{name}:{type(exc).__name__}")
            continue
        module_file = getattr(sys.modules[name], "__file__", "") or ""
        if not Path(module_file).resolve().is_relative_to(Path(args.checkout).resolve()):
            failed.append(f"{name}:outside-release")
    return _emit({"ok": not failed, "failed": failed})


def cmd_skills_sync(args: argparse.Namespace) -> int:
    from tools.skills_sync import sync_skills

    sync_skills(quiet=True)
    return _emit({"ok": True})


def cmd_venv_python(args: argparse.Namespace) -> int:
    from pm.environments import committed_venv, venv_python

    venv = committed_venv(Path(args.checkout))
    python = venv_python(venv) if venv is not None else None
    ok = python is not None and python.is_file()
    return _emit({"ok": ok, "python": str(python) if ok else None})


def _preflight_import_failures() -> list[str]:
    failed = []
    for name in PREFLIGHT_IMPORTS:
        try:
            importlib.import_module(name)
        except Exception as exc:  # health: allow BLE001 -- any import failure blocks the restart
            failed.append(f"{name}:{type(exc).__name__}")
    return failed


def _bitwarden_status(home: Path) -> dict:
    """One home's Bitwarden resolution through ``apply_all``, the call gateway startup makes."""
    from agent.secret_scope import load_env_file
    from agent.secret_sources.bitwarden import _encrypted_disk_cache_path
    from agent.secret_sources.registry import apply_all
    from hermes_cli.env_loader import _load_secrets_config

    section = (_load_secrets_config(home) or {}).get("bitwarden")
    if not isinstance(section, dict) or section.get("enabled") is not True:
        return {"home": str(home), "ok": True, "bitwarden": "disabled"}
    environ = {**os.environ, **load_env_file(home / ".env"), "HERMES_HOME": str(home)}
    reports = apply_all({"bitwarden": section}, home, environ=environ).sources
    if not reports:
        return {"home": str(home), "ok": False, "bitwarden": "enabled", "kind": "not_registered"}
    result = reports[0].result
    return {
        "home": str(home), "ok": result.ok and bool(result.secrets), "bitwarden": "enabled",
        "secrets": len(result.secrets), "kind": result.error_kind.value if result.error_kind else None,
        "error": (result.error or "")[:200] or None,
        "stale_cache": any("falling back" in warning for warning in result.warnings),
        "encrypted_cache_present": _encrypted_disk_cache_path(home).is_file(),
    }


def cmd_preflight(args: argparse.Namespace) -> int:
    failed = _preflight_import_failures()
    secrets = [_bitwarden_status(Path(raw)) for raw in args.home]
    failed += [f"secrets:{entry['home']}:{entry.get('kind') or 'empty'}" for entry in secrets if not entry["ok"]]
    return _emit({"ok": not failed, "failed": failed, "python": sys.executable, "secrets": secrets})


def _frontend_status(root: Path) -> dict:
    """Whether the dashboard UI and Desktop webapp bundles match this checkout."""
    from hermes_cli.main_web_build import _web_ui_build_needed
    from hermes_cli.source_build import source_product_current
    from hermes_cli.webapp import webapp_bundle_stale, webapp_dist_dir

    web_dir = root / "web"
    web_stale = (web_dir / "package.json").is_file() and _web_ui_build_needed(web_dir)
    dist = webapp_dist_dir(root)
    webapp_script = root / "apps" / "desktop" / "scripts" / "build-webapp.mjs"
    webapp_stale = webapp_script.is_file() and (
        webapp_bundle_stale(dist) or not source_product_current(root, "webapp", dist)
    )
    return {"ok": True, "web_stale": bool(web_stale), "webapp_stale": bool(webapp_stale)}


def cmd_frontend_status(args: argparse.Namespace) -> int:
    return _emit(_frontend_status(Path(args.checkout)))


def cmd_frontend_rebuild(args: argparse.Namespace) -> int:
    """Rebuild stale dashboard and/or webapp bundles with Hermes's own helpers."""
    root = Path(args.checkout)
    products = set(args.product or ("web", "webapp"))
    failed: list[str] = []
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        if "web" in products:
            from hermes_cli.main_web_build import _build_web_ui

            if not _build_web_ui(root / "web", fatal=False):
                failed.append("web")
        if "webapp" in products:
            from hermes_cli.webapp import WebappBuildError, prepare_webapp_renderer

            try:
                prepare_webapp_renderer(root, explicit=True)
            except (WebappBuildError, OSError, RuntimeError):
                failed.append("webapp")
    status = _frontend_status(root)
    status["failed"] = failed
    status["ok"] = not failed and not status["web_stale"] and not status["webapp_stale"]
    log = captured.getvalue().strip()
    if log:
        status["log"] = log[-400:]
    return _emit(status)


COMMANDS = {
    "idle": cmd_idle,
    "homes": cmd_homes,
    "drain": cmd_drain,
    "stamp": cmd_stamp,
    "imports": cmd_imports,
    "skills-sync": cmd_skills_sync,
    "venv-python": cmd_venv_python,
    "preflight": cmd_preflight,
    "frontend-status": cmd_frontend_status,
    "frontend-rebuild": cmd_frontend_rebuild,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--checkout", required=True, help="Hermes tree to import from")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("idle").add_argument("--home", action="append", default=[])
    drain = sub.add_parser("drain")
    drain.add_argument("state", choices=("on", "off"))
    drain.add_argument("--home", action="append", default=[])
    sub.add_parser("imports").add_argument("--compile", action="append", default=[])
    sub.add_parser("preflight").add_argument("--home", action="append", default=[])
    stamp = sub.add_parser("stamp")
    stamp.add_argument("--home", action="append", default=[], help="the one profile this deploy may migrate")
    for name in ("homes", "skills-sync", "venv-python", "frontend-status"):
        sub.add_parser(name)
    rebuild = sub.add_parser("frontend-rebuild")
    rebuild.add_argument("product", nargs="*", choices=("web", "webapp"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sys.path.insert(0, str(Path(args.checkout).resolve()))
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
