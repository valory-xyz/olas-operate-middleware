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
"""Integration test: the tables of contracts and staking terms equal the chain."""

import typing as t

import pytest
from autonomy.data.contracts.gnosis_safe.contract import (
    PROXY_FACTORY_CONTRACT,
    SAFE_CONTRACT,
)
from eth_abi import decode
from web3 import HTTPProvider, Web3

from operate.ledger import get_default_rpc
from operate.ledger.profiles import (
    CONTRACTS,
    RELAY_CONTRACTS,
    SERVICE_MANAGERS,
    STAKING,
)
from operate.ledger.staking_terms import DIRECT_MECH, STAKING_TERMS, marketplace_mech
from operate.operate_types import Chain
from operate.utils.safe_address import _PROXY_CREATION_CODE

_MULTICALL = Web3.to_checksum_address("0xcA11bde05977b3631167028862bE2a173976CA11")
_MULTICALL_ABI = [
    {
        "type": "function",
        "name": "tryAggregate",
        "stateMutability": "view",
        "inputs": [
            {"name": "requireSuccess", "type": "bool"},
            {
                "name": "calls",
                "type": "tuple[]",
                "components": [
                    {"name": "target", "type": "address"},
                    {"name": "callData", "type": "bytes"},
                ],
            },
        ],
        "outputs": [
            {
                "name": "",
                "type": "tuple[]",
                "components": [
                    {"name": "success", "type": "bool"},
                    {"name": "returnData", "type": "bytes"},
                ],
            }
        ],
    }
]
_CALLS_PER_REQUEST = 100

_STAKING_VALUES = {
    "stakingToken": "address",
    "minStakingDeposit": "uint256",
    "secondToken": "address",
    "secondTokenAmount": "uint256",
    "serviceRegistryTokenUtility": "address",
    "serviceRegistry": "address",
    "activityChecker": "address",
    "getAgentIds": "uint256[]",
}
_CHECKER_VALUES = {"mechMarketplace": "address", "agentMech": "address"}
#: What Relay's deposit contract and approval proxies state on every chain. Its routers state nothing.
_RELAY_ALLOCATOR = "0x63C1d3E9C646184529C5694630a01C00dF171b56"
_RELAY_PROXY_OWNER = "0x463cB782c8dd0a1887b77336DfF74D60F006F56E"


def _read(
    w3: Web3, addresses: t.Iterable[str], values: t.Dict[str, str]
) -> t.Dict[str, t.Dict[str, t.Any]]:
    """The values of each contract; None for one the contract doesn't have."""
    multicall = w3.eth.contract(address=_MULTICALL, abi=_MULTICALL_ABI)
    calls = [(address, name) for address in addresses for name in values]
    results: t.Dict[str, t.Dict[str, t.Any]] = {}
    for start in range(0, len(calls), _CALLS_PER_REQUEST):
        chunk = calls[start : start + _CALLS_PER_REQUEST]
        replies = multicall.functions.tryAggregate(
            False,
            [(address, Web3.keccak(text=f"{name}()")[:4]) for address, name in chunk],
        ).call()
        for (address, name), (success, data) in zip(chunk, replies, strict=True):
            value = decode([values[name]], data)[0] if success and data else None
            if value is not None and values[name] == "address":
                value = Web3.to_checksum_address(value)
            results.setdefault(address, {})[name] = value
    return results


def _staking_mismatches(w3: Web3, chain: Chain) -> t.List[str]:
    """What the chain's staking contracts state otherwise than the tables."""
    contracts = _read(w3, STAKING.get(chain, {}).values(), _STAKING_VALUES)
    checkers = _read(
        w3, {found["activityChecker"] for found in contracts.values()}, _CHECKER_VALUES
    )
    mismatches = []
    for address, found in contracts.items():
        terms = STAKING_TERMS[chain][address]
        checker = checkers[found["activityChecker"]]
        marketplace = checker["mechMarketplace"]
        second_token = found["secondToken"]
        pairs = {
            "token": (found["stakingToken"], terms.staking_token),
            "stake": (found["minStakingDeposit"], terms.min_staking_deposit),
            "second token": (
                {second_token: found["secondTokenAmount"]} if second_token else {},
                terms.additional_staking_tokens,
            ),
            "agent IDs": (found["getAgentIds"], terms.agent_ids),
            "spender": (
                found["serviceRegistryTokenUtility"],
                CONTRACTS[chain]["service_registry_token_utility"],
            ),
            "registry": (
                found["serviceRegistry"],
                CONTRACTS[chain]["service_registry"],
            ),
            "mech": (
                marketplace_mech(marketplace) if marketplace else DIRECT_MECH,
                terms.mech,
            ),
            "direct mech": (
                checker["agentMech"] or DIRECT_MECH.mech,
                DIRECT_MECH.mech,
            ),
        }
        mismatches += [
            f"{address} {name}: {on_chain} on chain, {expected} in the table"
            for name, (on_chain, expected) in pairs.items()
            if on_chain != expected
        ]
    return mismatches


def _relay_mismatches(w3: Web3, chain: Chain) -> t.List[str]:
    """Relay contracts of the table that aren't Relay's on the chain."""
    relay = RELAY_CONTRACTS[chain]
    depository = Web3.to_checksum_address(relay.depository)
    proxies = {
        Web3.to_checksum_address(address)
        for address in relay.spenders - {relay.depository}
    }
    routers = {
        Web3.to_checksum_address(address)
        for address in relay.swap_contracts - relay.spenders
    }
    mismatches = [
        f"{address} has no code"
        for address in {depository, *proxies, *routers}
        if not w3.eth.get_code(address)
    ]
    stated = _read(w3, [depository], {"allocator": "address"})
    if stated[depository]["allocator"] != _RELAY_ALLOCATOR:
        mismatches.append(f"{depository} isn't the deposit contract: {stated}")
    mismatches += [
        f"{address} isn't an approval proxy: {values}"
        for address, values in _read(w3, proxies, {"owner": "address"}).items()
        if values["owner"] != _RELAY_PROXY_OWNER
    ]
    return mismatches


@pytest.mark.integration
@pytest.mark.parametrize("chain", list(SERVICE_MANAGERS), ids=lambda chain: chain.value)
def test_tables_match_chain(chain: Chain) -> None:
    """Service manager, Safe factory, staking and Relay contracts are as in the tables."""
    w3 = Web3(HTTPProvider(get_default_rpc(chain)))
    assert w3.eth.chain_id == chain.id

    registry = CONTRACTS[chain]["service_registry"]
    manager = _read(w3, [registry], {"manager": "address"})[registry]["manager"]
    assert manager == SERVICE_MANAGERS[chain]
    code = _read(w3, [PROXY_FACTORY_CONTRACT], {"proxyCreationCode": "bytes"})
    assert code[PROXY_FACTORY_CONTRACT]["proxyCreationCode"] == _PROXY_CREATION_CODE
    assert w3.eth.get_code(Web3.to_checksum_address(SAFE_CONTRACT))

    assert _staking_mismatches(w3, chain) == []
    assert _relay_mismatches(w3, chain) == []
