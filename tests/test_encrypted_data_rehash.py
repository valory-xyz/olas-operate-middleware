# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025 Valory AG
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

"""Tests for moving the seed phrase file to the shared password hasher's parameters."""

import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import argon2
import pytest

from operate.constants import PASSWORD_HASHER
from operate.operate_types import EncryptedData, LedgerType
from operate.wallet.master import (
    EthereumMasterWallet,
    MasterWallet,
    MasterWalletManager,
)

PASSWORD = "correct_password"  # nosec B105
PHRASE = b"abandon ability able about above absent absorb abstract absurd abuse access accident"
ADDRESS = "0x" + "a" * 40


def _wallet(path: Path) -> EthereumMasterWallet:
    return EthereumMasterWallet(path=path, address=ADDRESS, safe_chains=[])


def _write_at_default_params(path: Path) -> None:
    with patch("operate.operate_types.PASSWORD_HASHER", argon2.PasswordHasher()):
        EncryptedData.new(path=path, password=PASSWORD, plaintext_bytes=PHRASE).store()


@pytest.fixture(name="wallet")
def fixture_wallet(tmp_path: Path) -> EthereumMasterWallet:
    """A wallet whose mnemonic file is at the library default parameters."""
    wallet = _wallet(tmp_path)
    _write_at_default_params(wallet.mnemonic_path)
    assert not EncryptedData.load(wallet.mnemonic_path).uses_current_params()
    return wallet


def _encrypted_at(**changed: t.Any) -> EncryptedData:
    kdfparams = {
        "time_cost": PASSWORD_HASHER.time_cost,
        "memory_cost": PASSWORD_HASHER.memory_cost,
        "parallelism": PASSWORD_HASHER.parallelism,
        "type": PASSWORD_HASHER.type.name,
        **changed,
    }
    return EncryptedData(
        path=Path("mnemonic.txt"),
        version=1,
        cipher="",
        cipherparams={},
        ciphertext="",
        kdf="",
        kdfparams=kdfparams,
    )


def test_file_at_every_current_param_is_current() -> None:
    """A file whose four parameters all match the hasher is current."""
    assert _encrypted_at().uses_current_params()


@pytest.mark.parametrize(
    "changed",
    [
        {"time_cost": PASSWORD_HASHER.time_cost + 1},
        {"memory_cost": PASSWORD_HASHER.memory_cost // 2},
        {"parallelism": PASSWORD_HASHER.parallelism + 1},
        {"type": argon2.Type.I.name},
    ],
    ids=["time_cost", "memory_cost", "parallelism", "type"],
)
def test_file_differing_in_one_param_is_not_current(
    changed: t.Dict[str, t.Any],
) -> None:
    """A file that differs from the hasher in any one parameter is re-encrypted."""
    assert not _encrypted_at(**changed).uses_current_params()


def test_mnemonic_reencrypted_on_login(wallet: EthereumMasterWallet) -> None:
    """A file at old parameters is re-encrypted at the shared parameters and decrypts to the same phrase."""
    wallet.upgrade_mnemonic_encryption(PASSWORD)

    upgraded = EncryptedData.load(wallet.mnemonic_path)
    assert upgraded.uses_current_params()
    assert upgraded.kdfparams["memory_cost"] == PASSWORD_HASHER.memory_cost
    assert upgraded.decrypt(PASSWORD) == PHRASE


def test_mnemonic_reencrypt_is_crash_safe(wallet: EthereumMasterWallet) -> None:
    """A crash before the replace leaves the old file intact, and the next run completes."""
    original = wallet.mnemonic_path.read_bytes()

    with patch("operate.resource.os.replace", side_effect=SystemExit):
        with pytest.raises(SystemExit):
            wallet.upgrade_mnemonic_encryption(PASSWORD)
    assert wallet.mnemonic_path.read_bytes() == original

    wallet.upgrade_mnemonic_encryption(PASSWORD)
    assert EncryptedData.load(wallet.mnemonic_path).uses_current_params()
    assert EncryptedData.load(wallet.mnemonic_path).decrypt(PASSWORD) == PHRASE


def test_mnemonic_reencrypt_verification_failure_keeps_old(
    wallet: EthereumMasterWallet,
) -> None:
    """A re-encrypted file that does not decrypt to the same phrase is not stored, is logged, and does not raise."""
    original = wallet.mnemonic_path.read_bytes()
    real_decrypt = EncryptedData.decrypt

    def _decrypt(self: EncryptedData, password: str) -> bytes:
        if self.uses_current_params():
            return b"another phrase"
        return real_decrypt(self, password)

    with (
        patch.object(EncryptedData, "decrypt", _decrypt),
        patch("operate.wallet.master.logger") as logger,
    ):
        wallet.upgrade_mnemonic_encryption(PASSWORD)

    assert wallet.mnemonic_path.read_bytes() == original
    logger.error.assert_called_once()


def test_mnemonic_reencrypt_write_failure_keeps_old_and_is_logged(
    wallet: EthereumMasterWallet,
) -> None:
    """A replace that fails with a permission error, which the file store skips quietly, leaves the old file and is logged."""
    original = wallet.mnemonic_path.read_bytes()

    with (
        patch("operate.resource.os.replace", side_effect=PermissionError("in use")),
        patch("operate.wallet.master.logger") as logger,
    ):
        wallet.upgrade_mnemonic_encryption(PASSWORD)

    assert wallet.mnemonic_path.read_bytes() == original
    logger.error.assert_called_once()


def test_mnemonic_reencrypt_with_wrong_password_keeps_old(
    wallet: EthereumMasterWallet,
) -> None:
    """A password that does not open the file leaves it as it was, with a warning naming the recovery flow."""
    original = wallet.mnemonic_path.read_bytes()

    with patch("operate.wallet.master.logger") as logger:
        wallet.upgrade_mnemonic_encryption("wrong_password")  # nosec B106

    assert wallet.mnemonic_path.read_bytes() == original
    logger.error.assert_not_called()
    logger.warning.assert_called_once()
    assert "seed-phrase recovery" in logger.warning.call_args.args[0]


def test_mnemonic_at_current_params_is_left_alone(tmp_path: Path) -> None:
    """A file already at the shared parameters is not rewritten."""
    wallet = _wallet(tmp_path)
    EncryptedData.new(
        path=wallet.mnemonic_path, password=PASSWORD, plaintext_bytes=PHRASE
    ).store()
    original = wallet.mnemonic_path.read_bytes()

    with patch.object(EncryptedData, "store") as store:
        wallet.upgrade_mnemonic_encryption(PASSWORD)

    store.assert_not_called()
    assert wallet.mnemonic_path.read_bytes() == original


def test_missing_mnemonic_is_a_no_op(tmp_path: Path) -> None:
    """A wallet without a mnemonic file has nothing to re-encrypt."""
    wallet = _wallet(tmp_path)

    wallet.upgrade_mnemonic_encryption(PASSWORD)

    assert not wallet.mnemonic_path.exists()


def test_manager_upgrades_each_wallet_and_logs_one_that_fails(tmp_path: Path) -> None:
    """A wallet that fails is logged by ledger and does not stop the others; a missing one is skipped."""
    manager = MasterWalletManager.__new__(MasterWalletManager)
    manager.path = tmp_path
    upgraded = MagicMock()
    loads: t.Dict[LedgerType, t.Any] = {
        LedgerType.ETHEREUM: ValueError("bad wallet"),
        LedgerType.SOLANA: upgraded,
    }

    def _load(ledger_type: LedgerType) -> t.Any:
        result = loads[ledger_type]
        if isinstance(result, Exception):
            raise result
        return result

    with (
        patch.object(MasterWalletManager, "exists", return_value=True),
        patch.object(MasterWalletManager, "load", side_effect=_load),
        patch("operate.wallet.master.logger") as logger,
    ):
        manager.upgrade_mnemonic_encryption(PASSWORD)

    upgraded.upgrade_mnemonic_encryption.assert_called_once_with(PASSWORD)
    logger.error.assert_called_once()
    assert LedgerType.ETHEREUM.name in logger.error.call_args.args

    with (
        patch.object(MasterWalletManager, "exists", return_value=False),
        patch.object(MasterWalletManager, "load") as load,
    ):
        manager.upgrade_mnemonic_encryption(PASSWORD)
    load.assert_not_called()


class _RecordingLock:
    """A lock that records whether it is held, so a test can see what runs under it."""

    def __init__(self) -> None:
        self.held = False

    def __enter__(self) -> None:
        assert not self.held
        self.held = True

    def __exit__(self, *_: t.Any) -> None:
        self.held = False


VALID_MNEMONIC = " ".join(["abandon"] * 11 + ["about"])
NEW_PASSWORD = "new_password"  # nosec B105


@pytest.mark.parametrize(
    ("write", "password_after"),
    [
        (lambda wallet: wallet.upgrade_mnemonic_encryption(PASSWORD), PASSWORD),
        (
            lambda wallet: wallet._reencrypt_mnemonic(  # pylint: disable=protected-access
                old_password=PASSWORD, new_password=NEW_PASSWORD
            ),
            NEW_PASSWORD,
        ),
        (
            lambda wallet: wallet.update_password_with_mnemonic(
                VALID_MNEMONIC, NEW_PASSWORD
            ),
            NEW_PASSWORD,
        ),
    ],
    ids=["upgrade", "password_change", "mnemonic_reset"],
)
def test_every_mnemonic_file_writer_holds_the_lock(
    wallet: EthereumMasterWallet,
    write: t.Callable[[EthereumMasterWallet], None],
    password_after: str,
) -> None:
    """Each writer reads and stores the mnemonic file only while holding the shared lock."""
    key_path = (
        wallet.path / EthereumMasterWallet._key
    )  # pylint: disable=protected-access
    key_path.write_text("{}", encoding="utf-8")
    lock = _RecordingLock()
    held_at: t.List[bool] = []
    real_load, real_store = EncryptedData.load, EncryptedData.store

    def _load(path: Path) -> EncryptedData:
        held_at.append(lock.held)
        return real_load(path)

    def _store(self: EncryptedData) -> None:
        held_at.append(lock.held)
        real_store(self)

    with (
        patch.object(EthereumMasterWallet, "_mnemonic_file_lock", lock),
        patch.object(EncryptedData, "load", side_effect=_load),
        patch.object(EncryptedData, "store", _store),
        patch.object(EthereumMasterWallet, "is_mnemonic_valid", return_value=True),
    ):
        write(wallet)

    assert held_at
    assert all(held_at)
    assert EncryptedData.load(wallet.mnemonic_path).decrypt(password_after)


def test_base_wallet_upgrade_is_abstract() -> None:
    """The base wallet leaves the upgrade to each ledger's wallet."""
    with pytest.raises(NotImplementedError):
        object.__new__(MasterWallet).upgrade_mnemonic_encryption(PASSWORD)
