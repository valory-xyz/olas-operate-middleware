# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024 Valory AG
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

"""Tests for utils module."""

import errno
import os
import platform
import shutil
import stat
import time
import typing as t
import warnings
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from deepdiff import DeepDiff

import operate.utils as utils
from operate.serialization import BigInt
from operate.utils import (
    concurrent_execute,
    concurrent_execute_async,
    create_backup,
    delete_key_file,
    is_disk_full,
    iter_lines_backwards,
    merge_sum_dicts,
    replace_file_text,
    safe_file_operation,
    secure_copy_private_key,
    subtract_dicts,
    unrecoverable_delete,
)

from tests.stored_files import locked_once


class TestUtils:
    """TestUtils"""

    @pytest.mark.parametrize(
        ("a", "b", "c", "d", "expected_result"),
        [
            ({}, {}, {}, {}, {}),
            (
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {},
                {},
                {},
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
            ),
            (
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {"a1": {"b1": {"c1": 3, "c2": 4}}},
                {},
                {},
                {"a1": {"b1": {"c1": 4, "c2": 6}}},
            ),
            (
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {"a1": {"b1": {"c1": 3, "c3": 4}}},
                {},
                {},
                {"a1": {"b1": {"c1": 4, "c2": 2, "c3": 4}}},
            ),
            (
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {"a1": {"b2": {"c1": 3, "c3": 4}}},
                {},
                {},
                {"a1": {"b1": {"c1": 1, "c2": 2}, "b2": {"c1": 3, "c3": 4}}},
            ),
            (
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {"a1": {"b2": 5}},
                {},
                {},
                {"a1": {"b1": {"c1": 1, "c2": 2}, "b2": 5}},
            ),
            (
                {"a1": {"b2": 5}},
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {},
                {},
                {"a1": {"b1": {"c1": 1, "c2": 2}, "b2": 5}},
            ),
        ],
    )
    def test_merge_sum_dicts(
        self, a: t.Dict, b: t.Dict, c: t.Dict, d: t.Dict, expected_result: t.Dict
    ) -> None:
        """test_merge_sum_dicts"""
        result = merge_sum_dicts(a, b, c, d)
        diff = DeepDiff(result, expected_result)
        if diff:
            print(diff)
        assert not diff, "Test failed."

    @pytest.mark.parametrize(
        ("a", "b", "expected_result"),
        [
            ({}, {}, {}),
            (
                {"a1": {"b1": {"c1": 10, "c2": 20}}},
                {"a1": {"b1": {"c1": 1, "c2": 2}}},
                {"a1": {"b1": {"c1": BigInt(9), "c2": BigInt(18)}}},
            ),
            (
                {"a1": {"b1": {"c1": 5, "c2": 20}}},
                {"a1": {"b1": {"c1": 10, "c2": 0}}},
                {"a1": {"b1": {"c1": BigInt(0), "c2": BigInt(20)}}},
            ),
            (
                {"a1": {"b1": {"c1": 10, "c2": 20}, "b2": {"d1": 5, "d4": 20}}},
                {"a1": {"b1": {"c1": 5, "c2": 0}}},
                {
                    "a1": {
                        "b1": {"c1": BigInt(5), "c2": BigInt(20)},
                        "b2": {"d1": BigInt(5), "d4": BigInt(20)},
                    }
                },
            ),
            (
                {"a1": {"b1": {"c1": 10, "c2": 20}}},
                {"a1": {"b1": {"c1": 1}}},
                {"a1": {"b1": {"c1": BigInt(9), "c2": BigInt(20)}}},
            ),
            (
                {"a1": {"b1": {"c1": 10}}},
                {"a1": {"b1": {"c1": 1, "c2": 20}}},
                {"a1": {"b1": {"c1": BigInt(9), "c2": BigInt(0)}}},
            ),
        ],
    )
    def test_subtract_dicts(
        self, a: t.Dict, b: t.Dict, expected_result: t.Dict
    ) -> None:
        """test_subtract_dicts"""
        result = subtract_dicts(a, b)
        diff = DeepDiff(result, expected_result)
        if diff:
            print(diff)
        assert not diff, "Test failed."


class TestSafeFileOperation:
    """Tests for the safe_file_operation helper."""

    def test_safe_file_operation_success(self) -> None:
        """It should call the operation once when no error occurs."""

        calls = []

        def operation(*args: t.Any, **kwargs: t.Any) -> None:
            calls.append((args, kwargs))

        safe_file_operation(operation, 1, key="value")

        assert calls == [((1,), {"key": "value"})]

    def test_safe_file_operation_retries_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It should retry up to three times on Windows before succeeding."""

        monkeypatch.setattr("operate.utils.platform.system", lambda: "Windows")
        monkeypatch.setattr("operate.utils.time.sleep", lambda _delay: None)

        attempts = {"count": 0}

        def flaky_operation() -> None:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise PermissionError("locked")

        safe_file_operation(flaky_operation)

        assert attempts["count"] == 3

    def test_safe_file_operation_raises_after_retries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It should raise the last error after exhausting retries."""

        monkeypatch.setattr("operate.utils.platform.system", lambda: "Windows")
        monkeypatch.setattr("operate.utils.time.sleep", lambda _delay: None)

        attempts = {"count": 0}

        def failing_operation() -> None:
            attempts["count"] += 1
            raise FileNotFoundError("missing")

        with pytest.raises(FileNotFoundError):
            safe_file_operation(failing_operation)

        assert attempts["count"] == 3


class TestReplaceFile:
    """Tests for replace_file_text and is_disk_full."""

    def test_replace_keeps_permissions(self, tmp_path: Path) -> None:
        """A replaced file keeps its mode, and no temporary file stays."""
        path = tmp_path / "file"
        path.write_text("old")
        path.chmod(0o640)
        replace_file_text(path, "new")
        assert path.read_text() == "new"
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o640
        assert list(tmp_path.iterdir()) == [path]

    @pytest.mark.skipif(os.name == "nt", reason="Links need a permission on Windows")
    def test_stale_link_is_not_written_through(self, tmp_path: Path) -> None:
        """A link left at the temporary file's place keeps its target intact."""
        path = tmp_path / "file"
        target = tmp_path / "target"
        for file in (path, target):
            file.write_text("old")
        (tmp_path / ".file.tmp").symlink_to(target)
        replace_file_text(path, "new")
        assert path.read_text() == "new"
        assert not path.is_symlink()
        assert target.read_text() == "old"

    def test_stopped_write_leaves_the_file_as_it_was(self, tmp_path: Path) -> None:
        """Also when it was no error that stopped it."""
        path = tmp_path / "file"
        path.write_text("old")

        def _stopped(tmp: Path, text: str) -> None:
            tmp.write_text(text[:1])
            raise KeyboardInterrupt

        with (
            patch("operate.utils.write_private_file", _stopped),
            pytest.raises(KeyboardInterrupt),
        ):
            replace_file_text(path, "new")
        assert path.read_text() == "old"
        assert list(tmp_path.iterdir()) == [path]

    @pytest.mark.parametrize(
        ("owner", "operation"), [(os, "replace"), (Path, "unlink")]
    )
    def test_short_windows_lock_does_not_lose_the_write(
        self, tmp_path: Path, owner: t.Any, operation: str
    ) -> None:
        """The replace, and the removal of a stale temporary file, are tried again."""
        path = tmp_path / "file"
        for file in (path, tmp_path / ".file.tmp"):
            file.write_text("old")

        with locked_once(owner, operation) as tries:
            replace_file_text(path, "new")

        assert len(tries) == 2
        assert path.read_text() == "new"
        assert list(tmp_path.iterdir()) == [path]

    def test_is_disk_full(self) -> None:
        """Also for a wrapped error and for the errors copytree collects."""
        cause = OSError(errno.EDQUOT, "Quota exceeded")
        wrapped = RuntimeError("failed")
        wrapped.__cause__ = cause
        assert is_disk_full(wrapped)
        assert is_disk_full(
            shutil.Error([("a", "b", str(OSError(errno.ENOSPC, "No space left")))])
        )
        assert is_disk_full(
            shutil.Error([("a", "b", "[WinError 112] There is not enough space")])
        )
        while_handling = RuntimeError("failed")
        while_handling.__context__ = cause
        assert is_disk_full(while_handling)
        assert not is_disk_full(shutil.Error([("a", "b", "[Errno 13] Denied")]))
        assert not is_disk_full(PermissionError(errno.EACCES, "Denied"))


class TestUnrecoverableDelete:
    """Tests for the unrecoverable_delete helper."""

    def test_unrecoverable_delete_removes_file(self, tmp_path: Path) -> None:
        """It should securely remove an existing file."""

        file_path = tmp_path / "secret.txt"
        file_path.write_bytes(b"initial data")

        unrecoverable_delete(file_path)

        assert not file_path.exists()

    def test_unrecoverable_delete_raises_for_directory(self, tmp_path: Path) -> None:
        """It should raise a ValueError when the path is a directory."""

        directory_path = tmp_path / "nested"
        directory_path.mkdir()

        with pytest.raises(ValueError, match="nested is not a file"):
            unrecoverable_delete(directory_path)

    def test_unrecoverable_delete_ignores_missing_file(self, tmp_path: Path) -> None:
        """It should silently return when the file does not exist."""

        missing_path = tmp_path / "missing.txt"

        # Should not raise
        unrecoverable_delete(missing_path)

        assert not missing_path.exists()

    def test_unrecoverable_delete_overwrites_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It should overwrite file contents before deletion."""

        file_path = tmp_path / "secure.txt"
        original_data = b"top secret"
        file_path.write_bytes(original_data)

        monkeypatch.setattr("operate.utils.os.urandom", lambda size: b"\xaa" * size)

        overwritten_data: t.List[bytes] = []
        original_remove = utils.os.remove

        def monitored_remove(path: t.Union[str, Path]) -> None:
            with open(path, "rb") as file:  # type: ignore[arg-type]
                overwritten_data.append(file.read())
            original_remove(path)

        monkeypatch.setattr("operate.utils.os.remove", monitored_remove)

        unrecoverable_delete(file_path)

        assert not file_path.exists()
        assert overwritten_data
        assert overwritten_data[0] == b"\xaa" * len(original_data)
        assert overwritten_data[0] != original_data


class TestParallelExecute:
    """Tests for the parallel_execute helper."""

    def test_parallel_execute_runs_and_preserves_order(self) -> None:
        """It should return results aligned to funcs/args_list order."""

        def add(a: int, b: int) -> int:
            return a + b

        def double(x: int) -> int:
            return x * 2

        def constant() -> str:
            return "ok"

        assert concurrent_execute(
            (add, (1, 2)),
            (double, (3,)),
            (constant, ()),
        ) == [3, 6, "ok"]

    def test_parallel_execute_propagates_exceptions(self) -> None:
        """It should propagate exceptions when ignore_exceptions is False."""

        def ok() -> str:
            return "ok"

        def boom() -> None:
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            concurrent_execute((ok, ()), (boom, ()))

    def test_parallel_execute_ignores_exceptions_when_enabled(self) -> None:
        """It should return None for failing calls when ignore_exceptions is True."""

        def ok() -> str:
            return "ok"

        def boom() -> None:
            raise RuntimeError("boom")

        result = concurrent_execute(
            (ok, ()), (boom, ()), (ok, ()), ignore_exceptions=True
        )
        assert result == ["ok", None, "ok"]

    def test_parallel_execute_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """It should raise TimeoutError when futures exceed DEFAULT_TIMEOUT."""

        from concurrent.futures import TimeoutError

        monkeypatch.setattr("operate.utils.DEFAULT_TIMEOUT", 0.01)

        def slow() -> None:
            time.sleep(0.05)

        with pytest.raises(TimeoutError):
            concurrent_execute((slow, ()))


class TestCreateBackup:
    """Tests for create_backup function (lines 67, 73)."""

    def test_create_backup_raises_when_path_does_not_exist(
        self, tmp_path: Path
    ) -> None:
        """Test create_backup raises FileNotFoundError when path doesn't exist (line 67)."""
        missing = tmp_path / "nonexistent.txt"
        with pytest.raises(FileNotFoundError):
            create_backup(missing)

    def test_create_backup_file(self, tmp_path: Path) -> None:
        """Test create_backup creates a timestamped copy of a file."""
        source = tmp_path / "data.txt"
        source.write_text("hello", encoding="utf-8")
        backup = create_backup(source)
        assert backup.exists()
        assert backup.read_text(encoding="utf-8") == "hello"
        assert ".bak" in backup.name

    def test_create_backup_directory(self, tmp_path: Path) -> None:
        """Test create_backup uses shutil.copytree for directories (line 73)."""
        source_dir = tmp_path / "mydir"
        source_dir.mkdir()
        (source_dir / "file.txt").write_text("content", encoding="utf-8")
        backup = create_backup(source_dir)
        assert backup.is_dir()
        assert (backup / "file.txt").read_text(encoding="utf-8") == "content"
        assert ".bak" in backup.name


class TestUnrecoverableDeleteErrors:
    """Tests for unrecoverable_delete error-handling branches (lines 164-167)."""

    def test_unrecoverable_delete_handles_permission_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Test PermissionError inside the delete block is caught and printed (lines 164-165)."""
        file_path = tmp_path / "locked.txt"
        file_path.write_bytes(b"data")

        with patch(
            "operate.utils.os.path.getsize", side_effect=PermissionError("denied")
        ):
            unrecoverable_delete(file_path)  # should not raise

        captured = capsys.readouterr()
        assert "Permission denied" in captured.out

    def test_unrecoverable_delete_handles_generic_exception(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Generic Exception inside the delete block is caught and printed (lines 166-167)."""
        file_path = tmp_path / "file.txt"
        file_path.write_bytes(b"data")

        with patch("operate.utils.os.path.getsize", side_effect=RuntimeError("oops")):
            unrecoverable_delete(file_path)  # should not raise

        captured = capsys.readouterr()
        assert "Error during secure deletion" in captured.out


class TestDeleteKeyFile:
    """Tests for delete_key_file."""

    def test_clean_delete_removes_the_file_and_logs_nothing(
        self, tmp_path: Path
    ) -> None:
        """A secure delete that removes the file is not followed by a plain delete or an error."""
        key_file = tmp_path / "key.txt"
        key_file.write_bytes(b"private key")
        log = MagicMock()

        delete_key_file(key_file, log)

        assert not key_file.exists()
        log.error.assert_not_called()

    def test_file_the_secure_delete_leaves_is_removed_plainly(
        self, tmp_path: Path
    ) -> None:
        """A secure delete that leaves the file is logged once, and the plain delete removes it."""
        key_file = tmp_path / "key.txt"
        key_file.write_bytes(b"private key")
        log = MagicMock()

        with patch("operate.utils.unrecoverable_delete"):
            delete_key_file(key_file, log)

        assert not key_file.exists()
        log.error.assert_called_once()
        assert "left it on disk" in log.error.call_args.args[0]


class TestSecureCopyPrivateKey:
    """Tests for secure_copy_private_key."""

    def test_copies_file_and_sets_permissions(self, tmp_path: Path) -> None:
        """Test normal case: file copied and chmod called."""
        src = tmp_path / "key.json"
        src.write_text("secret", encoding="utf-8")
        dst = tmp_path / "key_copy.json"

        mock_chmod = MagicMock()
        with patch.object(Path, "chmod", mock_chmod):
            secure_copy_private_key(src, dst)

        assert dst.read_text(encoding="utf-8") == "secret"
        mock_chmod.assert_called_once_with(0o600)

    def test_falls_back_to_os_chmod(self, tmp_path: Path) -> None:
        """Test fallback to os.chmod when Path.chmod raises PermissionError."""
        src = tmp_path / "key.json"
        src.write_text("secret", encoding="utf-8")
        dst = tmp_path / "key_copy.json"

        with patch.object(Path, "chmod", side_effect=PermissionError("no perms")):
            secure_copy_private_key(src, dst)

        assert dst.exists()

    def test_warns_when_both_chmod_fail(self, tmp_path: Path) -> None:
        """Test warning when both Path.chmod and os.chmod fail."""
        import shutil

        src = tmp_path / "key.json"
        src.write_text("secret", encoding="utf-8")
        dst = tmp_path / "key_copy.json"

        # Use shutil.copyfile (content only, no chmod) to avoid os.chmod in copy2
        with (
            patch("operate.utils.shutil.copy2", side_effect=shutil.copyfile),
            patch.object(Path, "chmod", side_effect=PermissionError("no perms")),
            patch("operate.utils.os.chmod", side_effect=OSError("os failed")),
        ):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                secure_copy_private_key(src, dst)

        assert dst.exists()
        assert any("Cannot set permissions" in str(w.message) for w in caught)


class TestConcurrentExecuteFromEventLoop:
    """Tests for concurrent_execute when called from a running event loop (lines 207-209)."""

    async def test_concurrent_execute_from_running_event_loop(self) -> None:
        """concurrent_execute uses ThreadPoolExecutor when an event loop is already running."""

        def add(a: int, b: int) -> int:
            return a + b

        result = concurrent_execute((add, (1, 2)))
        assert result == [3]


class TestConcurrentExecuteAsyncCallable:
    """Tests for concurrent_execute_async with async callables (line 227)."""

    async def test_concurrent_execute_with_async_callable(self) -> None:
        """Async callables are awaited directly (line 227)."""

        async def async_double(x: int) -> int:
            return x * 2

        result = await concurrent_execute_async((async_double, (5,)))
        assert result == [10]


class TestIterLinesBackwards:
    """Lines come back last first, whole, whatever the block size."""

    @pytest.mark.parametrize("block_size", [1, 2, 3, 5, 7, 64])
    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b"\n",
            b"a",
            b"one\ntwo\nthree",
            b"one\ntwo\nthree\n",
            b"\n\nlonger line here\nx\n\n",
        ],
    )
    def test_matches_lines_reversed(
        self, tmp_path: Path, content: bytes, block_size: int
    ) -> None:
        """Every block size yields the same lines as splitting the whole file."""
        path = tmp_path / "file"
        path.write_bytes(content)
        with open(path, "rb") as file:
            lines = list(iter_lines_backwards(file, block_size))
        assert lines == list(reversed(content.split(b"\n")))

    def test_reads_no_more_than_needed(self, tmp_path: Path) -> None:
        """Stopping after the last line leaves the start of the file unread."""
        path = tmp_path / "file"
        path.write_bytes(b"x" * 1000 + b"\nlast")
        with open(path, "rb") as file:
            bytes_read = []
            read = file.read

            def recording_read(*args: t.Any) -> bytes:
                data = read(*args)
                bytes_read.append(len(data))
                return data

            file.read = recording_read  # type: ignore[method-assign]
            iterator = iter_lines_backwards(file, 8)
            assert next(iterator) == b"last"
            assert sum(bytes_read) <= 8


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX permission bits")
@pytest.mark.parametrize("existing_mode", [None, 0o644, 0o666])
def test_write_private_file_is_owner_only_before_anything_is_written(
    tmp_path: Path, existing_mode: t.Optional[int]
) -> None:
    """The file is 0o600 before its content is written, whether it is new or already existed with looser permissions."""
    path = tmp_path / "key.txt"
    if existing_mode is not None:
        path.write_text("old", encoding="utf-8")
        os.chmod(path, existing_mode)
    modes_at_write: t.List[int] = []
    real_fdopen = os.fdopen

    def _fdopen(fd: int, *args: t.Any, **kwargs: t.Any) -> t.Any:
        modes_at_write.append(stat.S_IMODE(path.stat().st_mode))
        return real_fdopen(fd, *args, **kwargs)

    previous = os.umask(0)
    try:
        with patch("operate.utils.os.fdopen", side_effect=_fdopen):
            utils.write_private_file(path, "secret")
    finally:
        os.umask(previous)

    assert modes_at_write == [0o600]
    assert path.read_text(encoding="utf-8") == "secret"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_private_file_closes_the_descriptor_when_it_cannot_be_opened_as_a_file(
    tmp_path: Path,
) -> None:
    """A failure between opening and wrapping the descriptor still closes it."""
    path = tmp_path / "key.txt"
    with (
        patch("operate.utils.os.fdopen", side_effect=OSError("no fdopen")),
        patch("operate.utils.os.close", wraps=os.close) as close,
        pytest.raises(OSError, match="no fdopen"),
    ):
        utils.write_private_file(path, "secret")

    close.assert_called_once()
