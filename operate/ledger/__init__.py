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

"""Ledger helpers."""

import os
import typing as t
from copy import deepcopy
from math import ceil
from urllib.parse import urlparse

from aea.crypto.base import LedgerApi
from aea.crypto.registries import make_ledger_api
from aea_ledger_ethereum import DEFAULT_GAS_PRICE_STRATEGIES, EIP1559, GWEI, to_wei

from operate.operate_types import Chain

CHAINS = [
    Chain.ARBITRUM_ONE,
    Chain.BASE,
    Chain.CELO,
    Chain.ETHEREUM,
    Chain.GNOSIS,
    Chain.MODE,
    Chain.OPTIMISM,
    Chain.POLYGON,
    Chain.ROBINHOOD,
    Chain.SOLANA,
]

PEARL_RPC_PROXY = "https://proxy.autonolas.tech/pearl"

ARBITRUM_ONE_RPC = os.environ.get("ARBITRUM_ONE_RPC", f"{PEARL_RPC_PROXY}/arbitrum-rpc")
BASE_RPC = os.environ.get("BASE_RPC", f"{PEARL_RPC_PROXY}/base-rpc")
CELO_RPC = os.environ.get("CELO_RPC", f"{PEARL_RPC_PROXY}/celo-rpc")
ETHEREUM_RPC = os.environ.get("ETHEREUM_RPC", f"{PEARL_RPC_PROXY}/ethereum-rpc")
GNOSIS_RPC = os.environ.get("GNOSIS_RPC", f"{PEARL_RPC_PROXY}/gnosis-rpc")
MODE_RPC = os.environ.get("MODE_RPC", "https://mainnet.mode.network")
OPTIMISM_RPC = os.environ.get("OPTIMISM_RPC", f"{PEARL_RPC_PROXY}/optimism-rpc")
POLYGON_RPC = os.environ.get("POLYGON_RPC", f"{PEARL_RPC_PROXY}/polygon-rpc")
ROBINHOOD_RPC = os.environ.get("ROBINHOOD_RPC", f"{PEARL_RPC_PROXY}/robinhood-rpc")
SOLANA_RPC = os.environ.get("SOLANA_RPC", "https://api.mainnet-beta.solana.com")


DEFAULT_RPCS = {
    Chain.ARBITRUM_ONE: ARBITRUM_ONE_RPC,
    Chain.BASE: BASE_RPC,
    Chain.CELO: CELO_RPC,
    Chain.ETHEREUM: ETHEREUM_RPC,
    Chain.GNOSIS: GNOSIS_RPC,
    Chain.MODE: MODE_RPC,
    Chain.OPTIMISM: OPTIMISM_RPC,
    Chain.POLYGON: POLYGON_RPC,
    Chain.ROBINHOOD: ROBINHOOD_RPC,
    Chain.SOLANA: SOLANA_RPC,
}

# Decommissioned RPC hosts a saved service config may still point at
RETIRED_RPC_HOSTS: t.Tuple[str, ...] = ("rpc-gate.autonolas.tech",)

# Base currency for each chain
CURRENCY_DENOMS = {
    Chain.ARBITRUM_ONE: "ETH",
    Chain.BASE: "ETH",
    Chain.CELO: "CELO",
    Chain.ETHEREUM: "ETH",
    Chain.GNOSIS: "xDAI",
    Chain.MODE: "ETH",
    Chain.OPTIMISM: "ETH",
    Chain.POLYGON: "POL",
    Chain.ROBINHOOD: "ETH",
    Chain.SOLANA: "SOL",
}

# Smallest denomination for each chain
CURRENCY_SMALLEST_UNITS = {
    Chain.ARBITRUM_ONE: "Wei",
    Chain.BASE: "Wei",
    Chain.CELO: "Wei",
    Chain.ETHEREUM: "Wei",
    Chain.GNOSIS: "Wei",
    Chain.MODE: "Wei",
    Chain.OPTIMISM: "Wei",
    Chain.POLYGON: "Wei",
    Chain.ROBINHOOD: "Wei",
    Chain.SOLANA: "Lamport",
}

NATIVE_CURRENCY_DECIMALS = 18


def get_default_rpc(chain: Chain) -> str:
    """Get default RPC chain type."""
    return DEFAULT_RPCS[chain]


def get_rpc_host(rpc: t.Optional[str]) -> t.Optional[str]:
    """Get the lowercased host of an RPC URL, or None if it has none."""
    if not rpc:
        return None
    try:
        return urlparse(rpc).hostname
    except ValueError:
        return None


def is_retired_rpc(rpc: t.Optional[str]) -> bool:
    """Whether the RPC URL's host is a decommissioned one."""
    return get_rpc_host(rpc) in RETIRED_RPC_HOSTS


def get_currency_denom(chain: Chain) -> str:
    """Get currency denom by chain type."""
    return CURRENCY_DENOMS.get(chain, "NATIVE")


def get_currency_smallest_unit(chain: Chain) -> str:
    """Get currency denom by chain type."""
    return CURRENCY_SMALLEST_UNITS.get(chain, "Wei")


DEFAULT_LEDGER_APIS: t.Dict[Chain, LedgerApi] = {}


def make_chain_ledger_api(
    chain: Chain,
    rpc: t.Optional[str] = None,
) -> LedgerApi:
    """Get default RPC chain type."""
    if chain == Chain.SOLANA:  # TODO: Complete when Solana is supported
        raise NotImplementedError("Solana not yet supported.")

    gas_price_strategies = deepcopy(DEFAULT_GAS_PRICE_STRATEGIES)
    if chain in (Chain.BASE, Chain.MODE, Chain.OPTIMISM, Chain.ROBINHOOD):
        gas_price_strategies[EIP1559]["fallback_estimate"]["maxFeePerGas"] = to_wei(
            5, GWEI
        )
    elif chain == Chain.POLYGON:
        gas_price_strategies[EIP1559]["max_gas_fast"] = 10000
        gas_price_strategies[EIP1559]["fallback_estimate"]["maxFeePerGas"] = to_wei(
            6000, GWEI
        )

    ledger_api = make_ledger_api(
        chain.ledger_type.name.lower(),
        address=rpc or get_default_rpc(chain=chain),
        chain_id=chain.id,
        gas_price_strategies=gas_price_strategies,
        poa_chain=chain in (Chain.OPTIMISM, Chain.POLYGON),
    )

    return ledger_api


def get_default_ledger_api(chain: Chain) -> LedgerApi:
    """Get default RPC chain type."""
    if chain not in DEFAULT_LEDGER_APIS:
        DEFAULT_LEDGER_APIS[chain] = make_chain_ledger_api(
            chain=chain, rpc=get_default_rpc(chain=chain)
        )
    return DEFAULT_LEDGER_APIS[chain]


GAS_ESTIMATE_FALLBACK_ADDRESSES = [
    "0x000000000000000000000000000000000000dEaD",
    "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE",  # nosec
]
DEFAULT_GAS_ESTIMATE_MULTIPLIER = 1.10
# Each drain-mode retry widens the gas buffer by this step so that
# later attempts tolerate progressively larger post-estimate gas spikes.
EOA_DRAIN_RETRY_GAS_MULTIPLIER_STEP = 0.40


def is_gas_spike_error(err: str) -> bool:
    """Return True when *err* looks like an EIP-1559 gas-spike RPC rejection.

    Covers geth ``-32000 insufficient MaxFeePerGas`` and the go-ethereum
    variant ``max fee per gas less than block base fee``.
    """
    lower = err.lower()
    # Wording observed on testnet 46630 (OPE-1925); undocumented by Robinhood.
    if "rejected by chain policy" in lower:
        return False
    return (
        "-32000" in err
        or "insufficient maxfeepergas" in lower
        or "insufficient funds for gas" in lower
        or "max fee per gas less than block base fee" in lower
    )


# TODO backport to open aea/autonomy
# TODO This gas pricing management should be done at a lower level in the library
def update_tx_with_gas_pricing(tx: t.Dict, ledger_api: LedgerApi) -> None:
    """Update transaction with gas pricing."""
    tx.pop("maxFeePerGas", None)
    tx.pop("gasPrice", None)
    tx.pop("maxPriorityFeePerGas", None)

    gas_pricing = ledger_api.try_get_gas_pricing()
    if gas_pricing is None:
        raise RuntimeError("Unable to retrieve gas pricing.")

    if "maxFeePerGas" in gas_pricing and "maxPriorityFeePerGas" in gas_pricing:
        tx["maxFeePerGas"] = gas_pricing["maxFeePerGas"]
        tx["maxPriorityFeePerGas"] = gas_pricing["maxPriorityFeePerGas"]
    elif "gasPrice" in gas_pricing:
        tx["gasPrice"] = gas_pricing["gasPrice"]
    else:
        raise RuntimeError("Retrieved invalid gas pricing.")


# TODO backport to open aea/autonomy
# TODO This gas management should be done at a lower level in the library
def update_tx_with_gas_estimate(
    tx: t.Dict,
    ledger_api: LedgerApi,
    gas_estimate_multiplier: float = DEFAULT_GAS_ESTIMATE_MULTIPLIER,
) -> None:
    """Update transaction with gas estimate."""
    original_from = tx["from"]
    original_gas = tx.get("gas", 1)

    for address in [original_from] + GAS_ESTIMATE_FALLBACK_ADDRESSES:
        tx["from"] = address
        tx["gas"] = 1
        ledger_api.update_with_gas_estimate(tx)
        if tx["gas"] > 1:
            break

    tx["from"] = original_from
    if tx["gas"] == 1:
        tx["gas"] = original_gas
        print(f"[LEDGER] Unable to estimate gas. Restored {tx['gas']=}.")
    tx["gas"] = ceil(tx["gas"] * gas_estimate_multiplier)


class UnsupportedChainError(Exception):
    """Error for unsupported chains."""
