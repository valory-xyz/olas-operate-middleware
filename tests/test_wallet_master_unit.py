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

"""Unit tests for operate/wallet/master.py – no blockchain required."""

import json
import typing as t
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from autonomy.chain.exceptions import ChainInteractionError, ChainTimeoutError
from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3
from web3.exceptions import TimeExhausted

from operate.constants import (
    CLEAR_DELEGATION_GAS_ESTIMATE_MULTIPLIER,
    CLEAR_DELEGATION_RETRIES,
    CLEAR_DELEGATION_TIMEOUT,
    MSG_SAFE_CREATED_TRANSFER_FAILED,
    ZERO_ADDRESS,
)
from operate.exceptions import (
    BackupOwnerCheckFailedError,
    BackupOwnerInvalidError,
    BackupOwnerNotLinkedError,
)
from operate.funding_run.manager import LOCK_TIMEOUT
from operate.ledger.profiles import CONTRACTS, DEFAULT_EOA_TOPUPS, WRAPPED_NATIVE_ASSET
from operate.operate_types import Chain, LedgerType
from operate.utils.gnosis import BatchResult, Transfer
from operate.utils.safe_address import expected_pearl_wallet, pearl_wallet_salt
from operate.wallet.master import (
    CreateSafeStatus,
    DrainResult,
    EthereumMasterWallet,
    InsufficientFundsException,
    MasterWallet,
    MasterWalletManager,
)

# ---------------------------------------------------------------------------
# Test fixtures / helpers
# ---------------------------------------------------------------------------

EOA_ADDR = "0x" + "a" * 40  # valid lowercase 40-hex-char Ethereum address
SAFE_ADDR = "0x" + "b" * 40
BACKUP_ADDR = "0x" + "c" * 40
TOKEN_ADDR = "0x" + "d" * 40


#: The Pearl Wallet of EOA_ADDR, the same on every chain.
EXPECTED_SAFE = expected_pearl_wallet(
    Chain.GNOSIS, EOA_ADDR, pearl_wallet_salt(EOA_ADDR)
)


def _no_wallet_yet() -> MagicMock:
    """A ledger API whose chain has nothing at the expected address."""
    ledger_api = MagicMock()
    ledger_api.api.eth.get_code.return_value = b""
    return ledger_api


def _make_wallet(
    tmp_path: Path,
    safes: t.Optional[t.Dict] = None,
    safe_chains: t.Optional[t.List] = None,
) -> EthereumMasterWallet:
    """Create a minimal EthereumMasterWallet without real key files."""
    wallet = EthereumMasterWallet(
        path=tmp_path,
        address=EOA_ADDR,
        safes=safes or {},
        safe_chains=safe_chains or [],
    )
    wallet._password = "password123"  # pylint: disable=protected-access  # nosec B105
    return wallet


def _write_ethereum_json(path: Path, data: dict) -> None:
    """Write ethereum.json into *path*."""
    (path / "ethereum.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# MasterWallet base class – password property
# ---------------------------------------------------------------------------


class TestMasterWalletPassword:
    """Tests for MasterWallet.password property."""

    def test_raises_when_not_set(self, tmp_path: Path) -> None:
        """Test that accessing password raises when _password is None."""
        wallet = _make_wallet(tmp_path)
        wallet._password = None  # pylint: disable=protected-access
        with pytest.raises(ValueError, match="Password not set"):
            _ = wallet.password

    def test_getter_returns_value(self, tmp_path: Path) -> None:
        """Test that getter returns the stored password."""
        wallet = _make_wallet(tmp_path)
        assert wallet.password == "password123"  # nosec B105

    def test_setter_updates_value(self, tmp_path: Path) -> None:
        """Test that setter updates stored password."""
        wallet = _make_wallet(tmp_path)
        wallet.password = "new_password"  # nosec B105
        assert wallet.password == "new_password"  # nosec B105


# ---------------------------------------------------------------------------
# MasterWallet – ledger_api static method
# ---------------------------------------------------------------------------


class TestMasterWalletLedgerApi:
    """Tests for MasterWallet.ledger_api static method (lines 129-131)."""

    def test_no_rpc_calls_get_default_ledger_api(self, tmp_path: Path) -> None:
        """Test that calling without rpc delegates to get_default_ledger_api."""
        wallet = _make_wallet(tmp_path)
        mock_api = MagicMock()
        with patch(
            "operate.wallet.master.get_default_ledger_api", return_value=mock_api
        ) as mock_fn:
            result = wallet.ledger_api(Chain.GNOSIS)
        mock_fn.assert_called_once_with(chain=Chain.GNOSIS)
        assert result is mock_api

    def test_with_rpc_calls_make_chain_ledger_api(self, tmp_path: Path) -> None:
        """Test that calling with rpc delegates to make_chain_ledger_api."""
        wallet = _make_wallet(tmp_path)
        mock_api = MagicMock()
        with patch(
            "operate.wallet.master.make_chain_ledger_api", return_value=mock_api
        ) as mock_fn:
            result = wallet.ledger_api(Chain.GNOSIS, rpc="http://rpc.test")
        mock_fn.assert_called_once_with(chain=Chain.GNOSIS, rpc="http://rpc.test")
        assert result is mock_api


# ---------------------------------------------------------------------------
# MasterWallet – abstract / unimplemented base-class methods
# ---------------------------------------------------------------------------


class TestMasterWalletAbstractMethods:
    """Test that MasterWallet stub methods raise NotImplementedError."""

    def _base(self) -> MasterWallet:
        """Return a bare MasterWallet instance (bypassing __init__)."""
        return object.__new__(MasterWallet)

    def test_transfer_raises(self) -> None:
        """Test that base transfer() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().transfer("0x", 1, Chain.GNOSIS)

    def test_transfer_from_safe_then_eoa_raises(self) -> None:
        """Test that base transfer_from_safe_then_eoa() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().transfer_from_safe_then_eoa("0x", 1, Chain.GNOSIS)

    def test_transfer_batch_raises(self) -> None:
        """Test that base transfer_batch() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().transfer_batch(Chain.GNOSIS, [("0x", ZERO_ADDRESS, 1)])

    def test_transfer_batch_from_safe_then_eoa_raises(self) -> None:
        """Test that base transfer_batch_from_safe_then_eoa() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().transfer_batch_from_safe_then_eoa(
                Chain.GNOSIS, [("0x", ZERO_ADDRESS, 1)]
            )

    def test_drain_raises(self) -> None:
        """Test that base drain() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().drain("0x", Chain.GNOSIS)

    def test_new_raises(self, tmp_path: Path) -> None:
        """Test that base new() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().new("pw", tmp_path)  # type: ignore[attr-defined]

    def test_decrypt_mnemonic_raises(self) -> None:
        """Test that base decrypt_mnemonic() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().decrypt_mnemonic("pw")  # type: ignore[attr-defined]

    def test_create_safe_raises(self) -> None:
        """Test that base create_safe() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().create_safe(Chain.GNOSIS)

    def test_update_backup_owner_raises(self) -> None:
        """Test that base update_backup_owner() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().update_backup_owner(Chain.GNOSIS)

    def test_update_password_raises(self) -> None:
        """Test that base update_password() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().update_password("new")  # type: ignore[attr-defined]

    def test_is_mnemonic_valid_raises(self) -> None:
        """Test that base is_mnemonic_valid() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().is_mnemonic_valid("word1 word2")  # type: ignore[attr-defined]

    def test_update_password_with_mnemonic_raises(self) -> None:
        """Test that base update_password_with_mnemonic() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().update_password_with_mnemonic(  # type: ignore[attr-defined]
                "mnemonic", "pw"
            )

    def test_extended_json_raises(self) -> None:
        """Test that base extended_json raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            _ = self._base().extended_json  # type: ignore[attr-defined]

    def test_migrate_format_raises(self, tmp_path: Path) -> None:
        """Test that base migrate_format() raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self._base().migrate_format(tmp_path)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# MasterWallet – get_balance
# ---------------------------------------------------------------------------


class TestMasterWalletGetBalance:
    """Tests for MasterWallet.get_balance (lines 213-248)."""

    def test_from_safe_no_safe_on_chain_raises(self, tmp_path: Path) -> None:
        """Test that querying safe balance without a safe raises ValueError."""
        wallet = _make_wallet(tmp_path)
        with pytest.raises(ValueError, match="does not have a Safe"):
            wallet.get_balance(Chain.GNOSIS, from_safe=True)

    def test_from_safe_uses_safe_address(self, tmp_path: Path) -> None:
        """Test that safe balance query uses the safe address."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        mock_api = MagicMock()
        with (
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=mock_api
            ),
            patch(
                "operate.wallet.master.get_asset_balance", return_value=999
            ) as mock_bal,
        ):
            result = wallet.get_balance(Chain.GNOSIS, from_safe=True)
        mock_bal.assert_called_once_with(
            ledger_api=mock_api, asset_address=ZERO_ADDRESS, address=SAFE_ADDR
        )
        assert result == 999

    def test_from_eoa_uses_eoa_address(self, tmp_path: Path) -> None:
        """Test that EOA balance query uses the EOA address."""
        wallet = _make_wallet(tmp_path)
        mock_api = MagicMock()
        with (
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=mock_api
            ),
            patch(
                "operate.wallet.master.get_asset_balance", return_value=42
            ) as mock_bal,
        ):
            result = wallet.get_balance(Chain.GNOSIS, from_safe=False)
        mock_bal.assert_called_once_with(
            ledger_api=mock_api, asset_address=ZERO_ADDRESS, address=EOA_ADDR
        )
        assert result == 42

    def test_custom_rpc_uses_make_chain_ledger_api(self, tmp_path: Path) -> None:
        """Test that providing rpc uses make_chain_ledger_api."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        mock_api = MagicMock()
        with (
            patch(
                "operate.wallet.master.make_chain_ledger_api", return_value=mock_api
            ) as mock_fn,
            patch("operate.wallet.master.get_asset_balance", return_value=0),
        ):
            wallet.get_balance(Chain.GNOSIS, from_safe=True, rpc="http://custom-rpc")
        mock_fn.assert_called_once_with(Chain.GNOSIS, "http://custom-rpc")


# ---------------------------------------------------------------------------
# EthereumMasterWallet – _pre_transfer_checks
# ---------------------------------------------------------------------------


class TestPreTransferChecks:
    """Tests for EthereumMasterWallet._pre_transfer_checks (lines 287-305)."""

    def test_zero_amount_raises(self, tmp_path: Path) -> None:
        """Test that amount=0 raises ValueError."""
        wallet = _make_wallet(tmp_path)
        with pytest.raises(ValueError, match="greater than zero"):
            wallet._pre_transfer_checks(  # pylint: disable=protected-access
                EOA_ADDR, 0, Chain.GNOSIS, from_safe=False
            )

    def test_negative_amount_raises(self, tmp_path: Path) -> None:
        """Test that negative amount raises ValueError."""
        wallet = _make_wallet(tmp_path)
        with pytest.raises(ValueError, match="greater than zero"):
            wallet._pre_transfer_checks(  # pylint: disable=protected-access
                EOA_ADDR, -1, Chain.GNOSIS, from_safe=False
            )

    def test_from_safe_no_safe_raises(self, tmp_path: Path) -> None:
        """Test that from_safe with missing safe raises ValueError."""
        wallet = _make_wallet(tmp_path)
        with pytest.raises(ValueError, match="does not have a Safe"):
            wallet._pre_transfer_checks(  # pylint: disable=protected-access
                EOA_ADDR, 100, Chain.GNOSIS, from_safe=True
            )

    def test_insufficient_balance_raises(self, tmp_path: Path) -> None:
        """Test that insufficient balance raises InsufficientFundsException."""
        wallet = _make_wallet(
            tmp_path,
            safes={Chain.GNOSIS: SAFE_ADDR},
            safe_chains=[Chain.GNOSIS],
        )
        with patch.object(wallet, "get_balance", return_value=50):
            with pytest.raises(InsufficientFundsException):
                wallet._pre_transfer_checks(  # pylint: disable=protected-access
                    EOA_ADDR, 100, Chain.GNOSIS, from_safe=True
                )

    def test_success_returns_checksummed_address(self, tmp_path: Path) -> None:
        """Test that valid transfer returns checksummed destination address."""
        wallet = _make_wallet(
            tmp_path,
            safes={Chain.GNOSIS: SAFE_ADDR},
            safe_chains=[Chain.GNOSIS],
        )
        with patch.object(wallet, "get_balance", return_value=500):
            result = wallet._pre_transfer_checks(  # pylint: disable=protected-access
                EOA_ADDR, 100, Chain.GNOSIS, from_safe=True
            )
        assert result == "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa"


# ---------------------------------------------------------------------------
# EthereumMasterWallet – _transfer_from_safe / _transfer_erc20_from_safe
# ---------------------------------------------------------------------------


class TestTransferFromSafe:
    """Tests for _transfer_from_safe and _transfer_erc20_from_safe."""

    def test_transfer_from_safe_calls_gnosis_transfer(self, tmp_path: Path) -> None:
        """Test that _transfer_from_safe delegates to transfer_from_safe gnosis util."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        mock_api = MagicMock()
        with (
            patch.object(wallet, "_pre_transfer_checks", return_value=EOA_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.wallet.master.transfer_from_safe", return_value="0xtxhash"
            ) as mock_transfer,
        ):
            result = wallet._transfer_from_safe(  # pylint: disable=protected-access
                EOA_ADDR, 100, Chain.GNOSIS
            )
        mock_transfer.assert_called_once()
        assert result == "0xtxhash"

    def test_transfer_erc20_from_safe_delegates(self, tmp_path: Path) -> None:
        """Test that _transfer_erc20_from_safe delegates to gnosis util."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        mock_api = MagicMock()
        with (
            patch.object(wallet, "_pre_transfer_checks", return_value=EOA_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.wallet.master.transfer_erc20_from_safe", return_value="0xtxerc"
            ) as mock_erc,
        ):
            result = (
                wallet._transfer_erc20_from_safe(  # pylint: disable=protected-access
                    TOKEN_ADDR, EOA_ADDR, 100, Chain.GNOSIS
                )
            )
        mock_erc.assert_called_once()
        assert result == "0xtxerc"


# ---------------------------------------------------------------------------
# EthereumMasterWallet – transfer() routing
# ---------------------------------------------------------------------------


class TestEthereumTransferRouting:
    """Tests for EthereumMasterWallet.transfer() routing (lines 467-498)."""

    def test_from_safe_native_calls_transfer_from_safe(self, tmp_path: Path) -> None:
        """Test that from_safe + ZERO_ADDRESS routes to _transfer_from_safe."""
        wallet = _make_wallet(tmp_path)
        with patch.object(wallet, "_transfer_from_safe", return_value="0xtx1") as mock:
            result = wallet.transfer(
                EOA_ADDR, 100, Chain.GNOSIS, asset=ZERO_ADDRESS, from_safe=True
            )
        mock.assert_called_once_with(
            to=EOA_ADDR, amount=100, chain=Chain.GNOSIS, rpc=None
        )
        assert result == "0xtx1"

    def test_from_safe_erc20_calls_transfer_erc20_from_safe(
        self, tmp_path: Path
    ) -> None:
        """Test that from_safe + erc20 routes to _transfer_erc20_from_safe."""
        wallet = _make_wallet(tmp_path)
        with patch.object(
            wallet, "_transfer_erc20_from_safe", return_value="0xtx2"
        ) as mock:
            result = wallet.transfer(
                EOA_ADDR, 100, Chain.GNOSIS, asset=TOKEN_ADDR, from_safe=True
            )
        mock.assert_called_once_with(
            token=TOKEN_ADDR, to=EOA_ADDR, amount=100, chain=Chain.GNOSIS, rpc=None
        )
        assert result == "0xtx2"

    def test_from_eoa_native_calls_transfer_from_eoa(self, tmp_path: Path) -> None:
        """Test that from_eoa + ZERO_ADDRESS routes to _transfer_from_eoa."""
        wallet = _make_wallet(tmp_path)
        with patch.object(wallet, "_transfer_from_eoa", return_value="0xtx3") as mock:
            result = wallet.transfer(
                EOA_ADDR, 100, Chain.GNOSIS, asset=ZERO_ADDRESS, from_safe=False
            )
        mock.assert_called_once_with(
            to=EOA_ADDR, amount=100, chain=Chain.GNOSIS, rpc=None
        )
        assert result == "0xtx3"

    def test_from_eoa_erc20_calls_transfer_erc20_from_eoa(self, tmp_path: Path) -> None:
        """Test that from_eoa + erc20 routes to _transfer_erc20_from_eoa."""
        wallet = _make_wallet(tmp_path)
        with patch.object(
            wallet, "_transfer_erc20_from_eoa", return_value="0xtx4"
        ) as mock:
            result = wallet.transfer(
                EOA_ADDR, 100, Chain.GNOSIS, asset=TOKEN_ADDR, from_safe=False
            )
        mock.assert_called_once_with(
            token=TOKEN_ADDR, to=EOA_ADDR, amount=100, chain=Chain.GNOSIS, rpc=None
        )
        assert result == "0xtx4"


# ---------------------------------------------------------------------------
# EthereumMasterWallet – transfer_from_safe_then_eoa
# ---------------------------------------------------------------------------


class TestTransferFromSafeThenEoa:
    """Tests for EthereumMasterWallet.transfer_from_safe_then_eoa (lines 513-563)."""

    def test_insufficient_combined_balance_raises(self, tmp_path: Path) -> None:
        """Test that insufficient total balance raises InsufficientFundsException."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # Use ERC20 (no DUST added). safe=5, eoa=5, total=10 < 100.
        with (
            patch.object(wallet, "get_balance", side_effect=[5, 5]),
            patch(
                "operate.wallet.master.format_asset_amount", return_value="100 TOKEN"
            ),
        ):
            with pytest.raises(InsufficientFundsException):
                wallet.transfer_from_safe_then_eoa(
                    EOA_ADDR, 100, Chain.GNOSIS, asset=TOKEN_ADDR
                )

    def test_safe_covers_full_amount(self, tmp_path: Path) -> None:
        """Test that when safe covers all, only one transfer is made from safe."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # safe_balance=200 >= amount=100; eoa not needed for initial check
        with (
            patch.object(wallet, "get_balance", return_value=200),
            patch.object(wallet, "transfer", return_value="0xtx_safe") as mock_transfer,
        ):
            result = wallet.transfer_from_safe_then_eoa(
                EOA_ADDR, 100, Chain.GNOSIS, asset=TOKEN_ADDR
            )
        assert "0xtx_safe" in result
        # Should have transferred from safe only
        first_call_kwargs = mock_transfer.call_args_list[0][1]
        assert first_call_kwargs["from_safe"] is True

    def test_safe_and_eoa_both_used(self, tmp_path: Path) -> None:
        """Test that when safe balance insufficient, EOA also used."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # safe=40, eoa=80, total=120 >= 100; safe < 100 so both used
        # get_balance called: once for safe, once for eoa in initial check,
        # then again for eoa after safe transfer (3 calls total)
        with (
            patch.object(wallet, "get_balance", side_effect=[40, 80, 80]),
            patch.object(wallet, "transfer", return_value="0xtx") as mock_transfer,
        ):
            result = wallet.transfer_from_safe_then_eoa(
                EOA_ADDR, 100, Chain.GNOSIS, asset=TOKEN_ADDR
            )
        assert len(result) == 2
        # First transfer from safe, second from eoa
        assert mock_transfer.call_args_list[0][1]["from_safe"] is True
        assert mock_transfer.call_args_list[1][1]["from_safe"] is False


# ---------------------------------------------------------------------------
# EthereumMasterWallet – drain
# ---------------------------------------------------------------------------


class TestEthereumDrain:
    """Tests for EthereumMasterWallet.drain (lines 573-588)."""

    def test_drain_skips_zero_balance_assets(self, tmp_path: Path) -> None:
        """Test that drain sends nothing when all balances are zero."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        with (
            patch.object(wallet, "get_balance", return_value=0),
            patch.object(wallet, "transfer") as mock_transfer,
            patch.object(wallet, "transfer_batch") as mock_batch,
        ):
            wallet.drain("0xWithdrawal", Chain.GNOSIS)
        mock_transfer.assert_not_called()
        mock_batch.assert_not_called()

    def test_drain_from_safe_batches_non_zero_assets(self, tmp_path: Path) -> None:
        """Safe drain sends all positive-balance assets in one transfer_batch call."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # 100 for the first asset, 0 for the rest.
        balance_side_effect = [100] + [0] * 20
        with (
            patch.object(wallet, "get_balance", side_effect=balance_side_effect),
            patch.object(
                wallet,
                "transfer_batch",
                side_effect=lambda chain, transfers, rpc=None: BatchResult(
                    tx_hash="0xbatch", sent=list(transfers)
                ),
            ) as mock_batch,
            patch.object(wallet, "transfer") as mock_transfer,
        ):
            moved, left = wallet.drain("0xWithdrawal", Chain.GNOSIS)
        mock_transfer.assert_not_called()
        mock_batch.assert_called_once()
        transfers = mock_batch.call_args.kwargs["transfers"]
        assert len(transfers) == 1
        assert transfers[0][0] == "0xWithdrawal"
        assert transfers[0][2] == 100
        assert list(moved.values()) == [100]
        assert left == []

    def test_drain_from_eoa_transfers_per_asset(self, tmp_path: Path) -> None:
        """EOA drain keeps the per-asset transfer loop (not batchable)."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        balance_side_effect = [100] + [0] * 20
        with (
            patch.object(wallet, "get_balance", side_effect=balance_side_effect),
            patch.object(wallet, "transfer") as mock_transfer,
            patch.object(wallet, "transfer_batch") as mock_batch,
        ):
            moved, left = wallet.drain("0xWithdrawal", Chain.GNOSIS, from_safe=False)
        mock_batch.assert_not_called()
        assert mock_transfer.call_count == 1
        call_kwargs = mock_transfer.call_args[1]
        assert call_kwargs["to"] == "0xWithdrawal"
        assert call_kwargs["amount"] == 100
        assert call_kwargs["from_safe"] is False
        assert list(moved.values()) == [100]
        assert left == []


# ---------------------------------------------------------------------------
# EthereumMasterWallet – new() error paths
# ---------------------------------------------------------------------------


class TestEthereumMasterWalletNew:
    """Tests for EthereumMasterWallet.new() FileExistsError paths."""

    def test_raises_when_wallet_file_exists(self, tmp_path: Path) -> None:
        """Test FileExistsError raised when ethereum.txt already exists."""
        (tmp_path / "ethereum.txt").write_text("existing", encoding="utf-8")
        with pytest.raises(FileExistsError, match="Wallet file already exists"):
            EthereumMasterWallet.new("password", tmp_path)

    def test_raises_when_mnemonic_file_exists(self, tmp_path: Path) -> None:
        """Test FileExistsError raised when mnemonic file already exists."""
        (tmp_path / "ethereum.mnemonic.json").write_text("{}", encoding="utf-8")
        with pytest.raises(FileExistsError, match="Mnemonic file already exists"):
            EthereumMasterWallet.new("password", tmp_path)


# ---------------------------------------------------------------------------
# EthereumMasterWallet – decrypt_mnemonic
# ---------------------------------------------------------------------------


class TestDecryptMnemonic:
    """Tests for EthereumMasterWallet.decrypt_mnemonic."""

    def test_returns_none_when_mnemonic_path_missing(self, tmp_path: Path) -> None:
        """Test that None is returned when the mnemonic file does not exist."""
        wallet = _make_wallet(tmp_path)
        result = wallet.decrypt_mnemonic("any_password")
        assert result is None

    def test_returns_word_list_when_mnemonic_exists(self, tmp_path: Path) -> None:
        """Test that mnemonic is decrypted and returned as a list of words."""
        wallet = _make_wallet(tmp_path)
        mock_encrypted = MagicMock()
        mock_encrypted.decrypt.return_value = b"word1 word2 word3"
        with (
            patch(
                "operate.wallet.master.EncryptedData.load", return_value=mock_encrypted
            ),
            patch.object(
                type(wallet),
                "mnemonic_path",
                new_callable=lambda: property(lambda self: tmp_path / "fake.json"),
            ),
        ):
            # Create the fake mnemonic file so the exists() check passes
            (tmp_path / "fake.json").write_text("{}", encoding="utf-8")
            result = wallet.decrypt_mnemonic("password")
        assert result == ["word1", "word2", "word3"]


# ---------------------------------------------------------------------------
# EthereumMasterWallet – is_mnemonic_valid
# ---------------------------------------------------------------------------


class TestIsMnemonicValid:
    """Tests for EthereumMasterWallet.is_mnemonic_valid."""

    def test_returns_false_on_invalid_mnemonic(self, tmp_path: Path) -> None:
        """Test that invalid mnemonic returns False without raising."""
        wallet = _make_wallet(tmp_path)
        # No key file exists — will raise internally and return False
        result = wallet.is_mnemonic_valid("invalid mnemonic phrase here")
        assert result is False

    def test_returns_false_on_exception(self, tmp_path: Path) -> None:
        """Test that any exception during mnemonic check returns False."""
        wallet = _make_wallet(tmp_path)
        with patch("operate.wallet.master.Web3") as mock_web3_cls:
            mock_web3_cls.return_value.eth.account.from_mnemonic.side_effect = (
                Exception("boom")
            )
            result = wallet.is_mnemonic_valid("word " * 12)
        assert result is False


# ---------------------------------------------------------------------------
# EthereumMasterWallet – update_password_with_mnemonic
# ---------------------------------------------------------------------------


class TestUpdatePasswordWithMnemonic:
    """Tests for EthereumMasterWallet.update_password_with_mnemonic."""

    def test_invalid_mnemonic_raises_value_error(self, tmp_path: Path) -> None:
        """Test that an invalid mnemonic raises ValueError."""
        wallet = _make_wallet(tmp_path)
        with patch.object(wallet, "is_mnemonic_valid", return_value=False):
            with pytest.raises(ValueError, match="mnemonic is not valid"):
                wallet.update_password_with_mnemonic("bad mnemonic", "new_pass")


# ---------------------------------------------------------------------------
# EthereumMasterWallet – migrate_format
# ---------------------------------------------------------------------------


class TestMigrateFormat:
    """Tests for EthereumMasterWallet.migrate_format (lines 857-918)."""

    def _base_data(self) -> dict:
        return {
            "address": EOA_ADDR,
            "safes": {"gnosis": SAFE_ADDR},
            "safe_chains": ["gnosis"],
            "ledger_type": "ethereum",
            "canonical_backup_owner": None,
        }

    def test_migrates_old_safe_key_to_safes_dict(self, tmp_path: Path) -> None:
        """Test migration of old 'safe' key into 'safes' dict."""
        data = {
            "address": EOA_ADDR,
            "safe": SAFE_ADDR,
            "safe_chains": ["gnosis"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is True
        result = json.loads((tmp_path / "ethereum.json").read_text())
        assert "safes" in result
        assert result["safes"]["gnosis"] == SAFE_ADDR
        assert "safe" not in result

    def test_migrates_integer_chain_in_safe_chains(self, tmp_path: Path) -> None:
        """Test migration of integer chain index to string name in safe_chains."""
        data = self._base_data()
        data["safe_chains"] = [2]  # index 2 = "gnosis" in old_to_new_chains
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is True
        result = json.loads((tmp_path / "ethereum.json").read_text())
        assert "gnosis" in result["safe_chains"]

    def test_migrates_integer_ledger_type(self, tmp_path: Path) -> None:
        """Test migration of integer ledger_type to string."""
        data = self._base_data()
        data["ledger_type"] = 0  # index 0 = "ethereum"
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is True
        result = json.loads((tmp_path / "ethereum.json").read_text())
        assert result["ledger_type"] == "ethereum"

    def test_migrates_numeric_chain_key_in_safes(self, tmp_path: Path) -> None:
        """Test migration of numeric string chain key to chain name."""
        data = self._base_data()
        data["safes"] = {"2": SAFE_ADDR}  # "2" is numeric → "gnosis"
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is True
        result = json.loads((tmp_path / "ethereum.json").read_text())
        assert "gnosis" in result["safes"]
        assert "2" not in result["safes"]

    def test_migrates_optimistic_to_optimism_in_safes(self, tmp_path: Path) -> None:
        """Test migration of 'optimistic' key to 'optimism' in safes."""
        data = self._base_data()
        data["safes"] = {"optimistic": SAFE_ADDR, "gnosis": SAFE_ADDR}
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is True
        result = json.loads((tmp_path / "ethereum.json").read_text())
        assert "optimism" in result["safes"]
        assert "optimistic" not in result["safes"]

    def test_migrates_optimistic_to_optimism_in_safe_chains(
        self, tmp_path: Path
    ) -> None:
        """Test migration of 'optimistic' entry to 'optimism' in safe_chains."""
        data = self._base_data()
        data["safe_chains"] = ["gnosis", "optimistic"]
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is True
        result = json.loads((tmp_path / "ethereum.json").read_text())
        assert "optimism" in result["safe_chains"]
        assert "optimistic" not in result["safe_chains"]

    def test_no_migration_needed_returns_false(self, tmp_path: Path) -> None:
        """Test that already-current format returns False (no migration)."""
        data = self._base_data()
        _write_ethereum_json(tmp_path, data)
        migrated = EthereumMasterWallet.migrate_format(tmp_path)
        assert migrated is False


# ---------------------------------------------------------------------------
# EthereumMasterWallet – load (chain key normalisation)
# ---------------------------------------------------------------------------


class TestEthereumMasterWalletLoad:
    """Tests for EthereumMasterWallet.load (line 851 – chain normalisation)."""

    def test_load_normalises_chain_keys_to_enum(self, tmp_path: Path) -> None:
        """Test that load converts string chain keys to Chain enum."""
        data = {
            "address": EOA_ADDR,
            "safes": {"gnosis": SAFE_ADDR},
            "safe_chains": ["gnosis"],
            "ledger_type": "ethereum",
            "safe_nonce": None,
        }
        _write_ethereum_json(tmp_path, data)
        wallet = EthereumMasterWallet.load(tmp_path)
        assert Chain.GNOSIS in wallet.safes
        assert wallet.safes[Chain.GNOSIS] == SAFE_ADDR


# ---------------------------------------------------------------------------
# EthereumMasterWallet – create_safe
# ---------------------------------------------------------------------------


class TestCreateSafe:
    """Tests for EthereumMasterWallet.create_safe (lines 704-727)."""

    def test_chain_already_in_safes_returns_none(self, tmp_path: Path) -> None:
        """Test that no safe is created when chain already in safes."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        mock_api = MagicMock()
        with (
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.create_gnosis_safe") as mock_create,
        ):
            result = wallet.create_safe(Chain.GNOSIS)
        mock_create.assert_not_called()
        assert result is None

    def test_new_chain_creates_safe(self, tmp_path: Path) -> None:
        """Test that a new safe is created for a new chain."""
        wallet = _make_wallet(tmp_path)
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        mock_api = _no_wallet_yet()
        with (
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.wallet.master.create_gnosis_safe",
                return_value=(EXPECTED_SAFE, "0xtxhash"),
            ) as mock_create,
            patch("operate.wallet.master.get_owners", return_value=[EOA_ADDR]),
            patch.object(wallet, "store"),
        ):
            result = wallet.create_safe(Chain.GNOSIS)
        mock_create.assert_called_once()
        assert result == "0xtxhash"
        assert Chain.GNOSIS in wallet.safes
        assert wallet.safes[Chain.GNOSIS] == EXPECTED_SAFE

    def test_backup_owner_triggers_add_owner(self, tmp_path: Path) -> None:
        """Test that providing backup_owner calls add_owner."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        mock_api = MagicMock()
        with (
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.add_owner") as mock_add,
        ):
            wallet.create_safe(Chain.GNOSIS, backup_owner=BACKUP_ADDR)
        mock_add.assert_called_once()
        assert mock_add.call_args[1]["owner"] == BACKUP_ADDR


# ---------------------------------------------------------------------------
# EthereumMasterWallet – update_backup_owner
# ---------------------------------------------------------------------------


class TestUpdateBackupOwner:
    """Tests for EthereumMasterWallet.update_backup_owner (lines 736-791)."""

    def _patch_ledger_api(self, wallet: EthereumMasterWallet) -> MagicMock:
        """Return a patched ledger_api mock."""
        mock_api = MagicMock()
        wallet.ledger_api = MagicMock(return_value=mock_api)  # type: ignore[method-assign]
        return mock_api

    def test_chain_not_in_safes_raises(self, tmp_path: Path) -> None:
        """Test ValueError raised when chain has no safe."""
        wallet = _make_wallet(tmp_path)
        self._patch_ledger_api(wallet)
        with pytest.raises(ValueError, match="does not have a Safe"):
            wallet.update_backup_owner(Chain.GNOSIS)

    def test_more_than_two_owners_raises(self, tmp_path: Path) -> None:
        """Test RuntimeError raised when safe has more than 2 owners."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        self._patch_ledger_api(wallet)
        with patch(
            "operate.utils.gnosis.get_owners",
            return_value=["0xA", "0xB", "0xC"],
        ):
            with pytest.raises(RuntimeError, match="more than 2 owners"):
                wallet.update_backup_owner(Chain.GNOSIS)

    def test_backup_owner_equal_to_safe_raises(self, tmp_path: Path) -> None:
        """Test ValueError when backup_owner == safe address."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        self._patch_ledger_api(wallet)
        with patch(
            "operate.utils.gnosis.get_owners",
            return_value=[wallet.address, BACKUP_ADDR],
        ):
            with pytest.raises(ValueError, match="cannot be set as the Safe backup"):
                wallet.update_backup_owner(Chain.GNOSIS, backup_owner=SAFE_ADDR)

    def test_backup_owner_equal_to_master_raises(self, tmp_path: Path) -> None:
        """Test ValueError when backup_owner == master wallet address."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        self._patch_ledger_api(wallet)
        with patch(
            "operate.utils.gnosis.get_owners",
            return_value=[wallet.address],
        ):
            with pytest.raises(ValueError, match="master wallet cannot be set"):
                wallet.update_backup_owner(Chain.GNOSIS, backup_owner=wallet.address)

    def test_master_not_in_owners_returns_false(self, tmp_path: Path) -> None:
        """Test False returned when master address not in owners list."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        self._patch_ledger_api(wallet)
        with patch(
            "operate.utils.gnosis.get_owners",
            return_value=["0x" + "e" * 40],  # master address absent
        ):
            result = wallet.update_backup_owner(Chain.GNOSIS, backup_owner=BACKUP_ADDR)
        assert result is False

    def test_same_backup_owner_returns_false(self, tmp_path: Path) -> None:
        """Test False returned when backup_owner already matches current one."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        self._patch_ledger_api(wallet)
        with patch(
            "operate.utils.gnosis.get_owners",
            return_value=[wallet.address, BACKUP_ADDR],
        ):
            result = wallet.update_backup_owner(Chain.GNOSIS, backup_owner=BACKUP_ADDR)
        assert result is False

    def test_add_new_backup_owner_returns_true(self, tmp_path: Path) -> None:
        """Test that adding a new backup owner calls add_owner and returns True."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        self._patch_ledger_api(wallet)
        # Only master as owner → no existing backup
        with (
            patch("operate.utils.gnosis.get_owners", return_value=[wallet.address]),
            patch("operate.wallet.master.add_owner") as mock_add,
        ):
            result = wallet.update_backup_owner(Chain.GNOSIS, backup_owner=BACKUP_ADDR)
        mock_add.assert_called_once()
        assert result is True

    def test_remove_backup_owner_returns_true(self, tmp_path: Path) -> None:
        """Test that removing backup owner calls remove_owner and returns True."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        self._patch_ledger_api(wallet)
        with (
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[wallet.address, BACKUP_ADDR],
            ),
            patch("operate.wallet.master.remove_owner") as mock_remove,
        ):
            result = wallet.update_backup_owner(
                Chain.GNOSIS, backup_owner=None
            )  # remove
        mock_remove.assert_called_once()
        assert result is True

    def test_swap_backup_owner_returns_true(self, tmp_path: Path) -> None:
        """Test that swapping backup owner calls swap_owner and returns True."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        self._patch_ledger_api(wallet)
        new_backup = "0x" + "f" * 40
        with (
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[wallet.address, BACKUP_ADDR],
            ),
            patch("operate.wallet.master.swap_owner") as mock_swap,
        ):
            result = wallet.update_backup_owner(Chain.GNOSIS, backup_owner=new_backup)
        mock_swap.assert_called_once()
        assert result is True


# ---------------------------------------------------------------------------
# MasterWalletManager
# ---------------------------------------------------------------------------


class TestMasterWalletManager:
    """Tests for MasterWalletManager (lines 926-1048)."""

    def test_password_raises_when_none(self, tmp_path: Path) -> None:
        """Test that password property raises ValueError when not set."""
        manager = MasterWalletManager(path=tmp_path)
        with pytest.raises(ValueError, match="Password not set"):
            _ = manager.password

    def test_password_getter_returns_value(self, tmp_path: Path) -> None:
        """Test that password getter returns stored value."""
        manager = MasterWalletManager(path=tmp_path, password="secret")  # nosec B106
        assert manager.password == "secret"  # nosec B105

    def test_password_setter(self, tmp_path: Path) -> None:
        """Test that password setter updates value."""
        manager = MasterWalletManager(path=tmp_path)
        manager.password = "new_secret"  # nosec B105
        assert manager.password == "new_secret"  # nosec B105

    def test_setup_creates_directory(self, tmp_path: Path) -> None:
        """Test that setup() creates the wallet directory."""
        wallet_dir = tmp_path / "wallets"
        manager = MasterWalletManager(path=wallet_dir)
        result = manager.setup()
        assert wallet_dir.exists()
        assert result is manager  # returns self

    def test_create_unsupported_ledger_raises(self, tmp_path: Path) -> None:
        """Test that create() raises ValueError for unsupported ledger type."""
        manager = MasterWalletManager(path=tmp_path, password="pass")  # nosec B106
        with pytest.raises(ValueError, match="is not supported"):
            manager.create("not_a_real_ledger_type")  # type: ignore[arg-type]

    def test_exists_returns_false_when_files_missing(self, tmp_path: Path) -> None:
        """Test that exists() returns False when wallet files are absent."""
        manager = MasterWalletManager(path=tmp_path)
        assert manager.exists(LedgerType.ETHEREUM) is False

    def test_exists_returns_true_when_files_present(self, tmp_path: Path) -> None:
        """Test that exists() returns True when both config and key files exist."""
        (tmp_path / "ethereum.json").write_text("{}", encoding="utf-8")
        (tmp_path / "ethereum.txt").write_text("{}", encoding="utf-8")
        manager = MasterWalletManager(path=tmp_path)
        assert manager.exists(LedgerType.ETHEREUM) is True

    def test_load_unsupported_ledger_raises(self, tmp_path: Path) -> None:
        """Test that load() raises ValueError for unsupported ledger type."""
        manager = MasterWalletManager(path=tmp_path, password="pass")  # nosec B106
        with pytest.raises(ValueError, match="is not supported"):
            manager.load("not_a_real_ledger_type")  # type: ignore[arg-type]

    def test_load_sets_password_on_wallet(self, tmp_path: Path) -> None:
        """Test that load() sets the manager password on the loaded wallet."""
        test_password = "mgr_pass"  # nosec B105
        data = {
            "address": EOA_ADDR,
            "safes": {"gnosis": SAFE_ADDR},
            "safe_chains": ["gnosis"],
            "ledger_type": "ethereum",
            "safe_nonce": None,
        }
        _write_ethereum_json(tmp_path, data)
        manager = MasterWalletManager(
            path=tmp_path, password=test_password
        )  # nosec B106
        wallet = manager.load(LedgerType.ETHEREUM)
        assert wallet.password == test_password


# ---------------------------------------------------------------------------
# EthereumMasterWallet – _transfer_from_eoa (lines 307-367)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "asset"),
    [(1_000, ZERO_ADDRESS), (500, ZERO_ADDRESS), (500, TOKEN_ADDR)],
    ids=["native-drain", "native", "erc20"],
)
def test_a_reverted_eoa_transfer_raises(
    tmp_path: Path, amount: int, asset: str
) -> None:
    """It isn't reported as sent, and isn't tried again."""
    wallet = _make_wallet(tmp_path)
    wallet._crypto = MagicMock()  # pylint: disable=protected-access
    settler = MagicMock()
    settler.transact.return_value.settle.return_value.tx_receipt = {"status": 0}
    with (
        patch.object(wallet, "get_balance", return_value=1_000),
        patch.object(wallet, "ledger_api"),
        patch("operate.wallet.master.estimate_transfer_tx_fee", return_value=100),
        patch("operate.wallet.master.TxSettler", return_value=settler),
        pytest.raises(ChainInteractionError, match="reverted on-chain"),
    ):
        wallet.transfer(SAFE_ADDR, amount, Chain.GNOSIS, asset=asset, from_safe=False)
    settler.transact.assert_called_once()


class TestTransferFromEoa:
    """Tests for EthereumMasterWallet._transfer_from_eoa (lines 307-367)."""

    def test_happy_path_calls_tx_settler(self, tmp_path: Path) -> None:
        """Test that _transfer_from_eoa calls TxSettler and returns tx_hash (covers lines 311-367 including _build_tx inner function)."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()
        mock_api.get_transfer_transaction.return_value = {"tx": "data"}
        mock_api.update_with_gas_estimate.return_value = {"tx": "updated"}

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.return_value = mock_settler_inst
        mock_settler_inst.tx_hash = "0xtxhash"

        def settler_side_effect(**kwargs: t.Any) -> MagicMock:
            kwargs["tx_builder"]()  # call _build_tx to cover its body
            return mock_settler_inst

        with (
            patch.object(wallet, "get_balance", return_value=1000),
            patch("operate.wallet.master.estimate_transfer_tx_fee", return_value=100),
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", side_effect=settler_side_effect),
        ):
            result = wallet._transfer_from_eoa(  # pylint: disable=protected-access
                SAFE_ADDR, 500, Chain.GNOSIS
            )

        assert result == "0xtxhash"

    def test_drain_mode_raises_when_fee_exceeds_balance(self, tmp_path: Path) -> None:
        """Test that _transfer_from_eoa raises InsufficientFundsException when gas fee exceeds balance in drain mode."""
        wallet = _make_wallet(tmp_path)
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        mock_api = MagicMock()
        # balance=50, tx_fee=80: balance - tx_fee = -30 < 50 <= 50, so drain branch
        # drain_amount = 50 - 80*1.10 = -38 which is <=0, so raise immediately
        with (
            patch.object(wallet, "get_balance", return_value=50),
            patch("operate.wallet.master.estimate_transfer_tx_fee", return_value=80),
            patch.object(wallet, "ledger_api", return_value=mock_api),
        ):
            with pytest.raises(InsufficientFundsException):
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 50, Chain.GNOSIS
                )

    def test_gas_spike_raises_insufficient_funds(self, tmp_path: Path) -> None:
        """Test that _transfer_from_eoa re-raises gas spike ValueError as InsufficientFundsException."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()
        mock_api.get_transfer_transaction.return_value = {"tx": "data"}
        mock_api.update_with_gas_estimate.return_value = {"tx": "updated"}

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.side_effect = ValueError(
            "insufficient funds for gas * price + value"
        )

        with (
            patch.object(wallet, "get_balance", return_value=1000),
            patch("operate.wallet.master.estimate_transfer_tx_fee", return_value=100),
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", return_value=mock_settler_inst),
        ):
            with pytest.raises(InsufficientFundsException) as exc_info:
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 500, Chain.GNOSIS
                )

        assert exc_info.value.chain == "gnosis"

    def test_chain_interaction_error_gas_spike_raises_insufficient_funds(
        self, tmp_path: Path
    ) -> None:
        """Test that _transfer_from_eoa re-raises gas spike ChainInteractionError as InsufficientFundsException."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()
        mock_api.get_transfer_transaction.return_value = {"tx": "data"}
        mock_api.update_with_gas_estimate.return_value = {"tx": "updated"}

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.side_effect = ChainInteractionError(
            "max fee per gas less than block base fee"
        )

        with (
            patch.object(wallet, "get_balance", return_value=1000),
            patch("operate.wallet.master.estimate_transfer_tx_fee", return_value=100),
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", return_value=mock_settler_inst),
        ):
            with pytest.raises(InsufficientFundsException) as exc_info:
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 500, Chain.GNOSIS
                )

        assert exc_info.value.chain == "gnosis"

    def test_non_gas_error_propagates(self, tmp_path: Path) -> None:
        """Non-gas ValueError from _transfer_from_eoa propagates unchanged without being wrapped."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()
        mock_api.get_transfer_transaction.return_value = {"tx": "data"}
        mock_api.update_with_gas_estimate.return_value = {"tx": "updated"}

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.side_effect = ValueError("contract reverted")

        with (
            patch.object(wallet, "get_balance", return_value=1000),
            patch("operate.wallet.master.estimate_transfer_tx_fee", return_value=100),
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", return_value=mock_settler_inst),
        ):
            with pytest.raises(ValueError, match="contract reverted"):
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 500, Chain.GNOSIS
                )


# ---------------------------------------------------------------------------
# EthereumMasterWallet – _transfer_erc20_from_eoa (lines 407-455)
# ---------------------------------------------------------------------------


class TestTransferErc20FromEoa:
    """Tests for EthereumMasterWallet._transfer_erc20_from_eoa (lines 407-455)."""

    def test_happy_path_calls_tx_settler(self, tmp_path: Path) -> None:
        """Test that _transfer_erc20_from_eoa calls TxSettler and covers _build_transfer_tx body (lines 416-455)."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet._crypto = MagicMock()  # pylint: disable=protected-access

        mock_api = MagicMock()
        mock_instance = MagicMock()
        mock_instance.functions.transfer.return_value.build_transaction.return_value = {
            "tx": "erc20_data"
        }

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.return_value = mock_settler_inst
        mock_settler_inst.tx_hash = "0xerc20hash"

        def settler_side_effect(**kwargs: t.Any) -> MagicMock:
            kwargs["tx_builder"]()  # call _build_transfer_tx to cover its body
            return mock_settler_inst

        with (
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.registry_contracts") as mock_registry,
            patch("operate.wallet.master.update_tx_with_gas_pricing"),
            patch("operate.wallet.master.update_tx_with_gas_estimate"),
            patch("operate.wallet.master.TxSettler", side_effect=settler_side_effect),
        ):
            mock_registry.erc20.get_instance.return_value = mock_instance
            result = (
                wallet._transfer_erc20_from_eoa(  # pylint: disable=protected-access
                    TOKEN_ADDR, SAFE_ADDR, 100, Chain.GNOSIS
                )
            )

        assert result == "0xerc20hash"

    def test_gas_spike_raises_insufficient_funds(self, tmp_path: Path) -> None:
        """Test that _transfer_erc20_from_eoa re-raises gas spike ValueError as InsufficientFundsException."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet._crypto = MagicMock()  # pylint: disable=protected-access

        mock_api = MagicMock()

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.side_effect = ValueError(
            "insufficient funds for gas * price + value"
        )

        with (
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.registry_contracts"),
            patch("operate.wallet.master.update_tx_with_gas_pricing"),
            patch("operate.wallet.master.update_tx_with_gas_estimate"),
            patch(
                "operate.wallet.master.TxSettler",
                return_value=mock_settler_inst,
            ),
        ):
            with pytest.raises(InsufficientFundsException) as exc_info:
                wallet._transfer_erc20_from_eoa(  # pylint: disable=protected-access
                    TOKEN_ADDR, SAFE_ADDR, 100, Chain.GNOSIS
                )

        assert exc_info.value.chain == "gnosis"

    def test_chain_interaction_error_gas_spike_raises_insufficient_funds(
        self, tmp_path: Path
    ) -> None:
        """Test that _transfer_erc20_from_eoa re-raises gas spike ChainInteractionError as InsufficientFundsException."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet._crypto = MagicMock()  # pylint: disable=protected-access

        mock_api = MagicMock()

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.side_effect = ChainInteractionError(
            "max fee per gas less than block base fee"
        )

        with (
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.registry_contracts"),
            patch("operate.wallet.master.update_tx_with_gas_pricing"),
            patch("operate.wallet.master.update_tx_with_gas_estimate"),
            patch(
                "operate.wallet.master.TxSettler",
                return_value=mock_settler_inst,
            ),
        ):
            with pytest.raises(InsufficientFundsException) as exc_info:
                wallet._transfer_erc20_from_eoa(  # pylint: disable=protected-access
                    TOKEN_ADDR, SAFE_ADDR, 100, Chain.GNOSIS
                )

        assert exc_info.value.chain == "gnosis"

    def test_non_gas_error_propagates(self, tmp_path: Path) -> None:
        """Test that _transfer_erc20_from_eoa lets non-gas errors propagate unchanged."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet._crypto = MagicMock()  # pylint: disable=protected-access

        mock_api = MagicMock()

        mock_settler_inst = MagicMock()
        mock_settler_inst.transact.return_value = mock_settler_inst
        mock_settler_inst.settle.side_effect = ValueError("contract reverted")

        with (
            patch.object(wallet, "_pre_transfer_checks", return_value=SAFE_ADDR),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.registry_contracts"),
            patch("operate.wallet.master.update_tx_with_gas_pricing"),
            patch("operate.wallet.master.update_tx_with_gas_estimate"),
            patch(
                "operate.wallet.master.TxSettler",
                return_value=mock_settler_inst,
            ),
        ):
            with pytest.raises(ValueError, match="contract reverted"):
                wallet._transfer_erc20_from_eoa(  # pylint: disable=protected-access
                    TOKEN_ADDR, SAFE_ADDR, 100, Chain.GNOSIS
                )


# ---------------------------------------------------------------------------
# EthereumMasterWallet – transfer_from_safe_then_eoa native ZERO_ADDRESS paths
# ---------------------------------------------------------------------------


class TestTransferFromSafeThenEoaNative:
    """Tests for native ZERO_ADDRESS path in transfer_from_safe_then_eoa (lines 519, 546, 555)."""

    def test_native_dust_gas_deduction_and_eoa_drain(self, tmp_path: Path) -> None:
        """Test ZERO_ADDRESS path: DUST added (519), gas deducted (546), EOA balance set as amount (555)."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # Setup: safe=50, eoa=100 initially; eoa=60 re-fetched after safe transfer
        # amount=120: safe covers 50, EOA needed for remaining 70
        # After gas deduction of 5: remaining = 65
        # Re-fetched eoa_balance = 60 <= 65, so amount = 60 (line 555)
        balance_side_effect = [50, 100, 60]

        with (
            patch.object(wallet, "get_balance", side_effect=balance_side_effect),
            patch.object(wallet, "transfer", side_effect=["0xtx_safe", "0xtx_eoa"]),
            patch("operate.wallet.master.gas_fees_spent_in_tx", return_value=5),
            patch.object(wallet, "ledger_api", return_value=MagicMock()),
        ):
            result = wallet.transfer_from_safe_then_eoa(
                SAFE_ADDR, 120, Chain.GNOSIS, asset=ZERO_ADDRESS
            )

        assert "0xtx_safe" in result
        assert "0xtx_eoa" in result


# ---------------------------------------------------------------------------
# EthereumMasterWallet – create_safe with safes=None
# ---------------------------------------------------------------------------


class TestCreateSafeWithNoneSafes:
    """Test that create_safe initializes safes dict when safes is None (line 707)."""

    def test_create_safe_initializes_safes_when_none(self, tmp_path: Path) -> None:
        """Test that create_safe sets safes={} when self.safes is None (covers line 707)."""
        wallet = EthereumMasterWallet(
            path=tmp_path,
            address=EOA_ADDR,
            safes=None,  # type: ignore[arg-type]
            safe_chains=[],
        )
        wallet._password = (
            "password123"  # pylint: disable=protected-access  # nosec B105
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access

        mock_api = _no_wallet_yet()
        with (
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.wallet.master.create_gnosis_safe",
                return_value=(EXPECTED_SAFE, "0xtxhash"),
            ),
            patch("operate.wallet.master.get_owners", return_value=[EOA_ADDR]),
            patch.object(wallet, "store"),
        ):
            wallet.create_safe(Chain.GNOSIS)

        assert wallet.safes is not None
        assert isinstance(wallet.safes, dict)
        assert Chain.GNOSIS in wallet.safes


# ---------------------------------------------------------------------------
# EthereumMasterWallet – extended_json property (lines 793-839)
# ---------------------------------------------------------------------------


class TestExtendedJson:
    """Tests for EthereumMasterWallet.extended_json property (lines 793-839)."""

    def test_extended_json_returns_enriched_wallet_info(self, tmp_path: Path) -> None:
        """Test extended_json property builds wallet info with balances, owners (covers lines 793-839)."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )

        mock_api = MagicMock()

        with (
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR, BACKUP_ADDR],
            ),
            patch.object(wallet, "get_balance", return_value=1000),
            patch("operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID", {}),
        ):
            result = wallet.extended_json

        assert result["extended_json"] is True
        assert "balances" in result
        assert "all_safes_have_backup_owner" in result
        # BACKUP_ADDR is backup owner after removing EOA_ADDR → at least 1 backup owner
        assert result["all_safes_have_backup_owner"] is True
        assert "consistent_safe_address" in result
        assert "consistent_backup_owner" in result
        assert "consistent_backup_owner_count" in result
        # Safes is {Chain.GNOSIS: SAFE_ADDR} → 1 unique value → consistent
        assert result["consistent_safe_address"] is True
        # 1 owner set → consistent
        assert result["consistent_backup_owner"] is True


# ---------------------------------------------------------------------------
# EthereumMasterWallet – drain() transfer exception (new except block)
# ---------------------------------------------------------------------------


class TestEthereumDrainTransferException:
    """Tests for the exception handling in EthereumMasterWallet.drain."""

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("tx broadcast failed"),
            InsufficientFundsException("gas spike", chain=Chain.GNOSIS.value),
        ],
    )
    def test_drain_raises_the_error_of_the_batch(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """A Safe that isn't drained is no success for the caller."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # balance_side_effect: first asset has 100, rest are 0
        balance_side_effect = [100] + [0] * 20
        with (
            patch.object(wallet, "get_balance", side_effect=balance_side_effect),
            patch.object(wallet, "transfer_batch", side_effect=error),
            pytest.raises(type(error)) as raised,
        ):
            wallet.drain("0xWithdrawal", Chain.GNOSIS)
        assert raised.value is error

    @staticmethod
    def _drain_eoa(
        tmp_path: Path, balances: t.List[t.Any], transfer: t.Any = ()
    ) -> t.Tuple[DrainResult, MagicMock]:
        """Drain an EOA with one token; a native transfer needs at least 12 native units."""
        wallet = _make_wallet(tmp_path)
        with (
            patch.object(wallet, "get_balance", side_effect=balances) as get_balance,
            patch.object(wallet, "transfer", side_effect=transfer) as mock_transfer,
            patch(
                "operate.wallet.master.estimate_transfer_tx_fee", return_value=10
            ) as estimate,
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {Chain.GNOSIS.id: [TOKEN_ADDR]},
            ),
        ):
            result = wallet.drain(
                "0xWithdrawal", Chain.GNOSIS, from_safe=False, rpc="https://rpc.test"
            )
        for read in get_balance.call_args_list:
            assert read.kwargs["from_safe"] is False
            assert read.kwargs["rpc"] == "https://rpc.test"
        assert get_balance.call_args.kwargs["asset"] == ZERO_ADDRESS
        for asked in estimate.call_args_list:
            assert asked.kwargs == {
                "chain": Chain.GNOSIS,
                "sender_address": wallet.address,
                "to": "0xWithdrawal",
            }
        return result, mock_transfer

    def test_a_failed_eoa_transfer_leaves_its_asset(self, tmp_path: Path) -> None:
        """The other assets are still moved."""
        errors = [RuntimeError("tx broadcast failed"), "0xhash"]
        result, _ = self._drain_eoa(tmp_path, [100, 50, 50], errors)
        assert result == DrainResult(moved={ZERO_ADDRESS: 50}, left=[TOKEN_ADDR])

    def test_eoa_drain_sends_the_native_balance_that_gas_left(
        self, tmp_path: Path
    ) -> None:
        """The token transfer's gas is taken off before the native transfer."""
        result, transfer = self._drain_eoa(tmp_path, [100, 50, 43], ["0x1", "0x2"])
        assert result == DrainResult(moved={TOKEN_ADDR: 100, ZERO_ADDRESS: 43}, left=[])
        assert transfer.call_args.kwargs["amount"] == 43
        assert transfer.call_args.kwargs["rpc"] == "https://rpc.test"

    @pytest.mark.parametrize(("native", "sent"), [(11, False), (12, True)])
    def test_eoa_drain_skips_native_that_cannot_pay_its_gas(
        self, tmp_path: Path, native: int, sent: bool
    ) -> None:
        """Such a rest can't be moved, so it isn't reported either."""
        result, transfer = self._drain_eoa(tmp_path, [0, native, native], ["0x1"])
        assert transfer.called is sent
        assert result == DrainResult(moved={ZERO_ADDRESS: 12} if sent else {}, left=[])

    def test_unreadable_native_balance_is_left(self, tmp_path: Path) -> None:
        """It can't be told how much there is, so the asset is reported."""
        result, _ = self._drain_eoa(tmp_path, [0, 50, ConnectionError("down")])
        assert result == DrainResult(moved={}, left=[ZERO_ADDRESS])

    def test_drain_batch_all_prefiltered_leaves_every_asset(
        self, tmp_path: Path
    ) -> None:
        """A batch without any transfer moves nothing."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        with (
            patch.object(wallet, "get_balance", side_effect=[100, 50]),
            patch.object(
                wallet,
                "transfer_batch",
                return_value=BatchResult(tx_hash=None, sent=[]),
            ),
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {Chain.GNOSIS.id: [TOKEN_ADDR]},
            ),
        ):
            result = wallet.drain("0xWithdrawal", Chain.GNOSIS)
        assert result == DrainResult(moved={}, left=[TOKEN_ADDR, ZERO_ADDRESS])

    def test_drain_returns_moved_assets_on_success(self, tmp_path: Path) -> None:
        """drain() returns the transferred amount of each asset."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # First asset has 100, the rest 0.
        balance_side_effect = [100] + [0] * 20
        with (
            patch.object(wallet, "get_balance", side_effect=balance_side_effect),
            patch.object(
                wallet,
                "transfer_batch",
                side_effect=lambda chain, transfers, rpc=None: BatchResult(
                    tx_hash="0xbatch", sent=list(transfers)
                ),
            ),
        ):
            result = wallet.drain("0xWithdrawal", Chain.GNOSIS)
        assert list(result.moved.values()) == [100]
        assert result.left == []

    def test_drain_partial_batch_reports_only_moved_assets(
        self, tmp_path: Path
    ) -> None:
        """Assets dropped by the batch pre-filter are left, not moved."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # Pin the asset list to [TOKEN_ADDR, ZERO_ADDRESS]: token=100,
        # native=50. The batch reports only the token transfer as executed
        # (the native entry was dropped by the pre-filter).
        balance_side_effect = [100, 50]
        with (
            patch.object(wallet, "get_balance", side_effect=balance_side_effect),
            patch.object(
                wallet,
                "transfer_batch",
                return_value=BatchResult(
                    tx_hash="0xbatch",
                    sent=[Transfer("0xWithdrawal", TOKEN_ADDR, 100)],
                ),
            ),
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {Chain.GNOSIS.id: [TOKEN_ADDR]},
            ),
        ):
            result = wallet.drain("0xWithdrawal", Chain.GNOSIS)
        assert result == DrainResult(moved={TOKEN_ADDR: 100}, left=[ZERO_ADDRESS])


# ---------------------------------------------------------------------------
# EthereumMasterWallet – import_from_mnemonic classmethod
# ---------------------------------------------------------------------------

_TEST_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)


class TestEthereumImportFromMnemonic:
    """Tests for EthereumMasterWallet.import_from_mnemonic."""

    def test_imports_wallet_successfully(self, tmp_path: Path) -> None:
        """Happy path: wallet and mnemonic files are created, wallet object returned."""
        wallet, words = EthereumMasterWallet.import_from_mnemonic(
            mnemonic=_TEST_MNEMONIC,
            password="testpassword123",  # nosec B106
            path=tmp_path,
        )
        assert wallet.address is not None
        assert wallet.address.startswith("0x")
        assert len(wallet.address) == 42
        assert words == _TEST_MNEMONIC.split()

    def test_raises_file_exists_when_wallet_file_exists(self, tmp_path: Path) -> None:
        """Raises FileExistsError when the wallet key file already exists."""
        # Create the wallet file first
        (
            tmp_path / EthereumMasterWallet._key
        ).write_text(  # pylint: disable=protected-access
            "existing", encoding="utf-8"
        )
        with pytest.raises(FileExistsError, match="Wallet file already exists"):
            EthereumMasterWallet.import_from_mnemonic(
                mnemonic=_TEST_MNEMONIC,
                password="testpassword123",  # nosec B106
                path=tmp_path,
            )

    def test_raises_file_exists_when_mnemonic_file_exists(self, tmp_path: Path) -> None:
        """Raises FileExistsError when the mnemonic file already exists."""
        mnemonic_file = EthereumMasterWallet.mnemonic_filename()
        (tmp_path / mnemonic_file).write_text("{}", encoding="utf-8")
        with pytest.raises(FileExistsError, match="Mnemonic file already exists"):
            EthereumMasterWallet.import_from_mnemonic(
                mnemonic=_TEST_MNEMONIC,
                password="testpassword123",  # nosec B106
                path=tmp_path,
            )


# ---------------------------------------------------------------------------
# MasterWalletManager – import_from_mnemonic
# ---------------------------------------------------------------------------


class TestMasterWalletManagerImportFromMnemonic:
    """Tests for MasterWalletManager.import_from_mnemonic."""

    def test_delegates_to_ethereum_wallet(self, tmp_path: Path) -> None:
        """import_from_mnemonic with ETHEREUM delegates to EthereumMasterWallet."""
        manager = MasterWalletManager(
            path=tmp_path, password="testpassword123"
        ).setup()  # nosec B106
        wallet, words = manager.import_from_mnemonic(
            LedgerType.ETHEREUM, _TEST_MNEMONIC
        )
        assert isinstance(wallet, EthereumMasterWallet)
        assert words == _TEST_MNEMONIC.split()

    def test_raises_for_unsupported_ledger_type(self, tmp_path: Path) -> None:
        """import_from_mnemonic raises ValueError for unsupported ledger types."""
        manager = MasterWalletManager(
            path=tmp_path, password="testpassword123"
        ).setup()  # nosec B106
        with pytest.raises(ValueError, match="is not supported"):
            manager.import_from_mnemonic(LedgerType.SOLANA, _TEST_MNEMONIC)


# ---------------------------------------------------------------------------
# OPE-1507: canonical_backup_owner — new wallet-layer methods
# ---------------------------------------------------------------------------


class TestSyncBackupOwner:
    """Tests for EthereumMasterWallet.sync_backup_owner."""

    def test_sync_backup_owner_no_canonical(self, tmp_path: Path) -> None:
        """sync_backup_owner raises ValueError when no canonical is set."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet.canonical_backup_owner = None
        with pytest.raises(ValueError, match="No canonical backup owner"):
            wallet.sync_backup_owner()

    def test_sync_backup_owner_applies_only_divergent_chains(
        self, tmp_path: Path
    ) -> None:
        """sync_backup_owner updates divergent chains and skips synced ones."""
        wallet = _make_wallet(
            tmp_path,
            safes={Chain.GNOSIS: SAFE_ADDR, Chain.BASE: "0x" + "e" * 40},
            safe_chains=[Chain.GNOSIS, Chain.BASE],
        )
        wallet.canonical_backup_owner = BACKUP_ADDR

        # GNOSIS already synced; BASE diverges (has old backup "0xfff...")
        old_backup = "0x" + "f" * 40

        def _mock_get_owners(ledger_api: t.Any, safe: str) -> t.List[str]:
            if safe == SAFE_ADDR:
                # already synced
                return [EOA_ADDR, BACKUP_ADDR]
            # divergent
            return [EOA_ADDR, old_backup]

        with (
            patch("operate.utils.gnosis.get_owners", side_effect=_mock_get_owners),
            patch.object(
                wallet, "update_backup_owner", return_value=True
            ) as mock_update,
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=MagicMock()
            ),
        ):
            result = wallet.sync_backup_owner()

        # Only BASE should have been updated.
        assert result["canonical_backup_owner"] == BACKUP_ADDR
        assert result["all_succeeded"] is True
        # One synced (GNOSIS), one updated (BASE)
        assert len(result["results"]) == 2
        synced_chain_results = {r["chain"]: r for r in result["results"]}
        assert synced_chain_results[Chain.GNOSIS.value]["updated"] is False
        assert synced_chain_results[Chain.BASE.value]["updated"] is True
        # update_backup_owner called exactly once (for BASE only)
        mock_update.assert_called_once_with(chain=Chain.BASE, backup_owner=BACKUP_ADDR)

    def test_sync_backup_owner_records_failure(self, tmp_path: Path) -> None:
        """sync_backup_owner marks all_succeeded=False when an update fails."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet.canonical_backup_owner = BACKUP_ADDR

        with (
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR, "0x" + "f" * 40],  # divergent
            ),
            patch.object(
                wallet, "update_backup_owner", side_effect=RuntimeError("rpc down")
            ),
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=MagicMock()
            ),
        ):
            result = wallet.sync_backup_owner()

        assert result["all_succeeded"] is False
        assert "Failed" in result["results"][0]["message"]


class TestBackupOwnerStatus:
    """Tests for EthereumMasterWallet.backup_owner_status."""

    def test_backup_owner_status_returns_per_chain_state(self, tmp_path: Path) -> None:
        """backup_owner_status returns correct synced/missing state per chain."""
        wallet = _make_wallet(
            tmp_path,
            safes={Chain.GNOSIS: SAFE_ADDR},
            safe_chains=[Chain.GNOSIS],
        )
        wallet.canonical_backup_owner = BACKUP_ADDR

        with (
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR, BACKUP_ADDR],
            ),
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=MagicMock()
            ),
        ):
            status = wallet.backup_owner_status()

        assert status["canonical_backup_owner"] == BACKUP_ADDR
        assert status["all_chains_synced"] is True
        assert status["any_backup_missing"] is False
        assert status["existing_backup_on_any_chain"] is True
        assert len(status["chains"]) == 1
        assert status["chains"][0]["is_synced"] is True
        assert status["chains"][0]["current_backup_owner"] == BACKUP_ADDR

    def test_backup_owner_status_no_canonical(self, tmp_path: Path) -> None:
        """backup_owner_status with no canonical returns canonical=None and not synced."""
        wallet = _make_wallet(
            tmp_path,
            safes={Chain.GNOSIS: SAFE_ADDR},
            safe_chains=[Chain.GNOSIS],
        )
        wallet.canonical_backup_owner = None

        with (
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR, BACKUP_ADDR],
            ),
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=MagicMock()
            ),
        ):
            status = wallet.backup_owner_status()

        # canonical is None so no chain can match → not synced
        assert status["canonical_backup_owner"] is None
        assert status["all_chains_synced"] is False
        # But an existing backup IS present on-chain — frontend can detect this.
        assert status["existing_backup_on_any_chain"] is True
        assert status["chains"][0]["is_synced"] is False
        assert status["chains"][0]["current_backup_owner"] == BACKUP_ADDR

    def test_backup_owner_status_missing_backup(self, tmp_path: Path) -> None:
        """backup_owner_status marks any_backup_missing when a Safe has no backup."""
        wallet = _make_wallet(
            tmp_path,
            safes={Chain.GNOSIS: SAFE_ADDR},
            safe_chains=[Chain.GNOSIS],
        )
        wallet.canonical_backup_owner = BACKUP_ADDR

        with (
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR],  # no backup owner
            ),
            patch(
                "operate.wallet.master.get_default_ledger_api", return_value=MagicMock()
            ),
        ):
            status = wallet.backup_owner_status()

        assert status["any_backup_missing"] is True
        assert status["existing_backup_on_any_chain"] is False
        assert status["chains"][0]["current_backup_owner"] is None

    def test_backup_owner_status_chains_without_safe(self, tmp_path: Path) -> None:
        """backup_owner_status lists chains in safe_chains that have no safe yet."""
        wallet = _make_wallet(
            tmp_path,
            safes={},  # no safe on any chain
            safe_chains=[Chain.GNOSIS],
        )
        wallet.canonical_backup_owner = BACKUP_ADDR

        status = wallet.backup_owner_status()

        assert Chain.GNOSIS.value in status["chains_without_safe"]
        assert status["chains"] == []


class TestCreateSafeAutoAppliesCanonical:
    """Tests that create_safe auto-applies canonical_backup_owner."""

    def test_create_safe_auto_applies_canonical(self, tmp_path: Path) -> None:
        """create_safe uses canonical_backup_owner when no backup_owner is given."""
        wallet = _make_wallet(tmp_path, safes={}, safe_chains=[])
        wallet.canonical_backup_owner = BACKUP_ADDR

        mock_ledger_api = _no_wallet_yet()
        mock_crypto = MagicMock()
        wallet._crypto = mock_crypto  # pylint: disable=protected-access

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                return_value=mock_ledger_api,
            ),
            patch(
                "operate.wallet.master.create_gnosis_safe",
                return_value=(EXPECTED_SAFE, "0xtxhash"),
            ),
            patch("operate.wallet.master.get_owners", return_value=[EOA_ADDR]),
            patch("operate.wallet.master.add_owner") as mock_add_owner,
            patch.object(wallet, "store"),
        ):
            wallet.create_safe(chain=Chain.GNOSIS)

        # canonical_backup_owner should have been passed to add_owner
        mock_add_owner.assert_called_once_with(
            ledger_api=mock_ledger_api,
            crypto=mock_crypto,
            safe=EXPECTED_SAFE,
            owner=BACKUP_ADDR,
        )

    def test_create_safe_explicit_owner_overrides_canonical(
        self, tmp_path: Path
    ) -> None:
        """create_safe prefers explicit backup_owner over canonical."""
        wallet = _make_wallet(tmp_path, safes={}, safe_chains=[])
        wallet.canonical_backup_owner = BACKUP_ADDR
        explicit_owner = "0x" + "9" * 40

        mock_ledger_api = _no_wallet_yet()
        mock_crypto = MagicMock()
        wallet._crypto = mock_crypto  # pylint: disable=protected-access

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                return_value=mock_ledger_api,
            ),
            patch(
                "operate.wallet.master.create_gnosis_safe",
                return_value=(EXPECTED_SAFE, "0xtxhash"),
            ),
            patch("operate.wallet.master.get_owners", return_value=[EOA_ADDR]),
            patch("operate.wallet.master.add_owner") as mock_add_owner,
            patch.object(wallet, "store"),
        ):
            wallet.create_safe(chain=Chain.GNOSIS, backup_owner=explicit_owner)

        mock_add_owner.assert_called_once_with(
            ledger_api=mock_ledger_api,
            crypto=mock_crypto,
            safe=EXPECTED_SAFE,
            owner=explicit_owner,
        )


class TestMigrateFormatAddsCanonicalBackupOwner:
    """Tests for migrate_format canonical_backup_owner back-fill."""

    def test_migrate_format_adds_canonical_backup_owner(self, tmp_path: Path) -> None:
        """migrate_format adds canonical_backup_owner: null for legacy files."""
        data = {
            "address": EOA_ADDR,
            "safes": {"gnosis": SAFE_ADDR},
            "safe_chains": ["gnosis"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)

        migrated = EthereumMasterWallet.migrate_format(tmp_path)

        assert migrated is True
        import json as _json

        result = _json.loads((tmp_path / "ethereum.json").read_text(encoding="utf-8"))
        assert "canonical_backup_owner" in result
        assert result["canonical_backup_owner"] is None

    def test_migrate_format_no_migration_when_field_present(
        self, tmp_path: Path
    ) -> None:
        """migrate_format does not set migrated=True when field already exists."""
        data = {
            "address": EOA_ADDR,
            "safes": {"gnosis": SAFE_ADDR},
            "safe_chains": ["gnosis"],
            "ledger_type": "ethereum",
            "canonical_backup_owner": None,
        }
        _write_ethereum_json(tmp_path, data)

        migrated = EthereumMasterWallet.migrate_format(tmp_path)

        # No structural change → should be False
        assert migrated is False

    def test_migrate_format_infers_canonical_backup_owner_when_consistent(
        self, tmp_path: Path
    ) -> None:
        """migrate_format infers the backup owner when all safes agree."""
        second_safe = "0x" + "e" * 40
        ethereum_api = MagicMock()
        gnosis_api = MagicMock()
        data = {
            "address": EOA_ADDR,
            "safes": {"ethereum": SAFE_ADDR, "gnosis": second_safe},
            "safe_chains": ["ethereum", "gnosis"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                side_effect=(ethereum_api, gnosis_api),
            ) as mock_get_default_ledger_api,
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR, BACKUP_ADDR],
            ) as mock_get_owners,
        ):
            migrated = EthereumMasterWallet.migrate_format(tmp_path)

        assert migrated is True
        mock_get_default_ledger_api.assert_has_calls(
            [call(chain=Chain.ETHEREUM), call(chain=Chain.GNOSIS)]
        )
        assert mock_get_default_ledger_api.call_count == 2
        mock_get_owners.assert_has_calls(
            [
                call(ledger_api=ethereum_api, safe=SAFE_ADDR),
                call(ledger_api=gnosis_api, safe=second_safe),
            ]
        )
        assert mock_get_owners.call_count == 2
        result = json.loads((tmp_path / "ethereum.json").read_text(encoding="utf-8"))
        assert result["canonical_backup_owner"] == BACKUP_ADDR

    def test_migrate_format_leaves_canonical_backup_owner_none_when_inconsistent(
        self, tmp_path: Path
    ) -> None:
        """migrate_format leaves canonical_backup_owner unset when safes disagree."""
        second_safe = "0x" + "e" * 40
        other_backup = "0x" + "f" * 40
        ethereum_api = MagicMock()
        gnosis_api = MagicMock()
        data = {
            "address": EOA_ADDR,
            "safes": {"ethereum": SAFE_ADDR, "gnosis": second_safe},
            "safe_chains": ["ethereum", "gnosis"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                side_effect=(ethereum_api, gnosis_api),
            ) as mock_get_default_ledger_api,
            patch(
                "operate.utils.gnosis.get_owners",
                side_effect=([EOA_ADDR, BACKUP_ADDR], [EOA_ADDR, other_backup]),
            ) as mock_get_owners,
        ):
            migrated = EthereumMasterWallet.migrate_format(tmp_path)

        assert migrated is True
        mock_get_default_ledger_api.assert_has_calls(
            [call(chain=Chain.ETHEREUM), call(chain=Chain.GNOSIS)]
        )
        assert mock_get_default_ledger_api.call_count == 2
        mock_get_owners.assert_has_calls(
            [
                call(ledger_api=ethereum_api, safe=SAFE_ADDR),
                call(ledger_api=gnosis_api, safe=second_safe),
            ]
        )
        assert mock_get_owners.call_count == 2
        result = json.loads((tmp_path / "ethereum.json").read_text(encoding="utf-8"))
        assert result["canonical_backup_owner"] is None

    def test_migrate_format_leaves_canonical_backup_owner_none_when_owner_topology_is_malformed(
        self, tmp_path: Path
    ) -> None:
        """migrate_format only infers when each Safe has master plus one shared backup."""
        second_safe = "0x" + "e" * 40
        ethereum_api = MagicMock()
        gnosis_api = MagicMock()
        data = {
            "address": EOA_ADDR,
            "safes": {"ethereum": SAFE_ADDR, "gnosis": second_safe},
            "safe_chains": ["ethereum", "gnosis"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                side_effect=(ethereum_api, gnosis_api),
            ) as mock_get_default_ledger_api,
            patch(
                "operate.utils.gnosis.get_owners",
                side_effect=(
                    [EOA_ADDR, BACKUP_ADDR, second_safe],
                    [EOA_ADDR, BACKUP_ADDR],
                ),
            ) as mock_get_owners,
        ):
            migrated = EthereumMasterWallet.migrate_format(tmp_path)

        assert migrated is True
        mock_get_default_ledger_api.assert_has_calls(
            [call(chain=Chain.ETHEREUM), call(chain=Chain.GNOSIS)]
        )
        assert mock_get_default_ledger_api.call_count == 2
        mock_get_owners.assert_has_calls(
            [
                call(ledger_api=ethereum_api, safe=SAFE_ADDR),
                call(ledger_api=gnosis_api, safe=second_safe),
            ]
        )
        assert mock_get_owners.call_count == 2
        result = json.loads((tmp_path / "ethereum.json").read_text(encoding="utf-8"))
        assert result["canonical_backup_owner"] is None

    def test_migrate_format_leaves_canonical_backup_owner_none_when_master_owner_missing(
        self, tmp_path: Path
    ) -> None:
        """migrate_format does not infer when a Safe owners list excludes the master EOA."""
        second_safe = "0x" + "e" * 40
        ethereum_api = MagicMock()
        gnosis_api = MagicMock()
        data = {
            "address": EOA_ADDR,
            "safes": {"ethereum": SAFE_ADDR, "gnosis": second_safe},
            "safe_chains": ["ethereum", "gnosis"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                side_effect=(ethereum_api, gnosis_api),
            ) as mock_get_default_ledger_api,
            patch(
                "operate.utils.gnosis.get_owners",
                side_effect=([BACKUP_ADDR], [EOA_ADDR, BACKUP_ADDR]),
            ) as mock_get_owners,
        ):
            migrated = EthereumMasterWallet.migrate_format(tmp_path)

        assert migrated is True
        mock_get_default_ledger_api.assert_has_calls(
            [call(chain=Chain.ETHEREUM), call(chain=Chain.GNOSIS)]
        )
        assert mock_get_default_ledger_api.call_count == 2
        mock_get_owners.assert_has_calls(
            [
                call(ledger_api=ethereum_api, safe=SAFE_ADDR),
                call(ledger_api=gnosis_api, safe=second_safe),
            ]
        )
        assert mock_get_owners.call_count == 2
        result = json.loads((tmp_path / "ethereum.json").read_text(encoding="utf-8"))
        assert result["canonical_backup_owner"] is None

    def test_migrate_format_keeps_canonical_backup_owner_none_when_owner_lookup_fails(
        self, tmp_path: Path
    ) -> None:
        """migrate_format tolerates owner lookup failures during inference."""
        ethereum_api = MagicMock()
        data = {
            "address": EOA_ADDR,
            "safes": {"ethereum": SAFE_ADDR},
            "safe_chains": ["ethereum"],
            "ledger_type": "ethereum",
        }
        _write_ethereum_json(tmp_path, data)

        with (
            patch(
                "operate.wallet.master.get_default_ledger_api",
                return_value=ethereum_api,
            ) as mock_get_default_ledger_api,
            patch(
                "operate.utils.gnosis.get_owners",
                side_effect=RuntimeError("owner lookup failed"),
            ) as mock_get_owners,
        ):
            migrated = EthereumMasterWallet.migrate_format(tmp_path)

        assert migrated is True
        mock_get_default_ledger_api.assert_called_once_with(chain=Chain.ETHEREUM)
        mock_get_owners.assert_called_once_with(ledger_api=ethereum_api, safe=SAFE_ADDR)
        assert mock_get_owners.call_count == 1
        result = json.loads((tmp_path / "ethereum.json").read_text(encoding="utf-8"))
        assert result["canonical_backup_owner"] is None


# ---------------------------------------------------------------------------
# EthereumMasterWallet – _transfer_from_eoa drain-mode retry (OPE-1677)
# ---------------------------------------------------------------------------


class TestTransferFromEoaDrainModeRetry:
    """Tests for the drain-mode retry logic in _transfer_from_eoa (OPE-1677)."""

    def test_drain_mode_retries_on_rpc_rejection_succeeds(self, tmp_path: Path) -> None:
        """Retry loop succeeds on the third attempt when first two raise -32000."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()
        mock_api.get_transfer_transaction.return_value = {"tx": "data"}
        mock_api.update_with_gas_estimate.return_value = {"tx": "updated"}

        rpc_error = ValueError("-32000 insufficient MaxFeePerGas for sender balance")
        success_settler = MagicMock()
        success_settler.transact.return_value = success_settler
        success_settler.settle.return_value = success_settler
        success_settler.tx_hash = "0xsuccesshash"

        fail_settler = MagicMock()
        fail_settler.transact.side_effect = rpc_error

        # Attempts 1 and 2 fail; attempt 3 succeeds
        settler_instances = [fail_settler, fail_settler, success_settler]
        settler_call_count = iter(settler_instances)

        def settler_factory(**_kwargs: t.Any) -> MagicMock:
            return next(settler_call_count)

        with (
            patch.object(wallet, "get_balance", return_value=1_000_000),
            patch(
                "operate.wallet.master.estimate_transfer_tx_fee", return_value=100_000
            ),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.wallet.master.TxSettler", side_effect=settler_factory
            ) as mock_settler_cls,
        ):
            # balance=1_000_000, fee=100_000 → drain mode (amount=1_000_000)
            result = wallet._transfer_from_eoa(  # pylint: disable=protected-access
                SAFE_ADDR, 1_000_000, Chain.GNOSIS
            )

        assert result == "0xsuccesshash"
        # TxSettler constructed once per retry attempt (3 total)
        assert (
            mock_settler_cls.call_count == 3
        ), "Expected 3 TxSettler constructions (one per retry attempt)"

    def test_drain_mode_raises_insufficient_funds_after_all_retries_fail(
        self, tmp_path: Path
    ) -> None:
        """Test that InsufficientFundsException is raised after all 3 drain-mode retries fail."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()

        rpc_error = ValueError("-32000 insufficient MaxFeePerGas for sender balance")
        fail_settler = MagicMock()
        fail_settler.transact.side_effect = rpc_error

        with (
            patch.object(wallet, "get_balance", return_value=1_000_000),
            patch(
                "operate.wallet.master.estimate_transfer_tx_fee", return_value=100_000
            ),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", return_value=fail_settler),
        ):
            with pytest.raises(InsufficientFundsException) as exc_info:
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 1_000_000, Chain.GNOSIS
                )

        assert exc_info.value.chain == Chain.GNOSIS.value
        assert (
            exc_info.value.to_error_fields()["error_code"] == "INSUFFICIENT_SIGNER_GAS"
        )
        # Verify exception chaining preserves the original gas error
        assert exc_info.value.__cause__ is rpc_error

    @pytest.mark.parametrize(
        "error",
        [
            ValueError("unexpected network timeout"),
            ChainInteractionError(
                "{'code': -32000, 'message': 'Transaction rejected by chain policy'}"
            ),
        ],
    )
    def test_drain_mode_reraises_unrelated_exception(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """A non-gas error propagates immediately without retrying."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        mock_api = MagicMock()

        fail_settler = MagicMock()
        fail_settler.transact.side_effect = error

        call_count = {"n": 0}

        def counting_factory(**_kwargs: t.Any) -> MagicMock:
            call_count["n"] += 1
            return fail_settler

        with (
            patch.object(wallet, "get_balance", return_value=1_000_000),
            patch(
                "operate.wallet.master.estimate_transfer_tx_fee", return_value=100_000
            ),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", side_effect=counting_factory),
        ):
            with pytest.raises(type(error)) as exc_info:
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 1_000_000, Chain.GNOSIS
                )

        assert exc_info.value is error
        # Must not have retried — only one attempt before re-raise
        assert call_count["n"] == 1

    def test_drain_mode_amounts_shrink_across_retry_attempts(
        self, tmp_path: Path
    ) -> None:
        """Verify drain amount decreases as the gas multiplier widens on each retry."""
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        amounts_seen: t.List[int] = []

        class _CapturingSettler:
            """Fake TxSettler that captures drain amount from tx_builder."""

            def __init__(self, *, tx_builder: t.Callable, **_kw: t.Any) -> None:
                self._tx_builder = tx_builder

            def transact(self) -> "_CapturingSettler":
                self._tx_builder()
                raise ValueError("-32000 insufficient MaxFeePerGas")

        mock_api = MagicMock()

        def _fake_get_transfer_tx(**kwargs: t.Any) -> t.Dict:
            amounts_seen.append(kwargs["amount"])
            return {"value": kwargs["amount"], "gas": 0}

        mock_api.get_transfer_transaction.side_effect = _fake_get_transfer_tx
        mock_api.update_with_gas_estimate.side_effect = lambda **kw: {
            **kw["transaction"],
            "gas": 21000,
        }

        with (
            patch.object(wallet, "get_balance", return_value=1_000_000),
            patch(
                "operate.wallet.master.estimate_transfer_tx_fee", return_value=100_000
            ),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", _CapturingSettler),
        ):
            with pytest.raises(InsufficientFundsException):
                wallet._transfer_from_eoa(  # pylint: disable=protected-access
                    SAFE_ADDR, 1_000_000, Chain.GNOSIS
                )

        assert len(amounts_seen) == 3
        # With balance=1_000_000, fee=100_000:
        # attempt 1: 1_000_000 - 100_000*1.10 = 890_000
        # attempt 2: 1_000_000 - 100_000*1.50 = 850_000
        # attempt 3: 1_000_000 - 100_000*1.90 = 810_000
        assert amounts_seen[0] > amounts_seen[1] > amounts_seen[2]

    def test_drain_tx_estimates_gas_against_value_zero_copy(
        self, tmp_path: Path
    ) -> None:
        """Gas estimation must run on a value=0 copy, not the value-bearing tx.

        Regression test for the QA failure on Gnosis where calling
        ``eth_estimateGas`` directly on the drain tx (with value≈balance and
        gas=0) caused the RPC to simulate against the block gas limit and
        reject with ``-32000 insufficient MaxFeePerGas for sender balance``.
        The fix mirrors ``gnosis.drain_eoa``: estimate on a value=0 copy,
        graft the resulting gas onto the real tx so the broadcast check
        uses the real 21000.
        """
        wallet = _make_wallet(tmp_path)
        crypto_mock = MagicMock()
        crypto_mock.address = EOA_ADDR
        wallet._crypto = crypto_mock  # pylint: disable=protected-access

        captured: t.Dict[str, t.Any] = {}

        class _BuilderInvokingSettler:
            """Fake TxSettler that invokes ``tx_builder`` and records the result."""

            def __init__(self, *, tx_builder: t.Callable, **_kw: t.Any) -> None:
                self._tx_builder = tx_builder

            def transact(self) -> "_BuilderInvokingSettler":
                captured["built_tx"] = self._tx_builder()
                return self

            def settle(self) -> "_BuilderInvokingSettler":
                return self

            tx_hash = "0xok"
            tx_receipt = {"status": 1}

        mock_api = MagicMock()

        def _get_transfer_tx(**kwargs: t.Any) -> t.Dict:
            # Real value-bearing tx as returned by aea_ledger_ethereum
            return {
                "from": EOA_ADDR,
                "to": kwargs["destination_address"],
                "value": kwargs["amount"],
                "gas": 0,
                "maxFeePerGas": 1_000_000_000,  # 1 gwei
            }

        def _update_gas(**kwargs: t.Any) -> t.Dict:
            # Real RPC behaviour: estimate succeeds on value=0, fails on
            # value-bearing tx with the QA error. The test fails (test crashes
            # with that ValueError) if the fix is reverted.
            tx = kwargs["transaction"]
            captured.setdefault("update_calls", []).append(dict(tx))
            if tx["value"] != 0:
                raise ValueError(
                    "{'code': -32000, 'message': "
                    "'insufficient MaxFeePerGas for sender balance'}"
                )
            return {**tx, "gas": 21000}

        mock_api.get_transfer_transaction.side_effect = _get_transfer_tx
        mock_api.update_with_gas_estimate.side_effect = _update_gas

        with (
            patch.object(wallet, "get_balance", return_value=1_000_000),
            patch(
                "operate.wallet.master.estimate_transfer_tx_fee",
                return_value=100_000,
            ),
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch("operate.wallet.master.TxSettler", _BuilderInvokingSettler),
        ):
            result = wallet._transfer_from_eoa(  # pylint: disable=protected-access
                SAFE_ADDR, 1_000_000, Chain.GNOSIS
            )

        assert result == "0xok"
        # update_with_gas_estimate must have been called exactly once with value=0.
        update_calls = captured["update_calls"]
        assert len(update_calls) == 1, (
            f"Expected one gas-estimate call (on value=0 copy), "
            f"got {len(update_calls)}"
        )
        assert update_calls[0]["value"] == 0, (
            "Gas estimation called on value-bearing tx — block-gas-limit "
            "simulation will reject this on Gnosis with -32000."
        )
        # Real tx returned by the builder keeps the drain value and gets the
        # gas grafted from the estimate.
        built_tx = captured["built_tx"]
        assert built_tx["value"] > 0, "Drain tx must retain value after gas graft"
        assert built_tx["gas"] == 21000, "Real tx must carry the estimated gas"


class TestInsufficientFundsException:
    """Unit tests for InsufficientFundsException.to_error_fields()."""

    def test_gnosis_returns_correct_fields(self) -> None:
        """Gnosis chain produces all three structured fields with correct values."""
        exc = InsufficientFundsException("no gas", chain="gnosis")
        result = exc.to_error_fields()
        assert result["error_code"] == "INSUFFICIENT_SIGNER_GAS"
        assert result["chain"] == "gnosis"
        assert result["prefill_amount_wei"] == str(
            DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]
        )

    def test_base_returns_chain_specific_prefill(self) -> None:
        """Base chain uses its own DEFAULT_EOA_TOPUPS value."""
        exc = InsufficientFundsException("no gas", chain="base")
        result = exc.to_error_fields()
        assert result["chain"] == "base"
        assert result["prefill_amount_wei"] == str(
            DEFAULT_EOA_TOPUPS[Chain.BASE][ZERO_ADDRESS]
        )
        # Base prefill is different from Gnosis prefill
        assert result["prefill_amount_wei"] != str(
            DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]
        )


# ---------------------------------------------------------------------------
# EthereumMasterWallet – transfer_batch
# ---------------------------------------------------------------------------


class TestTransferBatch:
    """Tests for EthereumMasterWallet.transfer_batch."""

    def test_raises_without_safe(self, tmp_path: Path) -> None:
        """Test that transfer_batch raises ValueError when chain has no Safe."""
        wallet = _make_wallet(tmp_path)
        with pytest.raises(ValueError, match="does not have a Safe"):
            wallet.transfer_batch(Chain.GNOSIS, [(EOA_ADDR, ZERO_ADDRESS, 1)])

    def test_empty_transfers_returns_none(self, tmp_path: Path) -> None:
        """Test that an empty transfer list short-circuits to None."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        with patch("operate.wallet.master.transfer_batch_from_safe") as mock_batch:
            result = wallet.transfer_batch(Chain.GNOSIS, [])
        assert result == BatchResult(tx_hash=None, sent=[])
        mock_batch.assert_not_called()

    def test_routes_to_gnosis_helper(self, tmp_path: Path) -> None:
        """Test that transfer_batch delegates to gnosis.transfer_batch_from_safe."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        wallet._crypto = MagicMock()  # pylint: disable=protected-access
        mock_api = MagicMock()
        with (
            patch.object(wallet, "ledger_api", return_value=mock_api),
            patch(
                "operate.wallet.master.transfer_batch_from_safe",
                return_value=BatchResult(tx_hash="0xbatch", sent=[]),
            ) as mock_batch,
        ):
            result = wallet.transfer_batch(
                Chain.GNOSIS,
                [(EOA_ADDR, ZERO_ADDRESS, 5), (BACKUP_ADDR, TOKEN_ADDR, "7")],
            )

        assert result.tx_hash == "0xbatch"
        kwargs = mock_batch.call_args.kwargs
        assert kwargs["safe"] == SAFE_ADDR
        assert kwargs["ledger_api"] is mock_api
        assert kwargs["multisend_address"] == CONTRACTS[Chain.GNOSIS]["multisend"]
        # Addresses checksummed, amounts coerced to int, order preserved.
        from web3 import Web3 as _Web3  # pylint: disable=import-outside-toplevel

        assert kwargs["transfers"] == [
            (_Web3.to_checksum_address(EOA_ADDR), ZERO_ADDRESS, 5),
            (
                _Web3.to_checksum_address(BACKUP_ADDR),
                _Web3.to_checksum_address(TOKEN_ADDR),
                7,
            ),
        ]


# ---------------------------------------------------------------------------
# EthereumMasterWallet – transfer_batch_from_safe_then_eoa
# ---------------------------------------------------------------------------


@contextmanager
def _batch_ctx(
    wallet: EthereumMasterWallet,
    balances: t.List[int],
    batch_hash: t.Optional[str] = "0xbatch",
    transfer_rv: str = "0xtx_eoa",
    gas: int = 5,
) -> t.Iterator[t.Tuple[MagicMock, MagicMock]]:
    """Patch the collaborators of transfer_batch_from_safe_then_eoa.

    Yields the (transfer_batch, transfer) mocks; ``balances`` feeds
    ``get_balance`` in call order. The transfer_batch fake mirrors a fully
    executed batch (``sent`` = requested transfers) unless ``batch_hash``
    is None, which mimics an all-pre-filtered batch.
    """

    def _fake_batch(
        chain: Chain, transfers: t.List, rpc: t.Optional[str] = None
    ) -> BatchResult:
        del chain, rpc
        if batch_hash is None:
            return BatchResult(tx_hash=None, sent=[])
        return BatchResult(tx_hash=batch_hash, sent=list(transfers))

    with (
        patch.object(wallet, "get_balance", side_effect=balances),
        patch.object(wallet, "transfer_batch", side_effect=_fake_batch) as mock_batch,
        patch.object(wallet, "transfer", return_value=transfer_rv) as mock_transfer,
        patch.object(wallet, "ledger_api", return_value=MagicMock()),
        patch("operate.wallet.master.gas_fees_spent_in_tx", return_value=gas),
    ):
        yield mock_batch, mock_transfer


class TestTransferBatchFromSafeThenEoa:
    """Tests for EthereumMasterWallet.transfer_batch_from_safe_then_eoa."""

    def test_insufficient_aggregate_balance_raises(self, tmp_path: Path) -> None:
        """Cumulative per-asset requirement above Safe+EOA balance raises."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # ERC20 (no DUST): safe=5, eoa=5 — two transfers of 60+50=110 > 10.
        with (
            patch.object(wallet, "get_balance", side_effect=[5, 5]),
            patch(
                "operate.wallet.master.format_asset_amount", return_value="110 TOKEN"
            ),
        ):
            with pytest.raises(InsufficientFundsException):
                wallet.transfer_batch_from_safe_then_eoa(
                    Chain.GNOSIS,
                    [(EOA_ADDR, TOKEN_ADDR, 60), (BACKUP_ADDR, TOKEN_ADDR, 50)],
                )

    def test_safe_covers_all_single_batch_no_eoa(self, tmp_path: Path) -> None:
        """When the Safe covers everything, only one batch tx is sent."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # safe=200, eoa=50 for TOKEN_ADDR — covers 100 + 50 fully from Safe.
        with _batch_ctx(wallet, balances=[200, 50]) as (mock_batch, mock_transfer):
            result = wallet.transfer_batch_from_safe_then_eoa(
                Chain.GNOSIS,
                [(EOA_ADDR, TOKEN_ADDR, 100), (BACKUP_ADDR, TOKEN_ADDR, 50)],
            )

        assert result == ["0xbatch"]
        mock_transfer.assert_not_called()
        assert mock_batch.call_args.kwargs["transfers"] == [
            (EOA_ADDR, TOKEN_ADDR, 100),
            (BACKUP_ADDR, TOKEN_ADDR, 50),
        ]

    def test_native_shortfall_gas_deduction_and_eoa_drain(self, tmp_path: Path) -> None:
        """Gas eats the first native shortfall (skipped); the next drains the EOA."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # safe=50, eoa=100 (initial). Entry A: 55 → safe leg 50, shortfall 5.
        # Entry B: 120 → safe exhausted, shortfall 120. Batch gas = 5 is
        # deducted from the first native shortfall (A): 5 - 5 = 0 → A's EOA
        # leg is skipped without a transfer. B: re-read eoa balance = 60
        # <= 120 → amount capped to 60 (EOA drain mode).
        with _batch_ctx(wallet, balances=[50, 100, 60]) as (
            mock_batch,
            mock_transfer,
        ):
            result = wallet.transfer_batch_from_safe_then_eoa(
                Chain.GNOSIS,
                [
                    (EOA_ADDR, ZERO_ADDRESS, 55),
                    (BACKUP_ADDR, ZERO_ADDRESS, 120),
                ],
            )

        assert result == ["0xbatch", "0xtx_eoa"]
        assert mock_batch.call_args.kwargs["transfers"] == [
            (EOA_ADDR, ZERO_ADDRESS, 50)
        ]
        # Only B's EOA leg ran; A's gas-consumed shortfall was skipped.
        mock_transfer.assert_called_once()
        eoa_kwargs = mock_transfer.call_args.kwargs
        assert eoa_kwargs["to"] == BACKUP_ADDR
        assert eoa_kwargs["from_safe"] is False
        assert eoa_kwargs["amount"] == 60

    def test_native_entries_reordered_last(self, tmp_path: Path) -> None:
        """Caller input order does not matter: native entries are moved last."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # Native FIRST in the input; both entries fully Safe-covered.
        # Balance reads follow the sorted order: TOKEN (safe, eoa), then
        # native (safe, eoa).
        with _batch_ctx(wallet, balances=[200, 50, 300, 50]) as (
            mock_batch,
            mock_transfer,
        ):
            result = wallet.transfer_batch_from_safe_then_eoa(
                Chain.GNOSIS,
                [(EOA_ADDR, ZERO_ADDRESS, 100), (BACKUP_ADDR, TOKEN_ADDR, 50)],
            )

        assert result == ["0xbatch"]
        mock_transfer.assert_not_called()
        assert mock_batch.call_args.kwargs["transfers"] == [
            (BACKUP_ADDR, TOKEN_ADDR, 50),
            (EOA_ADDR, ZERO_ADDRESS, 100),
        ]

    def test_same_asset_split_across_recipients(self, tmp_path: Path) -> None:
        """Safe balance is allocated in order across same-asset entries."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # ERC20: safe=100, eoa=100; transfers 80 + 80. Safe leg: 80 to A,
        # 20 to B; EOA leg: 60 to B.
        with _batch_ctx(wallet, balances=[100, 100]) as (mock_batch, mock_transfer):
            result = wallet.transfer_batch_from_safe_then_eoa(
                Chain.GNOSIS,
                [(EOA_ADDR, TOKEN_ADDR, 80), (BACKUP_ADDR, TOKEN_ADDR, 80)],
            )

        assert result == ["0xbatch", "0xtx_eoa"]
        assert mock_batch.call_args.kwargs["transfers"] == [
            (EOA_ADDR, TOKEN_ADDR, 80),
            (BACKUP_ADDR, TOKEN_ADDR, 20),
        ]
        eoa_kwargs = mock_transfer.call_args.kwargs
        assert eoa_kwargs["to"] == BACKUP_ADDR
        assert eoa_kwargs["amount"] == 60
        assert eoa_kwargs["from_safe"] is False

    def test_batch_none_with_safe_leg_raises(self, tmp_path: Path) -> None:
        """A None batch despite a due Safe leg aborts before the EOA legs."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.GNOSIS: SAFE_ADDR}, safe_chains=[Chain.GNOSIS]
        )
        # ERC20: safe=50, eoa=100; amount 120 → safe leg 50 is due, but the
        # batch sends nothing (fully pre-filtered) → infrastructure failure
        # or balance race → fail loudly, EOA legs must not run.
        with _batch_ctx(wallet, balances=[50, 100], batch_hash=None) as (
            _mock_batch,
            mock_transfer,
        ):
            with pytest.raises(RuntimeError, match="executed 0 of 1"):
                wallet.transfer_batch_from_safe_then_eoa(
                    Chain.GNOSIS, [(EOA_ADDR, TOKEN_ADDR, 120)]
                )
        mock_transfer.assert_not_called()


# ---------------------------------------------------------------------------
# EthereumMasterWallet.create_safe_and_transfer_excess
# ---------------------------------------------------------------------------


class TestCreateSafeAndTransferExcess:
    """The Safe create/fund helper extracted from POST /api/wallet/safe."""

    @staticmethod
    def _run(
        wallet: EthereumMasterWallet,
        balances: t.Dict[str, int],
        transfer: t.Any = "0xtx",
        initial_funds: t.Optional[t.Dict[str, int]] = None,
        create_safe: t.Any = None,
    ) -> t.Tuple[t.Dict, MagicMock]:
        def _balances(**kwargs: t.Any) -> t.Dict:
            (address,) = kwargs["addresses"]
            return {address: dict(balances)}

        ledger_api = MagicMock()
        ledger_api.api.to_checksum_address.side_effect = lambda a: a.upper()
        with (
            patch.object(wallet, "ledger_api", return_value=ledger_api),
            patch("operate.wallet.master.get_assets_balances", side_effect=_balances),
            patch(
                "operate.utils.gnosis.get_owners",
                return_value=[EOA_ADDR, BACKUP_ADDR],
            ),
            patch.object(
                wallet,
                "transfer",
                **(
                    {"side_effect": transfer}
                    if not isinstance(transfer, str)
                    else {"return_value": transfer}
                ),
            ) as mock_transfer,
            patch.object(wallet, "create_safe", side_effect=create_safe) as mock_cs,
        ):
            result = wallet.create_safe_and_transfer_excess(
                chain=Chain.GNOSIS,
                backup_owner=BACKUP_ADDR,
                initial_funds=initial_funds,
            )
        mock_transfer.create_safe = mock_cs  # expose for assertions
        return result, mock_transfer

    def test_creates_safe_and_moves_excess_above_eoa_reserve(
        self, tmp_path: Path
    ) -> None:
        """Everything above DEFAULT_EOA_TOPUPS moves; the reserve stays."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = BACKUP_ADDR
        reserve = DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]

        def _create(chain: Chain, backup_owner: t.Optional[str]) -> str:
            wallet.safes[chain] = SAFE_ADDR
            return "0xcreate"

        result, mock_transfer = self._run(
            wallet, balances={ZERO_ADDRESS: reserve + 5}, create_safe=_create
        )

        assert result["status"] == CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED
        assert result["safe"] == SAFE_ADDR
        assert result["create_tx"] == "0xcreate"
        mock_transfer.assert_called_once_with(
            to=SAFE_ADDR,
            amount=5,
            chain=Chain.GNOSIS,
            asset=ZERO_ADDRESS,
            from_safe=False,
        )
        mock_transfer.create_safe.assert_called_once_with(
            chain=Chain.GNOSIS, backup_owner=Web3.to_checksum_address(BACKUP_ADDR)
        )

    def test_creation_failure_is_reported(self, tmp_path: Path) -> None:
        """A failed Safe creation yields SAFE_CREATION_FAILED and no transfers."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = BACKUP_ADDR

        result, mock_transfer = self._run(
            wallet, balances={}, create_safe=RuntimeError("boom")
        )

        assert result["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
        assert result["safe"] is None
        mock_transfer.assert_not_called()

    @pytest.mark.parametrize(
        ("transfer", "expected"),
        [
            ("0xtx", CreateSafeStatus.SAFE_EXISTS_TRANSFER_COMPLETED),
            (
                ["0xtx", RuntimeError("fail")],
                CreateSafeStatus.SAFE_EXISTS_TRANSFER_FAILED,
            ),
        ],
    )
    def test_existing_safe_topped_up_to_initial_funds(
        self, tmp_path: Path, transfer: t.Any, expected: CreateSafeStatus
    ) -> None:
        """With initial_funds, the Safe is topped up net of what it holds."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})

        result, mock_transfer = self._run(
            wallet,
            balances={ZERO_ADDRESS: 1, TOKEN_ADDR: 0},
            transfer=transfer,
            initial_funds={ZERO_ADDRESS: 11, TOKEN_ADDR: 7},
        )

        assert result["status"] == expected
        assert mock_transfer.call_count == 2
        mock_transfer.create_safe.assert_not_called()

    def test_new_safe_with_failed_transfer_is_reported(self, tmp_path: Path) -> None:
        """Safe created but the funding transfer failed: SAFE_CREATED_TRANSFER_FAILED."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = BACKUP_ADDR
        reserve = DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]

        def _create(chain: Chain, backup_owner: t.Optional[str]) -> str:
            wallet.safes[chain] = SAFE_ADDR
            return "0xcreate"

        result, _ = self._run(
            wallet,
            balances={ZERO_ADDRESS: reserve + 5},
            transfer=RuntimeError("fail"),
            create_safe=_create,
        )

        assert result["status"] == CreateSafeStatus.SAFE_CREATED_TRANSFER_FAILED
        assert result["message"] == MSG_SAFE_CREATED_TRANSFER_FAILED
        assert result["create_tx"] == "0xcreate"
        assert result["transfer_txs"] == {}
        assert result["transfer_errors"] == {ZERO_ADDRESS: "fail"}

    def test_existing_safe_already_funded(self, tmp_path: Path) -> None:
        """Nothing to move and nothing created: SAFE_EXISTS_ALREADY_FUNDED."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})

        result, mock_transfer = self._run(
            wallet, balances={ZERO_ADDRESS: 10}, initial_funds={ZERO_ADDRESS: 10}
        )

        assert result["status"] == CreateSafeStatus.SAFE_EXISTS_ALREADY_FUNDED
        mock_transfer.assert_not_called()


LINKED = Web3.to_checksum_address(BACKUP_ADDR)
OTHER = Web3.to_checksum_address("0x" + "e" * 40)
OTHER_SAFE = "0x" + "f" * 40


class TestNewSafeBackupOwner:
    """Which backup owner a new Master Safe gets, through create_safe_and_transfer_excess."""

    @staticmethod
    def _create(
        wallet: EthereumMasterWallet,
        backup_owner: t.Optional[str],
        owners: t.Any = None,
        chain: Chain = Chain.GNOSIS,
    ) -> t.Tuple[t.Dict, MagicMock]:
        """Create a Safe on `chain`; `owners` maps Safe -> owners, or is a side effect."""

        def _get_owners(ledger_api: t.Any, safe: str) -> t.List[str]:
            if isinstance(owners, Exception):
                raise owners
            return list((owners or {})[safe])

        def _create_safe(chain: Chain, backup_owner: t.Optional[str]) -> str:
            wallet.safes[chain] = SAFE_ADDR
            return "0xcreate"

        with (
            patch.object(wallet, "ledger_api", return_value=MagicMock()),
            patch("operate.utils.gnosis.get_owners", side_effect=_get_owners),
            patch(
                "operate.wallet.master.get_assets_balances",
                side_effect=lambda **kw: {a: {} for a in kw["addresses"]},
            ),
            patch.object(wallet, "transfer", return_value="0xtx"),
            patch.object(wallet, "create_safe", side_effect=_create_safe) as cs,
        ):
            result = wallet.create_safe_and_transfer_excess(
                chain=chain, backup_owner=backup_owner
            )
        return result, cs

    @pytest.mark.parametrize(
        "sent", [LINKED, LINKED.lower(), "0x" + LINKED[2:].upper()]
    )
    def test_create_safe_accepts_linked_backup_owner(
        self, tmp_path: Path, sent: str
    ) -> None:
        """The linked backup owner, in any casing, is accepted."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = LINKED

        _, create_safe = self._create(wallet, sent)

        create_safe.assert_called_once_with(chain=Chain.GNOSIS, backup_owner=LINKED)

    def test_create_safe_defaults_to_linked_backup_owner(self, tmp_path: Path) -> None:
        """With none sent, the Safe gets the linked backup owner."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = LINKED

        _, create_safe = self._create(wallet, None)

        create_safe.assert_called_once_with(chain=Chain.GNOSIS, backup_owner=LINKED)

    def test_create_safe_refuses_unlinked_backup_owner(self, tmp_path: Path) -> None:
        """Another backup owner than the linked one is refused before any transaction."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = LINKED

        with pytest.raises(BackupOwnerNotLinkedError):
            self._create(wallet, OTHER)

    def test_create_safe_linked_backup_owner_wins_over_existing_safes(
        self, tmp_path: Path
    ) -> None:
        """With one linked, a backup owner found only on an existing Safe is refused."""
        wallet = _make_wallet(tmp_path, safes={Chain.BASE: OTHER_SAFE})
        wallet.canonical_backup_owner = LINKED

        with pytest.raises(BackupOwnerNotLinkedError):
            self._create(wallet, OTHER, {OTHER_SAFE: [EOA_ADDR, OTHER]})

        assert Chain.GNOSIS not in wallet.safes

    def test_create_safe_with_linked_backup_owner_reads_no_safe_owners(
        self, tmp_path: Path
    ) -> None:
        """With one linked, unreadable Safe owners do not stop the Safe."""
        wallet = _make_wallet(tmp_path, safes={Chain.BASE: OTHER_SAFE})
        wallet.canonical_backup_owner = LINKED

        _, create_safe = self._create(wallet, None, ConnectionError("rpc down"))

        create_safe.assert_called_once_with(chain=Chain.GNOSIS, backup_owner=LINKED)

    def test_create_safe_accepts_backup_owner_of_existing_safe(
        self, tmp_path: Path
    ) -> None:
        """With none linked, a backup owner of any existing Safe is accepted."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.BASE: OTHER_SAFE, Chain.OPTIMISM: SAFE_ADDR}
        )
        owners = {OTHER_SAFE: [EOA_ADDR, OTHER], SAFE_ADDR: [EOA_ADDR, LINKED]}

        _, create_safe = self._create(wallet, OTHER.lower(), owners)

        create_safe.assert_called_once_with(chain=Chain.GNOSIS, backup_owner=OTHER)

    def test_create_safe_refuses_backup_owner_not_on_existing_safes(
        self, tmp_path: Path
    ) -> None:
        """With none linked, a backup owner on no existing Safe is refused."""
        wallet = _make_wallet(tmp_path, safes={Chain.BASE: OTHER_SAFE})

        with pytest.raises(BackupOwnerNotLinkedError):
            self._create(wallet, OTHER, {OTHER_SAFE: [EOA_ADDR, LINKED]})

    def test_create_safe_uses_shared_backup_owner(self, tmp_path: Path) -> None:
        """With none linked or sent, the backup owner every Safe shares is used."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.BASE: OTHER_SAFE, Chain.OPTIMISM: SAFE_ADDR}
        )
        owners = {OTHER_SAFE: [EOA_ADDR, LINKED], SAFE_ADDR: [LINKED, EOA_ADDR]}

        _, create_safe = self._create(wallet, None, owners)

        create_safe.assert_called_once_with(chain=Chain.GNOSIS, backup_owner=LINKED)

    @pytest.mark.parametrize(
        "owners",
        [
            pytest.param(
                {OTHER_SAFE: [EOA_ADDR, LINKED], SAFE_ADDR: [EOA_ADDR, OTHER]},
                id="safes_disagree",
            ),
            pytest.param(
                {OTHER_SAFE: [EOA_ADDR, LINKED], SAFE_ADDR: [EOA_ADDR]},
                id="one_safe_without_backup",
            ),
            pytest.param({OTHER_SAFE: [LINKED]}, id="master_eoa_not_an_owner"),
            pytest.param(
                {OTHER_SAFE: [EOA_ADDR, LINKED, OTHER]}, id="two_backup_owners"
            ),
            pytest.param({}, id="no_safes"),
        ],
    )
    def test_create_safe_refuses_without_shared_backup_owner(
        self, tmp_path: Path, owners: t.Dict[str, t.List[str]]
    ) -> None:
        """With none linked or sent and no single shared backup owner, it is refused."""
        safes = dict(zip([Chain.BASE, Chain.OPTIMISM], owners))
        wallet = _make_wallet(tmp_path, safes=safes)

        with pytest.raises(BackupOwnerNotLinkedError):
            self._create(wallet, None, owners)

    @pytest.mark.parametrize("sent", [None, OTHER])
    def test_create_safe_fails_closed_when_owners_unreadable(
        self, tmp_path: Path, sent: t.Optional[str]
    ) -> None:
        """An unreadable Safe owner list refuses the request; nothing is created."""
        wallet = _make_wallet(tmp_path, safes={Chain.BASE: OTHER_SAFE})

        with pytest.raises(BackupOwnerCheckFailedError):
            self._create(wallet, sent, ConnectionError("rpc down"))

        assert Chain.GNOSIS not in wallet.safes

    @pytest.mark.parametrize(
        "owners",
        [
            pytest.param({OTHER_SAFE: []}, id="no_owners"),
            pytest.param({OTHER_SAFE: [EOA_ADDR, "0x1234"]}, id="not_an_address"),
        ],
    )
    def test_create_safe_fails_closed_when_owners_read_wrong(
        self, tmp_path: Path, owners: t.Dict[str, t.List[str]]
    ) -> None:
        """A Safe read with no owners, or a non-address one, counts as unreadable."""
        wallet = _make_wallet(tmp_path, safes={Chain.BASE: OTHER_SAFE})

        with pytest.raises(BackupOwnerCheckFailedError):
            self._create(wallet, None, owners)

        assert Chain.GNOSIS not in wallet.safes

    def test_create_safe_ignores_backup_owner_if_the_safe_has_one(
        self, tmp_path: Path
    ) -> None:
        """A Safe that already has its backup owner gets no other one."""
        wallet = _make_wallet(tmp_path, safes={Chain.GNOSIS: SAFE_ADDR})
        wallet.canonical_backup_owner = LINKED

        result, create_safe = self._create(
            wallet, OTHER, {SAFE_ADDR: [EOA_ADDR, LINKED]}
        )

        create_safe.assert_not_called()
        assert result["safe"] == SAFE_ADDR

    @pytest.mark.parametrize("sent", ["not-an-address", EOA_ADDR])
    def test_create_safe_refuses_master_eoa_backup_owner(
        self, tmp_path: Path, sent: str
    ) -> None:
        """A sent backup owner that is not an address, or is the Master EOA, is invalid."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = LINKED

        with pytest.raises(BackupOwnerInvalidError):
            self._create(wallet, sent)

    @pytest.mark.parametrize("stored", ["not-an-address", EOA_ADDR])
    def test_resolver_refuses_invalid_stored_backup_owner(
        self, tmp_path: Path, stored: str
    ) -> None:
        """A stored linked backup owner that cannot back a Safe is refused as invalid."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = stored

        with pytest.raises(BackupOwnerInvalidError):
            wallet.resolve_new_safe_backup_owner(None)


# ---------------------------------------------------------------------------
# Signing passthroughs and EIP-7702 delegation clearing
# ---------------------------------------------------------------------------


def _wallet_with_real_key(tmp_path: Path) -> t.Tuple[EthereumMasterWallet, t.Any]:
    """A wallet whose crypto entity is a real eth-account LocalAccount."""
    account = Account.create()
    wallet = _make_wallet(tmp_path)
    wallet.address = account.address
    crypto = MagicMock()
    crypto.entity = account
    crypto.address = account.address
    wallet._crypto = crypto  # pylint: disable=protected-access
    return wallet, account


class TestSigningPassthroughs:
    """sign_authorization / unsafe_sign_hash / sign_typed_data."""

    def test_authorization_is_bound_to_the_chain(self, tmp_path: Path) -> None:
        """The 7702 authorization carries the given chain id, never 0."""
        wallet, account = _wallet_with_real_key(tmp_path)

        auth = wallet.sign_authorization(chain=Chain.BASE, address=TOKEN_ADDR, nonce=3)

        assert auth.chain_id == Chain.BASE.id
        assert auth.nonce == 3
        assert auth.authority.hex().lower() == account.address[2:].lower()

    def test_authorization_refuses_chain_id_zero(self, tmp_path: Path) -> None:
        """A chain resolving to id 0 is refused: that authorization is valid everywhere."""
        wallet, _ = _wallet_with_real_key(tmp_path)
        wallet._crypto = MagicMock()  # pylint: disable=protected-access

        with pytest.raises(ValueError, match="bound to a chain id"):
            wallet.sign_authorization(
                chain=MagicMock(id=0), address=TOKEN_ADDR, nonce=0
            )
        wallet._crypto.entity.sign_authorization.assert_not_called()  # pylint: disable=protected-access

    def test_unsafe_sign_hash_has_no_eip191_prefix(self, tmp_path: Path) -> None:
        """The signature recovers over the raw hash, as Simple7702Account expects."""
        wallet, account = _wallet_with_real_key(tmp_path)
        digest = bytes.fromhex("11" * 32)

        signature = wallet.unsafe_sign_hash(digest)

        assert (
            Account._recover_hash(  # pylint: disable=protected-access
                digest, signature=bytes.fromhex(signature[2:])
            )
            == account.address
        )

    def test_sign_typed_data_recovers_to_master_eoa(self, tmp_path: Path) -> None:
        """EIP-712 signatures come from the Master EOA key."""
        wallet, account = _wallet_with_real_key(tmp_path)
        message = {
            "types": {
                "EIP712Domain": [{"name": "name", "type": "string"}],
                "Ping": [{"name": "value", "type": "uint256"}],
            },
            "primaryType": "Ping",
            "domain": {"name": "test"},
            "message": {"value": 1},
        }

        signature = wallet.sign_typed_data(message)

        assert (
            Account.recover_message(
                encode_typed_data(full_message=message), signature=signature
            )
            == account.address
        )


class TestClearDelegation:
    """EthereumMasterWallet.clear_delegation."""

    @staticmethod
    def _run(
        wallet: EthereumMasterWallet,
        nonces: t.List[int],
        builds: int,
        settler_kwargs: t.Optional[t.Dict[str, t.Any]] = None,
        settle_error: t.Optional[Exception] = None,
    ) -> t.Tuple[str, t.List[t.Dict]]:
        ledger_api = MagicMock()
        ledger_api.api.eth.get_transaction_count.side_effect = nonces
        built: t.List[t.Dict] = []
        settler = MagicMock()
        settler.transact.return_value = settler
        settler.settle.return_value = settler
        settler.settle.side_effect = settle_error
        settler.tx_hash = "0xclear"

        def _settler(**kwargs: t.Any) -> MagicMock:
            if settler_kwargs is not None:
                settler_kwargs.update(kwargs)
            # Emulate TxSettler discarding tx_dict after nonce errors.
            for _ in range(builds):
                built.append(kwargs["tx_builder"]())
            return settler

        with (
            patch.object(wallet, "ledger_api", return_value=ledger_api),
            patch("operate.wallet.master.TxSettler", side_effect=_settler),
            patch(
                "operate.wallet.master.wrap_gas_spike_as_insufficient_funds",
                return_value=nullcontext(),
            ),
            patch("operate.wallet.master.update_tx_with_gas_estimate") as mock_est,
        ):
            tx_hash = wallet.clear_delegation(Chain.BASE)
        mock_est.assert_not_called()
        return tx_hash, built

    def test_authorizes_address_zero_with_nonce_plus_one(self, tmp_path: Path) -> None:
        """A self-sponsored authorization to address(0) on the source chain."""
        wallet, account = _wallet_with_real_key(tmp_path)

        tx_hash, (tx,) = self._run(wallet, nonces=[7], builds=1)

        assert tx_hash == "0xclear"
        (auth,) = tx["authorizationList"]
        assert tx["nonce"] == 7
        assert auth.nonce == 8
        assert auth.chain_id == Chain.BASE.id
        assert "0x" + auth.address.hex() == ZERO_ADDRESS
        assert tx["from"] == tx["to"] == account.address
        assert auth.authority.hex().lower() == account.address[2:].lower()

    @pytest.mark.parametrize(
        "error", [TimeExhausted("receipt"), ChainTimeoutError("not synced")]
    )
    def test_unmined_clearing_returns_its_hash(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """A receipt wait that times out is not a failure: the caller confirms later."""
        wallet, _ = _wallet_with_real_key(tmp_path)

        tx_hash, _ = self._run(wallet, nonces=[7], builds=1, settle_error=error)

        assert tx_hash == "0xclear"

    def test_rebuild_resigns_against_fresh_nonce(self, tmp_path: Path) -> None:
        """A rebuild after `nonce too low` never reuses a stale authorization."""
        wallet, _ = _wallet_with_real_key(tmp_path)

        _, (first, second) = self._run(wallet, nonces=[7, 9], builds=2)

        assert first["authorizationList"][0].nonce == 8
        assert second["nonce"] == 9
        assert second["authorizationList"][0].nonce == 10

    def test_clear_uses_gas_margin_and_short_budget(self, tmp_path: Path) -> None:
        """The clearing tx gets its own gas margin and retry budget, not the defaults."""
        wallet, _ = _wallet_with_real_key(tmp_path)
        kwargs: t.Dict[str, t.Any] = {}

        self._run(wallet, nonces=[7], builds=1, settler_kwargs=kwargs)

        assert kwargs["gas_estimate_multiplier"] == (
            CLEAR_DELEGATION_GAS_ESTIMATE_MULTIPLIER
        )
        assert kwargs["retries"] == CLEAR_DELEGATION_RETRIES
        assert kwargs["timeout"] == CLEAR_DELEGATION_TIMEOUT

    def test_clear_retry_budget_fits_lock_timeout(self, tmp_path: Path) -> None:
        """Worst-case send retries plus the receipt wait fit in LOCK_TIMEOUT."""
        wallet, _ = _wallet_with_real_key(tmp_path)
        kwargs: t.Dict[str, t.Any] = {}

        self._run(wallet, nonces=[7], builds=1, settler_kwargs=kwargs)

        assert kwargs["retries"] * kwargs["sleep"] + kwargs["timeout"] < LOCK_TIMEOUT


# ---------------------------------------------------------------------------
# Celo: CELO's ERC-20 face is native CELO, never a second asset
# ---------------------------------------------------------------------------

CELO_FACE = WRAPPED_NATIVE_ASSET[Chain.CELO]


class TestCeloNativeErc20Face:
    """The Master wallet moves and reports CELO once, as native."""

    def test_drain_moves_celo_only_as_native(self, tmp_path: Path) -> None:
        """Draining a Celo Safe sends CELO once, not again through its face."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.CELO: SAFE_ADDR}, safe_chains=[Chain.CELO]
        )
        with (
            patch.object(wallet, "get_balance", return_value=100),
            patch.object(
                wallet,
                "transfer_batch",
                side_effect=lambda chain, transfers, rpc=None: BatchResult(
                    tx_hash="0xbatch", sent=list(transfers)
                ),
            ) as mock_batch,
        ):
            wallet.drain("0xWithdrawal", Chain.CELO)

        assets = [tr[1] for tr in mock_batch.call_args.kwargs["transfers"]]
        assert ZERO_ADDRESS in assets
        assert CELO_FACE not in assets

    def test_new_safe_excess_moves_celo_only_as_native(self, tmp_path: Path) -> None:
        """Creating a Celo Safe moves the EOA's excess CELO once, as native."""
        wallet = _make_wallet(tmp_path)
        wallet.canonical_backup_owner = BACKUP_ADDR
        reserve = DEFAULT_EOA_TOPUPS[Chain.CELO][ZERO_ADDRESS]

        def _balances(**kwargs: t.Any) -> t.Dict:
            (address,) = kwargs["addresses"]
            return {address: {a: reserve + 5 for a in kwargs["asset_addresses"]}}

        def _create(chain: Chain, backup_owner: t.Optional[str]) -> str:
            wallet.safes[chain] = SAFE_ADDR
            return "0xcreate"

        with (
            patch.object(wallet, "ledger_api", return_value=MagicMock()),
            patch("operate.wallet.master.get_assets_balances", side_effect=_balances),
            patch.object(wallet, "transfer", return_value="0xtx") as mock_transfer,
            patch.object(wallet, "create_safe", side_effect=_create),
        ):
            wallet.create_safe_and_transfer_excess(
                chain=Chain.CELO, backup_owner=BACKUP_ADDR
            )

        moved = [c.kwargs["asset"] for c in mock_transfer.call_args_list]
        assert ZERO_ADDRESS in moved
        assert CELO_FACE not in moved

    def test_extended_json_lists_celo_only_as_native(self, tmp_path: Path) -> None:
        """Pearl Wallet balances on Celo hold CELO under the native address only."""
        wallet = _make_wallet(
            tmp_path, safes={Chain.CELO: SAFE_ADDR}, safe_chains=[Chain.CELO]
        )
        with (
            patch.object(wallet, "ledger_api", return_value=MagicMock()),
            patch("operate.utils.gnosis.get_owners", return_value=[EOA_ADDR]),
            patch.object(wallet, "get_balance", return_value=1000),
        ):
            balances = wallet.extended_json["balances"][Chain.CELO.value]

        for assets in balances.values():
            assert ZERO_ADDRESS in assets
            assert CELO_FACE not in assets
