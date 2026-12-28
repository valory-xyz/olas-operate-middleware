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

"""Tests for operate/ledger/__init__.py."""

import os
import subprocess  # nosec B404
import sys
import typing as t
from copy import deepcopy
from math import ceil
from unittest.mock import MagicMock, patch

import pytest
from aea_ledger_ethereum import DEFAULT_GAS_PRICE_STRATEGIES, EIP1559, GWEI, to_wei

from operate.ledger import (
    DEFAULT_GAS_ESTIMATE_MULTIPLIER,
    GAS_ESTIMATE_FALLBACK_ADDRESSES,
    PEARL_RPC_PROXY,
    RETIRED_RPC_HOSTS,
    get_currency_smallest_unit,
    get_rpc_host,
    is_retired_rpc,
    make_chain_ledger_api,
    update_tx_with_gas_estimate,
    update_tx_with_gas_pricing,
)
from operate.operate_types import Chain


def _default_rpc_in_fresh_process(chain: Chain, env: t.Dict[str, str]) -> str:
    """Read a chain's default RPC in a fresh interpreter, since it is read at import."""
    return subprocess.run(  # nosec B603
        [
            sys.executable,
            "-c",
            "from operate.ledger import DEFAULT_RPCS;"
            "from operate.operate_types import Chain;"
            f"print(DEFAULT_RPCS[Chain({chain.value!r})])",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


PEARL_RPC_DEFAULTS = [
    (Chain.ARBITRUM_ONE, "ARBITRUM_ONE_RPC", "arbitrum-rpc"),
    (Chain.BASE, "BASE_RPC", "base-rpc"),
    (Chain.CELO, "CELO_RPC", "celo-rpc"),
    (Chain.ETHEREUM, "ETHEREUM_RPC", "ethereum-rpc"),
    (Chain.GNOSIS, "GNOSIS_RPC", "gnosis-rpc"),
    (Chain.OPTIMISM, "OPTIMISM_RPC", "optimism-rpc"),
    (Chain.POLYGON, "POLYGON_RPC", "polygon-rpc"),
    (Chain.ROBINHOOD, "ROBINHOOD_RPC", "robinhood-rpc"),
]


class TestDefaultRpcs:
    """Tests for each chain's default RPC."""

    @pytest.mark.parametrize(("chain", "env_var", "route"), PEARL_RPC_DEFAULTS)
    def test_unset_env_uses_the_pearl_proxy(
        self, chain: Chain, env_var: str, route: str
    ) -> None:
        """Test an unset env var falls back to the chain's Pearl proxy route."""
        env = {k: v for k, v in os.environ.items() if k != env_var}
        assert _default_rpc_in_fresh_process(chain, env) == f"{PEARL_RPC_PROXY}/{route}"

    @pytest.mark.parametrize(
        ("chain", "env_var"),
        [(chain, env_var) for chain, env_var, _ in PEARL_RPC_DEFAULTS],
    )
    def test_env_override_wins(self, chain: Chain, env_var: str) -> None:
        """Test an env value replaces the default."""
        env = {**os.environ, env_var: "https://rpc.example.org"}
        assert _default_rpc_in_fresh_process(chain, env) == "https://rpc.example.org"


class TestIsRetiredRpc:
    """Tests for is_retired_rpc."""

    @pytest.mark.parametrize(
        "rpc",
        [
            "https://rpc-gate.autonolas.tech/gnosis-rpc/",
            "https://rpc-gate.autonolas.tech/base-rpc",
            "https://RPC-Gate.Autonolas.Tech/gnosis-rpc/",
            "http://rpc-gate.autonolas.tech",
            "https://rpc-gate.autonolas.tech:443/gnosis-rpc/",
        ],
    )
    def test_is_retired_rpc_matches_host_variants(self, rpc: str) -> None:
        """Test path, case, port and trailing-slash variants of a retired host match."""
        assert is_retired_rpc(rpc) is True

    @pytest.mark.parametrize(
        "rpc",
        [
            "https://rpc-gate.autonolas.tech.example.com/gnosis-rpc/",
            "https://example.com/rpc-gate.autonolas.tech/gnosis-rpc/",
            "https://proxy.autonolas.tech/pearl/gnosis-rpc",
            "https://my-node.example.org/rpc-gate",
        ],
    )
    def test_is_retired_rpc_rejects_lookalikes(self, rpc: str) -> None:
        """Test hosts that only contain the retired host's name do not match."""
        assert is_retired_rpc(rpc) is False

    @pytest.mark.parametrize("host", RETIRED_RPC_HOSTS)
    def test_retired_rpc_hosts_are_bare_lowercase_hostnames(self, host: str) -> None:
        """Test each entry is in the form get_rpc_host returns, so it can ever match."""
        assert get_rpc_host(f"https://{host}/") == host

    @pytest.mark.parametrize(
        "rpc", [None, "", "rpc-gate.autonolas.tech/gnosis-rpc/", "http://[::1"]
    )
    def test_is_retired_rpc_handles_missing_or_invalid(
        self, rpc: t.Optional[str]
    ) -> None:
        """Test a missing or unparsable RPC is not retired and does not raise."""
        assert is_retired_rpc(rpc) is False


class TestGetCurrencySmallestUnit:
    """Tests for get_currency_smallest_unit."""

    def test_known_chain_returns_correct_unit(self) -> None:
        """Test that known chains return their configured smallest unit."""
        assert get_currency_smallest_unit(Chain.SOLANA) == "Lamport"
        assert get_currency_smallest_unit(Chain.ETHEREUM) == "Wei"

    def test_unknown_chain_falls_back_to_wei(self) -> None:
        """Test unknown chain falls back to 'Wei' default."""
        mock_chain = MagicMock()
        result = get_currency_smallest_unit(mock_chain)
        assert result == "Wei"


class TestMakeChainLedgerApi:
    """Tests for make_chain_ledger_api."""

    def test_solana_raises_not_implemented(self) -> None:
        """Test Solana chain raises NotImplementedError."""
        with pytest.raises(NotImplementedError, match="Solana"):
            make_chain_ledger_api(Chain.SOLANA)

    @pytest.mark.parametrize(
        "chain", [Chain.BASE, Chain.MODE, Chain.OPTIMISM, Chain.ROBINHOOD]
    )
    def test_fallback_max_fee_per_gas_capped_at_5_gwei(self, chain: Chain) -> None:
        """Test cheap ETH L2s set fallback maxFeePerGas to 5 GWEI."""
        captured: dict = {}

        def fake_make_ledger_api(ledger_type: str, **kwargs: object) -> MagicMock:
            captured["gas_price_strategies"] = kwargs.get("gas_price_strategies")
            return MagicMock()

        with patch("operate.ledger.make_ledger_api", side_effect=fake_make_ledger_api):
            make_chain_ledger_api(chain)

        gps = captured["gas_price_strategies"]
        assert gps[EIP1559]["fallback_estimate"]["maxFeePerGas"] == to_wei(5, GWEI)

    def test_polygon_sets_max_gas_fast_and_max_fee_per_gas(self) -> None:
        """Test Polygon sets max_gas_fast and fallback maxFeePerGas."""
        captured: dict = {}

        def fake_make_ledger_api(ledger_type: str, **kwargs: object) -> MagicMock:
            captured["gas_price_strategies"] = kwargs.get("gas_price_strategies")
            return MagicMock()

        with patch("operate.ledger.make_ledger_api", side_effect=fake_make_ledger_api):
            make_chain_ledger_api(Chain.POLYGON)

        gps = captured["gas_price_strategies"]
        assert gps[EIP1559]["max_gas_fast"] == 10000
        assert gps[EIP1559]["fallback_estimate"]["maxFeePerGas"] == to_wei(6000, GWEI)

    def test_other_chains_do_not_modify_gas_strategies(self) -> None:
        """Test unmodified chains pass default gas_price_strategies unchanged."""
        default = deepcopy(DEFAULT_GAS_PRICE_STRATEGIES)
        captured: dict = {}

        def fake_make_ledger_api(ledger_type: str, **kwargs: object) -> MagicMock:
            captured["gas_price_strategies"] = kwargs.get("gas_price_strategies")
            return MagicMock()

        with patch("operate.ledger.make_ledger_api", side_effect=fake_make_ledger_api):
            make_chain_ledger_api(Chain.GNOSIS)

        assert captured["gas_price_strategies"] == default


class TestUpdateTxWithGasPricing:
    """Tests for update_tx_with_gas_pricing."""

    def test_removes_existing_gas_fields_before_applying(self) -> None:
        """Test that old gas fields are stripped before new pricing is applied."""
        mock_api = MagicMock()
        mock_api.try_get_gas_pricing.return_value = {"gasPrice": 100}
        tx = {
            "from": "0x1",
            "maxFeePerGas": 999,
            "maxPriorityFeePerGas": 99,
            "gasPrice": 50,
        }
        update_tx_with_gas_pricing(tx, mock_api)
        assert "maxFeePerGas" not in tx
        assert "maxPriorityFeePerGas" not in tx
        assert tx["gasPrice"] == 100

    def test_raises_when_gas_pricing_unavailable(self) -> None:
        """Test RuntimeError raised when gas pricing returns None."""
        mock_api = MagicMock()
        mock_api.try_get_gas_pricing.return_value = None
        with pytest.raises(RuntimeError, match="Unable to retrieve gas pricing"):
            update_tx_with_gas_pricing({}, mock_api)

    def test_applies_eip1559_gas_pricing(self) -> None:
        """Test EIP-1559 pricing sets maxFeePerGas and maxPriorityFeePerGas."""
        mock_api = MagicMock()
        mock_api.try_get_gas_pricing.return_value = {
            "maxFeePerGas": 500,
            "maxPriorityFeePerGas": 50,
        }
        tx: dict = {}
        update_tx_with_gas_pricing(tx, mock_api)
        assert tx["maxFeePerGas"] == 500
        assert tx["maxPriorityFeePerGas"] == 50
        assert "gasPrice" not in tx

    def test_applies_legacy_gas_price(self) -> None:
        """Test legacy pricing sets gasPrice."""
        mock_api = MagicMock()
        mock_api.try_get_gas_pricing.return_value = {"gasPrice": 77}
        tx: dict = {}
        update_tx_with_gas_pricing(tx, mock_api)
        assert tx["gasPrice"] == 77
        assert "maxFeePerGas" not in tx

    def test_raises_on_invalid_pricing_format(self) -> None:
        """Test RuntimeError raised when pricing format is unrecognised."""
        mock_api = MagicMock()
        mock_api.try_get_gas_pricing.return_value = {"unknown_field": 123}
        with pytest.raises(RuntimeError, match="invalid gas pricing"):
            update_tx_with_gas_pricing({}, mock_api)


class TestUpdateTxWithGasEstimate:
    """Tests for update_tx_with_gas_estimate."""

    def test_first_address_succeeds(self) -> None:
        """Test gas estimated successfully on first address."""

        def set_gas(tx: dict) -> None:
            tx["gas"] = 80000

        mock_api = MagicMock()
        mock_api.update_with_gas_estimate.side_effect = set_gas
        tx = {"from": "0xABCD", "gas": 50}
        update_tx_with_gas_estimate(tx, mock_api)

        assert tx["from"] == "0xABCD"
        assert tx["gas"] == ceil(80000 * DEFAULT_GAS_ESTIMATE_MULTIPLIER)
        assert mock_api.update_with_gas_estimate.call_count == 1

    def test_fallback_address_used_when_first_fails(self) -> None:
        """Test fallback address is tried when primary address fails."""
        addresses_seen: t.List[str] = []

        def set_gas(tx: dict) -> None:
            addresses_seen.append(tx["from"])
            if len(addresses_seen) == 1:
                tx["gas"] = 1  # Primary fails (gas unchanged at 1)
            else:
                tx["gas"] = 120000  # Fallback succeeds

        mock_api = MagicMock()
        mock_api.update_with_gas_estimate.side_effect = set_gas
        tx = {"from": "0xABCD"}
        update_tx_with_gas_estimate(tx, mock_api)

        assert tx["from"] == "0xABCD"
        assert tx["gas"] == ceil(120000 * DEFAULT_GAS_ESTIMATE_MULTIPLIER)
        assert mock_api.update_with_gas_estimate.call_count == 2
        assert addresses_seen[0] == "0xABCD"
        assert addresses_seen[1] == GAS_ESTIMATE_FALLBACK_ADDRESSES[0]

    def test_all_addresses_fail_restores_original_gas(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """Test original gas restored and warning printed when all addresses fail."""
        mock_api = MagicMock()
        mock_api.update_with_gas_estimate.side_effect = lambda tx: None  # no-op

        tx = {"from": "0xABCD", "gas": 50000}
        update_tx_with_gas_estimate(tx, mock_api)

        assert tx["from"] == "0xABCD"
        assert tx["gas"] == ceil(50000 * DEFAULT_GAS_ESTIMATE_MULTIPLIER)
        captured = capsys.readouterr()
        assert "Unable to estimate gas" in captured.out
        expected_calls = 1 + len(GAS_ESTIMATE_FALLBACK_ADDRESSES)
        assert mock_api.update_with_gas_estimate.call_count == expected_calls

    def test_custom_multiplier_is_applied(self) -> None:
        """Test custom gas_estimate_multiplier is applied to final gas."""

        def set_gas(tx: dict) -> None:
            tx["gas"] = 60000

        mock_api = MagicMock()
        mock_api.update_with_gas_estimate.side_effect = set_gas
        tx = {"from": "0x1"}
        update_tx_with_gas_estimate(tx, mock_api, gas_estimate_multiplier=2.0)

        assert tx["gas"] == ceil(60000 * 2.0)
