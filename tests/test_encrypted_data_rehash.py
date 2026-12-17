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

"""Tests for moving the seed phrase file to the shared password hasher's cost."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import argon2
import pytest

from operate.account.user import PASSWORD_HASHER
from operate.operate_types import EncryptedData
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


def _upgrade_path(wallet: EthereumMasterWallet) -> Path:
    return wallet.mnemonic_path.with_name(f"{wallet.mnemonic_path.name}.upgrade.tmp")


def test_mnemonic_reencrypted_on_login(wallet: EthereumMasterWallet) -> None:
    """A file at old parameters is re-encrypted at the shared parameters and decrypts to the same phrase."""
    wallet.upgrade_mnemonic_encryption(PASSWORD)

    upgraded = EncryptedData.load(wallet.mnemonic_path)
    assert upgraded.uses_current_params()
    assert upgraded.kdfparams["memory_cost"] == PASSWORD_HASHER.memory_cost
    assert upgraded.decrypt(PASSWORD) == PHRASE
    assert not _upgrade_path(wallet).exists()


def test_mnemonic_reencrypt_is_crash_safe(wallet: EthereumMasterWallet) -> None:
    """A crash before the replace leaves the old file intact, and a stale temp file does not block the next run."""
    original = wallet.mnemonic_path.read_bytes()
    _upgrade_path(wallet).write_text("left by a crash", encoding="utf-8")

    with patch("operate.wallet.master.os.replace", side_effect=SystemExit):
        with pytest.raises(SystemExit):
            wallet.upgrade_mnemonic_encryption(PASSWORD)
    assert wallet.mnemonic_path.read_bytes() == original

    _upgrade_path(wallet).write_text("left by a crash", encoding="utf-8")
    wallet.upgrade_mnemonic_encryption(PASSWORD)
    assert EncryptedData.load(wallet.mnemonic_path).uses_current_params()
    assert EncryptedData.load(wallet.mnemonic_path).decrypt(PASSWORD) == PHRASE
    assert not _upgrade_path(wallet).exists()


def test_mnemonic_reencrypt_verification_failure_keeps_old(
    wallet: EthereumMasterWallet,
) -> None:
    """A re-encrypted file that does not decrypt to the same phrase is discarded, logged, and does not raise."""
    original = wallet.mnemonic_path.read_bytes()
    real_decrypt = EncryptedData.decrypt

    def _decrypt(self: EncryptedData, password: str) -> bytes:
        if self.path == _upgrade_path(wallet):
            return b"another phrase"
        return real_decrypt(self, password)

    with (
        patch.object(EncryptedData, "decrypt", _decrypt),
        patch("operate.wallet.master.logger") as logger,
    ):
        wallet.upgrade_mnemonic_encryption(PASSWORD)

    assert wallet.mnemonic_path.read_bytes() == original
    assert not _upgrade_path(wallet).exists()
    logger.error.assert_called_once()


def test_mnemonic_reencrypt_with_wrong_password_keeps_old(
    wallet: EthereumMasterWallet,
) -> None:
    """A password that does not open the file leaves it as it was."""
    original = wallet.mnemonic_path.read_bytes()

    with patch("operate.wallet.master.logger") as logger:
        wallet.upgrade_mnemonic_encryption("wrong_password")  # nosec B106

    assert wallet.mnemonic_path.read_bytes() == original
    logger.error.assert_called_once()


def test_mnemonic_at_current_params_is_left_alone(tmp_path: Path) -> None:
    """A file already at the shared parameters is not rewritten."""
    wallet = _wallet(tmp_path)
    EncryptedData.new(
        path=wallet.mnemonic_path, password=PASSWORD, plaintext_bytes=PHRASE
    ).store()
    original = wallet.mnemonic_path.read_bytes()

    with patch("operate.wallet.master.os.replace") as replace:
        wallet.upgrade_mnemonic_encryption(PASSWORD)

    replace.assert_not_called()
    assert wallet.mnemonic_path.read_bytes() == original


def test_missing_mnemonic_is_a_no_op(tmp_path: Path) -> None:
    """A wallet without a mnemonic file has nothing to re-encrypt."""
    wallet = _wallet(tmp_path)

    wallet.upgrade_mnemonic_encryption(PASSWORD)

    assert not wallet.mnemonic_path.exists()


def test_manager_upgrades_every_wallet() -> None:
    """The manager re-encrypts each wallet's mnemonic with the given password."""
    wallet = MagicMock()
    manager = MasterWalletManager.__new__(MasterWalletManager)

    with patch.object(MasterWalletManager, "__iter__", return_value=iter([wallet])):
        manager.upgrade_mnemonic_encryption(PASSWORD)

    wallet.upgrade_mnemonic_encryption.assert_called_once_with(PASSWORD)


def test_base_wallet_upgrade_is_abstract() -> None:
    """The base wallet leaves the upgrade to each ledger's wallet."""
    with pytest.raises(NotImplementedError):
        object.__new__(MasterWallet).upgrade_mnemonic_encryption(PASSWORD)
