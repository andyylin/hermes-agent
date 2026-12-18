"""Mattermost threaded delivery: resolve thread channel_id before POST /posts."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig

_PERMISSIONS_403 = json.dumps(
    {"id": "api.context.permissions.app_error", "message": "You do not have the appropriate permissions."}
)


def _make_adapter():
    from plugins.platforms.mattermost.adapter import MattermostAdapter

    config = PlatformConfig(
        enabled=True,
        token="test-token",
        extra={"url": "https://mm.example.com"},
    )
    return MattermostAdapter(config)


class TestMattermostThreadChannelLiveAdapter:

    @pytest.mark.asyncio
    async def test_threaded_send_uses_threads_channel_when_chat_id_is_thread_root(self):
        adapter = _make_adapter()
        adapter._reply_mode = "thread"
        adapter._api_get = AsyncMock(
            return_value={"id": "thread_root", "channel_id": "chan_real", "root_id": ""},
        )
        adapter._api_post = AsyncMock(return_value={"id": "new_post"})

        result = await adapter.send(
            "thread_root",
            "cron note",
            metadata={"thread_id": "thread_root", "job_id": "j1"},
        )

        assert result.success is True
        payload = adapter._api_post.call_args[0][1]
        assert payload["channel_id"] == "chan_real"
        assert payload["root_id"] == "thread_root"
        assert payload["props"]["disable_mentions"] is True

    @pytest.mark.asyncio
    async def test_threaded_send_leaves_matching_channel_unchanged(self):
        adapter = _make_adapter()
        adapter._reply_mode = "thread"
        adapter._api_get = AsyncMock(
            return_value={"id": "thread_root", "channel_id": "chan_real", "root_id": ""},
        )
        adapter._api_post = AsyncMock(return_value={"id": "new_post"})

        await adapter.send("chan_real", "hello", reply_to="thread_root")

        payload = adapter._api_post.call_args[0][1]
        assert payload["channel_id"] == "chan_real"
        assert payload["root_id"] == "thread_root"

    @pytest.mark.asyncio
    async def test_threaded_send_retries_once_after_permissions_403(self):
        adapter = _make_adapter()
        adapter._reply_mode = "thread"
        adapter._api_get = AsyncMock(
            return_value={"id": "thread_root", "channel_id": "chan_real", "root_id": ""},
        )
        post_calls = []

        async def fake_post(path, payload):
            post_calls.append(dict(payload))
            if len(post_calls) == 1:
                adapter._last_post_status = 403
                adapter._last_post_error = _PERMISSIONS_403
                return {}
            adapter._last_post_status = 200
            adapter._last_post_error = ""
            return {"id": "reply_ok"}

        adapter._api_post = AsyncMock(side_effect=fake_post)

        result = await adapter.send(
            "thread_root",
            "cron note",
            metadata={"thread_id": "thread_root", "job_id": "j1"},
        )

        assert result.success is True
        assert len(post_calls) == 2
        assert post_calls[0]["channel_id"] == "chan_real"
        assert post_calls[1]["channel_id"] == "chan_real"
        assert post_calls[0]["root_id"] == "thread_root"
        assert post_calls[1]["root_id"] == "thread_root"

    @pytest.mark.asyncio
    async def test_threaded_send_failure_includes_server_error_id(self):
        adapter = _make_adapter()
        adapter._reply_mode = "thread"
        adapter._api_get = AsyncMock(
            return_value={"id": "thread_root", "channel_id": "chan_real", "root_id": ""},
        )

        async def fail_post(path, payload):
            adapter._last_post_status = 403
            adapter._last_post_error = _PERMISSIONS_403
            return {}

        adapter._api_post = AsyncMock(side_effect=fail_post)

        result = await adapter.send(
            "thread_root",
            "cron note",
            metadata={"thread_id": "thread_root", "job_id": "j1"},
        )

        assert result.success is False
        assert "api.context.permissions.app_error" in (result.error or "")


class TestMattermostThreadChannelStandalone:

    @pytest.mark.asyncio
    async def test_standalone_send_resolves_channel_and_disables_mentions(self, monkeypatch):
        from plugins.platforms.mattermost import adapter as mm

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
                return self._text if self._text else json.dumps(self._body_dict or {})

            async def json(self):
                return self._body_dict or {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Session:
            def __init__(self):
                self.post_calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, url, **kwargs):
                assert url.endswith("/api/v4/posts/thread_root")
                return _Resp(
                    200,
                    {"id": "thread_root", "channel_id": "chan_real", "root_id": ""},
                )

            def post(self, url, **kwargs):
                if url.endswith("/api/v4/posts"):
                    self.post_calls += 1
                    captured_posts.append(kwargs.get("json") or {})
                    return _Resp(201, {"id": "standalone_post"})
                raise AssertionError(f"unexpected post url {url}")

        import aiohttp

        monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _Session())

        result = await mm._standalone_send(
            pconfig,
            "thread_root",
            "cron digest",
            thread_id="thread_root",
        )

        assert result["success"] is True
        assert len(captured_posts) == 1
        payload = captured_posts[0]
        assert payload["channel_id"] == "chan_real"
        assert payload["root_id"] == "thread_root"
        assert payload["props"]["disable_mentions"] is True

    @pytest.mark.asyncio
    async def test_standalone_send_retries_post_once_after_permissions_403(self, monkeypatch):
        from plugins.platforms.mattermost import adapter as mm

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
                return self._text if self._text else json.dumps(self._body_dict or {})

            async def json(self):
                return self._body_dict or {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Session:
            def __init__(self):
                self.post_calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, url, **kwargs):
                return _Resp(
                    200,
                    {"id": "thread_root", "channel_id": "chan_real", "root_id": ""},
                )

            def post(self, url, **kwargs):
                if url.endswith("/api/v4/posts"):
                    self.post_calls += 1
                    captured_posts.append(kwargs.get("json") or {})
                    if self.post_calls == 1:
                        return _Resp(403, text=_PERMISSIONS_403)
                    return _Resp(201, {"id": "standalone_post"})
                raise AssertionError(f"unexpected post url {url}")

        import aiohttp

        monkeypatch.setattr(aiohttp, "ClientSession", lambda **_kw: _Session())

        result = await mm._standalone_send(
            pconfig,
            "thread_root",
            "cron digest",
            thread_id="thread_root",
        )

        assert result["success"] is True
        assert len(captured_posts) == 2
        assert all(p["channel_id"] == "chan_real" for p in captured_posts)
        assert all(p["root_id"] == "thread_root" for p in captured_posts)