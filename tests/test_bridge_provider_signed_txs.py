#!/usr/bin/env python3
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

"""Tests for the signed transactions a provider stores, sends again and looks up."""

import json
import typing as t
from unittest.mock import MagicMock, patch

import pytest
from aea_ledger_ethereum import EthereumCrypto
from web3 import Web3
from web3.datastructures import AttributeDict
from web3.exceptions import TransactionNotFound, Web3RPCError

from operate.bridge.providers.provider import (
    ExecutionData,
    FailureState,
    NONCE_SETTLED_BLOCKS,
    Provider,
    ProviderRequest,
    ProviderRequestStatus,
    QuoteData,
    SignedTx,
)
from operate.constants import ZERO_ADDRESS
from operate.exceptions import InsufficientFundsException

MODULE = "operate.bridge.providers.provider"
CRYPTO = EthereumCrypto()
APPROVE = "approve-0"
DEPOSIT = "deposit-0"


class FakeChain:
    """One account's view of a chain: what was sent, and what got mined."""

    def __init__(self) -> None:
        """Start empty, mining everything that is sent."""
        self.sent: t.List[str] = []
        self.receipts: t.Dict[str, int] = {}
        self.nonce = 0
        self.block_number = 100
        self.mines: t.List[t.Optional[int]] = []
        self.send_errors: t.List[t.Optional[Exception]] = []
        self.read_error: t.Optional[Exception] = None
        self.last_nonce_block = 0
        self.after_read: t.Optional[t.Callable[[], None]] = None

    def mine(self, tx_hash: str, status: int = 1) -> None:
        """Mine a transaction."""
        self.receipts[tx_hash] = status
        self.nonce += 1

    def _was_read(self) -> None:
        after_read, self.after_read = self.after_read, None
        if after_read is not None:
            after_read()

    # eth API

    def send_raw_transaction(self, raw: t.Any) -> None:
        """Take a transaction, and mine it unless told otherwise."""
        error = self.send_errors.pop(0) if self.send_errors else None
        self.sent.append(Web3.to_hex(raw))
        if error is not None:
            raise error
        status = self.mines.pop(0) if self.mines else 1
        if status is not None:
            self.mine(Web3.to_hex(Web3.keccak(raw)), status)

    def get_transaction_receipt(self, tx_hash: str) -> AttributeDict:
        """Receipt of a mined transaction."""
        if self.read_error is not None:
            raise self.read_error
        if tx_hash not in self.receipts:
            self._was_read()
            raise TransactionNotFound(tx_hash)
        return AttributeDict({"status": self.receipts[tx_hash], "blockNumber": 1})

    def get_transaction(self, tx_hash: str) -> AttributeDict:
        """Only mined transactions are known."""
        return self.get_transaction_receipt(tx_hash)

    def get_transaction_count(self, _: str, block: t.Optional[int] = None) -> int:
        """Next nonce at a block, or now."""
        is_earlier = block is not None and block < self.last_nonce_block
        nonce = self.nonce - is_earlier
        self._was_read()
        return nonce

    def get_balance(self, *_: t.Any) -> int:
        """Nothing."""
        return 0


class _Provider(Provider):
    """A provider whose request needs the given transactions."""

    labels: t.Tuple[str, ...] = (DEPOSIT,)
    tx_fields: t.Dict[str, int] = {"maxFeePerGas": 10, "maxPriorityFeePerGas": 1}

    def quote(self, provider_request: ProviderRequest) -> None:
        """Not used."""

    def _get_txs(
        self, provider_request: ProviderRequest, *args: t.Any, **kwargs: t.Any
    ) -> t.List[t.Tuple[str, t.Dict]]:
        return [
            (
                label,
                {
                    "to": CRYPTO.address,
                    "value": index,
                    "data": "0x",
                    "gas": 21_000,
                    "chainId": 100,
                    **self.tx_fields,
                },
            )
            for index, label in enumerate(self.labels)
        ]

    def _update_execution_status(self, provider_request: ProviderRequest) -> None:
        """Not used."""

    def _get_explorer_link(self, provider_request: ProviderRequest) -> t.Optional[str]:
        return None


@pytest.fixture(name="chain")
def chain_fixture() -> t.Iterator[FakeChain]:
    """A chain that every ledger api reads from and sends to."""
    chain = FakeChain()
    ledger_api = MagicMock()
    ledger_api.api.eth = chain
    ledger_api.try_get_gas_pricing.return_value = None
    ledger_api.update_with_gas_estimate.side_effect = lambda tx: tx
    ledger_api.send_signed_transaction.side_effect = (
        lambda tx_signed, raise_on_try: chain.send_raw_transaction(
            Web3.to_bytes(hexstr=tx_signed["raw_transaction"])
        )
    )
    with (
        patch(f"{MODULE}.get_default_ledger_api", return_value=ledger_api),
        patch(f"{MODULE}.ON_CHAIN_INTERACT_TIMEOUT", 0.01),
        patch(f"{MODULE}.ON_CHAIN_INTERACT_SLEEP", 0.001),
    ):
        yield chain


def _provider(*labels: str) -> _Provider:
    wallet_manager = MagicMock()
    wallet_manager.load.return_value.crypto = CRYPTO
    provider = _Provider(wallet_manager, "test", MagicMock())
    provider.labels = labels or (DEPOSIT,)
    return provider


def _request() -> ProviderRequest:
    side = {"chain": "gnosis", "address": CRYPTO.address, "token": ZERO_ADDRESS}
    return ProviderRequest(
        params={"from": side, "to": {**side, "amount": 1}},
        provider_id="test",
        id="r-1",
        status=ProviderRequestStatus.QUOTE_DONE,
        quote_data=QuoteData(60, 0, None, 0, {}),
        execution_data=None,
    )


def _execution(request: ProviderRequest) -> ExecutionData:
    assert request.execution_data is not None
    return request.execution_data


def _resume(provider: Provider, request: ProviderRequest) -> None:
    """What a Retry does with a request it can resume."""
    assert provider.failure_state(request) == FailureState.RESUMABLE
    request.status = ProviderRequestStatus.QUOTE_DONE
    provider.execute(request)


def _unconfirmed(chain: FakeChain, provider: Provider) -> ProviderRequest:
    """A request whose last transaction was sent and then got lost."""
    request = _request()
    chain.mines = [1] * (len(provider._get_txs(request)) - 1) + [None]
    provider.execute(request)
    assert request.status == ProviderRequestStatus.EXECUTION_PENDING
    request.status = ProviderRequestStatus.EXECUTION_FAILED
    return request


def test_each_transaction_is_stored_before_it_is_sent(chain: FakeChain) -> None:
    """The callback sees the signed transaction while it is still unsent."""
    request = _request()
    seen = []

    def _on_signed() -> None:
        signed = _execution(request).signed_txs
        seen.append(([tx.label for tx in signed], len(chain.sent)))
        assert _execution(request).from_tx_hash == signed[-1].tx_hash

    _provider(APPROVE, DEPOSIT).execute(request, _on_signed)

    assert seen == [([APPROVE], 0), ([APPROVE, DEPOSIT], 1)]
    assert [tx.raw_transaction for tx in _execution(request).signed_txs] == chain.sent
    assert request.status == ProviderRequestStatus.EXECUTION_PENDING


def test_failed_store_prevents_the_send(chain: FakeChain) -> None:
    """A transaction that could not be stored is not sent."""
    request = _request()

    _provider().execute(request, MagicMock(side_effect=OSError("disk full")))

    assert not chain.sent
    assert request.status == ProviderRequestStatus.EXECUTION_FAILED
    assert _execution(request).from_tx_hash is None
    assert "disk full" in str(_execution(request).message)


def test_raw_transactions_stay_out_of_replies_and_logs(chain: FakeChain) -> None:
    """Only the stored file holds the raw transaction."""
    provider = _provider()
    request = _request()
    provider.execute(request)
    raw = chain.sent[0]

    assert raw in json.dumps(request.json)
    assert raw not in json.dumps(provider.status_json(request))
    assert raw not in repr(request)
    assert raw not in str(t.cast(MagicMock, provider.logger).mock_calls)


def test_execution_data_round_trips_and_loads_an_older_file(chain: FakeChain) -> None:
    """The stored transactions survive a reload; an older file has none."""
    request = _request()
    _provider().execute(request)
    stored = json.loads(json.dumps(_execution(request).json))
    assert len(stored["signed_txs"]) == 1
    assert ExecutionData.from_json(stored) == request.execution_data

    del stored["signed_txs"], stored["tx_count"]
    older = ExecutionData.from_json(stored)
    assert older.signed_txs == []
    assert older.tx_count is None


def test_reverted_transaction_is_a_failure_and_keeps_its_hash(
    chain: FakeChain,
) -> None:
    """A revert ends the request; nothing can be delivered any more."""
    provider = _provider(APPROVE, DEPOSIT)
    request = _request()
    chain.mines = [0]
    provider.execute(request)

    assert len(chain.sent) == 1
    assert request.status == ProviderRequestStatus.EXECUTION_FAILED
    assert _execution(request).from_tx_hash == _execution(request).signed_txs[0].tx_hash
    assert provider.failure_state(request) == FailureState.FINAL


def test_refused_transaction_leaves_nothing_to_look_up(chain: FakeChain) -> None:
    """A clear refusal of the first transaction means a new quote is safe."""
    provider = _provider()
    request = _request()
    chain.send_errors = [Web3RPCError("insufficient funds for gas * price + value")]
    with pytest.raises(InsufficientFundsException):
        provider.execute(request)

    assert _execution(request).signed_txs == []
    assert _execution(request).from_tx_hash is None
    assert "error_code" in (_execution(request).provider_data or {})
    assert provider.failure_state(request) == FailureState.FINAL


def test_refusal_after_a_sent_transaction_is_not_insufficient_funds(
    chain: FakeChain,
) -> None:
    """Once the approval went out, its hash is kept and only the deposit is left."""
    provider = _provider(APPROVE, DEPOSIT)
    request = _request()
    chain.send_errors = [
        None,
        Web3RPCError("insufficient funds for gas * price + value"),
    ]
    provider.execute(request)

    assert request.status == ProviderRequestStatus.EXECUTION_FAILED
    assert _execution(request).provider_data is None
    assert [tx.label for tx in _execution(request).signed_txs] == [APPROVE]
    assert _execution(request).from_tx_hash == _execution(request).signed_txs[0].tx_hash

    # Nothing was paid, so the deposit gets a new quote.
    assert provider.failure_state(request) == FailureState.FINAL


@pytest.mark.parametrize("labels", [(DEPOSIT,), (APPROVE, DEPOSIT)])
def test_missing_transaction_is_sent_again_unchanged(
    chain: FakeChain, labels: t.Tuple[str, ...]
) -> None:
    """Only the transaction that is missing goes out again, byte for byte."""
    provider = _provider(*labels)
    request = _unconfirmed(chain, provider)
    sent = list(chain.sent)

    _resume(provider, request)

    assert chain.sent == [*sent, sent[-1]]
    assert len(_execution(request).signed_txs) == len(labels)
    assert request.status == ProviderRequestStatus.EXECUTION_PENDING
    assert (
        _execution(request).from_tx_hash == _execution(request).signed_txs[-1].tx_hash
    )


def test_missing_approval_gets_a_new_quote(chain: FakeChain) -> None:
    """An approval pays nothing, so the deposit isn't signed from an old quote."""
    provider = _provider(APPROVE, DEPOSIT)
    request = _request()
    chain.mines = [None]
    provider.execute(request)

    assert request.status == ProviderRequestStatus.EXECUTION_FAILED
    assert provider.failure_state(request) == FailureState.FINAL


def test_second_payment_follows_a_resent_first_one(chain: FakeChain) -> None:
    """A payment that got lost is sent again, and the next one after it."""
    provider = _provider("deposit-0", "deposit-1")
    request = _request()
    chain.mines = [None]
    provider.execute(request)
    first = chain.sent[0]

    _resume(provider, request)

    assert chain.sent[:2] == [first, first]
    assert len(chain.sent) == 3


def test_second_payment_that_was_never_signed_is_still_owed(chain: FakeChain) -> None:
    """A new quote would repeat the payment that was mined."""
    provider = _provider("deposit-0", "deposit-1")
    request = _request()
    chain.send_errors = [None, Web3RPCError("insufficient funds for gas")]
    provider.execute(request)

    _resume(provider, request)

    first, refused, second = chain.sent
    assert first not in (refused, second)
    assert request.status == ProviderRequestStatus.EXECUTION_PENDING


def test_any_version_with_an_unused_nonce_may_still_land(chain: FakeChain) -> None:
    """Versions of one transaction can carry different nonces."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    (first,) = _execution(request).signed_txs
    later = SignedTx(first.label, "0x" + "2" * 64, first.nonce + 1, "0x00")
    _execution(request).signed_txs.append(later)
    chain.nonce += 1

    assert provider.failure_state(request) == FailureState.RESUMABLE


@pytest.mark.parametrize(
    ("used_at", "state"),
    [
        (100 - NONCE_SETTLED_BLOCKS + 1, FailureState.RESUMABLE),
        (100 - NONCE_SETTLED_BLOCKS, FailureState.FINAL),
    ],
)
def test_nonce_counts_only_once_it_is_settled(
    chain: FakeChain, used_at: int, state: FailureState
) -> None:
    """A node may know a nonce before another one knows the receipt."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    chain.nonce += 1
    chain.last_nonce_block = used_at

    assert provider.failure_state(request) == state


def test_transaction_mined_during_the_lookup_is_found(chain: FakeChain) -> None:
    """Otherwise its used nonce would pass for a replacement, and be paid again."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    tx_hash = t.cast(str, _execution(request).from_tx_hash)
    chain.after_read = lambda: chain.mine(tx_hash)

    assert provider.failure_state(request) != FailureState.FINAL


def test_transaction_mined_before_the_resend_is_not_sent(chain: FakeChain) -> None:
    """A receipt that appears after the check still prevents the send."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    assert provider.failure_state(request) == FailureState.RESUMABLE
    chain.mine(t.cast(str, _execution(request).from_tx_hash))

    request.status = ProviderRequestStatus.QUOTE_DONE
    provider.execute(request)

    assert len(chain.sent) == 1
    assert request.status == ProviderRequestStatus.EXECUTION_PENDING


def test_refused_resend_keeps_the_transaction(chain: FakeChain) -> None:
    """A refusal may come from one node only, so the stored transaction stays."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    chain.send_errors = [Web3RPCError("nonce too low")]

    _resume(provider, request)

    assert request.status == ProviderRequestStatus.EXECUTION_FAILED
    assert len(_execution(request).signed_txs) == 1
    assert _execution(request).from_tx_hash is not None


@pytest.mark.parametrize("answer", ["already known", "502 bad gateway"])
def test_resend_without_a_clear_refusal_is_waited_for(
    chain: FakeChain, answer: str
) -> None:
    """A node that knows the transaction, or gives no answer, may have taken it."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    chain.send_errors = [Web3RPCError(answer)]

    _resume(provider, request)

    assert request.status == ProviderRequestStatus.EXECUTION_PENDING


def test_mined_request_waits_for_its_delivery(chain: FakeChain) -> None:
    """With everything mined there is nothing to send, and nothing to quote."""
    provider = _provider(APPROVE, DEPOSIT)
    request = _unconfirmed(chain, provider)
    chain.mine(_execution(request).signed_txs[-1].tx_hash)

    assert provider.failure_state(request) == FailureState.UNDELIVERED


@pytest.mark.parametrize(
    "tx_fields", [{"maxFeePerGas": 10, "maxPriorityFeePerGas": 1}, {"gasPrice": 10}]
)
def test_replaced_transaction_can_never_land(
    chain: FakeChain, tx_fields: t.Dict[str, int]
) -> None:
    """A used nonce without a receipt means another transaction took it."""
    provider = _provider()
    provider.tx_fields = tx_fields
    chain.nonce = 7
    request = _unconfirmed(chain, provider)
    assert provider.failure_state(request) == FailureState.RESUMABLE

    chain.nonce = 8

    assert provider.failure_state(request) == FailureState.FINAL


def test_every_version_of_a_repriced_transaction_is_looked_up(
    chain: FakeChain,
) -> None:
    """Any version may be the one that was mined, and its hash is then used."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    other = _unconfirmed(chain, _provider())
    first, second = _execution(other).signed_txs[0], _execution(request).signed_txs[0]
    first.tx_hash = "0x" + "1" * 64
    _execution(request).signed_txs = [first, second]
    _execution(request).from_tx_hash = second.tx_hash
    assert provider.failure_state(request) == FailureState.RESUMABLE

    chain.mine(first.tx_hash)

    assert provider.failure_state(request) == FailureState.UNDELIVERED
    assert _execution(request).from_tx_hash == first.tx_hash


def test_unreadable_chain_settles_nothing(chain: FakeChain) -> None:
    """A lookup that fails says nothing about the transaction."""
    provider = _provider()
    request = _unconfirmed(chain, provider)
    chain.read_error = ConnectionError("rpc down")

    assert provider.failure_state(request) == FailureState.UNREADABLE
