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

"""Checks of the Agent Wallet that the service registry reports for a service."""

import typing as t

from aea.helpers.logging import setup_logger
from aea_ledger_ethereum import LedgerApi
from autonomy.chain.service import DEFAULT_FALLBACK_HANDLER
from web3 import Web3

from operate.constants import ZERO_ADDRESS
from operate.exceptions import ReplyRefusedError
from operate.ledger.profiles import CONTRACTS
from operate.operate_types import Chain
from operate.utils.gnosis import get_owners
from operate.utils.safe_address import agent_wallet_salt, expected_agent_wallet

logger = setup_logger(name="operate.services.agent_wallet")

MAX_WALLET_INDEXES = 10

_WALLET_CREATED_TOPIC = (
    "0x" + Web3.keccak(text="CreateMultisigWithAgents(uint256,address)").hex()[-64:]
)
_LOG_CHUNK_BLOCKS = 100_000
_MAX_LOG_REQUESTS = 500


class NewAgentWallet(t.NamedTuple):
    """The number a new Agent Wallet is created with, and the address it gets."""

    salt: int
    address: str


def _candidates(
    chain: Chain, agent: str, service_id: int
) -> t.Iterator[NewAgentWallet]:
    for index in range(MAX_WALLET_INDEXES):
        salt = agent_wallet_salt(agent, chain, service_id, index)
        yield NewAgentWallet(salt, expected_agent_wallet(chain, agent, salt))


def new_agent_wallet(
    ledger_api: LedgerApi, chain: Chain, agent: str, service_id: int
) -> NewAgentWallet:
    """First of the service's possible Agent Wallets whose address is free."""
    for wallet in _candidates(chain, agent, service_id):
        if not ledger_api.api.eth.get_code(wallet.address):
            return wallet
    raise RuntimeError(
        f"No free Agent Wallet address for service {service_id} on {chain.value} "
        f"in {MAX_WALLET_INDEXES} indexes."
    )


def check_same_wallet(chain: Chain, reported: str, known: t.Optional[str]) -> None:
    """Refuse a reported Agent Wallet other than the known one, if there is one."""
    if known is None or known == ZERO_ADDRESS:
        return
    if reported.lower() != known.lower():
        raise ReplyRefusedError(
            f"The Agent Wallet on {chain.value} is reported at {reported}, not at {known}."
        )


def check_wallet_owners(
    ledger_api: LedgerApi, chain: Chain, wallet: str, allowed: t.Sequence[t.List[str]]
) -> None:
    """Refuse an Agent Wallet whose owners are none of the allowed sets."""
    owners = {owner.lower() for owner in get_owners(ledger_api=ledger_api, safe=wallet)}
    if owners not in [{owner.lower() for owner in owners_} for owners_ in allowed]:
        raise ReplyRefusedError(
            f"Agent Wallet {wallet} on {chain.value} has unexpected owners: {sorted(owners)}."
        )


def check_unsaved_wallet(  # pylint: disable=too-many-arguments
    ledger_api: LedgerApi,
    chain: Chain,
    service_id: int,
    reported: str,
    agent: str,
    master_safe: str,
) -> None:
    """Refuse an unsaved Agent Wallet unless its address and owner are the service's."""
    known = {wallet.address.lower() for wallet in _candidates(chain, agent, service_id)}
    if reported.lower() not in known and not _has_creation(
        ledger_api, chain, service_id, reported, agent
    ):
        raise ReplyRefusedError(
            f"No creation found for the Agent Wallet {reported} of service "
            f"{service_id} on {chain.value}."
        )
    check_wallet_owners(ledger_api, chain, reported, [[agent], [master_safe]])


def _has_creation(
    ledger_api: LedgerApi, chain: Chain, service_id: int, wallet: str, agent: str
) -> bool:
    """Whether a deployment of the service leads to `wallet`, looking at the newest first."""
    for tx_hash in _deployments(ledger_api, chain, service_id, wallet):
        data = bytes(ledger_api.api.eth.get_transaction(tx_hash)["input"])
        for salt in _salts(data):
            if expected_agent_wallet(chain, agent, salt).lower() == wallet.lower():
                return True
    return False


def _salts(data: bytes) -> t.Iterator[int]:
    """Numbers that follow the fallback handler in a transaction, as in a deployment payload."""
    handler = bytes.fromhex(DEFAULT_FALLBACK_HANDLER[2:]).rjust(32, b"\0")
    start = data.find(handler)
    while start != -1:
        end = start + len(handler)
        yield int.from_bytes(data[end : end + 32], "big")
        start = data.find(handler, start + 1)


def _deployments(
    ledger_api: LedgerApi, chain: Chain, service_id: int, wallet: str
) -> t.Iterator[t.Any]:
    """Hashes of the transactions that deployed the service with `wallet`, newest first."""
    topics = [
        _WALLET_CREATED_TOPIC,
        f"0x{service_id:064x}",
        f"0x{wallet[2:].lower():0>64}",
    ]
    end, size = ledger_api.api.eth.block_number, _LOG_CHUNK_BLOCKS
    for _ in range(_MAX_LOG_REQUESTS):
        if end < 0:
            return
        start = max(0, end - size + 1)
        try:
            logs = ledger_api.api.eth.get_logs(
                {
                    "address": CONTRACTS[chain]["service_registry"],
                    "topics": topics,
                    "fromBlock": hex(start),
                    "toBlock": hex(end),
                }
            )
        except Exception as e:  # pylint: disable=broad-except
            # RPCs limit the block range differently, so go on with a smaller one.
            if size == 1:
                raise
            logger.debug(f"No logs of {size} blocks on {chain.value}: {e!r}")
            size //= 2
            continue
        for log in reversed(logs):
            yield log["transactionHash"]
        end = start - 1
    raise ReplyRefusedError(
        f"The search for the creation of the Agent Wallet {wallet} of service "
        f"{service_id} on {chain.value} stopped at block {end}, "
        f"after {_MAX_LOG_REQUESTS} requests."
    )
