"""Inline lesson replies interleave MEDIA attachments with the text they follow.

Regression: a reply like "Example." + picture + "Your turn." + picture used to send all
prose first and dump every image afterward.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, build_session_key


class TestPlanInlineMediaDelivery:
    def test_interleaved_lesson_shape(self, tmp_path):
        a = tmp_path / "a.png"
        b = tmp_path / "b.png"
        body = f"Example.\nMEDIA:{a}\nYour turn.\nMEDIA:{b}"
        steps = BasePlatformAdapter.plan_inline_media_delivery(body)
        assert steps is not None
        assert [(s.text, [p for p, _ in s.media_files]) for s in steps] == [
            ("Example.", []),
            ("", [str(a)]),
            ("Your turn.", []),
            ("", [str(b)]),
        ]

    def test_trailing_media_tags_use_legacy_layout(self, tmp_path):
        a = tmp_path / "a.png"
        b = tmp_path / "b.png"
        body = f"Example.\nMEDIA:{a}\nMEDIA:{b}"
        assert BasePlatformAdapter.plan_inline_media_delivery(body) is None

    def test_extract_media_unchanged_for_trailing_tags(self, tmp_path):
        a = tmp_path / "a.png"
        media, cleaned = BasePlatformAdapter.extract_media(f"Before\nMEDIA:{a}\nAfter")
        assert media == [(str(a), False)]
        assert cleaned == "Before\nAfter"


class _OrderTrackingAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="test"), Platform.TELEGRAM)
        self.delivery_log: list[tuple[str, object]] = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content=None, **kwargs):
        self.delivery_log.append(("text", content))
        return SendResult(success=True, message_id="t1")

    async def send_multiple_images(self, chat_id, images, metadata=None, human_delay=0.0, **kwargs):
        paths = [unquote(item[0].removeprefix("file://")) for item in images]
        self.delivery_log.append(("images", paths))
        return SendResult(success=True, message_id="i1")

    async def get_chat_info(self, chat_id):
        return {"id": chat_id, "type": "dm"}


def _event():
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="c1", chat_type="dm")
    return MessageEvent(text="go", message_type=MessageType.TEXT, source=source, message_id="m1")


@pytest.mark.asyncio
async def test_process_message_background_sends_text_and_images_in_document_order(tmp_path, monkeypatch):
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    a.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 8)
    b.write_bytes(b"\x89PNG\r\n\x1a\n" + b"y" * 8)
    monkeypatch.setattr(
        "gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS",
        (tmp_path,),
    )
    adapter = _OrderTrackingAdapter()
    adapter._message_handler = AsyncMock(
        return_value=f"Example.\nMEDIA:{a}\nYour turn.\nMEDIA:{b}"
    )
    monkeypatch.setattr(
        adapter, "filter_media_delivery_paths",
        lambda files, session_key="": files,
    )

    await adapter._process_message_background(_event(), build_session_key(_event().source))

    assert adapter.delivery_log == [
        ("text", "Example."),
        ("images", [str(a)]),
        ("text", "Your turn."),
        ("images", [str(b)]),
    ]


@pytest.mark.asyncio
async def test_trailing_images_still_send_all_text_before_media(tmp_path, monkeypatch):
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    a.write_bytes(b"\x89PNG\r\n\x1a\n")
    b.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(
        "gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS",
        (tmp_path,),
    )
    adapter = _OrderTrackingAdapter()
    adapter._message_handler = AsyncMock(
        return_value=f"Example.\nMEDIA:{a}\nMEDIA:{b}"
    )
    monkeypatch.setattr(
        adapter, "filter_media_delivery_paths",
        lambda files, session_key="": files,
    )

    await adapter._process_message_background(_event(), build_session_key(_event().source))

    assert adapter.delivery_log == [
        ("text", "Example."),
        ("images", [str(a), str(b)]),
    ]


@pytest.mark.asyncio
async def test_each_text_segment_uses_send_final_ledgered(tmp_path, monkeypatch):
    """A retry must not duplicate the first paragraph or drop the later question."""
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    a.write_bytes(b"\x89PNG\r\n\x1a\n")
    b.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (tmp_path,))
    adapter = _OrderTrackingAdapter()
    adapter._message_handler = AsyncMock(
        return_value=f"Example.\nMEDIA:{a}\nYour turn.\nMEDIA:{b}"
    )
    monkeypatch.setattr(adapter, "filter_media_delivery_paths", lambda files, session_key="": files)
    ledgered = AsyncMock(side_effect=adapter.send_final_ledgered)
    monkeypatch.setattr(adapter, "send_final_ledgered", ledgered)

    await adapter._process_message_background(_event(), build_session_key(_event().source))

    assert [call.args[2] for call in ledgered.await_args_list] == ["Example.", "Your turn."]

@pytest.mark.asyncio
async def test_inline_steps_stage_docker_media_with_the_turn_cleanup(tmp_path, monkeypatch):
    """v1.0.6 replaced ``hand_back_unreadable_media`` with ``stage_docker_media``; the inline
    lesson path must stage too (with the turn's cleanup stack) or Docker attachments are sent
    from paths the sandbox can revoke, and the removed helper raises ImportError mid-turn."""
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    for src in (a, b):
        src.write_bytes(b"\x89PNG\r\n\x1a\n")
        (staged_dir / src.name).write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (tmp_path,))
    cleanups: list = []

    def swap(path: str) -> str:
        return str(staged_dir / path.rsplit("/", 1)[-1]) if path in (str(a), str(b)) else path

    async def fake_stage(media_files, local_files, cleanup):
        cleanups.append(cleanup)
        return [(swap(p), v) for p, v in media_files], [swap(p) for p in local_files]

    monkeypatch.setattr("gateway.platforms.docker_media_paths.stage_docker_media", fake_stage)
    adapter = _OrderTrackingAdapter()
    adapter._message_handler = AsyncMock(return_value=f"Example.\nMEDIA:{a}\nYour turn.\nMEDIA:{b}")
    monkeypatch.setattr(adapter, "filter_media_delivery_paths", lambda files, session_key="": files)

    await adapter._process_message_background(_event(), build_session_key(_event().source))

    assert adapter.delivery_log == [
        ("text", "Example."),
        ("images", [str(staged_dir / "a.png")]),
        ("text", "Your turn."),
        ("images", [str(staged_dir / "b.png")]),
    ]
    assert cleanups and all(c is not None for c in cleanups)
