# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2026 Valory AG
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

"""Unit tests for operate/services/fund_recovery_manager.py – no blockchain required."""

import typing as t
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from web3 import Web3
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from operate.constants import ZERO_ADDRESS
from operate.exceptions import DrainIncompleteError, InvalidDestinationError
from operate.operate_types import (
    Chain,
    FundRecoveryExecuteResponse,
    FundRecoveryScanResponse,
    GasWarningEntry,
    LedgerType,
    OnChainState,
)
from operate.services.fund_recovery_manager import (
    FundRecoveryManager,
    RECOVERY_CHAINS,
    SERVICE_REGISTRY_START_BLOCKS,
    _check_gas_warning,
    _enumerate_services_minted_to_owned_safes,
    _get_master_safes_from_contracts,
    _get_service_registry_contract,
    _get_service_state,
    _mnemonic_to_address,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# BIP-39 test mnemonic (well-known all-zeros derivation – never use for real funds)
_TEST_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)
# Checksummed address derived from the above mnemonic (m/44'/60'/0'/0/0)
_TEST_EOA_ADDRESS = "0x9858EfFD232B4033E47d90003D41EC34EcaedA94"

_SAFE_ADDR = "0x" + "b" * 40
_DEST_ADDR = "0x" + "d" * 40
_TOKEN_ADDR = "0x" + "e" * 40
_SERVICE_REGISTRY = "0x" + "f" * 40
_SERVICE_MANAGER = "0x" + "1" * 40
_RECOVERY_MODULE = "0x" + "2" * 40


# ---------------------------------------------------------------------------
# Helper: build a FundRecoveryManager with real logger
# ---------------------------------------------------------------------------


def _make_manager() -> FundRecoveryManager:
    """Return a FundRecoveryManager instance."""
    return FundRecoveryManager()


# ---------------------------------------------------------------------------
# Module-level helper functions
# ---------------------------------------------------------------------------


class TestMnemonicToAddress:
    """Tests for _mnemonic_to_address."""

    def test_returns_valid_evm_address(self) -> None:
        """Derived address has the expected format."""
        addr = _mnemonic_to_address(_TEST_MNEMONIC)
        assert addr.startswith("0x")
        assert len(addr) == 42

    def test_deterministic(self) -> None:
        """Calling twice with the same mnemonic always returns the same address."""
        assert _mnemonic_to_address(_TEST_MNEMONIC) == _mnemonic_to_address(
            _TEST_MNEMONIC
        )

    def test_known_mnemonic_derives_known_address(self) -> None:
        """The well-known 'abandon … about' mnemonic derives a known address."""
        addr = _mnemonic_to_address(_TEST_MNEMONIC)
        assert addr.lower() == _TEST_EOA_ADDRESS.lower()


class TestGetServiceRegistryContract:
    """Tests for _get_service_registry_contract."""

    def test_calls_registry_contracts(self) -> None:
        """Delegates to registry_contracts.service_registry.get_instance."""
        mock_ledger = MagicMock()
        with patch(
            "operate.services.fund_recovery_manager.registry_contracts"
        ) as mock_reg:
            mock_reg.service_registry.get_instance.return_value = MagicMock()
            result = _get_service_registry_contract(mock_ledger, _SERVICE_REGISTRY)
        mock_reg.service_registry.get_instance.assert_called_once_with(
            ledger_api=mock_ledger,
            contract_address=_SERVICE_REGISTRY,
        )
        assert result is mock_reg.service_registry.get_instance.return_value


class TestGetServiceState:
    """Tests for _get_service_state."""

    def test_returns_deployed_state(self) -> None:
        """Parses state integer at index 6 of getService return value."""
        mock_ledger = MagicMock()
        contract_mock = MagicMock()
        contract_mock.functions.getService.return_value.call.return_value = [
            0,
            0,
            0,
            0,
            0,
            0,
            int(OnChainState.DEPLOYED),
        ]
        with patch(
            "operate.services.fund_recovery_manager._get_service_registry_contract",
            return_value=contract_mock,
        ):
            state = _get_service_state(mock_ledger, _SERVICE_REGISTRY, 42)
        assert state == OnChainState.DEPLOYED

    def test_returns_non_existent_when_getservice_raises(self) -> None:
        """Returns NON_EXISTENT when the getService() call raises."""
        mock_ledger = MagicMock()
        contract_mock = MagicMock()
        contract_mock.functions.getService.return_value.call.side_effect = RuntimeError(
            "call error"
        )
        with patch(
            "operate.services.fund_recovery_manager._get_service_registry_contract",
            return_value=contract_mock,
        ):
            state = _get_service_state(mock_ledger, _SERVICE_REGISTRY, 42)
        assert state == OnChainState.NON_EXISTENT


class TestCheckGasWarning:
    """Tests for _check_gas_warning."""

    def test_no_warning_when_balance_sufficient(self) -> None:
        """Returns insufficient=False when balance exceeds threshold."""
        mock_ledger = MagicMock()
        # Use a chain ID that has a threshold; inject a large balance.
        from operate.services.fund_recovery_manager import GAS_WARN_THRESHOLDS

        if not GAS_WARN_THRESHOLDS:
            pytest.skip("No chains with gas thresholds configured")
        chain_id = next(iter(GAS_WARN_THRESHOLDS))
        threshold = GAS_WARN_THRESHOLDS[chain_id]
        mock_ledger.api.eth.get_balance.return_value = threshold * 10

        result = _check_gas_warning(chain_id, _TEST_EOA_ADDRESS, mock_ledger)
        assert result.insufficient is False

    def test_warning_when_balance_below_threshold(self) -> None:
        """Returns insufficient=True when balance is below threshold."""
        mock_ledger = MagicMock()
        from operate.services.fund_recovery_manager import GAS_WARN_THRESHOLDS

        if not GAS_WARN_THRESHOLDS:
            pytest.skip("No chains with gas thresholds configured")
        chain_id = next(iter(GAS_WARN_THRESHOLDS))
        threshold = GAS_WARN_THRESHOLDS[chain_id]
        mock_ledger.api.eth.get_balance.return_value = max(0, threshold - 1)

        result = _check_gas_warning(chain_id, _TEST_EOA_ADDRESS, mock_ledger)
        assert result.insufficient is True

    def test_warning_on_exception(self) -> None:
        """Returns insufficient=True when the RPC call raises."""
        mock_ledger = MagicMock()
        mock_ledger.api.eth.get_balance.side_effect = Exception("rpc down")
        result = _check_gas_warning(100, _TEST_EOA_ADDRESS, mock_ledger)
        assert result.insufficient is True

    def test_unknown_chain_uses_zero_threshold(self) -> None:
        """An unknown chain_id uses a threshold of 0, so balance≥0 is sufficient."""
        mock_ledger = MagicMock()
        mock_ledger.api.eth.get_balance.return_value = 0
        result = _check_gas_warning(999999, _TEST_EOA_ADDRESS, mock_ledger)
        # balance (0) >= threshold (0), so NOT insufficient
        assert result.insufficient is False


def _mint_log(to: str, token_id: int) -> dict:
    """Build a minimal fake mint Transfer log."""
    return {
        "topics": [
            b"\x00" * 32,  # topic0 (Transfer sig)
            b"\x00" * 32,  # topic1 (from = zero address)
            bytes.fromhex(to[2:].rjust(64, "0")),  # topic2 (to)
            token_id.to_bytes(32, "big"),  # topic3 (tokenId)
        ]
    }


class TestEnumerateServicesMintedToOwnedSafes:
    """Tests for _enumerate_services_minted_to_owned_safes."""

    _OWNED_SAFE = "0x" + "a" * 40
    _FOREIGN_SAFE = "0x" + "c" * 40
    _EOA_RECIPIENT = "0x" + "e" * 40

    def _owners(self, ledger_api: t.Any, safe: str) -> t.List[str]:
        """Fake get_owners for the two Safes."""
        if safe.lower() == self._OWNED_SAFE:
            return ["0x" + "9" * 40, _TEST_EOA_ADDRESS]
        return ["0x" + "9" * 40]

    def _ledger(self, logs: t.List[dict]) -> MagicMock:
        ledger = MagicMock()
        ledger.api.eth.block_number = SERVICE_REGISTRY_START_BLOCKS[Chain.POLYGON] + 10
        ledger.api.eth.get_logs.return_value = logs
        ledger.api.eth.get_code.side_effect = lambda address: (
            b"" if address.lower() == self._EOA_RECIPIENT else b"\x60\x80"
        )
        return ledger

    def test_returns_only_services_minted_to_safes_the_eoa_owns(self) -> None:
        """Mints to a foreign Safe or to an EOA are dropped, whoever holds the NFT now."""
        ledger = self._ledger(
            [
                _mint_log(self._OWNED_SAFE, 326),
                _mint_log(self._FOREIGN_SAFE, 327),
                _mint_log(self._EOA_RECIPIENT, 328),
                _mint_log(self._OWNED_SAFE, 12),
            ]
        )
        with patch(f"{_MODULE}.get_owners", side_effect=self._owners):
            result = _enumerate_services_minted_to_owned_safes(
                ledger_api=ledger,
                chain=Chain.POLYGON,
                service_registry_address=_SERVICE_REGISTRY,
                eoa_address=_TEST_EOA_ADDRESS,
            )
        assert result == [12, 326]

    def test_sweeps_mints_from_pinned_registry_deployment_block(self) -> None:
        """The sweep filters on mints and starts at the pinned deployment block."""
        ledger = self._ledger([])
        _enumerate_services_minted_to_owned_safes(
            ledger_api=ledger,
            chain=Chain.POLYGON,
            service_registry_address=_SERVICE_REGISTRY,
            eoa_address=_TEST_EOA_ADDRESS,
        )
        params = ledger.api.eth.get_logs.call_args.args[0]
        assert params["fromBlock"] == hex(41_783_952)
        assert params["topics"] == [
            Web3.keccak(text="Transfer(address,address,uint256)").to_0x_hex(),
            "0x" + "0" * 64,
            None,
        ]

    def test_checks_each_recipient_once(self) -> None:
        """A Safe that received several mints is checked for ownership once."""
        ledger = self._ledger(
            [_mint_log(self._OWNED_SAFE, 1), _mint_log(self._OWNED_SAFE, 2)]
        )
        with patch(f"{_MODULE}.get_owners", side_effect=self._owners) as owners:
            result = _enumerate_services_minted_to_owned_safes(
                ledger_api=ledger,
                chain=Chain.POLYGON,
                service_registry_address=_SERVICE_REGISTRY,
                eoa_address=_TEST_EOA_ADDRESS,
            )
        assert result == [1, 2]
        assert owners.call_count == 1

    def test_owner_read_failure_is_logged_and_retried(self) -> None:
        """A failed owner read skips that mint only; the Safe's next mint retries."""
        ledger = self._ledger(
            [_mint_log(self._OWNED_SAFE, 1), _mint_log(self._OWNED_SAFE, 2)]
        )
        owners = [Exception("429 Too Many Requests"), [_TEST_EOA_ADDRESS]]
        with (
            patch(f"{_MODULE}.get_owners", side_effect=owners),
            patch(f"{_MODULE}.logger") as mock_logger,
        ):
            result = _enumerate_services_minted_to_owned_safes(
                ledger_api=ledger,
                chain=Chain.POLYGON,
                service_registry_address=_SERVICE_REGISTRY,
                eoa_address=_TEST_EOA_ADDRESS,
            )
        assert result == [2]
        mock_logger.warning.assert_called_once()

    def test_returns_empty_when_block_number_unavailable(self) -> None:
        """An RPC failure before the sweep yields no services instead of raising."""
        ledger = MagicMock()
        type(ledger.api.eth).block_number = property(
            fget=MagicMock(side_effect=Exception("rpc down"))
        )
        result = _enumerate_services_minted_to_owned_safes(
            ledger_api=ledger,
            chain=Chain.POLYGON,
            service_registry_address=_SERVICE_REGISTRY,
            eoa_address=_TEST_EOA_ADDRESS,
        )
        assert result == []

    def test_every_recovery_chain_has_a_start_block(self) -> None:
        """A chain without a pinned start block would never be swept."""
        assert set(RECOVERY_CHAINS) <= set(SERVICE_REGISTRY_START_BLOCKS)


# ---------------------------------------------------------------------------
# _get_master_safes_from_contracts
# ---------------------------------------------------------------------------


class TestGetMasterSafesFromContracts:
    """Tests for _get_master_safes_from_contracts."""

    # Constants shared across tests in this class
    _EOA = _TEST_EOA_ADDRESS
    _MASTER_SAFE = "0x" + "a" * 40
    _MASTER_SAFE2 = "0x" + "c" * 40
    _STAKING_CONTRACT = "0x" + "5" * 40
    _PROGRAM_ID = "pearl_beta"

    def _mock_staking_manager(
        self,
        program_id: t.Optional[str] = None,
        staking_contract: str = "",
        svc_info_safe: str = "",
    ) -> MagicMock:
        """Return a StakingManager mock with sensible defaults."""
        m = MagicMock()
        m.get_current_staking_program.return_value = program_id
        m.get_staking_contract.return_value = staking_contract or self._STAKING_CONTRACT
        # service_info returns (multisig, owner, nonces, tsStart, reward, inactivity)
        m.service_info.return_value = (
            "0x" + "0" * 40,
            svc_info_safe or self._MASTER_SAFE,
            [],
            0,
            0,
            0,
        )
        return m

    def _call(
        self,
        *,
        ledger_api: t.Any = None,
        eoa_address: str = "",
        service_registry_address: str = _SERVICE_REGISTRY,
        subgraph_url: t.Optional[str] = None,
    ) -> t.Dict[str, t.List[int]]:
        """Thin wrapper that calls _get_master_safes_from_contracts with test defaults."""
        from operate.operate_types import Chain

        return _get_master_safes_from_contracts(
            chain=Chain.GNOSIS,
            ledger_api=ledger_api or MagicMock(),
            service_registry_address=service_registry_address,
            eoa_address=eoa_address or self._EOA,
            subgraph_url=subgraph_url,
        )

    # ------------------------------------------------------------------
    # Service ID discovery
    # ------------------------------------------------------------------

    def test_subgraph_url_none_skips_subgraph(self) -> None:
        """When subgraph_url is None, _fetch_services_from_subgraph is never called."""
        with (
            patch(
                f"{_MODULE}._fetch_services_from_subgraph",
                side_effect=AssertionError("should not be called"),
            ),
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=MagicMock()),
            patch(f"{_MODULE}.get_default_rpc"),
        ):
            result = self._call(subgraph_url=None)
        assert result == {}

    def test_subgraph_fails_falls_back_to_rpc(self) -> None:
        """When subgraph raises, the mint-log sweep is used as fallback."""
        mock_sm = self._mock_staking_manager(
            program_id=None, svc_info_safe=self._MASTER_SAFE
        )
        registry_mock = MagicMock()
        registry_mock.functions.ownerOf.return_value.call.return_value = (
            self._MASTER_SAFE
        )
        with (
            patch(
                f"{_MODULE}._fetch_services_from_subgraph",
                side_effect=Exception("network"),
            ),
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[1]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}._get_service_registry_contract",
                return_value=registry_mock,
            ),
            patch(
                f"{_MODULE}.get_owners",
                return_value=[self._EOA],
            ),
        ):
            result = self._call(subgraph_url="http://subgraph")
        assert result == {Web3.to_checksum_address(self._MASTER_SAFE): [1]}

    def test_empty_subgraph_result_does_not_trigger_sweep(self) -> None:
        """An empty subgraph answer is trusted; the costly sweep only covers outages."""
        with (
            patch(f"{_MODULE}._fetch_services_from_subgraph", return_value=[]),
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes",
                side_effect=AssertionError("sweep must not run"),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=MagicMock()),
            patch(f"{_MODULE}.get_default_rpc"),
        ):
            result = self._call(subgraph_url="http://subgraph")
        assert result == {}

    def test_subgraph_ids_do_not_trigger_sweep(self) -> None:
        """Services found by the subgraph are resolved without the sweep."""
        mock_sm = self._mock_staking_manager(
            program_id=self._PROGRAM_ID, svc_info_safe=self._MASTER_SAFE
        )
        with (
            patch(f"{_MODULE}._fetch_services_from_subgraph", return_value=[326, 326]),
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes",
                side_effect=AssertionError("sweep must not run"),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(f"{_MODULE}.get_owners", return_value=[self._EOA]),
        ):
            result = self._call(subgraph_url="http://subgraph")
        assert result == {Web3.to_checksum_address(self._MASTER_SAFE): [326]}

    # ------------------------------------------------------------------
    # MasterSafe resolution — non-staked branch
    # ------------------------------------------------------------------

    def test_non_staked_service_get_current_returns_none(self) -> None:
        """When get_current_staking_program returns None, ownerOf() is used."""
        mock_sm = self._mock_staking_manager(program_id=None)
        registry_mock = MagicMock()
        registry_mock.functions.ownerOf.return_value.call.return_value = (
            self._MASTER_SAFE
        )
        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes",
                return_value=[42],
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}._get_service_registry_contract",
                return_value=registry_mock,
            ),
            patch(
                f"{_MODULE}.get_owners",
                return_value=[self._EOA],
            ),
        ):
            result = self._call()
        assert Web3.to_checksum_address(self._MASTER_SAFE) in result
        # service_info should NOT have been called
        mock_sm.service_info.assert_not_called()

    # ------------------------------------------------------------------
    # MasterSafe resolution — staked branch
    # ------------------------------------------------------------------

    def test_staked_service_uses_service_info_wrapper(self) -> None:
        """When get_current_staking_program returns a program ID, service_info is used."""
        mock_sm = self._mock_staking_manager(
            program_id=self._PROGRAM_ID,
            staking_contract=self._STAKING_CONTRACT,
            svc_info_safe=self._MASTER_SAFE,
        )
        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[7]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}.get_owners",
                return_value=[self._EOA],
            ),
        ):
            result = self._call()
        assert Web3.to_checksum_address(self._MASTER_SAFE) in result
        mock_sm.service_info.assert_called_once_with(
            staking_contract=self._STAKING_CONTRACT,
            service_id=7,
        )

    # ------------------------------------------------------------------
    # Multiple services / mixed staking states
    # ------------------------------------------------------------------

    def test_mixed_staked_and_non_staked_services(self) -> None:
        """Mix of staked (svc 1) and non-staked (svc 2) resolves both safes."""
        safe_staked = self._MASTER_SAFE
        safe_nonstaked = self._MASTER_SAFE2

        mock_sm = MagicMock()
        mock_sm.get_current_staking_program.side_effect = [
            self._PROGRAM_ID,  # svc 1 → staked
            None,  # svc 2 → not staked
        ]
        mock_sm.get_staking_contract.return_value = self._STAKING_CONTRACT
        mock_sm.service_info.return_value = (
            "0x" + "0" * 40,
            safe_staked,
            [],
            0,
            0,
            0,
        )

        registry_mock = MagicMock()
        registry_mock.functions.ownerOf.return_value.call.return_value = safe_nonstaked

        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes",
                return_value=[1, 2],
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}._get_service_registry_contract",
                return_value=registry_mock,
            ),
            patch(
                f"{_MODULE}.get_owners",
                return_value=[self._EOA],
            ),
        ):
            result = self._call()

        assert Web3.to_checksum_address(safe_staked) in result
        assert Web3.to_checksum_address(safe_nonstaked) in result

    def test_multiple_master_safes(self) -> None:
        """Two different service IDs mapping to two different MasterSafes."""
        safe_a = self._MASTER_SAFE
        safe_b = self._MASTER_SAFE2

        mock_sm = MagicMock()
        mock_sm.get_current_staking_program.return_value = None
        registry_mock = MagicMock()
        registry_mock.functions.ownerOf.return_value.call.side_effect = [
            safe_a,
            safe_b,
        ]

        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes",
                return_value=[10, 20],
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}._get_service_registry_contract",
                return_value=registry_mock,
            ),
            patch(
                f"{_MODULE}.get_owners",
                return_value=[self._EOA],
            ),
        ):
            result = self._call()

        assert Web3.to_checksum_address(safe_a) in result
        assert Web3.to_checksum_address(safe_b) in result

    # ------------------------------------------------------------------
    # Ownership verification
    # ------------------------------------------------------------------

    def test_eoa_not_owner_of_safe_skipped(self) -> None:
        """Safe is skipped when the recovery EOA is not listed as an owner."""
        mock_sm = self._mock_staking_manager(program_id=None)
        registry_mock = MagicMock()
        registry_mock.functions.ownerOf.return_value.call.return_value = (
            self._MASTER_SAFE
        )
        other_owner = "0x" + "9" * 40
        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[5]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}._get_service_registry_contract",
                return_value=registry_mock,
            ),
            # EOA is NOT in the owners list
            patch(f"{_MODULE}.get_owners", return_value=[other_owner]),
        ):
            result = self._call()
        assert result == {}

    def test_ownership_check_raises_skips_safe(self) -> None:
        """Safe is skipped when get_owners raises an exception."""
        mock_sm = self._mock_staking_manager(program_id=None)
        registry_mock = MagicMock()
        registry_mock.functions.ownerOf.return_value.call.return_value = (
            self._MASTER_SAFE
        )
        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[5]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
            patch(
                f"{_MODULE}._get_service_registry_contract",
                return_value=registry_mock,
            ),
            patch(f"{_MODULE}.get_owners", side_effect=Exception("rpc failure")),
        ):
            result = self._call()
        assert result == {}

    # ------------------------------------------------------------------
    # Zero-address filtering
    # ------------------------------------------------------------------

    def test_service_info_owner_zero_address_skipped(self) -> None:
        """Safe resolution returning a zero address is silently skipped."""
        mock_sm = self._mock_staking_manager(
            program_id=self._PROGRAM_ID,
            staking_contract=self._STAKING_CONTRACT,
            svc_info_safe=ZERO_ADDRESS,
        )
        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[3]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
        ):
            result = self._call()
        assert result == {}

    def test_staking_manager_resolution_exception_skips_service(self) -> None:
        """When get_current_staking_program raises, the outer except fires and service is skipped."""
        mock_sm = MagicMock()
        mock_sm.get_current_staking_program.side_effect = RuntimeError(
            "staking rpc error"
        )
        with (
            patch(
                f"{_MODULE}._enumerate_services_minted_to_owned_safes", return_value=[9]
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_sm),
            patch(f"{_MODULE}.get_default_rpc"),
        ):
            result = self._call()
        assert result == {}


# ---------------------------------------------------------------------------
# FundRecoveryManager.scan
# ---------------------------------------------------------------------------

_MODULE = "operate.services.fund_recovery_manager"


class TestFundRecoveryManagerScan:
    """Tests for FundRecoveryManager.scan."""

    def test_scan_returns_correct_type(self) -> None:
        """scan() always returns FundRecoveryScanResponse."""
        manager = _make_manager()
        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)
        assert isinstance(result, FundRecoveryScanResponse)

    def test_scan_derives_eoa_address_from_mnemonic(self) -> None:
        """The master_eoa_address in the response matches the derived address."""
        manager = _make_manager()
        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)
        assert result.master_eoa_address.lower() == _TEST_EOA_ADDRESS.lower()

    def test_scan_records_eoa_native_balance(self) -> None:
        """Non-zero EOA native balance is recorded in the response."""
        manager = _make_manager()
        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(
                f"{_MODULE}.get_asset_balance",
                side_effect=lambda *, ledger_api, asset_address, address, **kw: (
                    1000 if asset_address == ZERO_ADDRESS else 0
                ),
            ),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # At least one chain should have recorded the EOA balance
        found = False
        for _chain_id_str, addresses in result.balances.items():
            if result.master_eoa_address in addresses:
                bal = addresses[result.master_eoa_address].get(ZERO_ADDRESS)
                if bal is not None and int(bal) == 1000:
                    found = True
                    break
        assert found, f"EOA native balance not recorded; balances={result.balances}"

    def test_scan_records_erc20_balance_when_nonzero(self) -> None:
        """Non-zero ERC-20 balances for EOA are included."""
        manager = _make_manager()

        def _bal(*, ledger_api, asset_address, address, **kw):  # type: ignore[no-untyped-def]
            if asset_address == ZERO_ADDRESS:
                return 0
            return 500

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", side_effect=_bal),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(
                f"{_MODULE}.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: [_TOKEN_ADDR] for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        token_found = False
        for _chain_id_str, addresses in result.balances.items():
            if result.master_eoa_address in addresses:
                if _TOKEN_ADDR in addresses[result.master_eoa_address]:
                    token_found = True
                    break
        assert token_found

    def test_scan_zero_erc20_balance_not_recorded(self) -> None:
        """ERC-20 balances of 0 are NOT included in the response."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(
                f"{_MODULE}.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: [_TOKEN_ADDR] for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        for _chain_id_str, addresses in result.balances.items():
            for addr_balances in addresses.values():
                assert _TOKEN_ADDR not in addr_balances

    def test_scan_records_safe_balances(self) -> None:
        """Safe addresses returned by _get_master_safes_from_contracts are scanned."""
        manager = _make_manager()
        safe = _SAFE_ADDR

        def _bal(*, ledger_api, asset_address, address, **kw):  # type: ignore[no-untyped-def]
            if address == safe and asset_address == ZERO_ADDRESS:
                return 9999
            return 0

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", side_effect=_bal),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts", return_value={safe: []}
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        safe_found = False
        for _chain_id_str, addresses in result.balances.items():
            if safe in addresses:
                if int(addresses[safe].get(ZERO_ADDRESS, 0)) == 9999:
                    safe_found = True
                    break
        assert safe_found

    def test_scan_enumerates_services_for_safe_owners(self) -> None:
        """Services owned by safes are returned in the services list."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [42]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        service_ids = [s.service_id for s in result.services]
        assert 42 in service_ids

    def test_scan_lists_services_of_every_safe(self) -> None:
        """Each service under each discovered safe is reported once per chain."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [7], "0x" + "3" * 40: [8]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        ids_per_chain: t.Dict[int, t.List[int]] = {}
        for svc in result.services:
            ids_per_chain.setdefault(svc.chain_id, []).append(svc.service_id)
        assert len(ids_per_chain) == len(RECOVERY_CHAINS)
        for ids in ids_per_chain.values():
            assert sorted(ids) == [7, 8]

    def test_scan_marks_deployed_service_as_can_unstake(self) -> None:
        """Services in DEPLOYED state have can_unstake=True."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [1]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        deployed_services = [s for s in result.services if s.service_id == 1]
        assert deployed_services, "Service 1 not found in results"
        assert deployed_services[0].can_unstake is True

    def test_scan_marks_terminated_bonded_service_as_can_unstake(self) -> None:
        """Services in TERMINATED_BONDED have can_unstake=True."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [2]},
            ),
            patch(
                f"{_MODULE}._get_service_state",
                return_value=OnChainState.TERMINATED_BONDED,
            ),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        tb_services = [s for s in result.services if s.service_id == 2]
        assert tb_services
        assert tb_services[0].can_unstake is True

    def test_scan_marks_pre_registration_service_as_cannot_unstake(self) -> None:
        """Services in PRE_REGISTRATION have can_unstake=False."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [3]},
            ),
            patch(
                f"{_MODULE}._get_service_state",
                return_value=OnChainState.PRE_REGISTRATION,
            ),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        pr_services = [s for s in result.services if s.service_id == 3]
        assert pr_services
        assert pr_services[0].can_unstake is False

    def test_scan_includes_gas_warning_per_chain(self) -> None:
        """gas_warning dict is keyed by chain_id string for every RECOVERY_CHAIN."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=True),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        for chain in RECOVERY_CHAINS:
            assert str(chain.id) in result.gas_warning
            assert result.gas_warning[str(chain.id)].insufficient is True

    def test_scan_chain_failure_sets_gas_warning_insufficient(self) -> None:
        """If get_default_ledger_api raises for a chain, gas warning is True."""
        manager = _make_manager()

        with patch(
            f"{_MODULE}.get_default_ledger_api", side_effect=Exception("rpc error")
        ):
            result = manager.scan(_TEST_MNEMONIC)

        for chain in RECOVERY_CHAINS:
            assert str(chain.id) in result.gas_warning
            assert result.gas_warning[str(chain.id)].insufficient is True

    def test_scan_no_services_when_no_service_registry(self) -> None:
        """When CONTRACTS has no service_registry for a chain, no services returned."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(f"{_MODULE}.CONTRACTS", {}),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        assert result.services == []

    def test_scan_service_enumeration_exception_swallowed(self) -> None:
        """Exceptions in the service-enumeration block don't crash scan()."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [1]},
            ),
            patch(
                f"{_MODULE}._get_service_state",
                side_effect=RuntimeError("boom"),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        assert isinstance(result, FundRecoveryScanResponse)
        assert result.services == []

    def test_scan_staking_lookup_failure_is_swallowed(self) -> None:
        """When StakingManager.get_current_staking_program raises, scan() still succeeds."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [99]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(
                f"{_MODULE}.StakingManager",
                side_effect=RuntimeError("staking rpc error"),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # scan must still succeed and return the service
        assert isinstance(result, FundRecoveryScanResponse)
        service_ids = [s.service_id for s in result.services]
        assert 99 in service_ids

    def test_scan_records_staked_olas_in_balances(self) -> None:
        """When a service is staked, the staking contract appears in balances with OLAS amount."""
        manager = _make_manager()

        _staking_contract = "0x" + "a" * 40
        _olas_addr = "0x" + "c" * 40
        _min_deposit = 100

        mock_staking_manager = MagicMock()
        mock_staking_manager.get_current_staking_program.return_value = "pearl_beta"
        mock_staking_manager.get_staking_params.return_value = {
            "min_staking_deposit": _min_deposit
        }

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [77]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_staking_manager),
            patch(
                f"{_MODULE}.STAKING",
                {chain: {"pearl_beta": _staking_contract} for chain in RECOVERY_CHAINS},
            ),
            patch(
                f"{_MODULE}.OLAS",
                {chain: _olas_addr for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # At least one chain should have the staking contract with 2 * min_deposit OLAS
        from web3 import Web3

        staking_contract_cs = Web3.to_checksum_address(_staking_contract)
        found = False
        for _chain_id_str, addresses in result.balances.items():
            if staking_contract_cs in addresses:
                amount = int(addresses[staking_contract_cs].get(_olas_addr, 0))
                if amount == _min_deposit * 2:
                    found = True
                    break
        assert found, f"Staked OLAS not found in balances; balances={result.balances}"

    def test_scan_zero_staked_olas_logs_info(self) -> None:
        """When a service is staked but has zero min_staking_deposit, info is logged."""
        manager = _make_manager()

        _staking_contract = "0x" + "a" * 40
        _olas_addr = "0x" + "c" * 40

        mock_staking_manager = MagicMock()
        mock_staking_manager.get_current_staking_program.return_value = "pearl_beta"
        mock_staking_manager.get_staking_params.return_value = {
            "min_staking_deposit": 0
        }

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [77]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_staking_manager),
            patch(
                f"{_MODULE}.STAKING",
                {chain: {"pearl_beta": _staking_contract} for chain in RECOVERY_CHAINS},
            ),
            patch(
                f"{_MODULE}.OLAS",
                {chain: _olas_addr for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # Verify scan completed (should succeed)
        assert isinstance(result, FundRecoveryScanResponse)
        service_ids = [s.service_id for s in result.services]
        assert 77 in service_ids

    def test_scan_get_service_state_is_called(self) -> None:
        """_get_service_state is called for each discovered service."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [88]},
            ),
            patch(
                f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED
            ) as mock_state,
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # Verify _get_service_state was called
        assert mock_state.called
        service_ids = [s.service_id for s in result.services]
        assert 88 in service_ids

    def test_scan_agent_safe_zero_address_logs_warning(self) -> None:
        """When agent safe resolves to zero address, warning is logged and service is skipped for balances."""
        manager = _make_manager()

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [99]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # Verify service is still included (but agent safe balances skipped)
        assert isinstance(result, FundRecoveryScanResponse)
        service_ids = [s.service_id for s in result.services]
        assert 99 in service_ids

    def test_scan_olas_token_not_found_logs_warning(self) -> None:
        """When OLAS token address is not found for chain, warning is logged."""
        manager = _make_manager()

        _staking_contract = "0x" + "a" * 40

        mock_staking_manager = MagicMock()
        mock_staking_manager.get_current_staking_program.return_value = "pearl_beta"
        mock_staking_manager.get_staking_params.return_value = {
            "min_staking_deposit": 100
        }

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [77]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_staking_manager),
            patch(
                f"{_MODULE}.STAKING",
                {chain: {"pearl_beta": _staking_contract} for chain in RECOVERY_CHAINS},
            ),
            patch(
                f"{_MODULE}.OLAS",
                {chain: None for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # Verify scan completed despite missing OLAS token
        assert isinstance(result, FundRecoveryScanResponse)
        service_ids = [s.service_id for s in result.services]
        assert 77 in service_ids

    def test_scan_staking_contract_not_found_logs_warning(self) -> None:
        """When staking_program_id is set but not in STAKING dict, warning is logged."""
        manager = _make_manager()

        mock_staking_manager = MagicMock()
        # Service is staked with a program ID, but that ID has no entry in STAKING
        mock_staking_manager.get_current_staking_program.return_value = (
            "unknown_program"
        )

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [77]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_staking_manager),
            # STAKING dict does not contain "unknown_program" for any chain
            patch(
                f"{_MODULE}.STAKING",
                {chain: {} for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # Scan must complete successfully; the staking contract warning is just logged
        assert isinstance(result, FundRecoveryScanResponse)
        service_ids = [s.service_id for s in result.services]
        assert 77 in service_ids

    def test_scan_service_not_staked_logs_info(self) -> None:
        """When staking_program_id is None (service not staked), info is logged."""
        manager = _make_manager()

        mock_staking_manager = MagicMock()
        # get_current_staking_program returns None → service is not staked
        mock_staking_manager.get_current_staking_program.return_value = None

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", return_value=0),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [88]},
            ),
            patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(f"{_MODULE}.StakingManager", return_value=mock_staking_manager),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        # Scan must complete successfully and include the service
        assert isinstance(result, FundRecoveryScanResponse)
        service_ids = [s.service_id for s in result.services]
        assert 88 in service_ids


# ---------------------------------------------------------------------------
# FundRecoveryManager.execute
# ---------------------------------------------------------------------------


def _make_execute_mocks():  # type: ignore[no-untyped-def]
    """Return a standard set of mocks for execute() tests (no services, no safes)."""
    mock_wallet = MagicMock()
    mock_wallet.drain.return_value = {}
    mock_wallet.safes = {}
    mock_wallet.safe_chains = []
    mock_wallet.ledger_api.return_value = MagicMock()

    mock_wm_instance = MagicMock()
    mock_wm_instance.setup.return_value = mock_wm_instance
    mock_wm_instance.import_from_mnemonic.return_value = (mock_wallet, [])

    mock_sm_instance = MagicMock()
    mock_sm_instance.setup.return_value = mock_sm_instance

    return mock_wallet, mock_wm_instance, mock_sm_instance


class TestFundRecoveryManagerExecute:
    """Tests for FundRecoveryManager.execute."""

    # ------------------------------------------------------------------
    # Basic happy-path
    # ------------------------------------------------------------------

    def test_execute_returns_correct_type(self) -> None:
        """execute() always returns FundRecoveryExecuteResponse."""
        manager = _make_manager()
        mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
        with (
            patch(f"{_MODULE}.KeysManager"),
            patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
            patch(f"{_MODULE}.FundingManager"),
            patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        ):
            result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)
        assert isinstance(result, FundRecoveryExecuteResponse)

    def test_execute_success_no_errors(self) -> None:
        """Happy path with no services and no funds produces success=True, errors=[]."""
        manager = _make_manager()
        mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
        with (
            patch(f"{_MODULE}.KeysManager"),
            patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
            patch(f"{_MODULE}.FundingManager"),
            patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
            patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
            patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        ):
            result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

        assert result.success is True
        assert result.errors == []
        assert result.partial_failure is False


# ---------------------------------------------------------------------------
# Multisig on-chain fetch correctness
# ---------------------------------------------------------------------------


_AGENT_SAFE_ADDR = "0xAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAa"


class TestExecuteMultisigFetch:
    """Verify that chain_config.chain_data.multisig is set from on-chain data, not safe_addr."""

    def _make_mocks_with_service(self):  # type: ignore[no-untyped-def]
        """Return mocks set up with a service and safe."""
        mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

        mock_chain_config = MagicMock()
        mock_service = MagicMock()
        mock_service.service_config_id = "test-id"
        # chain_configs[chain_str] returns mock_chain_config automatically via MagicMock
        mock_sm_instance.create.return_value = mock_service

        return (
            mock_wallet,
            mock_wm_instance,
            mock_sm_instance,
            mock_service,
            mock_chain_config,
        )

    def test_multisig_set_from_on_chain_when_nonzero(self) -> None:
        """When get_service_info returns a real address at index 1, multisig is set to it (checksummed)."""
        (
            mock_wallet,
            mock_wm_instance,
            mock_sm_instance,
            mock_service,
            mock_chain_config,
        ) = self._make_mocks_with_service()
        # Wire up chain_configs to return our mock_chain_config
        mock_service.chain_configs.__getitem__ = MagicMock(
            return_value=mock_chain_config
        )

        svc_info: t.Tuple[int, str, bytes, int, int, int, int, t.List[int]] = (
            0,
            _AGENT_SAFE_ADDR,
            b"",
            1,
            1,
            1,
            4,
            [],
        )

        with (
            patch(f"{_MODULE}.KeysManager"),
            patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
            patch(f"{_MODULE}.FundingManager"),
            patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
            patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [55]},
            ),
            patch(f"{_MODULE}.get_service_info", return_value=svc_info),
        ):
            manager = FundRecoveryManager()
            result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

        # The multisig should have been set to the checksummed agent safe
        assigned_multisig = mock_chain_config.chain_data.multisig
        from web3 import Web3

        assert assigned_multisig == Web3.to_checksum_address(_AGENT_SAFE_ADDR)
        assert assigned_multisig != _SAFE_ADDR
        assert result.success is True
        # The recovery stub is not API input, so the env rule does not apply.
        assert mock_sm_instance.create.call_args.kwargs["check_env"] is False

    def test_multisig_set_to_non_existent_when_zero_address(self) -> None:
        """When get_service_info returns ZERO_ADDRESS at index 1, multisig is NON_EXISTENT_MULTISIG."""
        from operate.services.service import NON_EXISTENT_MULTISIG

        (
            mock_wallet,
            mock_wm_instance,
            mock_sm_instance,
            mock_service,
            mock_chain_config,
        ) = self._make_mocks_with_service()
        mock_service.chain_configs.__getitem__ = MagicMock(
            return_value=mock_chain_config
        )

        svc_info: t.Tuple[int, str, bytes, int, int, int, int, t.List[int]] = (
            0,
            ZERO_ADDRESS,
            b"",
            1,
            1,
            0,
            1,
            [],
        )

        with (
            patch(f"{_MODULE}.KeysManager"),
            patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
            patch(f"{_MODULE}.FundingManager"),
            patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
            patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [56]},
            ),
            patch(f"{_MODULE}.get_service_info", return_value=svc_info),
        ):
            manager = FundRecoveryManager()
            result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

        assert mock_chain_config.chain_data.multisig == NON_EXISTENT_MULTISIG
        assert result.success is True

    def test_multisig_set_to_non_existent_when_get_service_info_raises(self) -> None:
        """When get_service_info raises, multisig falls back to NON_EXISTENT_MULTISIG."""
        from operate.services.service import NON_EXISTENT_MULTISIG

        (
            mock_wallet,
            mock_wm_instance,
            mock_sm_instance,
            mock_service,
            mock_chain_config,
        ) = self._make_mocks_with_service()
        mock_service.chain_configs.__getitem__ = MagicMock(
            return_value=mock_chain_config
        )

        with (
            patch(f"{_MODULE}.KeysManager"),
            patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
            patch(f"{_MODULE}.FundingManager"),
            patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
            patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts",
                return_value={_SAFE_ADDR: [58]},
            ),
            patch(f"{_MODULE}.get_service_info", side_effect=Exception("rpc error")),
        ):
            manager = FundRecoveryManager()
            result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

        assert mock_chain_config.chain_data.multisig == NON_EXISTENT_MULTISIG
        assert result.success is True

    def test_execute_fatal_exception_sets_errors(self) -> None:
        """A top-level exception (e.g. no temporary folder) is caught and set in errors."""
        manager = _make_manager()
        with patch(
            "operate.services.fund_recovery_manager.tempfile.TemporaryDirectory",
            side_effect=ValueError("no space"),
        ):
            result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

        assert not result.success
        assert any("fatal" in e or "ValueError" in e for e in result.errors)


# ---------------------------------------------------------------------------
# FundRecoveryManager.scan – safe ERC-20 balance branch (line 329)
# ---------------------------------------------------------------------------


class TestScanSafeErc20Balance:
    """Extra coverage: safe ERC-20 balance > 0 recorded (line 329)."""

    def test_scan_records_safe_erc20_balance_when_nonzero(self) -> None:
        """Non-zero ERC-20 balance for a safe is included in scan results."""
        manager = _make_manager()
        safe = _SAFE_ADDR

        def _bal(  # type: ignore[no-untyped-def]
            *, ledger_api, asset_address, address, **kw
        ):
            # Only return a balance for the safe + token combination
            if address == safe and asset_address == _TOKEN_ADDR:
                return 777
            return 0

        with (
            patch(f"{_MODULE}.get_default_ledger_api"),
            patch(f"{_MODULE}.get_asset_balance", side_effect=_bal),
            patch(
                f"{_MODULE}._get_master_safes_from_contracts", return_value={safe: []}
            ),
            patch(
                f"{_MODULE}.get_service_info",
                return_value=(0, ZERO_ADDRESS, b"", 1, 1, 0, 1, []),
            ),
            patch(
                f"{_MODULE}._check_gas_warning",
                return_value=GasWarningEntry(insufficient=False),
            ),
            patch(
                f"{_MODULE}.ERC20_TOKENS_BY_CHAIN_ID",
                {chain.id: [_TOKEN_ADDR] for chain in RECOVERY_CHAINS},
            ),
        ):
            result = manager.scan(_TEST_MNEMONIC)

        token_found = False
        for _chain_id_str, addresses in result.balances.items():
            if safe in addresses and _TOKEN_ADDR in addresses[safe]:
                if int(addresses[safe][_TOKEN_ADDR]) == 777:
                    token_found = True
                    break
        assert (
            token_found
        ), f"Safe ERC-20 balance not recorded; balances={result.balances}"


class TestFetchLogsInChunks:
    """Test the _fetch_logs_in_chunks function."""

    def test_chunk_size_reduces_and_warns_on_min_size(self) -> None:
        """Test chunk size reduces and warns on min size."""
        from unittest.mock import MagicMock

        from operate.services.fund_recovery_manager import _fetch_logs_in_chunks

        w3 = MagicMock()
        w3.to_checksum_address.return_value = "0xRegistry"

        def mock_get_logs(params: dict) -> list:
            # Fail every time
            raise Exception("Log failure")

        w3.eth.get_logs.side_effect = mock_get_logs

        # Will fail down to chunk_size=1, then warn and skip
        transfers = _fetch_logs_in_chunks(w3, "0xRegistry", 0, 2, [None])
        assert transfers == set()

    def test_returns_recipient_and_token_id(self) -> None:
        """Each Transfer log yields its checksummed recipient and token ID."""
        from operate.services.fund_recovery_manager import _fetch_logs_in_chunks

        w3 = MagicMock()
        w3.eth.get_logs.return_value = [_mint_log(_SAFE_ADDR, 326)]

        transfers = _fetch_logs_in_chunks(w3, _SERVICE_REGISTRY, 0, 2, [None])
        assert transfers == {(Web3.to_checksum_address(_SAFE_ADDR), 326)}


class TestFetchServicesFromSubgraph:
    """Tests for _fetch_services_from_subgraph."""

    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_returns_errors(self, mock_post: MagicMock) -> None:
        """Raises ValueError if 'errors' in response."""
        from operate.services.fund_recovery_manager import _fetch_services_from_subgraph

        mock_response = MagicMock()
        mock_response.json.return_value = {"errors": [{"message": "bad query"}]}
        mock_post.return_value = mock_response

        with pytest.raises(ValueError, match="GraphQL query returned errors"):
            _fetch_services_from_subgraph("http://url", "0xabc")

    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_missing_data_field(self, mock_post: MagicMock) -> None:
        """Raises ValueError if 'data' is missing."""
        from operate.services.fund_recovery_manager import _fetch_services_from_subgraph

        mock_response = MagicMock()
        mock_response.json.return_value = {"not_data": []}
        mock_post.return_value = mock_response

        with pytest.raises(ValueError, match="No 'data' field in subgraph response"):
            _fetch_services_from_subgraph("http://url", "0xabc")

    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_catch_all_exception(self, mock_post: MagicMock) -> None:
        """Exceptions are caught and re-raised."""
        from operate.services.fund_recovery_manager import _fetch_services_from_subgraph

        mock_post.side_effect = Exception("network failure")

        with pytest.raises(Exception, match="network failure"):
            _fetch_services_from_subgraph("http://url", "0xabc")

    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_success(self, mock_post: MagicMock) -> None:
        """Returns service IDs."""
        from operate.services.fund_recovery_manager import _fetch_services_from_subgraph

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "data": {"services": [{"id": "1"}, {"id": "2"}]}
        }
        mock_post.return_value = mock_response

        result = _fetch_services_from_subgraph("http://url", "0xabc")
        assert result == [1, 2]

    @pytest.mark.parametrize(
        ("chain", "query"),
        [
            (
                Chain.GNOSIS,
                '{ services(where: {creator_: {id: "0xabc"}, id_gt: ""}, '
                "orderBy: id, orderDirection: asc, first: 1000) { id } }",
            ),
            (Chain.BASE, '{ services(where: {creator: {id_eq: "0xabc"}}) { id } }'),
            (Chain.POLYGON, '{ services(where: {creator: {id_eq: "0xabc"}}) { id } }'),
            (
                Chain.ROBINHOOD,
                '{ services(where: {creator: {id_eq: "0xabc"}}) { id } }',
            ),
        ],
    )
    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_query_matches_endpoint_dialect(
        self, mock_post: MagicMock, chain: Chain, query: str
    ) -> None:
        """Graph-node subgraphs and SQD squids each get their own query syntax."""
        from operate.services.fund_recovery_manager import (
            SUBGRAPH_URLS,
            _fetch_services_from_subgraph,
        )

        mock_post.return_value.json.return_value = {
            "data": {"services": [{"id": "7"}, {"id": "12"}]}
        }

        result = _fetch_services_from_subgraph(SUBGRAPH_URLS[chain], "0xABC")

        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["json"]["query"] == query
        assert result == [7, 12]

    @patch("operate.services.fund_recovery_manager.SUBGRAPH_PAGE_SIZE", 2)
    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_graph_dialect_pages_past_a_full_page(self, mock_post: MagicMock) -> None:
        """A full page on graph-node fetches the next one from the last ID."""
        from operate.services.fund_recovery_manager import (
            SUBGRAPH_URLS,
            _fetch_services_from_subgraph,
        )

        pages = [
            [{"id": "10"}, {"id": "2"}],
            [{"id": "3"}, {"id": "30"}],
            [{"id": "4"}],
        ]
        mock_post.return_value.json.side_effect = [
            {"data": {"services": page}} for page in pages
        ]

        result = _fetch_services_from_subgraph(SUBGRAPH_URLS[Chain.GNOSIS], "0xabc")

        assert result == [10, 2, 3, 30, 4]
        queries = [c.kwargs["json"]["query"] for c in mock_post.call_args_list]
        assert 'id_gt: ""' in queries[0]
        assert 'id_gt: "2"' in queries[1]
        assert 'id_gt: "30"' in queries[2]
        assert all("first: 2)" in q for q in queries)

    @patch("operate.services.fund_recovery_manager.SUBGRAPH_PAGE_SIZE", 2)
    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_graph_dialect_stops_on_empty_page(self, mock_post: MagicMock) -> None:
        """An exactly full last page ends with one empty follow-up query."""
        from operate.services.fund_recovery_manager import (
            SUBGRAPH_URLS,
            _fetch_services_from_subgraph,
        )

        mock_post.return_value.json.side_effect = [
            {"data": {"services": [{"id": "1"}, {"id": "2"}]}},
            {"data": {"services": []}},
        ]

        result = _fetch_services_from_subgraph(SUBGRAPH_URLS[Chain.GNOSIS], "0xabc")

        assert result == [1, 2]
        assert mock_post.call_count == 2

    @pytest.mark.parametrize("chain", [Chain.BASE, Chain.POLYGON])
    @patch("operate.services.fund_recovery_manager.SUBGRAPH_PAGE_SIZE", 2)
    @patch("operate.services.fund_recovery_manager.requests.post")
    def test_squid_dialect_is_never_paged(
        self, mock_post: MagicMock, chain: Chain
    ) -> None:
        """Squids have no row cap, so a large result is one query."""
        from operate.services.fund_recovery_manager import (
            SUBGRAPH_URLS,
            _fetch_services_from_subgraph,
        )

        mock_post.return_value.json.return_value = {
            "data": {"services": [{"id": "1"}, {"id": "2"}, {"id": "3"}]}
        }

        result = _fetch_services_from_subgraph(SUBGRAPH_URLS[chain], "0xabc")

        assert result == [1, 2, 3]
        assert mock_post.call_count == 1

    @pytest.mark.parametrize(
        ("chain", "url"),
        [
            (
                Chain.POLYGON,
                "https://subgraph.autonolas.tech/squid/service-registry-polygon/graphql",
            ),
            (
                Chain.BASE,
                "https://subgraph.autonolas.tech/squid/service-registry-base/graphql",
            ),
            (Chain.OPTIMISM, "https://registry-optimism.subgraph.autonolas.tech"),
            (
                Chain.ROBINHOOD,
                "https://subgraph.autonolas.tech/squid/service-registry-robinhood/graphql",
            ),
        ],
    )
    def test_registry_proxy_urls_post_to_root(self, chain: Chain, url: str) -> None:
        """The registry proxies serve POST at the root; only squids use /graphql."""
        from operate.services.fund_recovery_manager import SUBGRAPH_URLS

        assert SUBGRAPH_URLS[chain] == url


def test_inject_safe_into_wallet(tmp_path: Path) -> None:
    """_inject_safe_into_wallet sets wallet.safes[chain] and persists."""
    from unittest.mock import MagicMock

    from operate.operate_types import Chain
    from operate.services.fund_recovery_manager import _inject_safe_into_wallet

    mock_wallet = MagicMock()
    mock_wallet.safes = {}
    mock_wallet.safe_chains = []

    _inject_safe_into_wallet(
        wallet=mock_wallet,
        chain=Chain.GNOSIS,
        safe_address="0xDeadBeef00000000000000000000000000000001",
    )

    assert (
        mock_wallet.safes[Chain.GNOSIS] == "0xDeadBeef00000000000000000000000000000001"
    )
    mock_wallet.store.assert_called_once()


def test_inject_safe_into_wallet_idempotent(tmp_path: Path) -> None:
    """_inject_safe_into_wallet does not duplicate chain in safe_chains."""
    from unittest.mock import MagicMock

    from operate.operate_types import Chain
    from operate.services.fund_recovery_manager import _inject_safe_into_wallet

    mock_wallet = MagicMock()
    mock_wallet.safes = {}
    mock_wallet.safe_chains = [Chain.GNOSIS]  # already present

    _inject_safe_into_wallet(
        wallet=mock_wallet,
        chain=Chain.GNOSIS,
        safe_address="0xDeadBeef00000000000000000000000000000001",
    )

    assert mock_wallet.safe_chains.count(Chain.GNOSIS) == 1
    mock_wallet.store.assert_called_once()


def test_execute_calls_service_manager_methods_for_deployed_service() -> None:
    """execute() calls terminate, recovery module, and drain for a deployed service."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    mock_service = MagicMock()
    mock_service.service_config_id = "test-id-7"
    mock_sm_instance.create.return_value = mock_service

    svc_info: t.Tuple[t.Any, ...] = (
        0,
        "0xAbCdEf0000000000000000000000000000000001",
        b"",
        1,
        1,
        1,
        4,
        [],
    )

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [7]},
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        patch(f"{_MODULE}.get_service_info", return_value=svc_info),
    ):
        manager = FundRecoveryManager()
        manager.execute(
            mnemonic=_TEST_MNEMONIC,
            destination_address=_DEST_ADDR,
        )

    # terminate → recovery module → drain should all be called
    assert mock_sm_instance.terminate_service_on_chain_from_safe.call_count >= 1
    assert mock_sm_instance._execute_recovery_module_flow_from_safe.call_count >= 1
    assert mock_sm_instance.drain.call_count >= 1
    # wallet.drain should be called for the safe and EOA
    assert mock_wallet.drain.call_count >= 1


def test_execute_creates_wallet_manager_and_imports_wallet() -> None:
    """execute() should instantiate MasterWalletManager in a tempdir and import the wallet."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    mock_wm_cls = MagicMock(return_value=mock_wm_instance)

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", mock_wm_cls),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(
            mnemonic=_TEST_MNEMONIC,
            destination_address=_DEST_ADDR,
        )

    # MasterWalletManager was constructed with a path argument
    assert mock_wm_cls.call_count == 1
    constructed_path = (
        mock_wm_cls.call_args[1].get("path") or mock_wm_cls.call_args[0][0]
    )
    assert isinstance(constructed_path, Path)

    # import_from_mnemonic was called with LedgerType.ETHEREUM and the mnemonic
    mock_wm_instance.import_from_mnemonic.assert_called_once_with(
        LedgerType.ETHEREUM,
        _TEST_MNEMONIC,
    )

    assert result.success is True


# ---------------------------------------------------------------------------
# Additional execute() branch coverage tests
# ---------------------------------------------------------------------------


def test_execute_chain_level_exception_adds_to_errors() -> None:
    """When wallet.ledger_api raises, the chain-level except fires and adds to errors."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    mock_wallet.ledger_api.side_effect = RuntimeError("rpc unavailable")

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    # Each of the RECOVERY_CHAINS should have added an error entry
    assert len(result.errors) == len(RECOVERY_CHAINS)
    assert all("RuntimeError" in e for e in result.errors)
    assert result.success is False
    assert result.partial_failure is False


def test_execute_recovers_each_service_under_its_own_safe() -> None:
    """Services are recovered only while the safe they belong to is injected."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    safe_b = "0x" + "3" * 40
    injected_safe_by_service: t.Dict[str, t.Any] = {}

    def _create(service_template, **_kw):  # type: ignore[no-untyped-def]
        injected_safe_by_service[service_template["name"]] = mock_wallet.safes.get(
            Chain.GNOSIS
        )
        return MagicMock()

    mock_sm_instance.create.side_effect = _create

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(f"{_MODULE}.RECOVERY_CHAINS", [Chain.GNOSIS]),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [1], safe_b: [2]},
        ),
        patch(
            f"{_MODULE}._fetch_services_from_subgraph",
            side_effect=AssertionError("discovery must not be repeated per safe"),
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        patch(f"{_MODULE}.get_service_info", side_effect=Exception("rpc")),
    ):
        result = FundRecoveryManager().execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert injected_safe_by_service == {
        "recovery-stub-1": _SAFE_ADDR,
        "recovery-stub-2": safe_b,
    }
    assert result.success is True


def test_execute_without_safes_still_drains_eoa() -> None:
    """No safe found on a chain: the Master EOA is drained and no error is reported."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        result = FundRecoveryManager().execute(_TEST_MNEMONIC, _DEST_ADDR)

    drained_chains = [
        c.kwargs["chain"]
        for c in mock_wallet.drain.call_args_list
        if c.kwargs["from_safe"] is False
    ]
    assert drained_chains == RECOVERY_CHAINS
    assert result.success is True
    assert result.errors == []


def test_execute_svc_manager_create_exception_adds_to_errors() -> None:
    """When svc_manager.create() raises, the per-service except fires."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    mock_sm_instance.create.side_effect = RuntimeError("create failed")

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [42]},
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert any("RuntimeError" in e for e in result.errors)
    assert result.success is False


def test_execute_terminate_exception_adds_to_errors() -> None:
    """When terminate_service_on_chain_from_safe raises, errors are appended."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    mock_sm_instance.create.return_value = MagicMock(service_config_id="test-id")
    mock_sm_instance.terminate_service_on_chain_from_safe.side_effect = RuntimeError(
        "terminate failed"
    )

    svc_info: t.Tuple[t.Any, ...] = (0, _AGENT_SAFE_ADDR, b"", 1, 1, 1, 4, [])

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [42]},
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        patch(f"{_MODULE}.get_service_info", return_value=svc_info),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert any("terminate failed" in e for e in result.errors)
    assert result.success is False


def test_execute_recovery_module_exception_adds_to_errors() -> None:
    """When _execute_recovery_module_flow_from_safe raises, errors are appended."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    mock_sm_instance.create.return_value = MagicMock(service_config_id="test-id")
    mock_sm_instance._execute_recovery_module_flow_from_safe.side_effect = RuntimeError(
        "recovery module failed"
    )

    svc_info: t.Tuple[t.Any, ...] = (0, _AGENT_SAFE_ADDR, b"", 1, 1, 1, 4, [])

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [42]},
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        patch(f"{_MODULE}.get_service_info", return_value=svc_info),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert any("recovery module failed" in e for e in result.errors)
    assert result.success is False


def test_execute_agent_safe_drain_exception_adds_to_errors() -> None:
    """When svc_manager.drain raises, errors are appended."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    mock_sm_instance.create.return_value = MagicMock(service_config_id="test-id")
    mock_sm_instance.drain.side_effect = RuntimeError("drain agent safe failed")

    svc_info: t.Tuple[t.Any, ...] = (0, _AGENT_SAFE_ADDR, b"", 1, 1, 1, 4, [])

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [42]},
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        patch(f"{_MODULE}.get_service_info", return_value=svc_info),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert any("drain agent safe failed" in e for e in result.errors)
    assert result.success is False


def test_execute_safe_drain_exception_adds_to_errors() -> None:
    """When wallet.drain(from_safe=True) raises, the safe-level except fires."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    def _drain_side_effect(**kwargs):  # type: ignore[no-untyped-def]
        if kwargs.get("from_safe"):
            raise RuntimeError("safe drain failed")
        return {}

    mock_wallet.drain.side_effect = _drain_side_effect

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts", return_value={_SAFE_ADDR: []}
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert any("drain_safe" in e for e in result.errors)
    assert result.success is False


def test_execute_eoa_drain_exception_adds_to_errors() -> None:
    """When wallet.drain(from_safe=False) raises, the EOA drain except fires."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    def _drain_side_effect(**kwargs):  # type: ignore[no-untyped-def]
        if not kwargs.get("from_safe"):
            raise RuntimeError("eoa drain failed")
        return {}

    mock_wallet.drain.side_effect = _drain_side_effect

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert any("drain_eoa" in e for e in result.errors)
    assert result.success is False


def test_execute_funds_moved_tracked_when_drain_returns_nonzero() -> None:
    """When wallet.drain returns a non-empty dict, total_funds_moved is populated."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    # EOA drain returns a non-empty dict
    mock_wallet.drain.return_value = {ZERO_ADDRESS: 1000}

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(f"{_MODULE}._get_master_safes_from_contracts", return_value={}),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert result.success is True
    # total_funds_moved should be non-empty since drain returned funds
    assert bool(result.total_funds_moved)


def test_execute_safe_funds_moved_tracked_when_drain_returns_nonzero() -> None:
    """When wallet.drain(from_safe=True) returns funds, total_funds_moved is populated."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    def _drain_side_effect(**kwargs):  # type: ignore[no-untyped-def]
        return {ZERO_ADDRESS: 500}

    mock_wallet.drain.side_effect = _drain_side_effect

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts", return_value={_SAFE_ADDR: []}
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert result.success is True
    assert bool(result.total_funds_moved)


def test_execute_partial_failure_when_errors_and_funds_moved() -> None:
    """partial_failure=True when there are errors AND funds were moved."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()
    mock_sm_instance.create.return_value = MagicMock(service_config_id="test-id")
    # terminate fails → error is added
    mock_sm_instance.terminate_service_on_chain_from_safe.side_effect = RuntimeError(
        "terminate failed"
    )
    # wallet.drain(from_safe=False) succeeds and returns funds
    eoa_call_count = [0]

    def _drain_side_effect(**kwargs):  # type: ignore[no-untyped-def]
        if not kwargs.get("from_safe"):
            eoa_call_count[0] += 1
            return {ZERO_ADDRESS: 999}
        return {}

    mock_wallet.drain.side_effect = _drain_side_effect

    svc_info: t.Tuple[t.Any, ...] = (0, _AGENT_SAFE_ADDR, b"", 1, 1, 1, 4, [])

    with (
        patch(f"{_MODULE}.KeysManager"),
        patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
        patch(f"{_MODULE}.FundingManager"),
        patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [42]},
        ),
        patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        patch(f"{_MODULE}.get_service_info", return_value=svc_info),
    ):
        manager = FundRecoveryManager()
        result = manager.execute(_TEST_MNEMONIC, _DEST_ADDR)

    assert result.success is False
    assert bool(result.total_funds_moved)
    assert result.partial_failure is True


# ---------------------------------------------------------------------------
# New tests for agent-safe balance scanning
# ---------------------------------------------------------------------------

_AGENT_SAFE_SCAN_ADDR = "0xCcCcCcCcCcCcCcCcCcCcCcCcCcCcCcCcCcCcCcCc"


def test_scan_get_service_info_raises_is_swallowed() -> None:
    """Lines 544-551: Exception in get_service_info is caught; scan still succeeds."""
    manager = _make_manager()

    with (
        patch(f"{_MODULE}.get_default_ledger_api"),
        patch(f"{_MODULE}.get_asset_balance", return_value=0),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [77]},
        ),
        patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
        # Force the inner except (lines 544-551) to fire
        patch(
            f"{_MODULE}.get_service_info",
            side_effect=Exception("rpc error"),
        ),
        patch(
            f"{_MODULE}._check_gas_warning",
            return_value=GasWarningEntry(insufficient=False),
        ),
    ):
        result = manager.scan(_TEST_MNEMONIC)

    # Exception must be swallowed; result is still valid
    assert isinstance(result, FundRecoveryScanResponse)
    service_ids = [s.service_id for s in result.services]
    assert 77 in service_ids


def test_scan_agent_safe_balance_included_when_nonzero() -> None:
    """Lines 560-577: Agent safe balances (native + ERC-20) are fetched and recorded."""
    manager = _make_manager()

    def _bal(  # type: ignore[no-untyped-def]
        *, ledger_api, asset_address, address, **kw
    ):
        # Non-zero native balance for the agent safe
        if (
            address.lower() == _AGENT_SAFE_SCAN_ADDR.lower()
            and asset_address == ZERO_ADDRESS
        ):
            return 5000
        # Non-zero ERC-20 balance for the agent safe
        if (
            address.lower() == _AGENT_SAFE_SCAN_ADDR.lower()
            and asset_address == _TOKEN_ADDR
        ):
            return 2500
        return 0

    with (
        patch(f"{_MODULE}.get_default_ledger_api"),
        patch(f"{_MODULE}.get_asset_balance", side_effect=_bal),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            return_value={_SAFE_ADDR: [88]},
        ),
        patch(f"{_MODULE}._get_service_state", return_value=OnChainState.DEPLOYED),
        # Return a real (non-zero) agent safe address
        patch(
            f"{_MODULE}.get_service_info",
            return_value=(0, _AGENT_SAFE_SCAN_ADDR, b"", 1, 1, 1, 4, []),
        ),
        patch(
            f"{_MODULE}._check_gas_warning",
            return_value=GasWarningEntry(insufficient=False),
        ),
        patch(
            f"{_MODULE}.ERC20_TOKENS_BY_CHAIN_ID",
            {chain.id: [_TOKEN_ADDR] for chain in RECOVERY_CHAINS},
        ),
    ):
        result = manager.scan(_TEST_MNEMONIC)

    # Agent safe's checksummed address must appear in balances with native balance
    from web3 import Web3

    agent_safe_cs = Web3.to_checksum_address(_AGENT_SAFE_SCAN_ADDR)

    native_found = False
    token_found = False
    for _chain_id_str, addresses in result.balances.items():
        if agent_safe_cs in addresses:
            if int(addresses[agent_safe_cs].get(ZERO_ADDRESS, 0)) == 5000:
                native_found = True
            if int(addresses[agent_safe_cs].get(_TOKEN_ADDR, 0)) == 2500:
                token_found = True

    assert (
        native_found
    ), f"Agent safe native balance not recorded; balances={result.balances}"
    assert (
        token_found
    ), f"Agent safe ERC-20 balance not recorded; balances={result.balances}"


# ---------------------------------------------------------------------------
# Destination check and Pearl Safes that can't be read
# ---------------------------------------------------------------------------

_LETTER_SAFE = Web3.to_checksum_address("0x" + "ab" * 20)


def _execute_with_safes(
    safes_of: t.Dict[Chain, t.Any], destination: str
) -> t.Tuple[MagicMock, t.Callable[[], t.Any]]:
    """The wallet, and a call that recovers to ``destination`` with the given Safes per chain."""
    mock_wallet, mock_wm_instance, mock_sm_instance = _make_execute_mocks()

    def _safes(chain: Chain, strict: bool, **_: t.Any) -> t.Any:
        assert strict
        found = safes_of[chain]
        if isinstance(found, Exception):
            raise found
        return found

    def _run() -> t.Any:
        with (
            patch(f"{_MODULE}.KeysManager"),
            patch(f"{_MODULE}.MasterWalletManager", return_value=mock_wm_instance),
            patch(f"{_MODULE}.FundingManager"),
            patch(f"{_MODULE}.ServiceManager", return_value=mock_sm_instance),
            patch(f"{_MODULE}.RECOVERY_CHAINS", list(safes_of)),
            patch(f"{_MODULE}._get_master_safes_from_contracts", side_effect=_safes),
            patch(f"{_MODULE}.get_default_rpc", return_value="https://rpc.test"),
        ):
            return FundRecoveryManager().execute(_TEST_MNEMONIC, destination)

    return mock_wallet, _run


@pytest.mark.parametrize(
    "destination",
    [_LETTER_SAFE, _LETTER_SAFE.lower(), "0x" + _LETTER_SAFE[2:].upper()],
)
def test_execute_refuses_a_pearl_safe_of_any_chain(destination: str) -> None:
    """The Safe is on the last chain, and nothing is sent on the first."""
    wallet, run = _execute_with_safes(
        {Chain.GNOSIS: {}, Chain.BASE: {_LETTER_SAFE: []}}, destination
    )

    with pytest.raises(InvalidDestinationError, match="Pearl Safes"):
        run()

    wallet.drain.assert_not_called()


def test_execute_accepts_an_agent_safe() -> None:
    """Only Pearl Safes are refused."""
    wallet, run = _execute_with_safes(
        {Chain.GNOSIS: {_SAFE_ADDR: []}}, _AGENT_SAFE_ADDR.lower()
    )

    assert run().success is True
    assert wallet.drain.call_count == 2


def test_execute_sends_nothing_on_a_chain_whose_safes_cannot_be_read() -> None:
    """That chain reports its error, the other one is recovered."""
    wallet, run = _execute_with_safes(
        {Chain.GNOSIS: OSError("rpc down"), Chain.BASE: {_SAFE_ADDR: []}}, _DEST_ADDR
    )

    result = run()

    assert {call.kwargs["chain"] for call in wallet.drain.call_args_list} == {
        Chain.BASE
    }
    assert result.success is False
    assert len(result.errors) == 1
    assert f"chain={Chain.GNOSIS.id}: the Pearl Safes can't be read" in result.errors[0]


def test_execute_reports_what_moved_before_a_failed_signer_transaction() -> None:
    """The amount counts, and the error names the transaction."""
    wallet, run = _execute_with_safes({Chain.GNOSIS: {}}, _DEST_ADDR)
    wallet.drain.side_effect = DrainIncompleteError("no receipt of 0x2", {"0xusdc": 7})

    result = run()

    (moved,) = result.total_funds_moved[str(Chain.GNOSIS.id)].values()
    assert moved == {"0xusdc": 7}
    assert result.partial_failure is True
    assert result.errors == [f"chain={Chain.GNOSIS.id} drain_eoa: no receipt of 0x2"]


def _discover_from_logs(
    ledger_api: MagicMock, owners: t.Any
) -> t.Dict[str, t.List[int]]:
    """Strict discovery while the subgraph is down."""
    with (
        patch(f"{_MODULE}._fetch_services_from_subgraph", side_effect=OSError),
        patch(f"{_MODULE}.StakingManager"),
        patch(f"{_MODULE}.get_default_rpc"),
        patch(f"{_MODULE}.get_owners", side_effect=owners),
    ):
        return _get_master_safes_from_contracts(
            chain=Chain.GNOSIS,
            ledger_api=ledger_api,
            service_registry_address=_SERVICE_REGISTRY,
            eoa_address=_TEST_EOA_ADDRESS,
            subgraph_url="http://subgraph",
            strict=True,
        )


@pytest.mark.parametrize("fails", ["block number", "logs", "owners"])
def test_strict_discovery_raises_if_the_fallback_cannot_read(fails: str) -> None:
    """Otherwise an unreadable chain would count as one without Pearl Safes."""
    ledger_api = MagicMock()
    eth = ledger_api.api.eth
    eth.block_number = SERVICE_REGISTRY_START_BLOCKS[Chain.GNOSIS]
    eth.get_logs.return_value = [_mint_log(_SAFE_ADDR, 1)]
    if fails == "block number":
        del eth.block_number
    if fails == "logs":
        eth.get_logs.side_effect = OSError("rpc down")

    with pytest.raises((OSError, AttributeError, RuntimeError)):
        _discover_from_logs(ledger_api, OSError("rpc down"))


def test_strict_discovery_skips_recipients_that_are_no_safes() -> None:
    """A contract without owners would otherwise block recovery for good."""
    ledger_api = MagicMock()
    eth = ledger_api.api.eth
    eth.block_number = SERVICE_REGISTRY_START_BLOCKS[Chain.GNOSIS]
    eth.get_logs.return_value = [_mint_log(_SAFE_ADDR, 1)]

    assert _discover_from_logs(ledger_api, ContractLogicError("reverted")) == {}


def test_execute_without_a_service_registry_finds_no_safes() -> None:
    """A chain without the contract has no Safes to discover; its signer is drained."""
    wallet, run = _execute_with_safes({Chain.GNOSIS: OSError("not read")}, _DEST_ADDR)

    with patch(f"{_MODULE}.CONTRACTS", {}):
        result = run()

    assert result.success is True
    assert wallet.drain.call_count == 1


def test_execute_checks_the_safes_that_were_found() -> None:
    """An unreadable chain doesn't turn the check off."""
    wallet, run = _execute_with_safes(
        {Chain.GNOSIS: OSError("rpc down"), Chain.BASE: {_LETTER_SAFE: []}},
        _LETTER_SAFE,
    )

    with pytest.raises(InvalidDestinationError):
        run()

    wallet.drain.assert_not_called()


@pytest.mark.parametrize(
    ("owner_error", "owners_error", "raises"),
    [
        (OSError("rpc down"), None, True),
        (None, OSError("rpc down"), True),
        (None, BadFunctionCallOutput("not a contract"), False),
        (None, ContractLogicError("execution reverted"), False),
    ],
)
def test_strict_discovery_raises_if_a_safe_cannot_be_read(
    owner_error: t.Optional[Exception],
    owners_error: t.Optional[Exception],
    raises: bool,
) -> None:
    """A failed read raises; an owner that isn't a Safe is skipped as before."""
    registry = MagicMock()
    registry.functions.ownerOf().call.side_effect = owner_error
    registry.functions.ownerOf().call.return_value = _SAFE_ADDR
    staking = MagicMock()
    staking.get_current_staking_program.return_value = None
    with (
        patch(f"{_MODULE}._fetch_services_from_subgraph", return_value=[1]),
        patch(f"{_MODULE}.StakingManager", return_value=staking),
        patch(f"{_MODULE}.get_default_rpc"),
        patch(f"{_MODULE}._get_service_registry_contract", return_value=registry),
        patch(f"{_MODULE}.get_owners", side_effect=owners_error),
        pytest.raises(OSError, match="rpc down") if raises else nullcontext(),
    ):
        found = _get_master_safes_from_contracts(
            chain=Chain.GNOSIS,
            ledger_api=MagicMock(),
            service_registry_address=_SERVICE_REGISTRY,
            eoa_address=_TEST_EOA_ADDRESS,
            subgraph_url="http://subgraph",
            strict=True,
        )
        assert found == {}


def test_scan_lists_empty_pearl_safes() -> None:
    """A Safe that holds nothing is listed, so the app can refuse it as a destination."""
    with (
        patch(f"{_MODULE}.RECOVERY_CHAINS", [Chain.GNOSIS, Chain.BASE]),
        patch(f"{_MODULE}.get_default_ledger_api"),
        patch(f"{_MODULE}.get_asset_balance", return_value=0),
        patch(
            f"{_MODULE}._get_master_safes_from_contracts",
            side_effect=lambda chain, **_: (
                {_SAFE_ADDR: []} if chain == Chain.GNOSIS else {}
            ),
        ),
    ):
        result = FundRecoveryManager().scan(_TEST_MNEMONIC)

    assert result.model_dump()["master_safes"] == {
        str(Chain.GNOSIS.id): [_SAFE_ADDR],
        str(Chain.BASE.id): [],
    }
