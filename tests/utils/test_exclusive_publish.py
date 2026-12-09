"""Windows exclusive publish: a held winner is a lost race, not a new secret."""

from pathlib import Path

import pytest

from utils.files import _exclusive_rename_published


def _deny_rename(_src, _dst) -> None:
    raise PermissionError(13, "Access is denied")


def test_permission_error_on_an_existing_target_keeps_the_winner(tmp_path: Path, monkeypatch) -> None:
    """Access denied on a file that is already there means another writer published it.

    Windows reports that held target as ``PermissionError``, not ``FileExistsError``.
    The loser must not replace the winner and must not raise.
    """
    winner = tmp_path / "secret"
    winner.write_bytes(b"a" * 32)
    pending = tmp_path / "pending"
    pending.write_bytes(b"b" * 32)
    monkeypatch.setattr("utils.files.os.rename", _deny_rename)

    assert _exclusive_rename_published(pending, winner) is False

    assert winner.read_bytes() == b"a" * 32
    assert pending.read_bytes() == b"b" * 32


def test_permission_error_without_a_published_file_propagates(tmp_path: Path, monkeypatch) -> None:
    """Access denied with nothing at the destination is a real denial, not a lost race."""
    missing = tmp_path / "secret"
    pending = tmp_path / "pending"
    pending.write_bytes(b"b" * 32)
    monkeypatch.setattr("utils.files.os.rename", _deny_rename)

    with pytest.raises(PermissionError):
        _exclusive_rename_published(pending, missing)

    assert not missing.exists()
    assert pending.read_bytes() == b"b" * 32


def test_file_exists_is_a_lost_race(tmp_path: Path, monkeypatch) -> None:
    winner = tmp_path / "secret"
    winner.write_bytes(b"a" * 32)
    pending = tmp_path / "pending"
    pending.write_bytes(b"b" * 32)

    def already_there(_src, _dst) -> None:
        raise FileExistsError(17, "File exists")

    monkeypatch.setattr("utils.files.os.rename", already_there)

    assert _exclusive_rename_published(pending, winner) is False
    assert winner.read_bytes() == b"a" * 32
