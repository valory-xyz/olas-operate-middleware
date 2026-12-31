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
"""Addresses of new Pearl and Agent Wallets, worked out without an RPC."""

import typing as t

from autonomy.chain.service import (
    DEFAULT_DEPLOY_PAYLOAD_WITH_RECOVERY,
    DEFAULT_FALLBACK_HANDLER,
)
from eth_abi import encode
from web3 import Web3

from operate.constants import ZERO_ADDRESS
from operate.ledger.profiles import CONTRACTS
from operate.operate_types import Chain

# Safe v1.3.0, at the same addresses on every supported chain.
SAFE_PROXY_FACTORY = "0xa6B71E26C5e0845f74c812102Ca7114b6a896AB2"
SAFE_SINGLETON = "0xd9Db270c1B5E3Bd161E8c8503c55cEABeE709552"
# `proxyCreationCode()` of the factory above.
_PROXY_CREATION_CODE = bytes.fromhex(
    "608060405234801561001057600080fd5b506040516101e63803806101e68339818101604052"
    "602081101561003357600080fd5b8101908080519060200190929190505050600073ffffffff"
    "ffffffffffffffffffffffffffffffff168173ffffffffffffffffffffffffffffffffffffff"
    "ff1614156100ca576040517f08c379a000000000000000000000000000000000000000000000"
    "00000000000081526004018080602001828103825260228152602001806101c4602291396040"
    "0191505060405180910390fd5b806000806101000a81548173ffffffffffffffffffffffffff"
    "ffffffffffffff021916908373ffffffffffffffffffffffffffffffffffffffff1602179055"
    "505060ab806101196000396000f3fe608060405273ffffffffffffffffffffffffffffffffff"
    "ffffff600054167fa619486e0000000000000000000000000000000000000000000000000000"
    "000060003514156050578060005260206000f35b3660008037600080366000845af43d600080"
    "3e60008114156070573d6000fd5b3d6000f3fea2646970667358221220d1429297349653a491"
    "8076d650332de1a1068c5f3e07c5c82360c277770b955264736f6c63430007060033496e7661"
    "6c69642073696e676c65746f6e20616464726573732070726f7669646564"
)

_SETUP_SELECTOR = Web3.keccak(
    text="setup(address[],uint256,address,bytes,address,address,uint256,address)"
)[:4]
_ENABLE_MODULE_SELECTOR = Web3.keccak(text="enableModule()")[:4]


def _number(types: t.Sequence[str], values: t.Sequence[t.Any]) -> int:
    return int.from_bytes(Web3.keccak(encode(types, values)), "big")


def pearl_wallet_salt(owner: str) -> int:
    """Number of an owner's Pearl Wallet, the same on every chain."""
    return _number(["address", "uint256"], [owner, 0])


def agent_wallet_salt(owner: str, chain: Chain, service_id: int, index: int = 0) -> int:
    """Number of a service's Agent Wallet; `index` rises when an address is taken."""
    return _number(
        ["address", "uint256", "uint256", "uint256"],
        [owner, chain.id, service_id, index],
    )


def agent_wallet_payload(salt: int) -> str:
    """Deployment payload that creates an Agent Wallet with the number `salt`."""
    return (
        DEFAULT_DEPLOY_PAYLOAD_WITH_RECOVERY.format(
            fallback_handler=DEFAULT_FALLBACK_HANDLER[2:]
        )
        + salt.to_bytes(32, "big").hex()
    )


def _safe_address(owner: str, salt: int, module: str, module_data: bytes) -> str:
    """CREATE2 address of a Safe with one owner, as the factory computes it."""
    setup = _SETUP_SELECTOR + encode(
        [
            "address[]",
            "uint256",
            "address",
            "bytes",
            "address",
            "address",
            "uint256",
            "address",
        ],
        [
            [owner],
            1,
            module,
            module_data,
            DEFAULT_FALLBACK_HANDLER,
            ZERO_ADDRESS,
            0,
            ZERO_ADDRESS,
        ],
    )
    create2_salt = Web3.keccak(Web3.keccak(setup) + salt.to_bytes(32, "big"))
    init_code = _PROXY_CREATION_CODE + encode(["address"], [SAFE_SINGLETON])
    digest = Web3.keccak(
        b"\xff"
        + bytes.fromhex(SAFE_PROXY_FACTORY[2:])
        + create2_salt
        + Web3.keccak(init_code)
    )
    return Web3.to_checksum_address(digest[-20:])


def expected_pearl_wallet(
    chain: Chain, owner: str, salt: int  # pylint: disable=unused-argument
) -> str:
    """Address of the Pearl Wallet that `owner` creates with the number `salt`."""
    return _safe_address(owner, salt, module=ZERO_ADDRESS, module_data=b"")


def expected_agent_wallet(chain: Chain, owner: str, salt: int) -> str:
    """Address of the Agent Wallet the registry creates for `owner` with `salt`."""
    return _safe_address(
        owner,
        salt,
        module=CONTRACTS[chain]["recovery_module"],
        module_data=_ENABLE_MODULE_SELECTOR,
    )
