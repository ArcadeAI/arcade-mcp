"""The credentials file holds bearer tokens, so other local users must never
be able to read it, not even for the moment between writing it and setting
its permissions."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from arcade_core.config_model import Config

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


@pytest.fixture
def config_dir(tmp_path: Path) -> Iterator[Path]:
    directory = tmp_path / ".arcade"
    previous_umask = os.umask(0o022)
    try:
        with patch.object(Config, "get_config_dir_path", return_value=directory):
            yield directory
    finally:
        os.umask(previous_umask)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_new_credentials_file_is_owner_only(config_dir: Path) -> None:
    Config(api_key="first-key").save_to_file()

    assert _mode(config_dir / "credentials.yaml") == 0o600


def test_file_is_owner_only_without_relying_on_a_later_chmod(config_dir: Path) -> None:
    with patch.object(Path, "chmod", side_effect=OSError("chmod unavailable")):
        Config(api_key="first-key").save_to_file()

    assert _mode(config_dir / "credentials.yaml") == 0o600


def test_existing_readable_file_is_tightened(config_dir: Path) -> None:
    config_dir.mkdir()
    credentials = config_dir / "credentials.yaml"
    credentials.write_text("cloud: {}\n", encoding="utf-8")
    credentials.chmod(0o644)

    Config(api_key="second-key").save_to_file()

    assert _mode(credentials) == 0o600


def test_handle_opened_on_old_file_does_not_see_new_tokens(config_dir: Path) -> None:
    Config(api_key="first-key").save_to_file()
    credentials = config_dir / "credentials.yaml"

    with credentials.open(encoding="utf-8") as held:
        Config(api_key="second-key").save_to_file()
        held.seek(0)
        seen_through_held_handle = held.read()

    assert "second-key" not in seen_through_held_handle
    assert "second-key" in credentials.read_text(encoding="utf-8")


def test_new_config_directory_is_owner_only(config_dir: Path) -> None:
    Config(api_key="first-key").save_to_file()

    assert _mode(config_dir) == 0o700


def test_failed_save_keeps_previous_file_and_leaves_no_temp_file(config_dir: Path) -> None:
    Config(api_key="first-key").save_to_file()
    credentials = config_dir / "credentials.yaml"

    with (
        patch("arcade_core.config_model.os.replace", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        Config(api_key="second-key").save_to_file()

    assert "first-key" in credentials.read_text(encoding="utf-8")
    assert sorted(p.name for p in config_dir.iterdir()) == ["credentials.yaml"]
