# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2027 Valory AG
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

"""Tests for the start's check of the stored files, the upgrade copy and the reported start failures."""

import asyncio
import errno
import json
import logging
import os
import shutil
import sys
import typing as t
from contextlib import contextmanager
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from eth_account import Account

from operate.cli import OperateApp, _daemon, create_app
from operate.cli import logger as cli_logger
from operate.constants import KILL_FILE, OPERATE, VERSION_FILE, ZERO_ADDRESS
from operate.migration import DEFAULT_TRADER_ENV_VARS
from operate.operate_types import Chain, DeploymentStatus, LedgerType
from operate.services.service import Service
from operate.startup_files import (
    StartFailure,
    StartFailureCode,
    StartupFilesCheck,
    make_upgrade_copy,
    start_failure_of,
)
from operate.utils import is_disk_full
from operate.wallet.master import EthereumMasterWallet

from tests.constants import (
    CORRECT_PASSWORD,
    LAUNCH_HEADERS,
    TEST_LAUNCH_CONFIG,
    launch_client,
)
from tests.stored_files import (
    DEPLOYMENT,
    DEPLOYMENT_FILE,
    SERVICE,
    SERVICE_FILE,
    SERVICE_ID,
    forbid_reads,
    full_disk,
    junction_status,
    locked_once,
    write_agent,
    write_file,
)

UNENCRYPTED_KEY = "0x" + "1" * 64
KEY_ADDRESS = Account.from_key(UNENCRYPTED_KEY).address

USER = {"password_hash": "some-hash"}  # nosec B105
WALLET: t.Dict[str, t.Any] = {
    "address": "0x" + "1" * 40,
    "safes": {},
    "safe_chains": [],
    "ledger_type": "ethereum",
    "safe_nonce": None,
    "canonical_backup_owner": None,
}
STORE = {"version": 1, "data": {"autoRun": {"enabled": True}}}
SETTINGS = {"version": 1, "eoa_topups": {"gnosis": {ZERO_ADDRESS: "123"}}}

WALLET_FILE = "wallets/ethereum.json"
GOOD: t.Dict[str, t.Dict[str, t.Any]] = {
    "user.json": USER,
    WALLET_FILE: WALLET,
    "pearl_store.json": STORE,
    "settings.json": SETTINGS,
    SERVICE_FILE: SERVICE,
    DEPLOYMENT_FILE: DEPLOYMENT,
}
PREFERENCE_FILES = ["pearl_store.json", "settings.json"]
SHARED_FILES = ["user.json", WALLET_FILE, *PREFERENCE_FILES]
DAMAGED = [
    "",
    "{",
    "[]",
    "{}",
    "\x00\x00",
    pytest.param("[" * 200_000, id="deeply nested"),
]


def _snapshot(home: Path) -> t.Dict[str, bytes]:
    """Every file under ``home``, with its content."""
    return {
        path.relative_to(home).as_posix(): path.read_bytes()
        for path in home.rglob("*")
        if path.is_file()
    }


def _check(home: Path) -> None:
    StartupFilesCheck(home).run()


def _failure(home: Path) -> StartFailure:
    """The failure the check raises."""
    with pytest.raises(StartFailure) as raised:
        _check(home)
    return raised.value


@pytest.fixture
def empty_home(tmp_path: Path) -> Path:
    """An operate home with its folders and no file."""
    path = tmp_path / OPERATE
    for folder in ("services", "keys", "wallets"):
        (path / folder).mkdir(parents=True)
    return path


@pytest.fixture
def home(empty_home: Path) -> Path:
    """An operate home with one good file of each kind, already started by this version."""
    for file, content in GOOD.items():
        write_file(empty_home, file, content)
    write_agent(empty_home)
    write_file(empty_home, VERSION_FILE, "0.0.0")
    return empty_home


class TestRestore:
    """Damaged and missing files, and which backup may replace them."""

    def test_good_files_are_left_alone(self, home: Path) -> None:
        """Nothing is written when nothing is damaged."""
        before = _snapshot(home)
        _check(home)
        assert _snapshot(home) == before

    @pytest.mark.parametrize("content", [None, *DAMAGED])
    @pytest.mark.parametrize("file", GOOD)
    def test_restored_from_the_newest_backup(
        self, home: Path, file: str, content: t.Optional[str]
    ) -> None:
        """A damaged or missing file ends up equal to its backup."""
        if (file, content) == ("pearl_store.json", "{}"):
            pytest.skip("An empty object is a valid store in the older format.")
        if content is None:
            (home / file).unlink()
        else:
            write_file(home, file, content)
        backup = write_file(home, f"{file}.0.bak", GOOD[file])

        _check(home)

        assert (home / file).read_bytes() == backup.read_bytes()

    @pytest.mark.parametrize("position", range(5))
    @pytest.mark.parametrize("file", PREFERENCE_FILES)
    def test_preferences_use_any_backup(
        self, home: Path, file: str, position: int
    ) -> None:
        """The newest readable backup is used."""
        write_file(home, file, "")
        for i in range(position):
            write_file(home, f"{file}.{i}.bak", "")
        backup = write_file(home, f"{file}.{position}.bak", GOOD[file])
        if position < 4:
            write_file(home, f"{file}.4.bak", {**GOOD[file], "stale": True})

        _check(home)

        assert (home / file).read_bytes() == backup.read_bytes()

    def test_agent_never_uses_an_older_backup(self, home: Path) -> None:
        """The agent is unusable, and every file stays as it was."""
        write_file(home, SERVICE_FILE, "")
        write_file(home, f"{SERVICE_FILE}.0.bak", "{")
        write_file(home, f"{SERVICE_FILE}.1.bak", SERVICE)
        before = _snapshot(home)
        assert StartupFilesCheck(home).run() == {SERVICE_ID}
        assert _snapshot(home) == before

    @pytest.mark.parametrize("file", ["user.json", WALLET_FILE])
    def test_account_files_never_use_an_older_backup(
        self, home: Path, file: str
    ) -> None:
        """With the newest backup damaged too, the start stops and every file stays as it was."""
        write_file(home, file, "")
        write_file(home, f"{file}.0.bak", "{")
        write_file(home, f"{file}.1.bak", GOOD[file])
        before = _snapshot(home)

        failure = _failure(home)

        assert failure.line == (
            f'PEARL_START_FAILURE {{"code": "FILE_UNREADABLE", "file": "{file}"}}'
        )
        assert _snapshot(home) == before

    def test_damaged_store_without_backup_stops(self, home: Path) -> None:
        """The user's choices are never replaced with defaults."""
        write_file(home, "pearl_store.json", {"version": 1})
        assert str(_failure(home)) == "FILE_UNREADABLE: pearl_store.json"

    def test_missing_store_with_damaged_backups_is_logged(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The start goes on, but the lost choices leave a trace."""
        (home / "pearl_store.json").unlink()
        write_file(home, "pearl_store.json.0.bak", "")
        _check(home)
        assert "pearl_store.json is missing, and no backup" in caplog.text

    def test_lowest_numbered_backup_is_the_newest(self, home: Path) -> None:
        """A crash while backups rotate can leave no `.0.bak`."""
        write_file(home, "user.json", "")
        backup = write_file(home, "user.json.1.bak", USER)
        _check(home)
        assert (home / "user.json").read_bytes() == backup.read_bytes()

    @pytest.mark.parametrize(
        "content",
        [
            "",
            {**SETTINGS, "eoa_topups": []},
            {**SETTINGS, "eoa_topups": {"gnosis": {ZERO_ADDRESS: float("inf")}}},
            {**SETTINGS, "version": 0},
        ],
    )
    def test_settings_start_from_defaults(
        self, home: Path, content: t.Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Damaged settings without a usable backup are removed, so the defaults apply."""
        write_file(home, "settings.json", content)
        write_file(home, "settings.json.0.bak", "")
        _check(home)
        assert not (home / "settings.json").exists()
        assert "Starting from defaults" in caplog.text

    def test_defaults_that_cannot_replace_the_file(self, home: Path) -> None:
        """A damaged file that stays would be read again."""
        write_file(home, "settings.json", "")
        with patch.object(Path, "unlink", side_effect=PermissionError):
            assert _failure(home).file == Path("settings.json")

    @pytest.mark.parametrize("is_missing", [True, False])
    @pytest.mark.parametrize("file", SHARED_FILES)
    def test_failed_restore_stops(
        self, home: Path, file: str, is_missing: bool
    ) -> None:
        """Defaults or an empty store would take the place of a good backup."""
        write_file(home, f"{file}.0.bak", GOOD[file])
        if is_missing:
            (home / file).unlink()
        else:
            write_file(home, file, "")
        before = _snapshot(home)
        with patch("operate.utils.os.replace", side_effect=PermissionError):
            assert _failure(home).file == Path(file)
        assert _snapshot(home) == before

    def test_failed_restore_of_an_agent(self, home: Path) -> None:
        """The start goes on, and only a failed `config.json` makes the agent unreadable."""
        for file in (SERVICE_FILE, DEPLOYMENT_FILE):
            write_file(home, file, "")
            write_file(home, f"{file}.0.bak", GOOD[file])
            before = _snapshot(home)
            with patch("operate.utils.os.replace", side_effect=PermissionError):
                unreadable = StartupFilesCheck(home).run()
            assert unreadable == ({SERVICE_ID} if file == SERVICE_FILE else set())
            assert _snapshot(home) == before
            _check(home)

    @pytest.mark.parametrize(
        ("file", "field"),
        [
            *(
                (WALLET_FILE, name)
                for name in ("address", "safes", "safe_chains", "ledger_type")
            ),
            *((SERVICE_FILE, name) for name in SERVICE if name != "version"),
            ("user.json", "password_hash"),
            ("settings.json", "eoa_topups"),
            ("pearl_store.json", "data"),
            *((DEPLOYMENT_FILE, name) for name in DEPLOYMENT),
        ],
    )
    def test_each_field_is_needed(
        self, home: Path, file: str, field: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A file without one of its fields is damaged, and the log says why."""
        write_file(home, file, {k: v for k, v in GOOD[file].items() if k != field})
        backup = write_file(home, f"{file}.0.bak", GOOD[file])
        saved_at = datetime(2026, 12, 31, 19, 44, 5, tzinfo=timezone.utc)
        os.utime(backup, (saved_at.timestamp(),) * 2)
        _check(home)
        assert (home / file).read_bytes() == backup.read_bytes()
        assert f"{home / file} is damaged: " in caplog.text
        assert (
            f"Restored the damaged {home / file} from {backup.name}, "
            "saved at 2026-12-31T19:44:05+00:00; any later changes are lost."
        ) in caplog.text

    @pytest.mark.parametrize(
        ("file", "content"),
        [
            ("user.json", {"password_hash": 1}),  # nosec B105
            (WALLET_FILE, {**WALLET, "safes": None}),
            (WALLET_FILE, {**WALLET, "safe_chains": None}),
            ("pearl_store.json", {**STORE, "data": None}),
            ("pearl_store.json", {**STORE, "version": "1"}),
            (SERVICE_FILE, {**SERVICE, "version": "9"}),
            (SERVICE_FILE, {"name": "an agent"}),
            (DEPLOYMENT_FILE, {**DEPLOYMENT, "nodes": None}),
        ],
    )
    def test_unusable_content_is_damaged(
        self, home: Path, file: str, content: t.Dict[str, t.Any]
    ) -> None:
        """A field of the wrong type, or an older agent config without its hash."""
        write_file(home, file, content)
        backup = write_file(home, f"{file}.0.bak", GOOD[file])
        _check(home)
        assert (home / file).read_bytes() == backup.read_bytes()

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            ('{"password_hash": "file-content"', "not valid JSON at line 1 column"),
            ('["file-content"]', "not a JSON object"),
            ('{"password_hash": ""}', "fields are missing or not usable"),
            ("\x00file-content", "not valid JSON"),
        ],
    )
    def test_reason_is_logged_without_content(
        self, home: Path, content: str, reason: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Support sees what was wrong, never what the file says."""
        write_file(home, "user.json", content)
        assert _failure(home).file == Path("user.json")
        assert f"user.json is damaged: {reason}" in caplog.text
        assert "file-content" not in caplog.text

    def test_unusable_value_is_logged_without_content(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An error's message can hold the value, so only its type is logged."""
        write_file(home, DEPLOYMENT_FILE, {**DEPLOYMENT, "status": "file-content"})
        _check(home)
        assert "deployment.json is damaged: ValueError." in caplog.text
        assert "file-content" not in caplog.text

    def test_short_windows_lock_does_not_keep_damaged_settings(
        self, home: Path
    ) -> None:
        """The removal is tried again."""
        write_file(home, "settings.json", "")
        with locked_once(Path, "unlink"):
            _check(home)
        assert not (home / "settings.json").exists()

    @pytest.mark.parametrize(
        "file", ["user.json", "settings.json", SERVICE_FILE, DEPLOYMENT_FILE]
    )
    def test_disk_full_while_restoring(self, home: Path, file: str) -> None:
        """The start stops, and the original file stays as it was."""
        write_file(home, file, "{")
        write_file(home, f"{file}.0.bak", GOOD[file])
        before = _snapshot(home)
        with (
            patch("operate.startup_files.shutil.copy2", side_effect=full_disk),
            pytest.raises(OSError, match="No space left") as raised,
        ):
            _check(home)
        failure = start_failure_of(raised.value)
        assert failure is not None
        assert failure.line == 'PEARL_START_FAILURE {"code": "DISK_FULL"}'
        assert _snapshot(home) == before


class TestOlderFormats:
    """A file in an older format is readable, and then upgraded."""

    @pytest.mark.parametrize(
        ("file", "old", "upgraded"),
        [
            (
                "user.json",
                {"password_sha": "abc"},  # nosec B105
                {"password_hash": "abc"},  # nosec B105
            ),
            ("pearl_store.json", {"a": 1}, {"version": 1, "data": {"a": 1}}),
            (
                WALLET_FILE,
                {
                    "address": WALLET["address"],
                    "safe": "0x2",
                    "safe_chains": [2],
                    "ledger_type": 0,
                    "safe_nonce": None,
                    "canonical_backup_owner": None,
                },
                {**WALLET, "safes": {"gnosis": "0x2"}, "safe_chains": ["gnosis"]},
            ),
        ],
    )
    @pytest.mark.parametrize("from_backup", [False, True])
    def test_upgraded(
        self, home: Path, file: str, old: t.Any, upgraded: t.Any, from_backup: bool
    ) -> None:
        """Also when it came from a backup older than the last upgrade."""
        write_file(home, f"{file}.0.bak" if from_backup else file, old)
        if from_backup:
            write_file(home, file, "")
        write_file(home, "wallets/ethereum.txt", "key")
        OperateApp(home=home)
        assert json.loads((home / file).read_text()) == upgraded

    def test_old_service_config_is_readable(self, home: Path) -> None:
        """Only the fields every version had are asked of it."""
        write_file(home, SERVICE_FILE, {"name": "an agent", "hash": "bafybei"})
        write_file(home, f"{SERVICE_FILE}.0.bak", SERVICE)
        before = _snapshot(home)
        _check(home)
        assert _snapshot(home) == before


class TestForbiddenAndNewer:
    """Files Pearl may not read, and files written by a newer version."""

    @staticmethod
    def _assert_stops_unchanged(
        home: Path, file: str, forbidden: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The start names ``file`` while ``forbidden`` may not be read, and changes nothing."""
        before = _snapshot(home)
        with monkeypatch.context() as context:
            forbid_reads(context, home / forbidden)
            failure = _failure(home)
        assert (failure.code, failure.file) == (
            StartFailureCode.FILE_UNREADABLE,
            Path(file),
        )
        assert _snapshot(home) == before

    @pytest.mark.parametrize("file", SHARED_FILES)
    def test_forbidden_file_is_never_replaced(
        self,
        home: Path,
        file: str,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Its backup is not used, and the system's reason is logged."""
        write_file(home, f"{file}.0.bak", GOOD[file])
        self._assert_stops_unchanged(home, file, file, monkeypatch)
        assert "Permission denied" in caplog.text

    def test_failing_disk_counts_as_forbidden(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shared file stops the start with its name, and an agent's only makes that agent unreadable."""
        for file in ("user.json", SERVICE_FILE):
            write_file(home, f"{file}.0.bak", GOOD[file])
        with monkeypatch.context() as context:
            forbid_reads(context, home / "user.json", errno.EIO)
            assert str(_failure(home)) == "FILE_UNREADABLE: user.json"
        forbid_reads(monkeypatch, home / SERVICE_FILE, errno.EIO)
        assert StartupFilesCheck(home).run() == {SERVICE_ID}

    @pytest.mark.parametrize("is_missing", [True, False])
    @pytest.mark.parametrize("file", SHARED_FILES)
    def test_forbidden_backup_stops(
        self, home: Path, file: str, is_missing: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It may be good, so no older backup, defaults or empty file take its place."""
        if is_missing:
            (home / file).unlink()
        else:
            write_file(home, file, "")
        write_file(home, f"{file}.0.bak", GOOD[file])
        write_file(home, f"{file}.1.bak", GOOD[file])
        self._assert_stops_unchanged(home, file, f"{file}.0.bak", monkeypatch)

    @pytest.mark.parametrize("file", PREFERENCE_FILES)
    def test_forbidden_older_backup_stops(
        self, home: Path, file: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It may hold newer choices than the good backup after it."""
        write_file(home, file, "")
        write_file(home, f"{file}.0.bak", "")
        write_file(home, f"{file}.1.bak", GOOD[file])
        write_file(home, f"{file}.2.bak", GOOD[file])
        self._assert_stops_unchanged(home, file, f"{file}.1.bak", monkeypatch)

    @pytest.mark.parametrize("file", PREFERENCE_FILES)
    def test_newer_shared_file_stops(
        self, home: Path, file: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Also without today's fields, and before anything else is restored."""
        write_file(home, file, {"version": 99})
        write_file(home, f"{file}.0.bak", GOOD[file])
        write_file(home, "user.json", "")
        write_file(home, "user.json.0.bak", USER)
        before = _snapshot(home)
        assert _failure(home).line == 'PEARL_START_FAILURE {"code": "NEWER_VERSION"}'
        assert f"{file} is from a newer version" in caplog.text
        assert _snapshot(home) == before

    def test_newer_backup_of_a_damaged_shared_file(self, home: Path) -> None:
        """The data was last used by a newer version, so older backups are not."""
        write_file(home, "pearl_store.json", "")
        write_file(home, "pearl_store.json.0.bak", {"version": 99})
        write_file(home, "pearl_store.json.1.bak", STORE)
        assert _failure(home).code is StartFailureCode.NEWER_VERSION


class TestMissingWallet:
    """An account without a wallet file."""

    @pytest.fixture
    def unfinished(self, empty_home: Path) -> Path:
        """A home where only the account was created."""
        write_file(empty_home, "user.json", USER)
        return empty_home

    @pytest.mark.parametrize(
        "leftovers",
        [
            ["ethereum.mnemonic.json"],
            ["ethereum.mnemonic.json", "ethereum.mnemonic.json.0.bak"],
            ["ethereum.mnemonic.json", "ethereum.txt"],
            ["ethereum.mnemonic.json", "ethereum.txt", ".ethereum.json.tmp"],
        ],
    )
    def test_leftovers_move_aside(
        self, unfinished: Path, leftovers: t.List[str]
    ) -> None:
        """Whichever step was reached, nothing is deleted and a wallet can be created."""
        for name in leftovers:
            write_file(unfinished, f"wallets/{name}", name)

        app = OperateApp(home=unfinished)

        (aside,) = (unfinished / "wallets").iterdir()
        assert aside.name.startswith("incomplete_")
        assert {path.name: path.read_text() for path in aside.iterdir()} == {
            name: name for name in leftovers
        }
        app.password = CORRECT_PASSWORD
        app.wallet_manager.create(LedgerType.ETHEREUM)
        assert app.wallet_manager.exists(LedgerType.ETHEREUM)

    def test_short_windows_lock_does_not_stop_the_move(self, unfinished: Path) -> None:
        """The rename is tried again."""
        write_file(unfinished, "wallets/ethereum.txt", "key")
        with locked_once(Path, "rename"):
            _check(unfinished)
        (aside,) = (unfinished / "wallets").iterdir()
        assert (aside / "ethereum.txt").read_text() == "key"

    def test_nothing_to_move(self, unfinished: Path) -> None:
        """Earlier leftovers stay where they are."""
        write_file(unfinished, "wallets/incomplete_1/ethereum.txt", "x")
        before = _snapshot(unfinished)
        _check(unfinished)
        assert _snapshot(unfinished) == before

    def test_no_wallets_folder(self, unfinished: Path) -> None:
        """The account exists, and the wallet was never started."""
        (unfinished / "wallets").rmdir()
        _check(unfinished)
        assert not (unfinished / "wallets").exists()

    @pytest.mark.parametrize(
        ("file", "sign"),
        [
            ("keys/0x1", "keys"),
            (SERVICE_FILE, "services"),
            (f"{WALLET_FILE}.0.bak", "a backup of it"),
        ],
    )
    def test_lost_wallet_stops(
        self, unfinished: Path, file: str, sign: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Keys, agents or a backup say that the wallet was finished; nothing moves."""
        write_file(unfinished, "wallets/ethereum.txt", "key")
        write_file(unfinished, file, "")
        before = _snapshot(unfinished)
        assert _failure(unfinished).file == Path(WALLET_FILE)
        assert _snapshot(unfinished) == before
        assert (
            f"ethereum.json is missing, but there is data of a finished wallet: {sign}."
            in caplog.text
        )

    def test_linked_wallet_whose_target_is_missing_stops(
        self, unfinished: Path
    ) -> None:
        """Its drive may only not be connected, so nothing moves."""
        wallet = unfinished / WALLET_FILE
        wallet.symlink_to(unfinished / "not-connected/ethereum.json")
        key = write_file(unfinished, "wallets/ethereum.txt", "key")
        assert _failure(unfinished).file == Path(WALLET_FILE)
        assert sorted((unfinished / "wallets").iterdir()) == [wallet, key]
        assert wallet.is_symlink()

    @pytest.mark.parametrize(
        "failing_write",
        [
            (Account, "encrypt"),
            (EthereumMasterWallet, "store"),
        ],
        ids=["key", "config"],
    )
    def test_wallet_route_works_after_a_creation_that_stopped(
        self,
        unfinished: Path,
        monkeypatch: pytest.MonkeyPatch,
        failing_write: t.Tuple[type, str],
    ) -> None:
        """Whichever file could not be written, the next try needs no restart."""
        app = create_app(home=unfinished, launch=TEST_LAUNCH_CONFIG)
        app.state.operate.password = CORRECT_PASSWORD
        with launch_client(app) as client:
            with monkeypatch.context() as patched:
                patched.setattr(*failing_write, full_disk)
                failed = client.post("/api/wallet", json={"ledger_type": "ethereum"})
            assert failed.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
            left = {path.name for path in (unfinished / "wallets").iterdir()}
            assert "ethereum.mnemonic.json" in left

            created = client.post("/api/wallet", json={"ledger_type": "ethereum"})

        assert created.status_code == HTTPStatus.OK, created.json()
        assert len(created.json()["mnemonic"]) == 12
        moved = (unfinished / "wallets").glob("incomplete_*/*")
        assert {path.name for path in moved} == left

    @pytest.mark.parametrize("has_leftover", [True, False])
    @pytest.mark.parametrize(
        ("file", "sign"),
        [
            (WALLET_FILE, WALLET_FILE),
            ("keys/0x1", "keys"),
            (SERVICE_FILE, "services"),
            (f"{WALLET_FILE}.0.bak", "a backup of it"),
        ],
    )
    def test_wallet_route_refuses_next_to_a_finished_wallet(
        self,
        unfinished: Path,
        file: str,
        sign: str,
        has_leftover: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Its files may hold funds, and a new wallet would hide that they are gone."""
        app = create_app(home=unfinished, launch=TEST_LAUNCH_CONFIG)
        app.state.operate.password = CORRECT_PASSWORD
        if has_leftover:
            write_file(unfinished, "wallets/ethereum.mnemonic.json", "x")
        write_file(unfinished, file, "{}")
        with launch_client(app) as client:
            before = _snapshot(unfinished / "wallets")
            response = client.post("/api/wallet", json={"ledger_type": "ethereum"})
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert _snapshot(unfinished / "wallets") == before
        assert f"there is data of a finished one: {sign}." in caplog.text


class TestStoppedRecovery:
    """A wallet recovery that stopped after it moved the earlier wallet aside."""

    @pytest.fixture
    def recovering(self, empty_home: Path) -> t.Iterator[OperateApp]:
        """An app whose wallet has a Safe, and whose prepared recovery can be completed."""
        backup_owner = "0x" + "2" * 40
        app = OperateApp(home=empty_home)
        app.create_user_account(password=CORRECT_PASSWORD)
        wallet, _ = app.create_wallet(LedgerType.ETHEREUM)
        wallet.safes = {Chain.GNOSIS: "0x" + "3" * 40}
        wallet.safe_chains = [Chain.GNOSIS]
        wallet.store()

        app = OperateApp(home=empty_home)
        module = "operate.wallet.wallet_recovery_manager"
        with (
            patch(f"{module}.get_default_ledger_api"),
            patch(
                f"{module}.get_owners", return_value=[wallet.address, backup_owner]
            ) as get_owners,
        ):
            bundle = app.wallet_recovery_manager.prepare_recovery("new-password")
            new_address = bundle["wallets"][0]["new_wallet"]["address"]
            get_owners.return_value = [new_address, backup_owner]
            yield app

    def test_account_file_that_stays_stops_the_start(
        self, empty_home: Path, recovering: OperateApp, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The account is there, and its wallet is not."""
        move = shutil.move

        def _move(src: t.Any, dst: t.Any) -> t.Any:
            if Path(src).name == "user.json":
                raise PermissionError("in use")
            return move(src, dst)

        with (
            patch("shutil.move", side_effect=_move),
            pytest.raises(RuntimeError),
        ):
            recovering.wallet_recovery_manager.complete_recovery()

        assert _failure(empty_home).file == Path(WALLET_FILE)
        assert "data of a finished wallet: wallet_recovery/*/old." in caplog.text

    def test_new_wallet_that_cannot_be_copied_leaves_the_account_missing(
        self, empty_home: Path, recovering: OperateApp
    ) -> None:
        """The earlier wallet, moved aside, still counts as account data."""
        with (
            patch("shutil.copytree", side_effect=full_disk),
            pytest.raises(RuntimeError),
        ):
            recovering.wallet_recovery_manager.complete_recovery()

        assert OperateApp(home=empty_home).account_status == "missing"


class TestAgents:
    """Agents that cannot be read never stop the start."""

    def _validity(self, home: Path) -> t.Tuple[t.Any, t.Any]:
        """What the API says about the agents, and the ids it lists."""
        with launch_client(create_app(home=home, launch=TEST_LAUNCH_CONFIG)) as client:
            listed = client.get("/api/v2/services").json()
            return (
                client.get("/api/v2/services/validate").json(),
                [service["service_config_id"] for service in listed],
            )

    def test_readable_agent(self, home: Path) -> None:
        """A good agent is listed."""
        assert self._validity(home) == ({SERVICE_ID: True}, [SERVICE_ID])

    @pytest.mark.parametrize("content", [None, "", {**SERVICE, "version": "9"}])
    def test_unreadable_agents(self, home: Path, content: t.Any) -> None:
        """One is unreadable, the other still works."""
        other = "services/sc-2/config.json"
        write_file(home, "services/sc-2/package/keep", "")
        if content is not None:
            write_file(home, other, content)
        write_file(home, "services/a-file", "")
        assert self._validity(home) == (
            {SERVICE_ID: True, "sc-2": False},
            [SERVICE_ID],
        )

    @pytest.mark.parametrize("file", [SERVICE_FILE, DEPLOYMENT_FILE])
    def test_forbidden_agent_file(
        self, home: Path, file: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The agent is unreadable, and its backup is not used."""
        write_file(home, f"{file}.0.bak", GOOD[file])
        forbid_reads(monkeypatch, home / file)
        assert self._validity(home) == ({SERVICE_ID: False}, [])

    @pytest.mark.parametrize(
        "content", [{**SERVICE, "version": 99}, {"version": 99, "other": 1}]
    )
    def test_newer_agent(self, home: Path, content: t.Any) -> None:
        """Its files are left for the newer version."""
        config = write_file(home, SERVICE_FILE, content)
        write_file(home, f"{SERVICE_FILE}.0.bak", SERVICE)
        deployment = write_file(home, DEPLOYMENT_FILE, {"another": "format"})
        before = config.read_bytes(), deployment.read_bytes()
        assert self._validity(home) == ({SERVICE_ID: "newer_version"}, [])
        assert (config.read_bytes(), deployment.read_bytes()) == before

    def test_newer_backup_of_a_damaged_agent(self, home: Path) -> None:
        """It is restored, so that the user is told to update."""
        write_file(home, SERVICE_FILE, "")
        backup = write_file(home, f"{SERVICE_FILE}.0.bak", {**SERVICE, "version": 99})
        assert self._validity(home) == ({SERVICE_ID: "newer_version"}, [])
        assert (home / SERVICE_FILE).read_bytes() == backup.read_bytes()

    @pytest.mark.parametrize(
        "content", ["", {"status": 1}, {**DEPLOYMENT, "status": 99}]
    )
    def test_deployment_starts_from_defaults(self, home: Path, content: t.Any) -> None:
        """The agent stays readable."""
        write_file(home, DEPLOYMENT_FILE, content)
        write_file(home, f"{DEPLOYMENT_FILE}.0.bak", "")
        write_file(home, f"{DEPLOYMENT_FILE}.1.bak", DEPLOYMENT)
        _check(home)
        assert not (home / DEPLOYMENT_FILE).exists()
        assert self._validity(home) == ({SERVICE_ID: True}, [SERVICE_ID])
        deployment = Service.load(home / f"services/{SERVICE_ID}").deployment
        assert deployment.status != DeploymentStatus.DEPLOYED

    @pytest.mark.parametrize("content", ["", {"status": 1}, None])
    def test_forbidden_deployment_backup_gives_defaults(
        self,
        home: Path,
        content: t.Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The agent stays readable, and the log says that its state is lost."""
        if content is None:
            (home / DEPLOYMENT_FILE).unlink()
        else:
            write_file(home, DEPLOYMENT_FILE, content)
        write_file(home, f"{DEPLOYMENT_FILE}.0.bak", DEPLOYMENT)
        with monkeypatch.context() as context:
            forbid_reads(context, home / f"{DEPLOYMENT_FILE}.0.bak")
            assert self._validity(home) == ({SERVICE_ID: True}, [SERVICE_ID])
        state = "missing" if content is None else "damaged"
        assert (
            f"deployment.json is {state}, and no backup of it can be used"
            in caplog.text
        )

    def test_forbidden_config_backup_makes_the_agent_unreadable(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It may be good, so the older one is not used."""
        write_file(home, SERVICE_FILE, "")
        write_file(home, f"{SERVICE_FILE}.0.bak", SERVICE)
        write_file(home, f"{SERVICE_FILE}.1.bak", SERVICE)
        before = _snapshot(home / "services")
        with monkeypatch.context() as context:
            forbid_reads(context, home / f"{SERVICE_FILE}.0.bak")
            assert self._validity(home) == ({SERVICE_ID: False}, [])
        assert _snapshot(home / "services") == before

    @pytest.mark.parametrize("content", ["", None])
    def test_damaged_package_does_not_stop_the_start(
        self, home: Path, content: t.Optional[str]
    ) -> None:
        """Also offline, when a missing package cannot be downloaded again."""
        package = home / f"services/{SERVICE_ID}/package/service.yaml"
        package.unlink()
        if content is not None:
            package.write_text(content, encoding="utf-8")
        with patch(
            "operate.services.service.download_verified", side_effect=ConnectionError
        ):
            create_app(home=home, launch=TEST_LAUNCH_CONFIG)

    def test_deployment_that_fails_to_load_does_not_stop_the_start(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Whatever the check could not foresee is logged for that agent only."""
        with patch(
            "operate.services.service.Deployment.load", side_effect=KeyError("status")
        ):
            assert self._validity(home) == ({SERVICE_ID: False}, [])
        assert f"Cannot read the deployment of {SERVICE_ID}." in caplog.text

    def test_folder_of_no_agent_is_left_alone(self, home: Path) -> None:
        """Neither restored from its backup nor given defaults."""
        write_file(home, "services/other/config.json", "")
        write_file(home, "services/other/config.json.0.bak", SERVICE)
        write_file(home, "services/other/deployment.json", "")
        before = _snapshot(home)
        assert StartupFilesCheck(home).run() == set()
        assert _snapshot(home) == before

    def test_one_forbidden_deployment_hides_no_other(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other agents' deployments are still answered."""
        write_agent(home, "sc-2")
        forbid_reads(monkeypatch, home / DEPLOYMENT_FILE)
        with launch_client(create_app(home=home, launch=TEST_LAUNCH_CONFIG)) as client:
            answer = client.get("/api/v2/services/deployment")
        assert list(answer.json()) == ["sc-2"]

    @pytest.mark.parametrize("folder", [SERVICE_ID, "bafybeiold"])
    def test_unreadable_agent_is_not_upgraded(self, home: Path, folder: str) -> None:
        """A trader's missing variables are not added to it, and it is not copied."""
        config = {**SERVICE, "name": "trader"}
        del config["agent_addresses"]
        write_file(home, f"services/{folder}/config.json", config)
        before = _snapshot(home)
        OperateApp(home=home)
        assert _snapshot(home) == before


class TestAccountStatus:
    """`GET` and `POST /api/account`."""

    def _account(
        self, home: Path, password: str = CORRECT_PASSWORD
    ) -> t.Tuple[t.Any, int]:
        """The account answer, and the status of a try to create one."""
        with launch_client(create_app(home=home, launch=TEST_LAUNCH_CONFIG)) as client:
            answer = client.get("/api/account").json()
            created = client.post("/api/account", json={"password": password})
            return answer, created.status_code

    def test_ready_after_restoring(self, home: Path) -> None:
        """A missing account file with a backup is an account."""
        (home / "user.json").rename(home / "user.json.0.bak")
        assert self._account(home) == (
            {"is_setup": True, "status": "ready"},
            HTTPStatus.CONFLICT,
        )

    @pytest.mark.parametrize("folder", ["wallets", "keys", f"services/{SERVICE_ID}"])
    def test_missing(self, empty_home: Path, folder: str) -> None:
        """Other data means the account file was lost, so no account is created."""
        write_file(empty_home, f"{folder}/a-file", "x")
        assert self._account(empty_home) == (
            {"is_setup": False, "status": "missing"},
            HTTPStatus.CONFLICT,
        )
        assert not (empty_home / "user.json").exists()

    @pytest.mark.parametrize(
        ("file", "status"), [("user.json", "ready"), ("keys/a-file", "missing")]
    )
    def test_refusal_comes_before_the_password_length(
        self, empty_home: Path, file: str, status: str
    ) -> None:
        """A longer password would not help."""
        write_file(empty_home, file, USER)
        assert self._account(empty_home, password="short") == (  # nosec B106
            {"is_setup": status == "ready", "status": status},
            HTTPStatus.CONFLICT,
        )

    def test_missing_when_a_folder_cannot_be_listed(
        self, empty_home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """What cannot be seen is never taken for a new user."""
        app = OperateApp(home=empty_home)

        def _walk(_: Path, onerror: t.Callable[[OSError], None]) -> t.Iterator[t.Any]:
            onerror(PermissionError())
            return iter(())

        with patch("operate.startup_files.os.walk", side_effect=_walk):
            assert app.account_status == "missing"
        assert "Could not list all of" in caplog.text

    def test_missing_when_the_recoveries_cannot_be_listed(
        self, empty_home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One of them may hold an earlier wallet."""
        app = OperateApp(home=empty_home)
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            assert app.account_status == "missing"
        assert f"Could not list all of {empty_home / 'wallet_recovery'}" in caplog.text

    @pytest.mark.parametrize(
        ("file", "content", "reason"),
        [
            ("user.json", USER, "Account already exists"),
            (
                f"keys/{KEY_ADDRESS}",
                {
                    "ledger": "ethereum",
                    "address": KEY_ADDRESS,
                    "private_key": UNENCRYPTED_KEY,
                },
                "The account file is missing",
            ),
        ],
    )
    def test_no_account_is_created_next_to_account_data(
        self, empty_home: Path, file: str, content: t.Dict[str, str], reason: str
    ) -> None:
        """Whoever asks for it: nothing is written, and no key is encrypted with the refused password."""
        app = OperateApp(home=empty_home)
        write_file(empty_home, file, content)
        before = _snapshot(empty_home)
        with pytest.raises(FileExistsError, match=reason):
            app.create_user_account(password=CORRECT_PASSWORD)
        assert app.password is None
        assert _snapshot(empty_home) == before

    async def test_overlapping_requests_create_one_account(
        self, empty_home: Path
    ) -> None:
        """The second request is refused, even when both started before there was an account."""
        both_started = asyncio.Event()
        started = []

        async def _body() -> t.AsyncIterator[bytes]:
            started.append(True)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=10)
            yield json.dumps({"password": CORRECT_PASSWORD}).encode()

        app = create_app(home=empty_home, launch=TEST_LAUNCH_CONFIG)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://localhost",
            headers=LAUNCH_HEADERS,
        ) as client:
            answers = await asyncio.gather(
                *(client.post("/api/account", content=_body()) for _ in range(2))
            )
        assert sorted(
            (answer.status_code, answer.json()["error"]) for answer in answers
        ) == [
            (HTTPStatus.OK, None),
            (HTTPStatus.CONFLICT, "Account already exists."),
        ]

    def test_none(self, empty_home: Path) -> None:
        """Empty folders, preferences, a prepared recovery and the system's own files are no account data."""
        write_file(empty_home, "pearl_store.json", STORE)
        write_file(empty_home, "keys/.DS_Store", "")
        write_file(empty_home, "wallet_recovery/wallet_recovery.json", "{}")
        write_file(empty_home, "wallet_recovery/eb-1/new/user.json", USER)
        write_file(empty_home, "wallet_recovery/eb-1/old/.DS_Store", "")
        (empty_home / "services/sc-empty").mkdir()
        assert self._account(empty_home) == (
            {"is_setup": False, "status": "none"},
            HTTPStatus.OK,
        )


class TestUpgradeCopy:
    """The copy made at an upgrade."""

    def _upgrade(self, home: Path, version: str = "1.0.0") -> OperateApp:
        with patch("operate.cli.__version__", version):
            return OperateApp(home=home)

    def _copies(self, home: Path) -> t.List[str]:
        return sorted(path.name for path in home.parent.iterdir() if path != home)

    @contextmanager
    def _copy_fails(self, path: Path, error: OSError) -> t.Iterator[None]:
        """Fail with ``error`` halfway through the copy of ``path`` only."""
        copy2 = shutil.copy2

        def _copy2(src: t.Any, dst: t.Any, **kwargs: t.Any) -> t.Any:
            if Path(src) == path:
                Path(dst).write_text("half")
                raise error
            return copy2(src, dst, **kwargs)

        with patch("operate.startup_files.shutil.copy2", side_effect=_copy2):
            yield

    def test_contents(self, home: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Only the listed files are copied; links and pipes are left out."""
        kept = [
            "x-quickstart-config.json",
            "keys/0x1",
            "wallet_recovery/bundle/new/user.json",
            "funding_runs/active.json",
        ]
        for file in kept:
            write_file(home, file, "{}")
        write_file(home, f"services/{SERVICE_ID}/persistent_data/history.db", "big")
        write_file(home, "other.txt", "x")
        (home / "keys/link").symlink_to(home / "user.json")
        (home / "wallets/linked").symlink_to(home / "keys", target_is_directory=True)
        if hasattr(os, "mkfifo"):  # not on Windows
            os.mkfifo(home / "wallets/pipe")
        expected = [
            *kept,
            "user.json",
            "settings.json",
            "pearl_store.json",
            WALLET_FILE,
            SERVICE_FILE,
        ]

        make_upgrade_copy(home, home.parent / "copy")

        for left_out in ("keys/link", "wallets/linked"):
            assert f"Left {home / left_out} out of the copy" in caplog.text
        copied = _snapshot(home.parent / "copy")
        assert sorted(copied) == sorted(expected)
        assert all(copied[file] == (home / file).read_bytes() for file in expected)

    def test_windows_junction_is_not_copied(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Windows reports one as a plain folder with the attribute of a reparse point."""
        junction = home / "keys/junction"
        write_file(home, "keys/junction/elsewhere", "x")
        lstat = os.lstat

        def _lstat(path: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
            status = lstat(path, *args, **kwargs)
            return junction_status(status) if Path(path) == junction else status

        with patch("operate.startup_files.os.lstat", side_effect=_lstat):
            make_upgrade_copy(home, home.parent / "copy")

        assert (home.parent / "copy/keys").is_dir()
        assert not (home.parent / "copy/keys/junction").exists()
        assert f"Left {junction} out of the copy" in caplog.text

    def test_linked_folder_is_not_copied(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Also when it is one of the folders to copy."""
        (home / "keys").rmdir()
        (home / "keys").symlink_to(home / "wallets", target_is_directory=True)
        make_upgrade_copy(home, home.parent / "copy")
        assert not (home.parent / "copy/keys").exists()
        assert f"Left {home / 'keys'} out of the copy" in caplog.text

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_copy_keeps_the_permissions_of_the_home(self, home: Path) -> None:
        """It holds keys too."""
        home.chmod(0o700)
        make_upgrade_copy(home, home.parent / "copy")
        assert (home.parent / "copy").stat().st_mode & 0o777 == 0o700

    @pytest.mark.parametrize("file", [SERVICE_FILE, "a-quickstart-config.json"])
    def test_config_that_cannot_be_copied_is_left_out(
        self, home: Path, file: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The wallets and keys are worth a copy without it."""
        write_file(home, file, "{}")
        error = PermissionError(errno.EACCES, "Permission denied")
        with self._copy_fails(home / file, error):
            make_upgrade_copy(home, home.parent / "copy")
        assert not (home.parent / "copy" / file).exists()
        assert (home.parent / "copy" / WALLET_FILE).exists()
        assert f"Left {home / file} out of the copy" in caplog.text

    @pytest.mark.parametrize("file", [SERVICE_FILE, "a-quickstart-config.json"])
    def test_disk_full_at_a_config_fails_the_copy(self, home: Path, file: str) -> None:
        """Every later file would be missing too."""
        write_file(home, file, "{}")
        error = OSError(errno.ENOSPC, "No space left on device")
        with (
            self._copy_fails(home / file, error),
            pytest.raises(OSError, match="No space left"),
        ):
            make_upgrade_copy(home, home.parent / "copy")
        assert self._copies(home) == []

    def test_account_file_that_cannot_be_copied_fails_the_copy(
        self, home: Path
    ) -> None:
        """A copy without it would look complete."""
        error = PermissionError(errno.EACCES, "Permission denied")
        with (
            self._copy_fails(home / "user.json", error),
            pytest.raises(PermissionError),
        ):
            make_upgrade_copy(home, home.parent / "copy")
        assert self._copies(home) == []

    @pytest.mark.parametrize("folder", ["wallets", "keys"])
    def test_account_folder_that_cannot_be_copied_fails_the_copy(
        self, home: Path, folder: str
    ) -> None:
        """A copy without one of its files would look complete."""
        copytree = shutil.copytree

        def _copytree(src: t.Any, dst: t.Any, **kwargs: t.Any) -> t.Any:
            copytree(src, dst, **kwargs)
            if Path(src) == home / folder:
                raise shutil.Error([(src, dst, "[Errno 13] Permission denied")])

        with (
            patch("operate.startup_files.shutil.copytree", side_effect=_copytree),
            pytest.raises(shutil.Error),
        ):
            make_upgrade_copy(home, home.parent / "copy")
        assert self._copies(home) == []

    def test_stopped_copy_is_deleted(self, home: Path) -> None:
        """Also when it was no file error that stopped it."""
        with (
            patch("operate.startup_files.shutil.copy2", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            make_upgrade_copy(home, home.parent / "copy")
        assert self._copies(home) == []

    def test_partial_copy_that_stays_is_logged(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """It can hold key files."""
        with (
            patch("operate.startup_files.shutil.copy2", side_effect=full_disk),
            patch("operate.startup_files.shutil.rmtree"),
            pytest.raises(OSError, match="No space left"),
        ):
            make_upgrade_copy(home, home.parent / "copy")
        assert f"Could not delete {home.parent / 'copy.tmp'}" in caplog.text

    def test_short_windows_lock_does_not_lose_the_copy(self, home: Path) -> None:
        """The rename is tried again."""
        with locked_once(Path, "rename"):
            make_upgrade_copy(home, home.parent / "copy")
        assert self._copies(home) == ["copy"]

    def test_interrupted_copy_is_replaced(self, home: Path) -> None:
        """A killed process leaves its unfinished copy behind."""
        write_file(home.parent / "copy.tmp", "stale", "x")
        make_upgrade_copy(home, home.parent / "copy")
        assert self._copies(home) == ["copy"]
        assert not (home.parent / "copy/stale").exists()

    def test_patch_release_makes_no_copy(self, home: Path) -> None:
        """Nor does it count as the version of the last copy."""
        write_file(home, VERSION_FILE, "1.0.0")
        self._upgrade(home, "1.0.1")
        assert self._copies(home) == []
        assert (home / VERSION_FILE).read_text() == "1.0.0"

    def test_copy_holds_the_restored_files(self, home: Path) -> None:
        """Damaged files are restored before they are copied."""
        write_file(home, "user.json", "")
        write_file(home, "user.json.0.bak", USER)
        self._upgrade(home)
        copied = home.parent / f"{OPERATE}_v0.0.0_bak/user.json"
        assert json.loads(copied.read_text()) == USER

    def test_no_copy_when_a_file_is_newer(self, home: Path) -> None:
        """The start stops before it writes anything."""
        write_file(home, "settings.json", {"version": 99})
        before = _snapshot(home)
        with pytest.raises(StartFailure):
            self._upgrade(home)
        assert self._copies(home) == []
        assert _snapshot(home) == before

    def test_failed_copy_is_deleted_and_not_tried_again(self, home: Path) -> None:
        """The start goes on, and the new version is recorded."""
        earlier = write_file(home.parent / f"{OPERATE}_v0.0.0_bak", "user.json", "x")
        with patch("operate.startup_files.shutil.copy2", side_effect=full_disk):
            self._upgrade(home)
        assert self._copies(home) == [earlier.parent.name]
        assert (home / VERSION_FILE).read_text() == "1.0.0"

        self._upgrade(home)
        assert self._copies(home) == [earlier.parent.name]

    def test_version_cannot_be_recorded_either(
        self, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The next start treats it as the same upgrade."""
        with (
            patch("operate.startup_files.shutil.copy2", side_effect=full_disk),
            patch("operate.utils.write_private_file", side_effect=full_disk),
        ):
            self._upgrade(home)
        assert "Could not record the new version" in caplog.text
        assert (home / VERSION_FILE).read_text() == "0.0.0"

        self._upgrade(home)
        assert self._copies(home) == [f"{OPERATE}_v0.0.0_bak"]

    @pytest.mark.parametrize("content", ["", "file-content"])
    def test_damaged_version_file(
        self, home: Path, content: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """It counts as missing."""
        write_file(home, VERSION_FILE, content)
        self._upgrade(home)
        assert self._copies(home) == [f"{OPERATE}_v0.10.21_bak"]
        assert "treating it as missing" in caplog.text
        assert "file-content" not in caplog.text
        assert (home / VERSION_FILE).read_text() == "1.0.0"

    def test_forbidden_version_file(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """It is not replaced, and no start makes a copy."""
        with monkeypatch.context() as context:
            forbid_reads(context, home / VERSION_FILE)
            self._upgrade(home)
        assert self._copies(home) == []
        assert "Could not read" in caplog.text
        assert (home / VERSION_FILE).read_text() == "0.0.0"


class TestUpgradeWrites:
    """Writes of upgraded files when the disk is full."""

    @pytest.mark.parametrize(
        ("file", "old"),
        [
            ("user.json", {"password_sha": "abc"}),  # nosec B105
            ("pearl_store.json", {"a": 1}),
            (WALLET_FILE, {**WALLET, "safe_chains": [2]}),
            (SERVICE_FILE, {**SERVICE, "name": "trader"}),
            (SERVICE_FILE, {**SERVICE, "version": 8, "package_path": "optimus"}),
            ("a-quickstart-config.json", {"principal_chain": "optimistic"}),
        ],
    )
    def test_disk_full_while_upgrading(self, home: Path, file: str, old: t.Any) -> None:
        """The start stops with the reason, also for an agent, and the file is intact."""
        path = write_file(home, file, old)
        write_file(home, "wallets/ethereum.txt", "key")
        before = path.read_bytes()
        with (
            patch("operate.utils.write_private_file", side_effect=full_disk),
            patch("operate.migration.download_verified", return_value=Path("package")),
            pytest.raises(OSError, match="No space left") as raised,
        ):
            OperateApp(home=home)
        assert is_disk_full(raised.value)
        assert path.read_bytes() == before

    @pytest.mark.parametrize("has_deployment", [True, False])
    def test_disk_full_with_nothing_to_write(
        self, home: Path, has_deployment: bool
    ) -> None:
        """Pearl starts, without a kill file; an agent never built has no status to reset."""
        if not has_deployment:
            (home / DEPLOYMENT_FILE).unlink()
        trader = {"name": "trader", "env_variables": DEFAULT_TRADER_ENV_VARS}
        write_file(home, SERVICE_FILE, {**SERVICE, **trader})
        write_file(home, "wallets/ethereum.txt", "key")
        write_text = Path.write_text

        def _write_text(self: Path, *args: t.Any, **kwargs: t.Any) -> t.Any:
            if self.is_relative_to(home):
                full_disk()
            return write_text(self, *args, **kwargs)

        with (
            patch("operate.utils.write_private_file", side_effect=full_disk),
            patch.object(Path, "write_text", _write_text),
        ):
            create_app(home=home, launch=TEST_LAUNCH_CONFIG)

    def test_kill_file_refused_for_another_reason(self, home: Path) -> None:
        """Only a full disk is tolerated."""
        (home / KILL_FILE).mkdir()
        with pytest.raises((IsADirectoryError, PermissionError)):
            create_app(home=home, launch=TEST_LAUNCH_CONFIG)

    def test_disk_full_while_resetting_a_deployment(self, home: Path) -> None:
        """A status that must be reset is a write the start needs."""
        write_file(home, DEPLOYMENT_FILE, {**DEPLOYMENT, "status": 2})
        with (
            patch("operate.utils.os.replace", side_effect=full_disk),
            pytest.raises(OSError, match="No space left") as raised,
        ):
            create_app(home=home, launch=TEST_LAUNCH_CONFIG)
        assert is_disk_full(raised.value)


class TestStartFailure:
    """Only what the stderr contract allows can be built."""

    @pytest.mark.parametrize(
        ("code", "file"),
        [
            (StartFailureCode.FILE_UNREADABLE, None),
            (StartFailureCode.FILE_UNREADABLE, Path("user.json").absolute()),
            (StartFailureCode.NEWER_VERSION, "settings.json"),
        ],
    )
    def test_invalid(self, code: StartFailureCode, file: t.Any) -> None:
        """A file goes with ``FILE_UNREADABLE``, relative to the home."""
        with pytest.raises(ValueError, match="with file|not relative"):
            StartFailure(code, file)


class TestDaemon:
    """What ``operate daemon`` says when it cannot start."""

    def _run(self, home: Path) -> None:
        with (
            patch("operate.cli.read_launch_config", return_value=TEST_LAUNCH_CONFIG),
            patch("operate.cli.detach_stdin"),
            patch("operate.cli.AppSingleInstance"),
        ):
            _daemon(home=home)

    def test_known_failure(
        self, home: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The reason is the last line of stderr, after the log, and the exit code is not 0."""
        write_file(home, WALLET_FILE, "secret-content")
        handler = logging.StreamHandler(sys.stderr)
        cli_logger.addHandler(handler)
        try:
            with pytest.raises(SystemExit) as raised:
                self._run(home)
        finally:
            cli_logger.removeHandler(handler)
        assert raised.value.code == 1
        stderr = capsys.readouterr().err
        assert "Cannot start: FILE_UNREADABLE" in stderr
        assert stderr.splitlines()[-1] == (
            'PEARL_START_FAILURE {"code": "FILE_UNREADABLE", "file": "wallets/ethereum.json"}'
        )
        assert "secret-content" not in stderr

    def test_other_failure(
        self, home: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Any other error gives no reason."""
        with (
            patch("operate.cli.create_app", side_effect=RuntimeError("other")),
            pytest.raises(RuntimeError, match="other"),
        ):
            self._run(home)
        assert "PEARL_START_FAILURE" not in capsys.readouterr().err
