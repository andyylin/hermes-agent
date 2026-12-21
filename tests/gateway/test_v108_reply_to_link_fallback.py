"""v1.0.8 merge guard: KEEP 7 `reply_to` threading and `owed` de-duplication must
survive alongside upstream's `link_fallback` accounting in image batches."""

from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult


class _LinkFallbackStub(BasePlatformAdapter):
    """Base per-image loop whose native image send is refused and falls back to a link."""

    name = "stub"

    def __init__(self):
        self.calls = []

    async def connect(self, *, is_reconnect: bool = False):
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        return SendResult(success=True, message_id="text")

    async def get_chat_info(self, chat_id):
        return {}

    async def send_image(self, chat_id, image_url, caption=None, reply_to=None, metadata=None, **kwargs):
        self.calls.append(reply_to)
        return SendResult(success=True, message_id="link", link_fallback=True)


@pytest.mark.asyncio
async def test_base_batch_keeps_reply_to_and_reports_link_fallback():
    adapter = _LinkFallbackStub()
    result = await adapter.send_multiple_images(
        "chan", [("https://example.com/a.png", "a")], reply_to="root-1")
    assert adapter.calls == ["root-1"]
    assert result.success is False
    assert result.link_fallback is True


def _mm_adapter():
    from plugins.platforms.mattermost.adapter import MattermostAdapter
    adapter = MattermostAdapter(PlatformConfig(
        enabled=True, token="test-token", extra={"url": "https://mm.example.com"}))
    adapter._reply_mode = "thread"
    return adapter


@pytest.mark.asyncio
async def test_mattermost_refused_remote_image_links_once_and_reports_link_fallback():
    adapter = _mm_adapter()
    adapter._load_batch_image = AsyncMock(return_value=None)
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="link"))
    adapter._post_message = AsyncMock(return_value={"id": "p"})

    result = await adapter.send_multiple_images(
        "chan", [("https://example.com/a.png", "a")], reply_to="root-1")

    adapter.send.assert_awaited_once()  # the link went out once; owed keeps it out of any fallback
    adapter._post_message.assert_not_awaited()
    assert result.success is False
    assert result.link_fallback is True


@pytest.mark.asyncio
async def test_mattermost_failed_post_fallback_keeps_reply_to_and_skips_linked_image(tmp_path):
    img = tmp_path / "tray.png"
    img.write_bytes(b"\x89PNG" + b"\x00" * 8)
    local = f"file://{img}"
    remote = "https://example.com/refused.png"

    adapter = _mm_adapter()

    async def load(image_url, index):
        return None if image_url == remote else (b"\x89PNG", "tray.png", "image/png")

    adapter._load_batch_image = load
    adapter._upload_file = AsyncMock(return_value="file_1")
    adapter._post_message = AsyncMock(return_value={})  # bundled post fails -> per-image fallback
    adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="link"))
    seen = {}

    async def fake_base(chat_id, images, metadata=None, human_delay=0.0, reply_to=None):
        seen["images"] = list(images)
        seen["reply_to"] = reply_to
        return SendResult(success=True, message_id="fb")

    adapter_super = type(adapter).__mro__[1]
    original = adapter_super.send_multiple_images
    adapter_super.send_multiple_images = lambda self, *a, **k: fake_base(*a, **k)
    try:
        result = await adapter.send_multiple_images(
            "chan", [(remote, "r"), (local, "tray")], reply_to="root-1")
    finally:
        adapter_super.send_multiple_images = original

    adapter.send.assert_awaited_once()
    assert seen["images"] == [(local, "tray")]  # refused link not re-sent by the fallback
    assert seen["reply_to"] == "root-1"
    assert result.success is True
    assert result.link_fallback is False
