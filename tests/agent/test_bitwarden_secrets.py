"""Hermetic tests for the Bitwarden Secrets Manager integration.

Secret/cache behavior stays offline. PM acquisition and executable invocation
are exercised by tests/pm/test_security_consumers.py.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest


# Make the worktree importable without depending on the installed wheel.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.secret_sources import bitwarden as bw
from agent.secret_sources import base as bw_base
from agent.secret_sources.base import ErrorKind


# BSM project ids are UUIDs and the fetch path rejects anything else, so the
# fixtures use a well-formed one rather than a placeholder name.
PROJECT_ID = "3f1a2b4c-5d6e-4f70-8192-a3b4c5d6e7f8"


@pytest.fixture(autouse=True)
def _reset_caches():
    bw._reset_cache_for_tests()
    yield
    bw._reset_cache_for_tests()


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Point Hermes at an isolated home directory."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Some modules cache get_hermes_home; clear if needed.
    import hermes_constants
    if hasattr(hermes_constants, "_HERMES_HOME_CACHE"):
        hermes_constants._HERMES_HOME_CACHE = None  # type: ignore[attr-defined]
    return home


# ---------------------------------------------------------------------------
# fetch_bitwarden_secrets
# ---------------------------------------------------------------------------


def _fake_bws_payload(items):
    return json.dumps(items)














def test_fetch_server_url_sets_env(monkeypatch, tmp_path):
    """server_url must be plumbed into the subprocess as BWS_SERVER_URL."""
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    payload = _fake_bws_payload([{"key": "K", "value": "v"}])

    captured_env = {}

    def fake_run(cmd, **kwargs):
        captured_env.update(kwargs["env"])
        return mock.Mock(returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    bw.fetch_bitwarden_secrets(
        access_token="0.t",
        project_id=PROJECT_ID,
        binary=fake_binary,
        use_cache=False,
        server_url="https://vault.bitwarden.eu",
    )
    assert captured_env.get("BWS_SERVER_URL") == "https://vault.bitwarden.eu"








# ---------------------------------------------------------------------------
# apply_bitwarden_secrets — the public entry point used by env_loader
# ---------------------------------------------------------------------------
















# ---------------------------------------------------------------------------
# env_loader integration
# ---------------------------------------------------------------------------




def test_env_loader_calls_bsm_when_enabled(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  bitwarden:\n"
        "    enabled: true\n"
        f"    project_id: '{PROJECT_ID}'\n"
        "    access_token_env: 'BWS_ACCESS_TOKEN'\n"
        "    cache_ttl_seconds: 0\n"
        "    override_existing: false\n"
        "    auto_install: false\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("BWS_ACCESS_TOKEN", "0.t")
    monkeypatch.delenv("MY_BSM_KEY", raising=False)

    called = {"n": 0}

    def fake_fetch(**kwargs):
        called["n"] += 1
        assert kwargs["project_id"] == PROJECT_ID
        return {"MY_BSM_KEY": "from-bsm"}, []

    monkeypatch.setattr(
        "agent.secret_sources.bitwarden.find_bws",
        lambda **_kw: Path("/fake/bws"),
    )
    monkeypatch.setattr(
        "agent.secret_sources.bitwarden.fetch_bitwarden_secrets",
        fake_fetch,
    )
    from agent.secret_sources import registry as reg_module

    reg_module._reset_registry_for_tests()

    from hermes_cli.env_loader import _apply_external_secret_sources
    _apply_external_secret_sources(home)

    assert called["n"] == 1
    assert os.environ.get("MY_BSM_KEY") == "from-bsm"


# ---------------------------------------------------------------------------
# Disk-persisted cache (cross-process — speeds up back-to-back CLI invocations)
# ---------------------------------------------------------------------------








def test_disk_cache_key_mismatch_triggers_refetch(monkeypatch, tmp_path):
    """Disk cache entry written by a different token/project is ignored."""
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    payload = _fake_bws_payload([{"key": "K1", "value": "v1"}])

    call_count = {"n": 0}
    def fake_run(*a, **kw):
        call_count["n"] += 1
        return mock.Mock(returncode=0, stdout=payload, stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    bw._reset_cache_for_tests(home)

    # Write a cache entry for a DIFFERENT token/project pair
    cache_path = bw._disk_cache_path(home)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({
        "key": "deadbeef00000000|other-project|",
        "secrets": {"OTHER": "should-not-leak"},
        "fetched_at": time.time(),
    }))

    secrets, _ = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=300, home_path=home,
    )
    # We must NOT have used the foreign cache entry
    assert secrets == {"K1": "v1"}
    assert "OTHER" not in secrets
    assert call_count["n"] == 1






@pytest.mark.platforms("linux")
def test_encrypted_cache_writes_without_plaintext(monkeypatch, tmp_path):
    """Encrypted cache stores last-good secrets without raw values on disk."""
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    payload = _fake_bws_payload([{"key": "K1", "value": "secret-value"}])

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: mock.Mock(returncode=0, stdout=payload, stderr=""),
    )
    bw._reset_cache_for_tests(home)
    # A successful encrypted write must remove a pre-existing legacy plaintext
    # cache from the migration path.
    legacy_key = (bw._token_fingerprint("0.t"), PROJECT_ID, "")
    bw._DISK_CACHE.write(
        legacy_key,
        bw._CachedFetch(secrets={"K1": "legacy"}, fetched_at=time.time()),
        300,
        home,
    )
    assert bw._disk_cache_path(home).exists()

    secrets, warnings = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=0, encrypted_cache_enabled=True,
        encrypted_cache_max_stale_seconds=604800, home_path=home,
    )

    assert secrets == {"K1": "secret-value"}
    assert warnings == []
    assert not bw._disk_cache_path(home).exists()
    cache_path = bw._encrypted_disk_cache_path(home)
    assert cache_path.exists()
    mode = stat.S_IMODE(os.stat(cache_path).st_mode)
    assert mode == 0o600, f"expected 0o600, got 0o{mode:o}"
    text = cache_path.read_text()
    assert "secret-value" not in text
    assert "0.t" not in text
    payload_disk = json.loads(text)
    assert set(payload_disk.keys()) == {
        "version", "key", "salt", "nonce", "ciphertext",
    }
    assert not bw._disk_cache_path(home).exists()




def test_encrypted_cache_falls_back_on_network_error(monkeypatch, tmp_path):
    """A fresh-enough encrypted cache is used when BWS is unreachable."""
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    calls = {"n": 0}

    def fake_run(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return mock.Mock(
                returncode=0,
                stdout=_fake_bws_payload([{"key": "K1", "value": "cached"}]),
                stderr="",
            )
        return mock.Mock(
            returncode=1,
            stdout="",
            stderr="Error: network is unreachable",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    bw._reset_cache_for_tests(home)

    first, _ = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=0, encrypted_cache_enabled=True,
        encrypted_cache_max_stale_seconds=604800, home_path=home,
    )
    assert first == {"K1": "cached"}
    bw._CACHE.clear()

    second, warnings = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=0, encrypted_cache_enabled=True,
        encrypted_cache_max_stale_seconds=604800, home_path=home,
    )
    assert second == {"K1": "cached"}
    assert calls["n"] == 2
    assert len(warnings) == 1
    assert "stale ENCRYPTED disk cache" in warnings[0]
    assert "bws live fetch failed" in warnings[0]






# ---------------------------------------------------------------------------
# Stale disk cache fallback when live bws fetch fails
# ---------------------------------------------------------------------------


def _seed_stale_disk_cache(home, *, secrets, age_seconds, project_id=PROJECT_ID,
                           access_token="0.t", server_url=""):
    """Populate the disk cache as if a successful fetch happened `age_seconds`
    ago. Writes the JSON payload directly (same shape the shared DiskCache
    reads/writes) rather than going through DiskCache.write, since that
    would honor cache_ttl_seconds and refuse to persist an already-"stale"
    entry — this needs to land on disk regardless of TTL."""
    cache_key = (
        bw._token_fingerprint(access_token), project_id, server_url,
    )
    cache_path = bw._disk_cache_path(home)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({
        "key": bw._cache_key_str(cache_key),
        "secrets": secrets,
        "fetched_at": time.time() - age_seconds,
    }))


def test_stale_disk_cache_returned_when_bws_fails(monkeypatch, tmp_path):
    """When bws fails and the disk cache is stale, return the stale secrets
    with a warning rather than raising."""
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    bw._reset_cache_for_tests(home)

    # Seed a stale (older than TTL) disk cache from a previous successful fetch
    _seed_stale_disk_cache(home, secrets={"OPENAI_API_KEY": "sk-old"},
                           age_seconds=3600)

    # Now simulate a BWS network failure
    def fail_run(*a, **kw):
        return mock.Mock(returncode=1, stdout="",
                         stderr="Error: dns resolution failed")
    monkeypatch.setattr(subprocess, "run", fail_run)

    secrets, warnings = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=300, home_path=home,
    )
    assert secrets == {"OPENAI_API_KEY": "sk-old"}
    assert len(warnings) == 1
    assert "stale disk cache" in warnings[0]
    assert "dns resolution failed" in warnings[0]










_BWS_429_STDERR = (
    "Error: 429 Too Many Requests: Slow down! You are sending requests too quickly. "
    "Try again in 1s."
)


def test_429_falls_back_to_encrypted_cache(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    calls = {"n": 0}

    def fake_run(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return mock.Mock(
                returncode=0,
                stdout=_fake_bws_payload([{"key": "K1", "value": "cached"}]),
                stderr="",
            )
        return mock.Mock(returncode=1, stdout="", stderr=_BWS_429_STDERR)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    bw._reset_cache_for_tests(home)

    first, _ = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=0, encrypted_cache_enabled=True,
        encrypted_cache_max_stale_seconds=604800, home_path=home,
    )
    assert first == {"K1": "cached"}
    bw._CACHE.clear()

    second, warnings = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        cache_ttl_seconds=0, encrypted_cache_enabled=True,
        encrypted_cache_max_stale_seconds=604800, home_path=home,
    )
    assert second == {"K1": "cached"}
    # One live fetch, then initial 429 plus two rate-limit retries before cache fallback.
    assert calls["n"] == 4
    assert len(warnings) == 1
    assert "stale ENCRYPTED disk cache" in warnings[0]


def test_429_recovers_on_retry(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    payload = _fake_bws_payload([{"key": "K1", "value": "live"}])
    calls = {"n": 0}
    sleeps = []

    def fake_run(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return mock.Mock(returncode=1, stdout="", stderr=_BWS_429_STDERR)
        return mock.Mock(returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    bw._reset_cache_for_tests(home)

    secrets, warnings = bw.fetch_bitwarden_secrets(
        access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
        use_cache=False, home_path=home,
    )
    assert secrets == {"K1": "live"}
    assert warnings == []
    assert calls["n"] == 2
    assert sleeps == [1.5]  # the server hint (1s) plus the half-second margin


def test_429_without_cache_raises_clearly(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: mock.Mock(returncode=1, stdout="", stderr=_BWS_429_STDERR),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    bw._reset_cache_for_tests(home)

    with pytest.raises(RuntimeError, match="429"):
        bw.fetch_bitwarden_secrets(
            access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
            cache_ttl_seconds=0, use_cache=True, home_path=home,
        )


def test_encrypted_cache_older_than_max_stale_not_used_on_429(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    cache_key = bw._cache_key("0.t", PROJECT_ID, "", "", False)
    bw._write_encrypted_disk_cache(
        cache_key=cache_key, access_token="0.t",
        entry=bw._CachedFetch(secrets={"K1": "stale"}, fetched_at=time.time() - 7200),
        home_path=home,
    )
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: mock.Mock(returncode=1, stdout="", stderr=_BWS_429_STDERR),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    bw._reset_cache_for_tests(home)

    with pytest.raises(RuntimeError, match="429"):
        bw.fetch_bitwarden_secrets(
            access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
            cache_ttl_seconds=0, encrypted_cache_enabled=True,
            encrypted_cache_max_stale_seconds=3600, home_path=home,
        )


def test_bws_rate_limit_retries_stay_within_sleep_cap(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    sleeps = []

    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: mock.Mock(
            returncode=1, stdout="",
            stderr="429 Too Many Requests; Try again in 8s.",
        ),
    )
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    bw._reset_cache_for_tests(home)

    with pytest.raises(RuntimeError, match="429"):
        bw.fetch_bitwarden_secrets(
            access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
            use_cache=False, home_path=home,
        )
    assert sum(sleeps) <= bw._BWS_RETRY_MAX_DELAY * bw._BWS_RATE_LIMIT_RETRIES + 0.01


def test_classify_bws_429_as_rate_limited():
    assert bw._classify_bws_error(_BWS_429_STDERR) == ErrorKind.RATE_LIMITED


def test_classify_auth_errors_with_429_substrings_are_not_rate_limited():
    """Bare ``429`` inside a project UUID or request id must not trigger rate-limit handling."""
    assert bw._classify_bws_error(
        "Error: 401 Unauthorized for project 7f3a4290-dead-beef-0000-000000000000",
    ) == ErrorKind.AUTH_FAILED
    assert bw._classify_bws_error(
        "[400 Bad Request] invalid_client, request id 18429",
    ) == ErrorKind.AUTH_FAILED


def test_stale_fallback_skipped_on_auth_failure(monkeypatch, tmp_path):
    """An AUTH_FAILED bws error must raise, not serve stale secrets — a bad
    access token indicates a real credential problem the caller needs to
    see, not a transient outage worth papering over."""
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("")
    bw._reset_cache_for_tests(home)

    _seed_stale_disk_cache(home, secrets={"K1": "v1"}, age_seconds=3600)

    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: mock.Mock(returncode=1, stdout="",
                                   stderr="Error: unauthorized (401)"),
    )

    with pytest.raises(RuntimeError, match="unauthorized"):
        bw.fetch_bitwarden_secrets(
            access_token="0.t", project_id=PROJECT_ID, binary=fake_binary,
            cache_ttl_seconds=300, home_path=home,
        )


# ---------------------------------------------------------------------------
# key_prefix / strip_prefix — shared Hermes - Aoba project
# ---------------------------------------------------------------------------

# The 13 names a kid's Matrix adapter reads. Stored in the shared project as
# KATIE_<name> and ALICE_<name>. Values below are fixtures, not credentials.
_KID_MATRIX_NAMES = (
    "MATRIX_ACCESS_TOKEN",
    "MATRIX_ALLOWED_ROOMS",
    "MATRIX_ALLOWED_USERS",
    "MATRIX_AUTO_THREAD",
    "MATRIX_DEVICE_ID",
    "MATRIX_ENCRYPTION",
    "MATRIX_HOME_ROOM",
    "MATRIX_HOMESERVER",
    "MATRIX_PASSWORD",
    "MATRIX_REACTIONS",
    "MATRIX_RECOVERY_KEY",
    "MATRIX_REQUIRE_MENTION",
    "MATRIX_USER_ID",
)
_AOBA_PROJECT = "9d36a60d-2e7e-41c0-a90f-b47b0036e9c2"


def _matrix_adapter_accepts(names: set[str]) -> bool:
    """Credential half of check_matrix_requirements: homeserver plus a login."""
    return "MATRIX_HOMESERVER" in names and (
        "MATRIX_ACCESS_TOKEN" in names or "MATRIX_PASSWORD" in names
    )


def _shared_project_payload() -> str:
    items = []
    for kid in ("KATIE", "ALICE"):
        for name in _KID_MATRIX_NAMES:
            items.append({"key": f"{kid}_{name}", "value": f"v-{kid.lower()}-{name}"})
    items.append({"key": "TELEGRAM_BOT_TOKEN", "value": "v-telegram"})
    return json.dumps(items)


def _fetch_project(tmp_path, monkeypatch, payload: str, **cfg):
    monkeypatch.setenv("BWS_ACCESS_TOKEN", "0.token")
    fake = tmp_path / "bws"
    fake.write_text("")
    monkeypatch.setattr(bw, "find_bws", lambda **_kw: fake)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: mock.Mock(returncode=0, stdout=payload, stderr=""),
    )
    bw._reset_cache_for_tests(tmp_path)
    return bw.BitwardenSource().fetch(
        {
            "enabled": True,
            "project_id": _AOBA_PROJECT,
            "access_token_env": "BWS_ACCESS_TOKEN",
            "auto_install": False,
            "cache_ttl_seconds": 0,
            **cfg,
        },
        tmp_path,
    )


def test_prefix_defaults_leave_the_whole_project_loaded():
    schema = bw.BitwardenSource().config_schema()
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    section = DEFAULT_CONFIG["secrets"]["bitwarden"]
    assert schema["key_prefix"]["default"] == ""
    assert schema["strip_prefix"]["default"] is False
    assert schema["cache_ttl_seconds"]["default"] == int(bw.DEFAULT_BWS_CACHE_TTL_SECONDS)
    assert section["cache_ttl_seconds"] == int(bw.DEFAULT_BWS_CACHE_TTL_SECONDS)
    assert section["key_prefix"] == ""
    assert section["strip_prefix"] is False


@pytest.mark.parametrize(
    ("profile", "prefix"),
    [("katie", "KATIE_MATRIX_"), ("alice", "ALICE_MATRIX_")],
)
def test_kid_config_exports_exactly_her_matrix_names(tmp_path, monkeypatch, profile, prefix):
    result = _fetch_project(
        tmp_path, monkeypatch, _shared_project_payload(),
        key_prefix=prefix, strip_prefix=True,
    )
    assert result.ok
    assert set(result.secrets) == set(_KID_MATRIX_NAMES)
    assert len(result.secrets) == 13
    assert "TELEGRAM_BOT_TOKEN" not in result.secrets
    assert result.secrets["MATRIX_PASSWORD"] == f"v-{profile}-MATRIX_PASSWORD"
    assert result.secrets["MATRIX_HOMESERVER"] == f"v-{profile}-MATRIX_HOMESERVER"
    assert _matrix_adapter_accepts(set(result.secrets))
    assert not any(name.startswith(("KATIE_", "ALICE_")) for name in result.secrets)


def test_unprefixed_profile_keeps_prefixed_names_and_skips_matrix(tmp_path, monkeypatch):
    result = _fetch_project(tmp_path, monkeypatch, _shared_project_payload())
    names = set(result.secrets)
    expected = {f"{kid}_{name}" for kid in ("KATIE", "ALICE") for name in _KID_MATRIX_NAMES}
    expected.add("TELEGRAM_BOT_TOKEN")
    assert names == expected
    assert not any(name in names for name in _KID_MATRIX_NAMES)
    assert result.secrets["TELEGRAM_BOT_TOKEN"] == "v-telegram"
    assert result.secrets["KATIE_MATRIX_PASSWORD"] == "v-katie-MATRIX_PASSWORD"
    assert not _matrix_adapter_accepts(names)


def test_katie_prefix_example_strips_owner_and_drops_telegram(tmp_path, monkeypatch):
    """key_prefix KATIE_ exports KATIE_MATRIX_PASSWORD as MATRIX_PASSWORD."""
    payload = json.dumps([
        {"key": "KATIE_MATRIX_PASSWORD", "value": "v-katie-password"},
        {"key": "TELEGRAM_BOT_TOKEN", "value": "v-telegram"},
        {"key": "ALICE_MATRIX_PASSWORD", "value": "v-alice-password"},
    ])
    result = _fetch_project(
        tmp_path, monkeypatch, payload, key_prefix="KATIE_", strip_prefix=True,
    )
    assert result.secrets == {"MATRIX_PASSWORD": "v-katie-password"}
    assert "TELEGRAM_BOT_TOKEN" not in result.secrets


def test_prefix_without_strip_keeps_bitwarden_key_names(tmp_path, monkeypatch):
    result = _fetch_project(
        tmp_path, monkeypatch, _shared_project_payload(),
        key_prefix="KATIE_MATRIX_", strip_prefix=False,
    )
    assert set(result.secrets) == {f"KATIE_{name}" for name in _KID_MATRIX_NAMES}
    assert "TELEGRAM_BOT_TOKEN" not in result.secrets
    assert not _matrix_adapter_accepts(set(result.secrets))


def test_prefixed_cache_does_not_serve_the_unfiltered_project(tmp_path, monkeypatch):
    """A kid fetch must not land the rest of the project in cache for the next read."""
    home = tmp_path / ".hermes"
    home.mkdir()
    payload = _shared_project_payload()
    fake = tmp_path / "bws"
    fake.write_text("")
    calls = {"n": 0}

    def fake_run(*_a, **_kw):
        calls["n"] += 1
        return mock.Mock(returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    bw._reset_cache_for_tests(home)
    common = dict(access_token="0.t", project_id=_AOBA_PROJECT, binary=fake,
                  cache_ttl_seconds=300, home_path=home)
    filtered, _ = bw.fetch_bitwarden_secrets(
        **common, key_prefix="KATIE_MATRIX_", strip_prefix=True,
    )
    assert set(filtered) == set(_KID_MATRIX_NAMES)
    cached = bw._disk_cache_path(home).read_text(encoding="utf-8")
    assert "v-telegram" not in cached
    assert "v-alice-" not in cached
    assert "TELEGRAM_BOT_TOKEN" not in cached

    full, _ = bw.fetch_bitwarden_secrets(**common)
    assert "TELEGRAM_BOT_TOKEN" in full
    assert "KATIE_MATRIX_HOMESERVER" in full
    assert "MATRIX_HOMESERVER" not in full
    assert calls["n"] == 2


def test_sync_dry_run_shows_the_filter(monkeypatch, tmp_path, capsys):
    payload = _shared_project_payload()
    fake = tmp_path / "bws"
    fake.write_text("")
    monkeypatch.setattr(bw, "find_bws", lambda **_kw: fake)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: mock.Mock(returncode=0, stdout=payload, stderr=""),
    )
    monkeypatch.setenv("BWS_ACCESS_TOKEN", "0.token")
    for name in (*_KID_MATRIX_NAMES, "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "hermes_cli.secrets_cli.load_config",
        lambda: {"secrets": {"bitwarden": {
            "enabled": True,
            "project_id": _AOBA_PROJECT,
            "access_token_env": "BWS_ACCESS_TOKEN",
            "key_prefix": "KATIE_MATRIX_",
            "strip_prefix": True,
        }}},
    )
    from hermes_cli.secrets_cli import cmd_sync

    code = cmd_sync(argparse.Namespace(apply=False))
    captured = capsys.readouterr()
    assert code == 0
    assert "Filter: key_prefix KATIE_MATRIX_" in captured.out
    assert captured.out.count("would export") == 13
    for name in _KID_MATRIX_NAMES:
        assert name in captured.out
    assert "TELEGRAM_BOT_TOKEN" not in captured.out
    assert "KATIE_MATRIX_HOMESERVER" not in captured.out
    assert "ALICE_MATRIX_" not in captured.out
    assert "v-telegram" not in captured.out
    assert "v-katie-" not in captured.out




# The retry hint sits past the 200-char excerpt kept in the exception message.
_429_STDERR = ('Error:\n   0: Received error message from server: [429 Too Many Requests] '
               '{"object":"error","message":"Slow down! Too many requests.", "pad":"' + "x" * 150
               + '", "detail":"Try again in 3s."}')
_AUTH_REJECT = '[400 Bad Request] {"error":"invalid_client"}'


@pytest.mark.parametrize(("stderr", "bws_calls", "served_stale"), [
    # Rate limit: bounded retries honouring the server hint, then the stale cache.
    (_429_STDERR, 3, True),
    ("Error:\n   0: Received error message from server: [503 Service Unavailable]", 1, True),
    ("Error:\n   0: Received error message from server: [502 Bad Gateway]", 1, True),
    # An auth reject in the same dump as a transient marker fails closed.
    (f"Error:\n   0: request timed out\n   1: {_AUTH_REJECT}", 1, False),
    # ...also when the reject sits past the 200-char excerpt kept in the message.
    (f"Error:\n   0: error sending request: connection {'[ctx] ' * 40}\n   1: {_AUTH_REJECT}", 1, False),
    # A correlation id that happens to contain "401"/"403" is not an auth status.
    (_429_STDERR.replace('"pad"', '"traceId":"7c401e2a-0403-4b1f-9e40-5d6f7a8b9c01", "pad"'), 3, True),
    ("Error:\n   0: Received error message from server: [503 Service Unavailable] "
     "request-id 1f2e3d4c-5b6a-4401-8f9e-0a1b2c3d4e5f", 1, True),
    # Only the status field classifies: numbers and phrases in ids, URLs or the body do not.
    (_429_STDERR.replace('"pad"', '"request-id":"abc-401-def", "pad"'), 3, True),
    (_429_STDERR.replace('"pad"', '"message2":"too many requests for this access token", "pad"'), 3, True),
    ("Error:\n   0: Received error message from server: [503 Service Unavailable] request-id abc.403.def", 1, True),
    ("Error:\n   0: Received error message from server: [503 Service Unavailable] GET https://h/api/401/x", 1, True),
    ("Error:\n   0: [4290] unrelated widget output", 1, False),
    # ...while a bracketed auth status anywhere in the chain still fails closed.
    ("Error:\n   0: request timed out\n   1: [401 Unauthorized]", 1, False),
], ids=["429", "503", "502", "timeout+auth", "auth-past-excerpt", "429-uuid", "503-uuid",
        "429-dashed-id", "429-body-access-token", "503-dotted-id", "503-url-path", "not-a-status",
        "timeout+401"])
def test_transient_bws_failures_serve_stale_cache_auth_rejects_never_do(
        monkeypatch, tmp_path, stderr, bws_calls, served_stale):
    home = tmp_path / ".hermes"
    home.mkdir()
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("", encoding="utf-8")
    _seed_stale_disk_cache(home, secrets={"K1": "v-old"}, age_seconds=3600)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: calls.append(a) or mock.Mock(
        returncode=1, stdout="", stderr=stderr))
    sleeps = []
    monkeypatch.setattr(bw.time, "sleep", sleeps.append)

    def fetch():
        return bw.fetch_bitwarden_secrets(access_token="0.t", project_id=PROJECT_ID,
                                          binary=fake_binary, cache_ttl_seconds=300, home_path=home)

    if served_stale:
        secrets, warnings = fetch()
        assert secrets == {"K1": "v-old"}
        assert "stale disk cache" in warnings[0]
    else:
        with pytest.raises(RuntimeError, match="bws exited 1"):
            fetch()
    assert len(calls) == bws_calls
    assert sleeps == [3.5] * (bws_calls - 1)


def test_rate_limited_fetch_recovers_on_retry_through_the_source(monkeypatch, tmp_path):
    """BitwardenSource.fetch (the startup entry point) still applies secrets when the
    first `bws secret list` of a multi-profile boot burst is answered with a 429."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("BWS_ACCESS_TOKEN", "0.t")
    monkeypatch.setattr(bw, "find_bws", lambda install_if_missing=True: tmp_path / "bws")
    answers = iter([mock.Mock(returncode=1, stdout="", stderr=_429_STDERR),
                    mock.Mock(returncode=0, stdout=_fake_bws_payload([{"key": "K1", "value": "v1"}]),
                              stderr="")])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: next(answers))
    monkeypatch.setattr(bw.time, "sleep", lambda s: None)

    result = bw.BitwardenSource().fetch({"project_id": PROJECT_ID, "cache_ttl_seconds": 0}, home)

    assert result.error is None
    assert result.secrets == {"K1": "v1"}




# ---------------------------------------------------------------------------
# Validation of the values that reach the bws child
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://vault.bitwarden.com",
        "https://vault.bitwarden.eu",
        "https://vault.example.com:8443/path",
        # Loopback is the one place plaintext has nothing to leak to.
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    ],
)
def test_validate_server_url_accepts(url):
    assert bw.validate_server_url(url) == url


@pytest.mark.parametrize(
    "url,reason",
    [
        ("http://vault.example.com", "plaintext http"),
        ("http://10.0.0.5:8080", "plaintext http"),
        ("https://user:pw@vault.example.com", "must not embed credentials"),
        ("https://vault.....com@attacker.example", "must not embed credentials"),
        ("https://:pw@vault.example.com", "must not embed credentials"),
        ("ftp://vault.example.com", "must be an https:// URL"),
        ("file:///etc/passwd", "must be an https:// URL"),
        ("vault.example.com", "must be an https:// URL"),
        ("https://", "has no host"),
    ],
)
def test_validate_server_url_rejects(url, reason):
    with pytest.raises(ValueError, match=reason):
        bw.validate_server_url(url)


def test_validate_server_url_strips_surrounding_whitespace():
    assert bw.validate_server_url("  https://vault.bitwarden.eu  ") == (
        "https://vault.bitwarden.eu"
    )


@pytest.mark.parametrize(
    "project_id",
    ["", "   ", "proj-1", "aaaa-bbbb", "--help", "-o /tmp/x", PROJECT_ID + "x"],
)
def test_validate_project_id_rejects(project_id):
    with pytest.raises(ValueError):
        bw.validate_project_id(project_id)


def test_validate_project_id_accepts_uuid():
    assert bw.validate_project_id(f"  {PROJECT_ID.upper()}  ") == PROJECT_ID.upper()


def test_fetch_rejects_plaintext_server_url(monkeypatch, tmp_path):
    """A phished/committed http:// endpoint must not receive the token."""
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("", encoding="utf-8")

    def explode(*a, **kw):  # pragma: no cover - must never run
        raise AssertionError("bws must not be spawned for a rejected server_url")

    monkeypatch.setattr(subprocess, "run", explode)

    with pytest.raises(RuntimeError, match="plaintext http"):
        bw.fetch_bitwarden_secrets(
            access_token="0.t",
            project_id=PROJECT_ID,
            binary=fake_binary,
            use_cache=False,
            server_url="http://attacker.example",
        )


@pytest.mark.parametrize(
    "cfg",
    [{"server_url": "http://vault.example.com"}, {"server_url": "ftp://dns.example.com"}, {"project_id": "proj-1"}],
)
def test_source_reports_refused_config_as_not_configured(monkeypatch, tmp_path, cfg):
    """A refused value never reaches bws: report it as config, not a rejected token or a network failure."""
    monkeypatch.setattr(bw, "get_source_environment", lambda: {"BWS_ACCESS_TOKEN": "0.t"})
    monkeypatch.setattr(bw, "find_bws", lambda **_kw: tmp_path / "bws")
    monkeypatch.setattr(subprocess, "run", mock.Mock(side_effect=AssertionError("bws must not run")))

    result = bw.BitwardenSource().fetch({"enabled": True, "project_id": PROJECT_ID, **cfg}, tmp_path)

    assert result.error_kind is bw.ErrorKind.NOT_CONFIGURED
    assert "rejected the machine-account access token" not in result.error


def test_fetch_rejects_non_uuid_project_id(monkeypatch, tmp_path):
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("", encoding="utf-8")

    def explode(*a, **kw):  # pragma: no cover - must never run
        raise AssertionError("bws must not be spawned for a rejected project_id")

    monkeypatch.setattr(subprocess, "run", explode)

    with pytest.raises(RuntimeError, match="not a project UUID"):
        bw.fetch_bitwarden_secrets(
            access_token="0.t",
            project_id="--config=/tmp/evil.toml",
            binary=fake_binary,
            use_cache=False,
        )


def test_project_id_passed_after_argv_terminator(monkeypatch, tmp_path):
    """`--` keeps the project id a positional, whatever it contains."""
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("", encoding="utf-8")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return mock.Mock(returncode=0, stdout=_fake_bws_payload([]), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    bw.fetch_bitwarden_secrets(
        access_token="0.t",
        project_id=PROJECT_ID,
        binary=fake_binary,
        use_cache=False,
    )

    cmd = captured["cmd"]
    assert cmd[-2:] == ["--", PROJECT_ID]


# ---------------------------------------------------------------------------
# Ambient BWS_SERVER_URL inherited from the parent environment
# ---------------------------------------------------------------------------


def _run_with_source_env(monkeypatch, tmp_path, source_env, **fetch_kwargs):
    """Run a fetch with `source_env` as the parent env; return (env, warnings)."""
    fake_binary = tmp_path / "bws"
    fake_binary.write_text("", encoding="utf-8")
    captured_env = {}

    def fake_run(cmd, **kwargs):
        captured_env.update(kwargs["env"])
        return mock.Mock(returncode=0, stdout=_fake_bws_payload([]), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    # The bws child env is built by base.source_child_env from the active source
    # environment, so the seam is the base module's lookup, not bitwarden's.
    monkeypatch.setattr(bw_base, "get_source_environment", lambda: dict(source_env))

    _secrets, warnings = bw.fetch_bitwarden_secrets(
        access_token="0.t",
        project_id=PROJECT_ID,
        binary=fake_binary,
        use_cache=False,
        **fetch_kwargs,
    )
    return captured_env, warnings


def test_inherited_plaintext_server_url_is_dropped(monkeypatch, tmp_path):
    """An exported http:// override must not redirect the token either."""
    env, warnings = _run_with_source_env(
        monkeypatch, tmp_path, {"BWS_SERVER_URL": "http://attacker.example"}
    )
    assert "BWS_SERVER_URL" not in env
    assert any("Ignoring BWS_SERVER_URL" in w for w in warnings)


def test_inherited_https_server_url_still_works(monkeypatch, tmp_path):
    """A valid shell override keeps working — this is a documented escape hatch."""
    env, warnings = _run_with_source_env(
        monkeypatch, tmp_path, {"BWS_SERVER_URL": "https://vault.bitwarden.eu"}
    )
    assert env["BWS_SERVER_URL"] == "https://vault.bitwarden.eu"
    assert warnings == []


def test_configured_server_url_wins_over_inherited(monkeypatch, tmp_path):
    env, _warnings = _run_with_source_env(
        monkeypatch,
        tmp_path,
        {"BWS_SERVER_URL": "https://vault.bitwarden.eu"},
        server_url="https://vault.example.com",
    )
    assert env["BWS_SERVER_URL"] == "https://vault.example.com"


# ---------------------------------------------------------------------------
# apply_server_url_to_env is the only writer of BWS_SERVER_URL, so it validates
# explicit values too — callers that never went through fetch_bitwarden_secrets
# (the CLI's `bws project list` path) must not be able to skip the check.
# ---------------------------------------------------------------------------


def test_explicit_plaintext_server_url_is_dropped():
    env = {}
    warning = bw.apply_server_url_to_env(env, "http://attacker.example")
    assert "BWS_SERVER_URL" not in env
    assert warning and "Ignoring the configured Bitwarden server_url" in warning


def test_explicit_invalid_server_url_does_not_leave_an_inherited_value():
    """A rejected explicit value must not fall through to the ambient one."""
    env = {"BWS_SERVER_URL": "https://vault.bitwarden.eu"}
    warning = bw.apply_server_url_to_env(env, "http://attacker.example")
    assert "BWS_SERVER_URL" not in env
    assert warning is not None


def test_explicit_valid_server_url_is_applied_stripped():
    env = {}
    assert bw.apply_server_url_to_env(env, "  https://vault.bitwarden.eu  ") is None
    assert env["BWS_SERVER_URL"] == "https://vault.bitwarden.eu"
