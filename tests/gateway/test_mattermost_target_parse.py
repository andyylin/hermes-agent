"""Mattermost ``mattermost:<channel>[:<thread>]`` target parsing and delivery.

Cron and send_message used to pass ``channel:thread`` as ``chat_id`` with
``thread_id=None`` because the Mattermost plugin registered no
``parse_target_ref_fn``. Mattermost then 403'd the post.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiohttp
import pytest

from cron.scheduler import _deliver_result
from cron.scheduler_delivery import _resolve_delivery_targets
from gateway.config import Platform, PlatformConfig
from gateway.outbound.targets import resolve_send_target
from gateway.platform_registry import platform_registry
from hermes_cli.plugins import discover_plugins
from plugins.platforms.mattermost.adapter import _parse_target_ref, _standalone_send

_CHANNEL = "ttnn6bawx3gk8eeghm8foozzha"
_THREAD = "t7iz7aw98tdqjywgktexh3ge4a"
_THREAD_REF = f"{_CHANNEL}:{_THREAD}"


@pytest.fixture
def mattermost_plugin():
    discover_plugins()
    entry = platform_registry.get("mattermost")
    assert entry is not None
    assert callable(entry.parse_target_ref_fn)
    return entry


def test_parse_channel_and_thread_ids():
    assert _parse_target_ref(_THREAD_REF) == (_CHANNEL, _THREAD)
    assert _parse_target_ref(f"  {_CHANNEL}:{_THREAD}  ") == (_CHANNEL, _THREAD)


def test_parse_plain_channel_id():
    assert _parse_target_ref(_CHANNEL) == (_CHANNEL, None)
    assert _parse_target_ref(f"  {_CHANNEL}  ") == (_CHANNEL, None)


@pytest.mark.parametrize("raw", [
    "",
    "   ",
    ":",
    f":{_THREAD}",
    f"{_CHANNEL}:",
    f"{_CHANNEL}:   ",
    "a:b:c",
    f"{_CHANNEL}:{_THREAD}:extra",
    f"{_CHANNEL} {_THREAD}",
    f"{_CHANNEL}: {_THREAD} extra",
])
def test_parse_malformed_targets_raise(raw):
    with pytest.raises(ValueError):
        _parse_target_ref(raw)


def test_resolve_send_target_splits_channel_and_thread(mattermost_plugin):
    assert resolve_send_target("mattermost", _THREAD_REF) == (_CHANNEL, _THREAD, None)
    assert resolve_send_target(
        "mattermost", _THREAD_REF, pass_unresolved_references=True
    ) == (_CHANNEL, _THREAD, None)


def test_resolve_send_target_plain_channel(mattermost_plugin):
    assert resolve_send_target("mattermost", _CHANNEL) == (_CHANNEL, None, None)
    assert resolve_send_target(
        "mattermost", _CHANNEL, pass_unresolved_references=True
    ) == (_CHANNEL, None, None)


@pytest.mark.parametrize("raw", ["", "   ", "a:b:c", f"{_CHANNEL}:", f":{_THREAD}"])
def test_resolve_send_target_rejects_malformed(mattermost_plugin, raw):
    chat_id, thread_id, error = resolve_send_target(
        "mattermost", raw, pass_unresolved_references=True
    )
    assert chat_id is None
    assert thread_id is None
    assert error


def test_cron_resolves_mattermost_thread_target(mattermost_plugin):
    targets = _resolve_delivery_targets({
        "id": "j1", "name": "Report", "deliver": f"mattermost:{_THREAD_REF}",
    })
    assert len(targets) == 1
    assert targets[0]["platform"] == "mattermost"
    assert targets[0]["chat_id"] == _CHANNEL
    assert targets[0]["thread_id"] == _THREAD


def test_cron_resolves_plain_mattermost_channel(mattermost_plugin):
    targets = _resolve_delivery_targets({
        "id": "j1", "name": "Report", "deliver": f"mattermost:{_CHANNEL}",
    })
    assert len(targets) == 1
    assert targets[0]["chat_id"] == _CHANNEL
    assert targets[0]["thread_id"] is None


def test_cron_skips_malformed_mattermost_thread_target(mattermost_plugin):
    skipped: list[str] = []
    targets = _resolve_delivery_targets(
        {"id": "j1", "name": "Report", "deliver": "mattermost:a:b:c"},
        skipped=skipped,
    )
    assert targets == []
    assert skipped
    assert "a:b:c" in skipped[0]


def _gateway_config():
    config = MagicMock()
    config.platforms = {Platform.MATTERMOST: PlatformConfig(enabled=True, token="tok", extra={})}
    config.get_home_channel = lambda _platform: None
    config.get_connected_platforms = lambda: [Platform.MATTERMOST]
    return config


def test_cron_standalone_delivery_passes_thread_id(mattermost_plugin, monkeypatch):
    seen = []

    async def sender(pconfig, chat_id, message, *, thread_id=None, **_kw):
        seen.append({"chat_id": chat_id, "thread_id": thread_id, "message": message})
        return {"success": True, "platform": "mattermost", "chat_id": chat_id, "message_id": "m1"}

    monkeypatch.setattr(mattermost_plugin, "standalone_sender_fn", sender)
    with patch("gateway.config.load_gateway_config", return_value=_gateway_config()), \
         patch("cron.scheduler.load_config", return_value={"cron": {"wrap_response": False}}):
        error = _deliver_result(
            {"id": "j1", "name": "Report", "deliver": f"mattermost:{_THREAD_REF}"},
            "the report", adapters=None, loop=None,
        )
    assert error is None
    assert len(seen) == 1
    assert seen[0]["chat_id"] == _CHANNEL
    assert seen[0]["thread_id"] == _THREAD
    assert "the report" in seen[0]["message"]


def test_cron_live_delivery_passes_thread_id(mattermost_plugin):
    loop = MagicMock()
    loop.is_running.return_value = True
    router_calls = []

    def fake_run_coro(coro, _loop):
        future = Future()
        try:
            future.set_result(asyncio.run(coro))
        except BaseException as exc:
            future.set_exception(exc)
        return future

    class _SendResult:
        success = True
        message_id = "m1"

    router = MagicMock()

    async def _deliver_to_platform(target, text, metadata, transport=None):
        router_calls.append({"target": target, "text": text, "metadata": metadata})
        return _SendResult()

    router._deliver_to_platform = _deliver_to_platform
    adapter = MagicMock()

    with patch("gateway.config.load_gateway_config", return_value=_gateway_config()), \
         patch("cron.scheduler.load_config", return_value={"cron": {"wrap_response": False}}), \
         patch("gateway.delivery.DeliveryRouter", return_value=router), \
         patch("asyncio.run_coroutine_threadsafe", side_effect=fake_run_coro):
        error = _deliver_result(
            {"id": "j1", "name": "Report", "deliver": f"mattermost:{_THREAD_REF}"},
            "the report",
            adapters={Platform.MATTERMOST: adapter},
            loop=loop,
        )

    assert error is None
    assert len(router_calls) == 1
    target = router_calls[0]["target"]
    assert target.chat_id == _CHANNEL
    assert target.thread_id == _THREAD
    assert router_calls[0]["metadata"]["thread_id"] == _THREAD


@pytest.mark.asyncio
async def test_standalone_send_uses_thread_id_as_root_id(monkeypatch):
    monkeypatch.setenv("MATTERMOST_URL", "https://mm.example.com")
    monkeypatch.setenv("MATTERMOST_TOKEN", "tok")
    pconfig = SimpleNamespace(token="tok", extra={})
    captured_posts: list[dict] = []

    class _Resp:
        def __init__(self, status, body_dict=None, text=""):
            self.status = status
            self._body_dict = body_dict
            self._text = text

        async def text(self):
            return self._text if self._text else "{}"

        async def json(self):
            return self._body_dict or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, **kwargs):
            assert url.endswith(f"/api/v4/posts/{_THREAD}")
            return _Resp(200, {"id": _THREAD, "channel_id": _CHANNEL, "root_id": ""})

        def post(self, url, **kwargs):
            if url.endswith("/api/v4/posts"):
                captured_posts.append(kwargs.get("json") or {})
                return _Resp(201, {"id": "standalone_post"})
            raise AssertionError(f"unexpected post url {url}")

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _Session())
    result = await _standalone_send(pconfig, _CHANNEL, "cron digest", thread_id=_THREAD)

    assert result["success"] is True
    assert captured_posts[0]["channel_id"] == _CHANNEL
    assert captured_posts[0]["root_id"] == _THREAD
