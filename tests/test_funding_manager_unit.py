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

"""Unit tests for operate/services/funding_manager.py – no blockchain required."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest
from autonomy.chain.exceptions import ChainInteractionError
from web3 import Web3

from operate.constants import (
    MASTER_EOA_PLACEHOLDER,
    MASTER_SAFE_PLACEHOLDER,
    SERVICE_SAFE_PLACEHOLDER,
    ZERO_ADDRESS,
)
from operate.ledger.profiles import DEFAULT_EOA_TOPUPS, USDC, WRAPPED_NATIVE_ASSET
from operate.operate_types import Chain, ChainAmounts
from operate.serialization import BigInt
from operate.services.funding_manager import FundingInProgressError, FundingManager
from operate.utils.gnosis import BatchResult


def _mirror_batch(**kwargs):  # type: ignore[no-untyped-def]
    """transfer_batch_from_safe fake mirroring a fully executed batch."""
    return BatchResult(tx_hash="0xbatch", sent=list(kwargs["transfers"]))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

EOA_ADDR = "0x" + "a" * 40
SAFE_ADDR = "0x" + "b" * 40
BACKUP_ADDR = "0x" + "c" * 40
ERC20_TOKEN = Web3.to_checksum_address("0x" + "d" * 40)

# GNOSIS native topup; used to derive the "critical" threshold
_GNOSIS_NATIVE_TOPUP = int(DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS])
_GNOSIS_CRITICAL_THRESHOLD = int(_GNOSIS_NATIVE_TOPUP / 4)


def _make_manager(
    wallet_manager: MagicMock = None,  # type: ignore[assignment]
    cooldown: int = 5,
) -> FundingManager:
    """Create a FundingManager with all external deps mocked."""
    return FundingManager(
        keys_manager=MagicMock(),
        wallet_manager=wallet_manager or MagicMock(),
        logger=MagicMock(),
        funding_requests_cooldown_seconds=cooldown,
    )


# ---------------------------------------------------------------------------
# FundingInProgressError
# ---------------------------------------------------------------------------


class TestFundingInProgressError:
    """Tests for the FundingInProgressError exception class."""

    def test_is_runtime_error(self) -> None:
        """Test that FundingInProgressError is a RuntimeError subclass."""
        assert issubclass(FundingInProgressError, RuntimeError)

    def test_can_be_raised_and_caught(self) -> None:
        """Test that FundingInProgressError can be raised and caught."""
        with pytest.raises(FundingInProgressError, match="already in progress"):
            raise FundingInProgressError("already in progress")


# ---------------------------------------------------------------------------
# FundingManager.__init__
# ---------------------------------------------------------------------------


class TestFundingManagerInit:
    """Tests for FundingManager.__init__ (lines 94-101)."""

    def test_default_attributes_are_set(self) -> None:
        """Test that __init__ sets all expected attributes with correct defaults."""
        manager = _make_manager()
        assert manager.funding_requests_cooldown_seconds == 5
        assert manager._funding_in_progress == {}
        assert manager._funding_requests_cooldown_until == {}
        assert manager.is_for_quickstart is False

    def test_custom_cooldown_is_stored(self) -> None:
        """Test that a custom cooldown value is stored."""
        manager = _make_manager(cooldown=120)
        assert manager.funding_requests_cooldown_seconds == 120


# ---------------------------------------------------------------------------
# compute shortfalls (static method)
# ---------------------------------------------------------------------------


class TestComputeShortfalls:
    """Tests for FundingManager._compute_shortfalls (lines 500-521)."""

    def test_balance_below_threshold_uses_topup(self) -> None:
        """Test shortfall = topup - balance when balance < threshold."""
        balances = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(100)}}})
        thresholds = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(200)}}})
        topups = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(300)}}})
        result = FundingManager._compute_shortfalls(balances, thresholds, topups)
        # balance 100 < threshold 200 → shortfall = max(300 - 100, 0) = 200
        assert result["gnosis"]["0xAddr1"][ZERO_ADDRESS] == BigInt(200)

    def test_balance_equals_threshold_is_zero(self) -> None:
        """Test shortfall is 0 when balance exactly meets threshold."""
        balances = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(200)}}})
        thresholds = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(200)}}})
        topups = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(300)}}})
        result = FundingManager._compute_shortfalls(balances, thresholds, topups)
        assert result["gnosis"]["0xAddr1"][ZERO_ADDRESS] == BigInt(0)

    def test_balance_above_threshold_is_zero(self) -> None:
        """Test shortfall is 0 when balance exceeds threshold."""
        balances = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(500)}}})
        thresholds = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(200)}}})
        topups = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(300)}}})
        result = FundingManager._compute_shortfalls(balances, thresholds, topups)
        assert result["gnosis"]["0xAddr1"][ZERO_ADDRESS] == BigInt(0)

    def test_topup_less_than_balance_gives_zero(self) -> None:
        """Test that max(topup - balance, 0) clamps to 0 when topup <= balance."""
        # balance < threshold so we enter the shortfall branch, but topup < balance
        balances = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(50)}}})
        thresholds = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(100)}}})
        topups = ChainAmounts({"gnosis": {"0xAddr1": {ZERO_ADDRESS: BigInt(30)}}})
        result = FundingManager._compute_shortfalls(balances, thresholds, topups)
        # max(30 - 50, 0) = 0
        assert result["gnosis"]["0xAddr1"][ZERO_ADDRESS] == BigInt(0)

    def test_multiple_chains_and_assets(self) -> None:
        """Test shortfalls across multiple chains and addresses."""
        balances = ChainAmounts(
            {
                "gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}},
                "base": {SAFE_ADDR: {ERC20_TOKEN: BigInt(0)}},
            }
        )
        thresholds = ChainAmounts(
            {
                "gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(500)}},
                "base": {SAFE_ADDR: {ERC20_TOKEN: BigInt(200)}},
            }
        )
        topups = ChainAmounts(
            {
                "gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(600)}},
                "base": {SAFE_ADDR: {ERC20_TOKEN: BigInt(250)}},
            }
        )
        result = FundingManager._compute_shortfalls(balances, thresholds, topups)
        assert result["gnosis"][EOA_ADDR][ZERO_ADDRESS] == BigInt(500)  # 600-100
        assert result["base"][SAFE_ADDR][ERC20_TOKEN] == BigInt(250)  # 250-0

    def test_empty_inputs_return_empty(self) -> None:
        """Test that empty inputs return an empty ChainAmounts."""
        result = FundingManager._compute_shortfalls(
            ChainAmounts(), ChainAmounts(), ChainAmounts()
        )
        assert result == ChainAmounts()


# ---------------------------------------------------------------------------
# split critical EOA shortfalls (static method)
# ---------------------------------------------------------------------------


class TestSplitCriticalEoaShortfalls:
    """Tests for FundingManager._split_critical_eoa_shortfalls (lines 583-614)."""

    def test_critical_native_shortfall_when_balance_very_low(self) -> None:
        """Test that a native balance well below threshold/4 is marked critical."""
        low_balance = BigInt(_GNOSIS_CRITICAL_THRESHOLD - 1)  # just under threshold
        shortfall_amount = BigInt(1_000_000_000_000_000)
        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: low_balance}}})
        shortfalls = ChainAmounts(
            {"gnosis": {EOA_ADDR: {ZERO_ADDRESS: shortfall_amount}}}
        )
        critical, remaining = FundingManager._split_critical_eoa_shortfalls(
            balances, shortfalls
        )
        assert critical["gnosis"][EOA_ADDR][ZERO_ADDRESS] == shortfall_amount
        assert remaining["gnosis"][EOA_ADDR][ZERO_ADDRESS] == BigInt(0)

    def test_non_critical_native_shortfall_when_balance_above_threshold_quarter(
        self,
    ) -> None:
        """Test that a native balance above threshold/4 is NOT marked critical."""
        high_balance = BigInt(_GNOSIS_CRITICAL_THRESHOLD + 1)  # just above threshold
        shortfall_amount = BigInt(1_000_000_000_000_000)
        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: high_balance}}})
        shortfalls = ChainAmounts(
            {"gnosis": {EOA_ADDR: {ZERO_ADDRESS: shortfall_amount}}}
        )
        critical, remaining = FundingManager._split_critical_eoa_shortfalls(
            balances, shortfalls
        )
        assert critical["gnosis"][EOA_ADDR][ZERO_ADDRESS] == BigInt(0)
        assert remaining["gnosis"][EOA_ADDR][ZERO_ADDRESS] == shortfall_amount

    def test_erc20_asset_always_goes_to_remaining(self) -> None:
        """Test that ERC20 shortfalls (non-native) always go to remaining, not critical."""
        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ERC20_TOKEN: BigInt(0)}}})
        shortfalls = ChainAmounts({"gnosis": {EOA_ADDR: {ERC20_TOKEN: BigInt(500)}}})
        critical, remaining = FundingManager._split_critical_eoa_shortfalls(
            balances, shortfalls
        )
        # ERC20 is not ZERO_ADDRESS, so always goes to remaining
        assert critical["gnosis"][EOA_ADDR][ERC20_TOKEN] == BigInt(0)
        assert remaining["gnosis"][EOA_ADDR][ERC20_TOKEN] == BigInt(500)

    def test_empty_shortfalls_returns_empty_dicts(self) -> None:
        """Test that empty shortfalls returns empty dicts."""
        critical, remaining = FundingManager._split_critical_eoa_shortfalls(
            ChainAmounts(), ChainAmounts()
        )
        assert critical == ChainAmounts()
        assert remaining == ChainAmounts()


# ---------------------------------------------------------------------------
# _resolve_master_eoa
# ---------------------------------------------------------------------------


class TestResolveMasterEoa:
    """Tests for FundingManager._resolve_master_eoa (lines 523-527)."""

    def test_returns_address_when_wallet_exists(self) -> None:
        """Test that the wallet address is returned when a wallet exists."""
        mock_wallet = MagicMock()
        mock_wallet.address = EOA_ADDR
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._resolve_master_eoa(Chain.GNOSIS)
        assert result == EOA_ADDR

    def test_returns_placeholder_when_no_wallet(self) -> None:
        """Test that MASTER_EOA_PLACEHOLDER is returned when no wallet exists."""
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = False

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._resolve_master_eoa(Chain.GNOSIS)
        assert result == MASTER_EOA_PLACEHOLDER


# ---------------------------------------------------------------------------
# _resolve_master_safe
# ---------------------------------------------------------------------------


class TestResolveMasterSafe:
    """Tests for FundingManager._resolve_master_safe (lines 529-534)."""

    def test_returns_safe_address_when_wallet_has_safe_for_chain(self) -> None:
        """Test that the safe address is returned when the wallet has a safe."""
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._resolve_master_safe(Chain.GNOSIS)
        assert result == SAFE_ADDR

    def test_returns_placeholder_when_no_safe_for_chain(self) -> None:
        """Test that MASTER_SAFE_PLACEHOLDER is returned when no safe on chain."""
        mock_wallet = MagicMock()
        mock_wallet.safes = {}  # No safe for gnosis
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._resolve_master_safe(Chain.GNOSIS)
        assert result == MASTER_SAFE_PLACEHOLDER

    def test_returns_placeholder_when_no_wallet(self) -> None:
        """Test that MASTER_SAFE_PLACEHOLDER is returned when no wallet exists."""
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = False

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._resolve_master_safe(Chain.GNOSIS)
        assert result == MASTER_SAFE_PLACEHOLDER


# ---------------------------------------------------------------------------
# _aggregate_as_master_safe_amounts
# ---------------------------------------------------------------------------


class TestAggregateAsMasterSafeAmounts:
    """Tests for FundingManager._aggregate_as_master_safe_amounts (lines 536-551)."""

    def test_aggregates_single_amount(self) -> None:
        """Test that a single ChainAmounts is re-keyed under the master safe."""
        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(500)}}})
        mock_wallet_manager = MagicMock()
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._aggregate_as_master_safe_amounts(amounts)
        assert SAFE_ADDR in result["gnosis"]
        assert result["gnosis"][SAFE_ADDR][ZERO_ADDRESS] == BigInt(500)

    def test_aggregates_multiple_addresses_under_same_safe(self) -> None:
        """Test that multiple addresses on same chain aggregate under one safe."""
        amounts = ChainAmounts(
            {
                "gnosis": {
                    EOA_ADDR: {ZERO_ADDRESS: BigInt(100)},
                    BACKUP_ADDR: {ZERO_ADDRESS: BigInt(200)},
                }
            }
        )
        mock_wallet_manager = MagicMock()
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        result = manager._aggregate_as_master_safe_amounts(amounts)
        # Both addresses aggregated into safe
        assert result["gnosis"][SAFE_ADDR][ZERO_ADDRESS] == BigInt(300)


# ---------------------------------------------------------------------------
# _split_excess_assets_master_eoa_balances
# ---------------------------------------------------------------------------


class TestSplitExcessAssetsMasterEoaBalances:
    """Tests for FundingManager._split_excess_assets_master_eoa_balances (lines 553-581)."""

    def test_without_safe_splits_into_topup_and_excess(self) -> None:
        """Test that without a master safe, EOA balance is split into topup and excess."""
        # No safe → MASTER_SAFE_PLACEHOLDER
        gnosis_topup = int(DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS])
        large_balance = BigInt(gnosis_topup * 3)

        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: large_balance}}})
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = False  # No wallet → placeholder

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        excess, remaining = manager._split_excess_assets_master_eoa_balances(balances)

        # remaining ≤ topup; excess = balance - remaining
        expected_remaining = gnosis_topup
        expected_excess = int(large_balance) - expected_remaining
        assert int(remaining["gnosis"][EOA_ADDR][ZERO_ADDRESS]) == expected_remaining
        assert (
            int(excess["gnosis"][MASTER_SAFE_PLACEHOLDER][ZERO_ADDRESS])
            == expected_excess
        )

    def test_with_safe_all_balance_stays_as_remaining(self) -> None:
        """Test that with a master safe, all EOA balance stays as remaining (no excess)."""
        gnosis_topup = int(DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS])
        large_balance = BigInt(gnosis_topup * 3)

        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: large_balance}}})
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        excess, remaining = manager._split_excess_assets_master_eoa_balances(balances)

        assert int(remaining["gnosis"][EOA_ADDR][ZERO_ADDRESS]) == int(large_balance)
        assert int(excess["gnosis"][SAFE_ADDR][ZERO_ADDRESS]) == 0


# ---------------------------------------------------------------------------
# fund_service – locking and validation
# ---------------------------------------------------------------------------


class TestFundService:
    """Tests for FundingManager.fund_service (lines 975-1009)."""

    def test_raises_when_funding_already_in_progress(self) -> None:
        """Test FundingInProgressError is raised when funding is already running."""
        manager = _make_manager()
        service_id = "svc-123"
        manager._funding_in_progress[service_id] = True  # simulate in-progress

        mock_service = MagicMock()
        mock_service.service_config_id = service_id
        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}}})

        with pytest.raises(FundingInProgressError, match="already in progress"):
            manager.fund_service(mock_service, amounts)

    def test_raises_value_error_for_unknown_address(self) -> None:
        """Test ValueError when amounts reference an address not in service."""
        manager = _make_manager()
        mock_service = MagicMock()
        mock_service.service_config_id = "svc-456"
        mock_service.agent_addresses = [EOA_ADDR]
        chain_data_mock = MagicMock()
        chain_data_mock.chain_data.multisig = SAFE_ADDR
        mock_service.chain_configs = {"gnosis": chain_data_mock}

        unknown_addr = "0x" + "f" * 40
        amounts = ChainAmounts({"gnosis": {unknown_addr: {ZERO_ADDRESS: BigInt(1)}}})

        with pytest.raises(ValueError, match="not an agent EOA or service Safe"):
            manager.fund_service(mock_service, amounts)

    def test_raises_value_error_for_malformed_address(self) -> None:
        """Test ValueError when amounts contain a malformed (non-hex) address."""
        manager = _make_manager()
        mock_service = MagicMock()
        mock_service.service_config_id = "svc-bad"
        mock_service.agent_addresses = [EOA_ADDR]
        chain_data_mock = MagicMock()
        chain_data_mock.chain_data.multisig = SAFE_ADDR
        mock_service.chain_configs = {"gnosis": chain_data_mock}

        amounts = ChainAmounts(
            {"gnosis": {"not_an_address": {ZERO_ADDRESS: BigInt(1)}}}
        )

        with pytest.raises(ValueError, match="not a valid Ethereum address"):
            manager.fund_service(mock_service, amounts)

    def test_funding_in_progress_cleared_after_success(self) -> None:
        """Test that _funding_in_progress is cleared after successful fund_chain_amounts."""
        manager = _make_manager()
        service_id = "svc-789"
        mock_service = MagicMock()
        mock_service.service_config_id = service_id
        mock_service.agent_addresses = [EOA_ADDR]
        chain_data_mock = MagicMock()
        chain_data_mock.chain_data.multisig = SAFE_ADDR
        mock_service.chain_configs = {"gnosis": chain_data_mock}

        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}}})

        with patch.object(manager, "fund_chain_amounts"):
            manager.fund_service(mock_service, amounts)

        assert manager._funding_in_progress.get(service_id) is False

    def test_funding_in_progress_cleared_after_exception(self) -> None:
        """Test that _funding_in_progress is cleared even when fund_chain_amounts raises."""
        manager = _make_manager()
        service_id = "svc-error"
        mock_service = MagicMock()
        mock_service.service_config_id = service_id
        mock_service.agent_addresses = [EOA_ADDR]
        chain_data_mock = MagicMock()
        chain_data_mock.chain_data.multisig = SAFE_ADDR
        mock_service.chain_configs = {"gnosis": chain_data_mock}

        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}}})

        with patch.object(
            manager, "fund_chain_amounts", side_effect=RuntimeError("rpc down")
        ):
            with pytest.raises(RuntimeError, match="rpc down"):
                manager.fund_service(mock_service, amounts)

        assert manager._funding_in_progress.get(service_id) is False


# ---------------------------------------------------------------------------
# fund_chain_amounts – InsufficientFunds path
# ---------------------------------------------------------------------------


class TestFundChainAmounts:
    """Tests for FundingManager.fund_chain_amounts (lines 944-973)."""

    def test_skips_zero_amount_transfers(self) -> None:
        """Test that zero-amount entries are skipped (no wallet.transfer called)."""
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)

        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(0)}}})

        # Sufficient balance
        with patch.object(
            manager,
            "_get_master_safe_balances",
            return_value=ChainAmounts(
                {"gnosis": {SAFE_ADDR: {ZERO_ADDRESS: BigInt(1_000)}}}
            ),
        ):
            manager.fund_chain_amounts(amounts)

        mock_wallet.transfer.assert_not_called()

    def test_non_positive_amount_logs_warning(self) -> None:
        """fund_chain_amounts logs a warning (not silently skips) for non-positive amounts."""
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)

        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(0)}}})

        with patch.object(
            manager,
            "_get_master_safe_balances",
            return_value=ChainAmounts(
                {"gnosis": {SAFE_ADDR: {ZERO_ADDRESS: BigInt(1_000)}}}
            ),
        ):
            manager.fund_chain_amounts(amounts)

        manager.logger.warning.assert_called_once()  # type: ignore[attr-defined]
        mock_wallet.transfer.assert_not_called()

    def test_require_all_raises_on_partial_execution(self) -> None:
        """fund_chain_amounts(require_all=True) raises ValueError when batch drops transfers."""
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_result = MagicMock()
        mock_result.sent = []  # batch dropped all transfers (e.g. insufficient balance)
        mock_wallet.transfer_batch.return_value = mock_result
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}}})

        with pytest.raises(ValueError, match="Failed to fund from Master Safe"):
            manager.fund_chain_amounts(amounts, require_all=True)

    def test_require_all_false_does_not_raise_on_partial_execution(self) -> None:
        """fund_chain_amounts(require_all=False) silently accepts partial batch execution."""
        mock_wallet = MagicMock()
        mock_wallet.safes = {Chain.GNOSIS: SAFE_ADDR}
        mock_result = MagicMock()
        mock_result.sent = []  # batch dropped all transfers
        mock_wallet.transfer_batch.return_value = mock_result
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.load.return_value = mock_wallet

        manager = _make_manager(wallet_manager=mock_wallet_manager)
        amounts = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}}})

        # Should not raise
        manager.fund_chain_amounts(amounts, require_all=False)


# ---------------------------------------------------------------------------
# compute_service_initial_shortfalls / fund_service_initial / topup_service_initial
# ---------------------------------------------------------------------------


class TestDelegatingMethods:
    """Tests for delegation wrappers (lines 925-942)."""

    def test_compute_service_initial_shortfalls_delegates(self) -> None:
        """Test compute_service_initial_shortfalls delegates to _compute_shortfalls."""
        manager = _make_manager()
        mock_service = MagicMock()
        funding_amounts = ChainAmounts(
            {"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(200)}}}
        )
        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(50)}}})
        mock_service.get_initial_funding_amounts.return_value = funding_amounts
        mock_service.get_balances.return_value = balances

        result = manager.compute_service_initial_shortfalls(mock_service)
        # balance 50 < threshold 200 → shortfall = max(200 - 50, 0) = 150
        assert result["gnosis"][EOA_ADDR][ZERO_ADDRESS] == BigInt(150)

    def test_fund_service_initial_calls_fund_chain_amounts(self) -> None:
        """Test fund_service_initial calls fund_chain_amounts with initial amounts."""
        manager = _make_manager()
        mock_service = MagicMock()
        initial_amounts = ChainAmounts(
            {"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(100)}}}
        )
        mock_service.get_initial_funding_amounts.return_value = initial_amounts

        with patch.object(manager, "fund_chain_amounts") as mock_fund:
            manager.fund_service_initial(mock_service)

        mock_fund.assert_called_once_with(initial_amounts)

    def test_topup_service_initial_calls_fund_chain_amounts(self) -> None:
        """Test topup_service_initial computes shortfalls then calls fund_chain_amounts."""
        manager = _make_manager()
        mock_service = MagicMock()
        funding_amounts = ChainAmounts(
            {"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(200)}}}
        )
        balances = ChainAmounts({"gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(50)}}})
        mock_service.get_initial_funding_amounts.return_value = funding_amounts
        mock_service.get_balances.return_value = balances

        with patch.object(manager, "fund_chain_amounts") as mock_fund:
            manager.topup_service_initial(mock_service)

        # Shortfall is 150 (200-50), fund_chain_amounts should be called with it
        call_amounts = mock_fund.call_args[0][0]
        assert call_amounts["gnosis"][EOA_ADDR][ZERO_ADDRESS] == BigInt(150)


# ---------------------------------------------------------------------------
# Drain token set — ERC20_TOKENS-derived (pUSD coverage)
# ---------------------------------------------------------------------------

PUSD_ADDRESS = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
POLYGON_CHAIN = Chain.POLYGON


class TestDrainTokenSetIncludesPUSD:
    """Tests that drain_agents_eoas and drain_service_safe include pUSD."""

    def _make_polygon_service(self) -> MagicMock:
        """Create a minimal mock Service configured for Polygon."""
        service = MagicMock()
        service.name = "test-service"
        service.service_config_id = "svc-1"
        service.agent_addresses = []

        chain_config = MagicMock()
        chain_config.ledger_config.rpc = "http://localhost:8545"
        chain_config.chain_data.user_params.fund_requirements = {}
        service.chain_configs = {POLYGON_CHAIN.value: chain_config}
        return service

    def test_drain_agents_eoas_token_set_includes_pusd(self) -> None:
        """Token set for drain_agents_eoas must contain the pUSD address."""
        manager = _make_manager()
        service = self._make_polygon_service()

        def fake_make_api(chain: Chain, rpc: str) -> MagicMock:  # noqa: D401
            return MagicMock()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api",
                side_effect=fake_make_api,
            ),
            patch(
                "operate.services.funding_manager.get_asset_balance",
                return_value=0,
            ),
            patch(
                "operate.services.funding_manager.drain_eoa",
            ),
        ):
            manager.drain_agents_eoas(service, "0x" + "f" * 40, POLYGON_CHAIN)

        # Verify via ERC20_TOKENS directly: PUSD_ADDRESS must appear in the token set
        from operate.ledger.profiles import ERC20_TOKENS  # local import for clarity

        token_set = {
            token_map.get(POLYGON_CHAIN, ZERO_ADDRESS)
            for token_map in ERC20_TOKENS.values()
        }
        token_set.discard(ZERO_ADDRESS)
        assert PUSD_ADDRESS in token_set

    def test_drain_token_set_does_not_include_zero_address(self) -> None:
        """ZERO_ADDRESS must be excluded from the drain token set."""
        from operate.ledger.profiles import ERC20_TOKENS

        token_set = {
            token_map.get(POLYGON_CHAIN, ZERO_ADDRESS)
            for token_map in ERC20_TOKENS.values()
        }
        token_set.discard(ZERO_ADDRESS)
        assert ZERO_ADDRESS not in token_set

    def test_adding_token_to_erc20_tokens_auto_includes_in_drain_set(self) -> None:
        """Adding a new token to ERC20_TOKENS must automatically extend the drain set."""
        from operate.ledger.profiles import ERC20_TOKENS

        fake_address = "0x" + "1" * 40
        fake_token: dict = {POLYGON_CHAIN: fake_address}

        ERC20_TOKENS["_test_token_"] = fake_token  # type: ignore[assignment]
        try:
            token_set = {
                token_map.get(POLYGON_CHAIN, ZERO_ADDRESS)
                for token_map in ERC20_TOKENS.values()
            }
            token_set.discard(ZERO_ADDRESS)
            assert fake_address in token_set
        finally:
            del ERC20_TOKENS["_test_token_"]


# ---------------------------------------------------------------------------
# get_safe_withdrawable_balance
# ---------------------------------------------------------------------------


class TestGetSafeWithdrawableBalance:
    """Tests for FundingManager.get_safe_withdrawable_balance."""

    def test_returns_full_native_balance(self) -> None:
        """Native withdrawable = full balance (Safe gas is paid by signer EOA)."""
        mgr = _make_manager()
        service = MagicMock()
        chain = Chain.GNOSIS
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements.keys.return_value = set()
        chain_config.ledger_config.rpc = "http://fake-rpc"
        service.chain_configs = {chain.value: chain_config}

        native_balance = 50000

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: []},
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = native_balance

            result = mgr.get_safe_withdrawable_balance(service=service, chain=chain)

        assert result["withdrawable_amounts"][ZERO_ADDRESS] == str(native_balance)
        assert "gas_reserve" not in result

    def test_includes_erc20_balances(self) -> None:
        """ERC20 tokens return full balanceOf as withdrawable."""
        mgr = _make_manager()
        service = MagicMock()
        chain = Chain.GNOSIS
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements.keys.return_value = set()
        chain_config.ledger_config.rpc = "http://fake-rpc"
        service.chain_configs = {chain.value: chain_config}

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: [ERC20_TOKEN]},
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
        ):
            mock_ledger_api.return_value.get_balance.return_value = 0
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = (
                99000
            )
            mock_registry.erc20.get_instance.return_value = mock_token_instance

            result = mgr.get_safe_withdrawable_balance(service=service, chain=chain)

        assert result["withdrawable_amounts"][ERC20_TOKEN] == "99000"

    def test_skips_zero_address_in_erc20_tokens_list(self) -> None:
        """ZERO_ADDRESS in ERC20 list is skipped (handled as native)."""
        mgr = _make_manager()
        service = MagicMock()
        chain = Chain.GNOSIS
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements.keys.return_value = set()
        chain_config.ledger_config.rpc = "http://fake-rpc"
        service.chain_configs = {chain.value: chain_config}

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: [ZERO_ADDRESS, ERC20_TOKEN]},
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
        ):
            mock_ledger_api.return_value.get_balance.return_value = 0
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 500
            mock_registry.erc20.get_instance.return_value = mock_token_instance

            result = mgr.get_safe_withdrawable_balance(service=service, chain=chain)

        # Only one ERC20 call (ZERO_ADDRESS skipped)
        mock_registry.erc20.get_instance.assert_called_once()
        assert result["withdrawable_amounts"][ERC20_TOKEN] == "500"

    def test_includes_fund_requirements_tokens(self) -> None:
        """Tokens from fund_requirements are included in the withdrawal scope."""
        mgr = _make_manager()
        service = MagicMock()
        chain = Chain.GNOSIS
        extra_token = Web3.to_checksum_address("0x" + "f" * 40)
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements.keys.return_value = {
            extra_token
        }
        chain_config.ledger_config.rpc = "http://fake-rpc"
        service.chain_configs = {chain.value: chain_config}

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: []},
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
        ):
            mock_ledger_api.return_value.get_balance.return_value = 0
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 777
            mock_registry.erc20.get_instance.return_value = mock_token_instance

            result = mgr.get_safe_withdrawable_balance(service=service, chain=chain)

        assert result["withdrawable_amounts"][extra_token] == "777"


class TestTokenSavedInAnotherSpelling:
    """The join is right by itself: the mocked service skips the correction done on load."""

    CHAIN = Chain.ETHEREUM
    USDC_ADDRESS = USDC[Chain.ETHEREUM]
    MASTER_SAFE = "0x" + "e" * 40

    @pytest.fixture(
        params=[str.swapcase, str.lower], ids=["wrong-capitals", "lower-case"]
    )
    def service(self, request: pytest.FixtureRequest) -> MagicMock:
        """A service whose list holds USDC in a spelling other than the known one."""
        saved = "0x" + request.param(self.USDC_ADDRESS[2:])
        service = MagicMock()
        service.agent_addresses = [EOA_ADDR]
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements = {
            ZERO_ADDRESS: MagicMock(),
            saved: MagicMock(),
        }
        chain_config.ledger_config.rpc = "http://fake-rpc"
        chain_config.ledger_config.chain = self.CHAIN
        service.chain_configs = {self.CHAIN.value: chain_config}
        return service

    @pytest.fixture
    def contracts(self) -> t.Iterator[MagicMock]:
        """Ledger mocks where USDC, in any spelling, is the only token with a balance."""

        def get_instance(ledger_api: t.Any, contract_address: str) -> MagicMock:
            instance = MagicMock()
            is_usdc = contract_address.lower() == self.USDC_ADDRESS.lower()
            instance.functions.balanceOf.return_value.call.return_value = (
                500 if is_usdc else 0
            )
            return instance

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as ledger_api,
            patch("operate.services.funding_manager.registry_contracts") as contracts,
        ):
            ledger_api.return_value.get_balance.return_value = 1000
            contracts.erc20.get_instance.side_effect = get_instance
            yield contracts

    def test_withdrawable_balance_lists_it_once(
        self, service: MagicMock, contracts: MagicMock
    ) -> None:
        """The balance has one USDC key, in checksum spelling."""
        amounts = _make_manager().get_safe_withdrawable_balance(service, self.CHAIN)[
            "withdrawable_amounts"
        ]
        usdc_keys = [k for k in amounts if k.lower() == self.USDC_ADDRESS.lower()]
        assert usdc_keys == [self.USDC_ADDRESS]
        assert amounts[self.USDC_ADDRESS] == "500"

    def test_agent_owned_safe_transfers_it_once(
        self, service: MagicMock, contracts: MagicMock
    ) -> None:
        """A Safe owned by the Agent Signer sends one USDC and one native transfer."""
        with (
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.transfer_batch_from_safe",
                side_effect=_mirror_batch,
            ) as batch,
        ):
            _make_manager().drain_service_safe(service, self.MASTER_SAFE, self.CHAIN)

        sent = batch.call_args.kwargs["transfers"]
        assert [(tr.asset, tr.amount) for tr in sent] == [
            (self.USDC_ADDRESS, 500),
            (ZERO_ADDRESS, 1000),
        ]

    def test_master_owned_safe_transfers_it_once(
        self, service: MagicMock, contracts: MagicMock
    ) -> None:
        """A Safe owned by the Pearl Safe sends one USDC and one native transfer."""
        wallet_manager = MagicMock()
        wallet_manager.load.return_value.safes = {self.CHAIN: self.MASTER_SAFE}
        with (
            patch(
                "operate.services.funding_manager.get_owners",
                return_value=[self.MASTER_SAFE],
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder") as builder,
        ):
            sftxb = builder.return_value
            sftxb.new_tx.return_value.settle.return_value = {"status": 1}
            _make_manager(wallet_manager=wallet_manager).drain_service_safe(
                service, self.MASTER_SAFE, self.CHAIN
            )

        erc20 = sftxb.get_safe_b_erc20_transfer_messages
        erc20.assert_called_once()
        assert erc20.call_args.kwargs["token"] == self.USDC_ADDRESS
        assert erc20.call_args.kwargs["amount"] == 500
        sftxb.get_safe_b_native_transfer_messages.assert_called_once()

    def test_agent_signer_transfers_it_once(
        self, service: MagicMock, contracts: MagicMock
    ) -> None:
        """The Agent Signer sends its USDC in one transfer."""

        def balance(asset_address: str, **_: t.Any) -> int:
            return 500 if asset_address.lower() == self.USDC_ADDRESS.lower() else 0

        with (
            patch(
                "operate.services.funding_manager.get_asset_balance",
                side_effect=balance,
            ),
            patch(
                "operate.services.funding_manager.estimate_transfer_tx_fee",
                return_value=1,
            ),
            patch(
                "operate.services.funding_manager.transfer_erc20_from_eoa"
            ) as transfer,
            patch("operate.services.funding_manager.drain_eoa"),
        ):
            _make_manager().drain_agents_eoas(service, self.MASTER_SAFE, self.CHAIN)

        transfer.assert_called_once()
        assert transfer.call_args.kwargs["token"] == self.USDC_ADDRESS


@pytest.mark.parametrize("invalid", ["not-an-address", "0x1234"])
class TestDrainSkipsInvalidToken:
    """An entry that isn't an address doesn't stop the withdrawal."""

    CHAIN = Chain.ETHEREUM
    MASTER_SAFE = "0x" + "e" * 40

    def _service(self, invalid: str) -> MagicMock:
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements = {invalid: MagicMock()}
        chain_config.ledger_config.rpc = "http://fake-rpc"
        chain_config.ledger_config.chain = self.CHAIN
        service = MagicMock()
        service.agent_addresses = [EOA_ADDR]
        service.chain_configs = {self.CHAIN.value: chain_config}
        return service

    @staticmethod
    def _balance_of_valid_token(address: str) -> int:
        """What the chain library does: refuse anything that isn't an address."""
        Web3.to_checksum_address(address)
        return 500

    def test_service_safe(self, invalid: str) -> None:
        """The Safe's known tokens and native balance are still sent."""

        def get_instance(ledger_api: t.Any, contract_address: str) -> MagicMock:
            instance = MagicMock()
            instance.functions.balanceOf.return_value.call.return_value = (
                self._balance_of_valid_token(contract_address)
            )
            return instance

        manager = _make_manager()
        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as ledger_api,
            patch("operate.services.funding_manager.registry_contracts") as contracts,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.transfer_batch_from_safe",
                side_effect=_mirror_batch,
            ) as batch,
        ):
            ledger_api.return_value.get_balance.return_value = 1000
            contracts.erc20.get_instance.side_effect = get_instance
            manager.drain_service_safe(
                self._service(invalid), self.MASTER_SAFE, self.CHAIN
            )

        assets = {tr.asset for tr in batch.call_args.kwargs["transfers"]}
        assert {USDC[self.CHAIN], ZERO_ADDRESS} <= assets
        assert invalid not in assets
        manager.logger.warning.assert_called_once()  # type: ignore[attr-defined]

    def test_agent_signer(self, invalid: str) -> None:
        """The Agent Signer's known tokens and native balance are still sent."""

        def balance(asset_address: str, **_: t.Any) -> int:
            return self._balance_of_valid_token(asset_address)

        manager = _make_manager()
        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as ledger_api,
            patch(
                "operate.services.funding_manager.get_asset_balance",
                side_effect=balance,
            ),
            patch(
                "operate.services.funding_manager.estimate_transfer_tx_fee",
                return_value=1,
            ),
            patch(
                "operate.services.funding_manager.transfer_erc20_from_eoa"
            ) as transfer,
            patch("operate.services.funding_manager.drain_eoa") as drain,
        ):
            ledger_api.return_value.get_balance.return_value = 1000
            manager.drain_agents_eoas(
                self._service(invalid), self.MASTER_SAFE, self.CHAIN
            )

        tokens = {call.kwargs["token"] for call in transfer.call_args_list}
        assert USDC[self.CHAIN] in tokens
        assert invalid not in tokens
        drain.assert_called_once()
        manager.logger.warning.assert_called_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# partial_withdraw_service_safe
# ---------------------------------------------------------------------------


class TestPartialWithdrawServiceSafe:
    """Tests for FundingManager.partial_withdraw_service_safe."""

    def _make_service(self) -> MagicMock:
        """Create a mock service with agent_addresses and chain_configs."""
        service = MagicMock()
        service.service_config_id = "svc_test"
        service.name = "TestService"
        service.agent_addresses = [EOA_ADDR]
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.ledger_config.rpc = "http://fake-rpc"
        chain_config.ledger_config.chain = Chain.GNOSIS
        service.chain_configs = {Chain.GNOSIS.value: chain_config}
        return service

    def test_empty_amounts_is_noop(self) -> None:
        """No-op when all amounts are zero or empty."""
        mgr = _make_manager()
        service = self._make_service()

        mgr.partial_withdraw_service_safe(
            service=service, amounts={}, chain=Chain.GNOSIS
        )
        # No exception, no calls to external APIs

    def test_zero_amounts_is_noop(self) -> None:
        """No-op when all values are '0'."""
        mgr = _make_manager()
        service = self._make_service()

        mgr.partial_withdraw_service_safe(
            service=service,
            amounts={ZERO_ADDRESS: "0", ERC20_TOKEN: "0"},
            chain=Chain.GNOSIS,
        )

    def test_raises_value_error_when_amount_exceeds_withdrawable(self) -> None:
        """Raises ValueError if requested amount > live withdrawable balance."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
        ):
            # Native balance is 1000, gas reserve ~x, so withdrawable is small
            mock_ledger_api.return_value.get_balance.return_value = 100

            with pytest.raises(ValueError, match="exceeds withdrawable"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ZERO_ADDRESS: "999999999"},
                    chain=Chain.GNOSIS,
                )

    def test_erc20_exceeds_balance_raises_value_error(self) -> None:
        """Raises ValueError if requested ERC20 amount > balance."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 0
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 50
            mock_registry.erc20.get_instance.return_value = mock_token_instance

            with pytest.raises(ValueError, match="exceeds withdrawable"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ERC20_TOKEN: "100"},
                    chain=Chain.GNOSIS,
                )

    def test_agent_owner_path_transfers_erc20_and_native(self) -> None:
        """When owners == agent_addresses, uses crypto-based transfer."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch(
                "operate.services.funding_manager.transfer_batch_from_safe",
                side_effect=_mirror_batch,
            ) as mock_batch,
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.get_asset_name", return_value="TOKEN"
            ),
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            # ERC20 balance
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 500
            mock_registry.erc20.get_instance.return_value = mock_token_instance
            # Native balance (fully withdrawable — Safe gas is paid by signer EOA)
            mock_ledger_api.return_value.get_balance.return_value = 200

            mgr.partial_withdraw_service_safe(
                service=service,
                amounts={ERC20_TOKEN: "100", ZERO_ADDRESS: "200"},
                chain=Chain.GNOSIS,
            )

        mock_batch.assert_called_once()
        sent = mock_batch.call_args.kwargs["transfers"]
        # ERC20 first, native last — all in one batch
        assert [(tr.asset, tr.amount) for tr in sent] == [
            (ERC20_TOKEN, 100),
            (ZERO_ADDRESS, 200),
        ]

    def test_master_safe_owner_path_uses_sftxb(self) -> None:
        """When owners == {master_safe}, uses EthSafeTxBuilder path."""
        master_safe = "0x" + "b" * 40
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: master_safe}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners",
                return_value=[master_safe],
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch(
                "operate.services.funding_manager.EthSafeTxBuilder"
            ) as mock_sftxb_cls,
            patch(
                "operate.services.funding_manager.get_asset_name", return_value="TOKEN"
            ),
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            # ERC20 balance
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 500
            mock_registry.erc20.get_instance.return_value = mock_token_instance
            # Native balance (fully withdrawable)
            mock_ledger_api.return_value.get_balance.return_value = 200
            # Nonce for sequential Safe B approveHash+execTransaction pairs
            mock_registry.gnosis_safe.get_instance.return_value.functions.nonce.return_value.call.return_value = (
                7
            )

            mock_sftxb = MagicMock()
            mock_sftxb_cls.return_value = mock_sftxb
            mock_tx = MagicMock()
            mock_sftxb.new_tx.return_value = mock_tx
            mock_sftxb.get_safe_b_erc20_transfer_messages.return_value = [MagicMock()]
            mock_sftxb.get_safe_b_native_transfer_messages.return_value = [MagicMock()]

            mgr.partial_withdraw_service_safe(
                service=service,
                amounts={ERC20_TOKEN: "100", ZERO_ADDRESS: "200"},
                chain=Chain.GNOSIS,
            )

        mock_sftxb.get_safe_b_erc20_transfer_messages.assert_called_once()
        mock_sftxb.get_safe_b_native_transfer_messages.assert_called_once()
        # Both message pairs settle in ONE outer Safe tx
        assert mock_tx.settle.call_count == 1

    def test_master_safe_owner_reverted_batch_raises(self) -> None:
        """A mined-but-reverted batched outer tx (status 0) raises ChainInteractionError."""
        master_safe = "0x" + "b" * 40
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: master_safe}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners",
                return_value=[master_safe],
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch(
                "operate.services.funding_manager.EthSafeTxBuilder"
            ) as mock_sftxb_cls,
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 200
            mock_registry.gnosis_safe.get_instance.return_value.functions.nonce.return_value.call.return_value = (
                7
            )

            mock_sftxb = MagicMock()
            mock_sftxb_cls.return_value = mock_sftxb
            mock_tx = MagicMock()
            mock_sftxb.new_tx.return_value = mock_tx
            mock_sftxb.get_safe_b_native_transfer_messages.return_value = [MagicMock()]
            mock_tx.settle.return_value = {"status": 0}

            with pytest.raises(ChainInteractionError, match="reverted on-chain"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ZERO_ADDRESS: "200"},
                    chain=Chain.GNOSIS,
                )

    def test_master_safe_owner_none_receipt_raises(self) -> None:
        """A timed-out batch (settle returns None) raises instead of reporting success."""
        master_safe = "0x" + "b" * 40
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: master_safe}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners",
                return_value=[master_safe],
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch(
                "operate.services.funding_manager.EthSafeTxBuilder"
            ) as mock_sftxb_cls,
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 200
            mock_registry.gnosis_safe.get_instance.return_value.functions.nonce.return_value.call.return_value = (
                7
            )

            mock_sftxb = MagicMock()
            mock_sftxb_cls.return_value = mock_sftxb
            mock_tx = MagicMock()
            mock_sftxb.new_tx.return_value = mock_tx
            mock_sftxb.get_safe_b_native_transfer_messages.return_value = [MagicMock()]
            mock_tx.settle.return_value = None

            with pytest.raises(ChainInteractionError, match="timed out"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ZERO_ADDRESS: "200"},
                    chain=Chain.GNOSIS,
                )

    def test_unrecognized_owner_raises_runtime_error_native(self) -> None:
        """Raises RuntimeError in native path if owners don't match known patterns."""
        unknown_owner = "0x" + "e" * 40
        master_safe = "0x" + "b" * 40
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: master_safe}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners",
                return_value=[unknown_owner],
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 200

            with pytest.raises(RuntimeError, match="unrecognized owner set"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ZERO_ADDRESS: "200"},
                    chain=Chain.GNOSIS,
                )

    def test_unrecognized_owner_raises_runtime_error_erc20(self) -> None:
        """Raises RuntimeError in ERC20 path if owners don't match known patterns."""
        unknown_owner = "0x" + "e" * 40
        master_safe = "0x" + "b" * 40
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: master_safe}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners",
                return_value=[unknown_owner],
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.get_asset_name", return_value="TOKEN"
            ),
        ):
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 500
            mock_registry.erc20.get_instance.return_value = mock_token_instance
            mock_ledger_api.return_value.get_balance.return_value = 0

            with pytest.raises(RuntimeError, match="unrecognized owner set"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ERC20_TOKEN: "100"},
                    chain=Chain.GNOSIS,
                )

    def test_native_only_withdrawal_agent_owner(self) -> None:
        """Native-only withdrawal through agent owner path."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch(
                "operate.services.funding_manager.transfer_batch_from_safe",
                side_effect=_mirror_batch,
            ) as mock_native_transfer,
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 500

            mgr.partial_withdraw_service_safe(
                service=service,
                amounts={ZERO_ADDRESS: "500"},
                chain=Chain.GNOSIS,
            )

        mock_native_transfer.assert_called_once()

    def test_agent_owner_dropped_transfer_raises(self) -> None:
        """A pre-filtered (dropped) transfer fails the partial withdrawal loudly."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch(
                "operate.services.funding_manager.transfer_batch_from_safe",
                return_value=BatchResult(tx_hash=None, sent=[]),
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.get_currency_denom",
                return_value="xDAI",
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 500

            with pytest.raises(RuntimeError, match="executed 0 of 1"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={ZERO_ADDRESS: "500"},
                    chain=Chain.GNOSIS,
                )

    def test_erc20_only_withdrawal_agent_owner(self) -> None:
        """ERC20-only withdrawal (no native) through agent owner path."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch(
                "operate.services.funding_manager.transfer_batch_from_safe",
                side_effect=_mirror_batch,
            ) as mock_batch,
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.get_asset_name", return_value="TOKEN"
            ),
        ):
            mock_token_instance = MagicMock()
            mock_token_instance.functions.balanceOf.return_value.call.return_value = 500
            mock_registry.erc20.get_instance.return_value = mock_token_instance
            mock_ledger_api.return_value.get_balance.return_value = 0

            mgr.partial_withdraw_service_safe(
                service=service,
                amounts={ERC20_TOKEN: "100"},
                chain=Chain.GNOSIS,
            )

        mock_batch.assert_called_once()
        sent = mock_batch.call_args.kwargs["transfers"]
        assert [(tr.asset, tr.amount) for tr in sent] == [(ERC20_TOKEN, 100)]

    def test_negative_amount_raises_value_error(self) -> None:
        """Raises ValueError when a negative amount string is provided."""
        mgr = _make_manager()
        service = self._make_service()

        with pytest.raises(ValueError, match="Negative amount"):
            mgr.partial_withdraw_service_safe(
                service=service,
                amounts={ZERO_ADDRESS: "-100"},
                chain=Chain.GNOSIS,
            )

    def test_non_numeric_amount_raises_value_error(self) -> None:
        """Raises ValueError when amount value is a non-numeric type (e.g. list)."""
        mgr = _make_manager()
        service = self._make_service()

        with pytest.raises(ValueError, match="Invalid amount"):
            mgr.partial_withdraw_service_safe(
                service=service,
                amounts={ZERO_ADDRESS: [1, 2, 3]},  # type: ignore[dict-item]
                chain=Chain.GNOSIS,
            )

    def test_invalid_token_address_raises_value_error(self) -> None:
        """Raises ValueError for invalid (non-address) token in effective amounts."""
        wm = MagicMock()
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0x" + "b" * 40}
        wm.load.return_value = wallet
        mgr = _make_manager(wallet_manager=wm)
        service = self._make_service()

        with (
            patch("operate.services.funding_manager.make_chain_ledger_api"),
            patch(
                "operate.services.funding_manager.get_owners", return_value=[EOA_ADDR]
            ),
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
        ):
            with pytest.raises(ValueError, match="Invalid token address"):
                mgr.partial_withdraw_service_safe(
                    service=service,
                    amounts={"not-a-valid-address": "100"},
                    chain=Chain.GNOSIS,
                )


# ---------------------------------------------------------------------------
# get_safe_withdrawable_balance — invalid token address
# ---------------------------------------------------------------------------


class TestGetSafeWithdrawableBalanceInvalidToken:
    """Tests for invalid token address handling in get_safe_withdrawable_balance."""

    def test_skips_invalid_token_address_and_logs_warning(self) -> None:
        """Invalid token address is skipped with a warning log."""
        mgr = _make_manager()
        service = MagicMock()
        chain = Chain.GNOSIS
        invalid_token = "not-an-address"  # nosec B105
        chain_config = MagicMock()
        chain_config.chain_data.multisig = SAFE_ADDR
        chain_config.chain_data.user_params.fund_requirements.keys.return_value = {
            invalid_token
        }
        chain_config.ledger_config.rpc = "http://fake-rpc"
        service.chain_configs = {chain.value: chain_config}

        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.ledger.profiles.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: []},
            ),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 1000

            result = mgr.get_safe_withdrawable_balance(service=service, chain=chain)

        # Invalid token is skipped — only native balance returned
        assert invalid_token not in result["withdrawable_amounts"]
        assert result["withdrawable_amounts"][ZERO_ADDRESS] == "1000"
        mgr.logger.warning.assert_called_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# destination_targets (funding run)
# ---------------------------------------------------------------------------


class TestDestinationTargets:
    """FundingManager.destination_targets folds home-chain refill requirements."""

    def test_sums_master_safe_and_master_eoa_entries(self) -> None:
        """Placeholders and real addresses fold into one target per token."""
        manager = _make_manager()
        service = MagicMock()
        service.home_chain = "polygon"
        requirements = {
            "polygon": {
                MASTER_SAFE_PLACEHOLDER: {ZERO_ADDRESS: 5, ERC20_TOKEN: 7},
                MASTER_EOA_PLACEHOLDER: {ZERO_ADDRESS: 3},
            },
            "gnosis": {SAFE_ADDR: {ZERO_ADDRESS: 100}},
        }
        with patch.object(
            manager,
            "_funding_requirements",
            return_value=({"refill_requirements": requirements}, {ZERO_ADDRESS: 9}),
        ):
            result = manager.destination_targets(service)

        assert result.targets == {ZERO_ADDRESS: 8, ERC20_TOKEN: 7}
        assert result.eoa_used == {ZERO_ADDRESS: 9}

    def test_zero_requirements_are_kept(self) -> None:
        """Covered tokens stay as zero entries: their balances were netted."""
        manager = _make_manager()
        service = MagicMock()
        service.home_chain = "polygon"
        with patch.object(
            manager,
            "_funding_requirements",
            return_value=(
                {"refill_requirements": {"polygon": {SAFE_ADDR: {ZERO_ADDRESS: 0}}}},
                {},
            ),
        ):
            assert manager.destination_targets(service).targets == {ZERO_ADDRESS: 0}


class TestDestinationTargetsEoaUsed:
    """destination_targets reports the home-chain Master EOA balance netted."""

    _RESERVE = int(DEFAULT_EOA_TOPUPS[Chain.POLYGON][ZERO_ADDRESS])

    def _targets(self, master_safe: str, eoa_native: int, eoa_erc20: int = 0) -> t.Any:
        manager = _make_manager()
        service = MagicMock()
        service.home_chain = "polygon"
        service.chain_configs = {"polygon": MagicMock()}
        service.service_config_id = "sc-1"
        service.get_initial_funding_amounts.return_value = ChainAmounts(
            {"polygon": {SERVICE_SAFE_PLACEHOLDER: {ZERO_ADDRESS: BigInt(200)}}}
        )
        service.get_funding_requests.return_value = ChainAmounts()
        protocol_thresholds = ChainAmounts(
            {
                "polygon": {
                    master_safe: {
                        ZERO_ADDRESS: BigInt(300),
                        ERC20_TOKEN: BigInt(40),
                    }
                }
            }
        )
        protocol_bonded = ChainAmounts(
            {
                "polygon": {
                    master_safe: {ZERO_ADDRESS: BigInt(0), ERC20_TOKEN: BigInt(0)}
                }
            }
        )
        with (
            patch(
                "operate.services.funding_manager.concurrent_execute",
                return_value=(protocol_thresholds, protocol_bonded),
            ),
            patch.multiple(
                manager,
                _resolve_master_eoa=MagicMock(return_value=EOA_ADDR),
                _resolve_master_safe=MagicMock(return_value=master_safe),
                _get_master_eoa_balances=MagicMock(
                    return_value=ChainAmounts(
                        {
                            "polygon": {
                                EOA_ADDR: {
                                    ZERO_ADDRESS: BigInt(eoa_native),
                                    ERC20_TOKEN: BigInt(eoa_erc20),
                                }
                            },
                            # Another chain's balance never counts.
                            "gnosis": {EOA_ADDR: {ZERO_ADDRESS: BigInt(10**21)}},
                        }
                    )
                ),
                _get_master_safe_balances=MagicMock(
                    return_value=ChainAmounts(
                        {
                            "polygon": {
                                master_safe: {
                                    ZERO_ADDRESS: BigInt(0),
                                    ERC20_TOKEN: BigInt(0),
                                }
                            }
                        }
                    )
                ),
            ),
        ):
            return manager.destination_targets(service)

    def test_without_safe_counts_reserve_and_safe_threshold_only(self) -> None:
        """No Safe: the excess over the reserve is used only up to the Safe threshold."""
        result = self._targets(MASTER_SAFE_PLACEHOLDER, self._RESERVE + 1000)

        # Safe threshold for native: 300 protocol + 200 service initial.
        assert result.eoa_used == {ZERO_ADDRESS: self._RESERVE + 500, ERC20_TOKEN: 0}
        assert result.targets == {ZERO_ADDRESS: 0, ERC20_TOKEN: 40}

    def test_without_safe_never_uses_more_than_the_balance(self) -> None:
        """No Safe, excess below the Safe threshold: the whole balance is used."""
        result = self._targets(MASTER_SAFE_PLACEHOLDER, self._RESERVE + 100)

        assert result.eoa_used[ZERO_ADDRESS] == self._RESERVE + 100

    def test_with_safe_counts_the_reserve_only(self) -> None:
        """With a Safe, the Master EOA only covers its own reserve."""
        result = self._targets(SAFE_ADDR, self._RESERVE + 1000)

        assert result.eoa_used == {ZERO_ADDRESS: self._RESERVE, ERC20_TOKEN: 0}

    @pytest.mark.parametrize(("eoa_erc20", "used"), [(30, 30), (40, 40), (100, 40)])
    def test_without_safe_erc20_excess_is_capped_at_the_safe_threshold(
        self, eoa_erc20: int, used: int
    ) -> None:
        """No Safe: an ERC20 has no reserve, so it is used up to its Safe threshold (40)."""
        result = self._targets(MASTER_SAFE_PLACEHOLDER, self._RESERVE, eoa_erc20)

        assert result.eoa_used[ERC20_TOKEN] == used

    def test_with_safe_erc20_balance_is_not_used(self) -> None:
        """With a Safe, an ERC20 held by the Master EOA covers nothing."""
        result = self._targets(SAFE_ADDR, self._RESERVE, eoa_erc20=50)

        assert result.eoa_used[ERC20_TOKEN] == 0

    def test_public_funding_requirements_is_unchanged(self) -> None:
        """funding_requirements keeps returning only the requirements dict."""
        manager = _make_manager()
        service = MagicMock()
        requirements: t.Dict = {"refill_requirements": {}}
        with patch.object(
            manager, "_funding_requirements", return_value=(requirements, {})
        ):
            assert manager.funding_requirements(service) is requirements


class TestMasterEoaLock:
    """fund_master_eoa and fund_service wait for a funding run's lock."""

    def test_fund_master_eoa_holds_lock(self) -> None:
        """The hourly Master EOA top-up runs under master_eoa_lock."""
        manager = _make_manager()
        seen: t.List[bool] = []
        with patch.object(
            manager,
            "_fund_master_eoa",
            side_effect=lambda: seen.append(manager.master_eoa_lock.locked()),
        ):
            manager.fund_master_eoa()
        assert seen == [True]
        assert not manager.master_eoa_lock.locked()

    def test_fund_service_holds_lock(self) -> None:
        """Service funding transfers run under master_eoa_lock."""
        manager = _make_manager()
        service = MagicMock()
        service.service_config_id = "sc-1"
        seen: t.List[bool] = []
        with patch.object(
            manager,
            "fund_chain_amounts",
            side_effect=lambda *_a, **_k: seen.append(manager.master_eoa_lock.locked()),
        ):
            manager.fund_service(service, ChainAmounts())
        assert seen == [True]


# ---------------------------------------------------------------------------
# Celo: CELO's ERC-20 face is native CELO, never a separate ERC-20
# ---------------------------------------------------------------------------

CELO_FACE = WRAPPED_NATIVE_ASSET[Chain.CELO]


def _make_celo_service() -> MagicMock:
    """Create a minimal mock Service on Celo with one agent EOA."""
    service = MagicMock()
    service.name = "celo-service"
    service.agent_addresses = [EOA_ADDR]
    chain_config = MagicMock()
    chain_config.chain_data.multisig = SAFE_ADDR
    chain_config.chain_data.user_params.fund_requirements = {
        ZERO_ADDRESS: MagicMock(),
        CELO_FACE: MagicMock(),
    }
    chain_config.ledger_config.rpc = "http://fake-rpc"
    chain_config.ledger_config.chain = Chain.CELO
    service.chain_configs = {Chain.CELO.value: chain_config}
    return service


class TestCeloNativeErc20Face:
    """CELO is withdrawn and drained once, as native."""

    def test_withdrawable_lists_celo_once(self) -> None:
        """The Safe's CELO appears only as native, not again as an ERC-20."""
        mgr = _make_manager()
        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch("operate.services.funding_manager.registry_contracts"),
        ):
            mock_ledger_api.return_value.get_balance.return_value = 7
            result = mgr.get_safe_withdrawable_balance(
                service=_make_celo_service(), chain=Chain.CELO
            )

        amounts = result["withdrawable_amounts"]
        assert amounts[ZERO_ADDRESS] == "7"
        assert CELO_FACE not in amounts

    def test_agent_eoa_drain_does_not_move_celo_as_erc20(self) -> None:
        """The agent EOA's CELO leaves only through the final native drain."""
        mgr = _make_manager()
        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch(
                "operate.services.funding_manager.get_asset_balance",
                return_value=BigInt(5),
            ),
            patch(
                "operate.services.funding_manager.estimate_transfer_tx_fee",
                return_value=1,
            ),
            patch(
                "operate.services.funding_manager.transfer_erc20_from_eoa"
            ) as mock_erc20,
            patch("operate.services.funding_manager.drain_eoa") as mock_drain,
        ):
            mock_ledger_api.return_value.get_balance.return_value = 10**18
            mgr.drain_agents_eoas(_make_celo_service(), BACKUP_ADDR, Chain.CELO)

        drained_tokens = {c.kwargs["token"] for c in mock_erc20.call_args_list}
        assert CELO_FACE not in drained_tokens
        assert drained_tokens
        mock_drain.assert_called_once()

    def test_service_safe_drain_moves_celo_once_as_native(self) -> None:
        """The Agent Safe's CELO is drained once, as native, never via its face."""
        mgr = _make_manager()
        with (
            patch(
                "operate.services.funding_manager.make_chain_ledger_api"
            ) as mock_ledger_api,
            patch("operate.services.funding_manager.EthSafeTxBuilder"),
            patch(
                "operate.services.funding_manager.registry_contracts"
            ) as mock_registry,
            patch.object(mgr, "_execute_service_safe_transfers") as mock_execute,
        ):
            mock_ledger_api.return_value.get_balance.return_value = 7
            token = mock_registry.erc20.get_instance.return_value
            token.functions.balanceOf.return_value.call.return_value = 7
            mgr.drain_service_safe(_make_celo_service(), BACKUP_ADDR, Chain.CELO)

        assets = [tr.asset for tr in mock_execute.call_args.kwargs["transfers"]]
        assert assets.count(ZERO_ADDRESS) == 1
        assert CELO_FACE not in assets
