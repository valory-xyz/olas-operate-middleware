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
"""Tests for operate.services.agent_wallet."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest

from operate.constants import ZERO_ADDRESS
from operate.exceptions import ReplyRefusedError
from operate.ledger.profiles import (
    CONTRACTS,
    SERVICE_MANAGERS,
    SERVICE_REGISTRY_START_BLOCKS,
)
from operate.operate_types import Chain
from operate.services import agent_wallet
from operate.services.agent_wallet import (
    MAX_WALLET_INDEXES,
    check_same_wallet,
    check_unsaved_wallet,
    new_agent_wallet,
)
from operate.utils.safe_address import (
    agent_wallet_payload,
    agent_wallet_salt,
    expected_agent_wallet,
)

_CHAIN = Chain.GNOSIS
#: First topic of a `CreateMultisigWithAgents` log on Gnosis.
_CREATED_TOPIC = "0x2d53f895cd5faf3cddba94a25c2ced2105885b5b37450ff430ffa3cbdf332c74"
_AGENT = "0x1111111111111111111111111111111111111111"
_OTHER_AGENT = "0x2222222222222222222222222222222222222222"
_MASTER_SAFE = "0x3333333333333333333333333333333333333333"
_SERVICE_ID = 7
#: A number that isn't one of those Pearl works out.
_OLD_NUMBER = 1_700_000_000
_OLD_WALLET = expected_agent_wallet(_CHAIN, _AGENT, _OLD_NUMBER)


def _wallet_at(index: int) -> str:
    salt = agent_wallet_salt(_AGENT, _CHAIN, _SERVICE_ID, index)
    return expected_agent_wallet(_CHAIN, _AGENT, salt)


def _ledger_api_with_code_at(taken: t.Collection[str]) -> MagicMock:
    ledger_api = MagicMock()
    ledger_api.api.eth.get_code.side_effect = lambda address: (
        b"\x01" if address in taken else b""
    )
    return ledger_api


def test_address_is_that_of_a_wallet_on_chain() -> None:
    """The address equals the one the registry gave a wallet with this owner and number."""
    owner = "0x1A4399257A38B54347873E823d51becd9EcBcA9a"
    wallet = "0x2d69F2A48cE9Cf547a832a10EadA6c2F2728BfC3"
    assert expected_agent_wallet(Chain.GNOSIS, owner, 1798708952) == wallet
    # Another chain has another recovery module, which is part of the address.
    assert expected_agent_wallet(Chain.BASE, owner, 1798708952) != wallet


@pytest.mark.parametrize(
    ("chain", "service_id", "index", "number"),
    [
        (
            Chain.GNOSIS,
            7,
            0,
            64348626080348069763154476616348096393831132677535138197882751442028605290937,
        ),
        (
            Chain.BASE,
            7,
            0,
            62370045802813645642909234424501587616375340163055384537456404875466710908729,
        ),
        (
            Chain.GNOSIS,
            8,
            0,
            2254689122974497290984645998923996745718182887401809836465841868467571415811,
        ),
        (
            Chain.GNOSIS,
            7,
            1,
            83708422831522764442054471339573225149219461085380729206679491826685572413604,
        ),
    ],
)
def test_number_does_not_change(
    chain: Chain, service_id: int, index: int, number: int
) -> None:
    """The number comes from the owner, chain, service and index."""
    owner = "0x1A4399257A38B54347873E823d51becd9EcBcA9a"
    assert agent_wallet_salt(owner, chain, service_id, index) == number


@pytest.mark.parametrize("taken", [0, 1, MAX_WALLET_INDEXES - 1])
def test_agent_wallet_uses_next_index(taken: int) -> None:
    """The first index whose address has no contract is used."""
    ledger_api = _ledger_api_with_code_at({_wallet_at(i) for i in range(taken)})

    wallet = new_agent_wallet(ledger_api, _CHAIN, _AGENT, _SERVICE_ID)

    assert wallet.address == _wallet_at(taken)
    assert wallet.salt == agent_wallet_salt(_AGENT, _CHAIN, _SERVICE_ID, taken)


def test_agent_wallet_index_limit() -> None:
    """With all addresses taken, the search fails."""
    ledger_api = _ledger_api_with_code_at({_wallet_at(i) for i in range(10)})

    with pytest.raises(RuntimeError, match="No free Agent Wallet address"):
        new_agent_wallet(ledger_api, _CHAIN, _AGENT, _SERVICE_ID)

    assert ledger_api.api.eth.get_code.call_count == 10


def test_saved_wallet_is_compared_in_any_case() -> None:
    """Only another address is refused, and only if one is saved."""
    check_same_wallet(_CHAIN, _OLD_WALLET.lower(), _OLD_WALLET)
    check_same_wallet(_CHAIN, _OLD_WALLET, None)
    check_same_wallet(_CHAIN, _OLD_WALLET, ZERO_ADDRESS)
    with pytest.raises(ReplyRefusedError):
        check_same_wallet(_CHAIN, _wallet_at(0), _OLD_WALLET)


def _deployment(number: int) -> bytes:
    """Transaction data with a deployment payload at an odd offset, as in a batch."""
    return b"\xab" * 101 + bytes.fromhex(agent_wallet_payload(number)[2:]) + b"\xcd" * 9


class _FakeLogs:
    """An RPC with one log per given block, which limits the block range of a request."""

    def __init__(
        self, inputs: t.Dict[int, bytes], head: int = 250_000, max_range: int = 100_000
    ) -> None:
        self.inputs = inputs
        self.max_range = max_range
        self.requests: t.List[t.Dict[str, t.Any]] = []
        self.eth = MagicMock(block_number=head)
        self.eth.get_logs.side_effect = self._get_logs
        self.eth.get_transaction.side_effect = lambda block: {"input": inputs[block]}

    def _get_logs(self, request: t.Dict[str, t.Any]) -> t.List[t.Dict[str, t.Any]]:
        self.requests.append(request)
        assert request["topics"][0] == _CREATED_TOPIC
        start, end = int(request["fromBlock"], 16), int(request["toBlock"], 16)
        if end - start + 1 > self.max_range:
            raise ValueError("range too large")
        return [
            {"transactionHash": block}
            for block in sorted(self.inputs)
            if start <= block <= end
        ]


def _check(
    logs: _FakeLogs,
    reported: str = _OLD_WALLET,
    owners: t.Sequence[str] = (_AGENT,),
    first_block: int = 0,
) -> None:

    def _owners(ledger_api: t.Any, safe: str) -> t.List[str]:
        return list(owners) if safe == reported else [_OTHER_AGENT]

    with (
        patch.object(agent_wallet, "get_owners", side_effect=_owners),
        patch.dict(SERVICE_REGISTRY_START_BLOCKS, {_CHAIN: first_block}),
    ):
        check_unsaved_wallet(
            ledger_api=MagicMock(api=logs),
            chain=_CHAIN,
            service_id=_SERVICE_ID,
            reported=reported,
            agent=_AGENT,
            master_safe=_MASTER_SAFE,
        )


@pytest.mark.parametrize(
    ("inputs", "accepted"),
    [
        ({240_000: _deployment(_OLD_NUMBER)}, True),
        ({5: _deployment(_OLD_NUMBER)}, True),
        # A later deployment that reuses the wallet doesn't carry its number.
        ({10: _deployment(_OLD_NUMBER), 200_000: b"\x01\x02"}, True),
        ({10: _deployment(3) + _deployment(_OLD_NUMBER)}, True),
        ({10: _deployment(3)}, False),
        ({10: b""}, False),
        ({}, False),
    ],
    ids=[
        "recent",
        "oldest-blocks",
        "reused-later",
        "second-in-batch",
        "other-number",
        "no-number",
        "no-creation",
    ],
)
def test_unsaved_agent_wallet_from_creation(
    inputs: t.Dict[int, bytes], accepted: bool
) -> None:
    """An unsaved Agent Wallet is accepted if its creation leads to its address."""
    if accepted:
        _check(_FakeLogs(inputs))
        return
    with pytest.raises(ReplyRefusedError, match="No creation found"):
        _check(_FakeLogs(inputs))


def test_unsaved_agent_wallet_of_another_agent_is_refused() -> None:
    """The creation has to lead to the address with this agent as the owner."""
    other = expected_agent_wallet(_CHAIN, _OTHER_AGENT, _OLD_NUMBER)
    with pytest.raises(ReplyRefusedError, match="No creation found"):
        _check(_FakeLogs({10: _deployment(_OLD_NUMBER)}), reported=other)


def test_unsaved_agent_wallet_at_a_known_address_needs_no_search() -> None:
    """An Agent Wallet at one of the possible addresses is recognised without its creation."""
    logs = _FakeLogs({})
    _check(logs, reported=_wallet_at(3).lower())
    assert not logs.requests


@pytest.mark.parametrize(
    ("owners", "accepted"),
    [
        ([_AGENT.lower()], True),
        ([_MASTER_SAFE], True),
        ([_AGENT, _MASTER_SAFE], False),
        ([_OTHER_AGENT], False),
        ([], False),
    ],
)
def test_unsaved_agent_wallet_owners(owners: t.List[str], accepted: bool) -> None:
    """Its owner is the agent or, after a termination, the Master Safe."""
    if accepted:
        _check(_FakeLogs({}), reported=_wallet_at(0), owners=owners)
        return
    with pytest.raises(ReplyRefusedError, match="unexpected owners"):
        _check(_FakeLogs({}), reported=_wallet_at(0), owners=owners)


def test_creation_search_asks_for_the_wallet_of_the_service() -> None:
    """The search looks at the registry's logs for this service and wallet only."""
    logs = _FakeLogs({5: _deployment(_OLD_NUMBER)})
    _check(logs)
    request = logs.requests[0]
    assert request["address"] == CONTRACTS[_CHAIN]["service_registry"]
    assert request["topics"][1:] == [
        f"0x{_SERVICE_ID:064x}",
        "0x" + "0" * 24 + _OLD_WALLET[2:].lower(),
    ]


def test_creation_search_ends_at_the_first_block_of_the_registry() -> None:
    """Blocks from before the registry aren't searched."""
    logs = _FakeLogs({5: _deployment(_OLD_NUMBER)}, head=60_000)
    with pytest.raises(ReplyRefusedError, match="No creation found"):
        _check(logs, first_block=6)
    assert [request["fromBlock"] for request in logs.requests] == [hex(6)]


def test_creation_search_reports_an_rpc_that_gives_no_logs() -> None:
    """An RPC that refuses even one block fails the check with its own error."""
    with patch("operate.utils.event_logs.time.sleep"):
        with pytest.raises(RuntimeError, match="range too large"):
            _check(_FakeLogs({}, max_range=0))


def test_creation_search_covers_every_chain_and_is_logged() -> None:
    """No chain is searched from its first block, and the log names what is searched."""
    assert set(SERVICE_REGISTRY_START_BLOCKS) == set(SERVICE_MANAGERS)

    with patch.object(agent_wallet, "logger") as logger:
        _check(_FakeLogs({200_000: _deployment(_OLD_NUMBER)}), first_block=1_000)

    message = logger.info.call_args.args[0]
    for part in (_OLD_WALLET, str(_SERVICE_ID), _CHAIN.value, "1000-250000"):
        assert part in message
