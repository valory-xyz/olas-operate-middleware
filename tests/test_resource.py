# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------
"""Tests for LocalResource and key file integrity."""

import json
import os
import platform
import signal
import subprocess  # nosec
import sys
import typing as t
from pathlib import Path
from time import sleep, time
from unittest.mock import patch

import pytest

from operate.constants import ZERO_ADDRESS
from operate.keys import Key
from operate.operate_types import LedgerType
from operate.resource import N_BACKUPS, backup_paths

from tests.stored_files import forbid_reads, full_disk


def _run_read_write() -> int:
    """Run the read-write script."""
    process = subprocess.Popen(  # pylint: disable=subprocess-run-check # nosec
        args=[
            sys.executable,
            Path(__file__).parent / "rw.py",
        ],
    )
    return process.pid


def _terminate_process(pid: int) -> None:
    """Terminate process in a platform-specific way."""
    if platform.system() == "Windows":
        # Use taskkill on Windows
        subprocess.run(  # pylint: disable=subprocess-run-check # nosec
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        # Use os.kill on Unix-like systems to avoid dependency on the kill binary
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # Process already exited


def test_no_corruption() -> None:
    """Test that the key file is not corrupted during read-write operations."""
    # Create a temporary resource to store the key
    temp_resource = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xkey")
    temp_resource.path = Path("key.json")
    temp_resource.store()
    success = True

    current_time = time()
    while time() - current_time < 5:
        pid = _run_read_write()
        sleep(1)
        _terminate_process(pid)

        # On Windows, wait a bit longer for file handles to be released
        if platform.system() == "Windows":
            sleep(0.5)

        try:
            with open(temp_resource.path) as f:
                final_key = json.load(f)  # this line should not fail for 5 seconds
        except (json.JSONDecodeError, FileNotFoundError, PermissionError):
            break

    # Final validation
    try:
        with open(temp_resource.path) as f:
            final_key = json.load(f)
    except (json.JSONDecodeError, FileNotFoundError, PermissionError):
        success = False

    # Cleanup
    for file in Path(".").glob("key.json*"):
        try:
            file.unlink()
        except (PermissionError, FileNotFoundError):
            # On Windows, files might still be locked
            pass

    assert success, "Key file should not be corrupted after read-write operations"
    assert len(final_key) == 3, "Key should not be empty after 5 seconds"
    assert final_key["address"] == ZERO_ADDRESS, "Key address should match"
    assert final_key["ledger"] == LedgerType.ETHEREUM, "Ledger type should match"
    assert final_key["private_key"] == "0xkey", "Public key should match"


def test_store_raises_when_path_is_none() -> None:
    """Test that store() raises RuntimeError when path is None."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xkey")
    key.path = None  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="Path value not provided"):
        key.store()


def test_store_cleans_up_stale_tmp_file(tmp_path: Path) -> None:
    """Test that store() removes a pre-existing stale .tmp file before writing."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xkey")
    key.path = tmp_path / "key.json"

    # Pre-create a stale tmp file
    tmp_file = tmp_path / ".key.json.tmp"
    tmp_file.write_text("stale content", encoding="utf-8")
    assert tmp_file.exists()

    key.store()

    # After store, the key file should exist with correct content
    assert key.path.exists()
    data = json.loads(key.path.read_text(encoding="utf-8"))
    assert data["address"] == ZERO_ADDRESS

    # The stale tmp file should be gone
    assert not tmp_file.exists()


def test_store_confirmed_replaces_the_file_without_raising(tmp_path: Path) -> None:
    """store_confirmed() raises nothing when the write lands, and the file then holds the resource."""
    path = tmp_path / "key.json"
    old_key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xold")
    old_key.path = path
    old_key.store()
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xkey")
    key.path = path

    key.store_confirmed()

    assert json.loads(path.read_text(encoding="utf-8")) == key.json


def _refuse_replace_of(file: Path) -> t.Callable[[Path, Path], None]:
    """Refuse to replace ``file`` only, as Windows does while it is in use."""
    original = os.replace

    def _replace(source: Path, target: Path) -> None:
        if target == file:
            raise PermissionError("in use")
        original(source, target)

    return _replace


@pytest.mark.parametrize("refused", [True, False])
def test_store_leaves_no_temporary_file(
    tmp_path: Path, refused: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused replace keeps the old content and is logged; a failed write raises."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xold")
    key.path = tmp_path / "key.json"
    key.store()
    before = key.path.read_bytes()
    key.private_key = "0xnew"

    if refused:
        with patch("operate.utils.os.replace", _refuse_replace_of(key.path)):
            key.store()
        assert f"Could not replace {key.path}; it was not saved." in caplog.text
    else:

        def _refuse(path: Path, *_: object, **__: object) -> None:
            path.touch()
            raise PermissionError("denied")

        with (
            patch.object(Path, "write_text", _refuse),
            pytest.raises(PermissionError, match="denied"),
        ):
            key.store()

    assert key.path.read_bytes() == before
    assert not list(tmp_path.glob(".*.tmp"))


def test_store_confirmed_raises_when_the_replace_is_refused(tmp_path: Path) -> None:
    """The caller learns that the file still holds the old content."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xold")
    key.path = tmp_path / "key.json"
    key.store()
    before = key.path.read_bytes()
    key.private_key = "0xnew"
    with (
        patch("operate.utils.os.replace", _refuse_replace_of(key.path)),
        pytest.raises(OSError, match="key.json was not written"),
    ):
        key.store_confirmed()
    assert key.path.read_bytes() == before


def test_store_confirmed_accepts_a_save_without_its_backup(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The data is saved, so only the backup is logged as missing."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xkey")
    key.path = tmp_path / "key.json"
    with patch("operate.resource.shutil.copy2", full_disk):
        key.store_confirmed()
    assert json.loads(key.path.read_text(encoding="utf-8")) == key.json
    assert f"Saved {key.path}, but not its backup." in caplog.text


def _full_disk_halfway(_: Path, target: Path) -> None:
    target.write_text("{", encoding="utf-8")
    full_disk()


@pytest.mark.parametrize("has_newest_backup", [True, False])
def test_failed_backup_copy_leaves_no_partial_backup(
    tmp_path: Path, has_newest_backup: bool
) -> None:
    """A failed copy leaves the backups as they were, and no partial one."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xold")
    key.path = tmp_path / "key.json"
    key.store()
    if not has_newest_backup:
        (tmp_path / "key.json.0.bak").unlink()
    key.private_key = "0xnew"
    with patch("operate.resource.shutil.copy2", _full_disk_halfway):
        key.store_confirmed()
    assert json.loads(key.path.read_text(encoding="utf-8")) == key.json
    backups = {
        path.name: json.loads(path.read_text(encoding="utf-8"))["private_key"]
        for path in tmp_path.iterdir()
        if path != key.path
    }
    assert backups == ({"key.json.0.bak": "0xold"} if has_newest_backup else {})


def _save(key: Key, private_key: str) -> t.List[t.Optional[str]]:
    """Save ``private_key``, and return what each backup holds, newest first."""
    key.private_key = private_key
    key.store_confirmed()
    return [
        (
            json.loads(path.read_text(encoding="utf-8"))["private_key"]
            if path.exists()
            else None
        )
        for path in backup_paths(t.cast(Path, key.path))
    ]


def _key_with_all_backups(tmp_path: Path) -> Key:
    """A key saved with "0x0" to "0x4", so that no backup is missing."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0x0")
    key.path = tmp_path / "key.json"
    for number in range(N_BACKUPS):
        _save(key, f"0x{number}")
    return key


def test_refused_saves_cost_no_backup(tmp_path: Path) -> None:
    """A save that did not replace the file makes no backup of the old content."""
    key = _key_with_all_backups(tmp_path)
    with patch("operate.utils.os.replace", _refuse_replace_of(tmp_path / "key.json")):
        for private_key in ("0x5", "0x6"):
            key.private_key = private_key
            key.store()
    assert _save(key, "0x7") == ["0x7", "0x4", "0x3", "0x2", "0x1"]


def test_failed_backup_copies_cost_no_backup(tmp_path: Path) -> None:
    """However many copies fail, the good backups stay, and the next copy that works is the newest."""
    key = _key_with_all_backups(tmp_path)
    with patch("operate.resource.shutil.copy2", full_disk):
        for private_key in ("0x5", "0x6"):
            assert _save(key, private_key) == ["0x4", "0x3", "0x2", "0x1", "0x0"]
    assert _save(key, "0x7") == ["0x7", "0x4", "0x3", "0x2", "0x1"]


def test_refused_backup_replace_costs_one_backup(tmp_path: Path) -> None:
    """However often it is refused, only the oldest backup is lost, and the next save fills the gap."""
    key = _key_with_all_backups(tmp_path)
    newest = tmp_path / "key.json.0.bak"
    with patch("operate.utils.os.replace", _refuse_replace_of(newest)):
        for private_key in ("0x5", "0x6"):
            assert _save(key, private_key) == [None, "0x4", "0x3", "0x2", "0x1"]
    assert _save(key, "0x7") == ["0x7", "0x6", "0x4", "0x3", "0x2"]


def test_refused_backup_move_costs_one_backup(tmp_path: Path) -> None:
    """However often the newest backup cannot be moved, only the oldest is lost, and the next save fills the gap."""
    key = _key_with_all_backups(tmp_path)
    newest = tmp_path / "key.json.0.bak"
    rename = Path.rename

    def _rename(self: Path, target: Path) -> Path:
        if self == newest:
            raise PermissionError("in use")
        if target.exists():  # Windows never overwrites here.
            raise FileExistsError(target)
        return rename(self, target)

    with patch.object(Path, "rename", _rename):
        for private_key in ("0x5", "0x6", "0x7"):
            assert _save(key, private_key) == ["0x4", None, "0x3", "0x2", "0x1"]
    assert _save(key, "0x8") == ["0x8", "0x4", "0x3", "0x2", "0x1"]


def test_store_confirmed_saves_when_the_old_file_cannot_be_backed_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A missing newest backup, as after a failed one, does not stop the next save."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xold")
    key.path = tmp_path / "key.json"
    with patch("operate.resource.shutil.copy2", full_disk):
        key.store_confirmed()
        key.private_key = "0xnew"
        key.store_confirmed()
    assert json.loads(key.path.read_text(encoding="utf-8")) == key.json
    assert f"Could not back up {key.path} before saving." in caplog.text


def test_store_confirmed_logs_why_the_file_cannot_be_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A save that cannot be confirmed raises, with the reason in the log."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xkey")
    key.path = tmp_path / "key.json"
    forbid_reads(monkeypatch, key.path)
    with pytest.raises(PermissionError):
        key.store_confirmed()
    assert f"Could not read {key.path} back." in caplog.text


@pytest.mark.parametrize("has_old_file", [True, False])
def test_store_confirmed_keeps_the_reason_of_a_failed_write(
    tmp_path: Path, has_old_file: bool
) -> None:
    """The caller sees the full disk, whether or not there was a file before."""
    key = Key(LedgerType.ETHEREUM, ZERO_ADDRESS, "0xold")
    key.path = tmp_path / "key.json"
    if has_old_file:
        key.store()
    key.private_key = "0xnew"
    with (
        patch.object(Path, "write_text", full_disk),
        pytest.raises(OSError, match="No space left"),
    ):
        key.store_confirmed()


def test_annotations_fallback_when_inspect_get_annotations_fails() -> None:
    """Test LocalResource._annotations falls back to __annotations__ when inspect fails."""
    expected = dict(getattr(Key, "__annotations__", {}))
    with patch(
        "operate.resource.inspect.get_annotations",
        side_effect=RuntimeError("boom"),
    ):
        result = Key._annotations()  # pylint: disable=protected-access

    assert result == expected
