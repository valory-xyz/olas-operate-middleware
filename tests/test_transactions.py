"""Tests for the confirm step and the record of sent transactions."""

import typing as t
from unittest.mock import MagicMock

import pytest
from autonomy.chain.exceptions import (
    ChainInteractionError,
    ChainTimeoutError,
    TxNotConfirmedError,
)

from operate.constants import ZERO_ADDRESS
from operate.exceptions import InsufficientFundsException, TransactionReverted
from operate.operate_types import Chain
from operate.utils.gas import wrap_gas_spike_as_insufficient_funds
from operate.utils.transactions import (
    Transfer,
    TransferLog,
    TransferOutcome,
    confirm,
    current_transfer_log,
    record_transfers,
)

CHAIN = Chain.GNOSIS
SAFE = "0x" + "a1" * 20
OTHER = "0x" + "b2" * 20
SIGNER = "0x" + "c3" * 20
OLAS = "0xcE11e14225575945b8E6Dc0D4F2dD4C570f79d9f"


def _settler(
    tx_hash: str = "0x1",
    receipt: t.Optional[t.Dict] = None,
    error: t.Optional[Exception] = None,
) -> MagicMock:
    settler = MagicMock(tx_hash=tx_hash, tx_receipt=receipt or {"status": 1})
    settler.crypto.address = SIGNER
    settler.settle.return_value = settler
    settler.settle.side_effect = error
    return settler


def _olas(amount: int, to: str = SAFE) -> Transfer:
    return Transfer(to=to, asset=OLAS, amount=amount)


def _native(amount: int) -> Transfer:
    return Transfer(to=SAFE, asset=ZERO_ADDRESS, amount=amount)


def _rows(log: TransferLog) -> t.List[t.Optional[str]]:
    return [row["tx_hash"] for row in log.transfers()]


def _raise_wrapped(ledger_api: MagicMock, error: Exception) -> None:
    with wrap_gas_spike_as_insufficient_funds("gnosis", "test", ledger_api, SIGNER):
        raise error


def test_mined_transaction_is_sent() -> None:
    """Every due token moved, so each has its hash in checksum spelling."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5)._replace(asset=OLAS.lower()))
    log.expect(CHAIN, _native(3))

    with record_transfers(log):
        settled = confirm(_settler(), CHAIN, [_olas(5), _native(3)])

    assert settled.tx_hash == "0x1"
    assert log.outcome(failed=False) == TransferOutcome.SENT
    assert log.transfers() == [
        {"chain": "gnosis", "token": OLAS, "tx_hash": "0x1"},
        {"chain": "gnosis", "token": ZERO_ADDRESS, "tx_hash": "0x1"},
    ]


def test_nothing_due_is_sent() -> None:
    """An action with nothing to move did all it had to."""
    log = TransferLog()
    assert log.outcome(failed=False) == TransferOutcome.SENT
    assert log.transfers() == []
    assert log.outcome(failed=True) == TransferOutcome.NOT_SENT


def test_due_token_that_was_not_sent() -> None:
    """A dropped transfer is never reported as sent."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))
    assert log.outcome(failed=False) == TransferOutcome.NOT_SENT
    assert _rows(log) == [None]


def test_only_transaction_reverts() -> None:
    """A reverted transaction moved nothing, and leaves no hash."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))

    with record_transfers(log), pytest.raises(TransactionReverted) as exc_info:
        confirm(_settler("0xbad", receipt={"status": 0}), CHAIN, [_olas(5)])

    assert exc_info.value.tx_hash == "0xbad"
    assert log.outcome(failed=True) == TransferOutcome.NOT_SENT
    assert _rows(log) == [None]


def test_revert_after_a_mined_transaction() -> None:
    """The first token keeps its hash."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))
    log.expect(CHAIN, _native(3))

    with record_transfers(log):
        confirm(_settler("0x1"), CHAIN, [_olas(5)])
        with pytest.raises(TransactionReverted):
            confirm(_settler("0x2", receipt={"status": 0}), CHAIN, [_native(3)])

    assert log.outcome(failed=True) == TransferOutcome.UNKNOWN
    assert _rows(log) == ["0x1", None]


@pytest.mark.parametrize(
    "error",
    [
        TxNotConfirmedError("no receipt", tx_hash="0x1"),
        ChainTimeoutError("RPC node not synced with block 7"),
    ],
)
def test_unconfirmed_transaction_keeps_its_hash(error: Exception) -> None:
    """It may have moved the money: unknown, with the hash."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))

    with record_transfers(log), pytest.raises(TxNotConfirmedError) as exc_info:
        confirm(_settler(error=error), CHAIN, [_olas(5)])

    assert exc_info.value.tx_hash == "0x1"
    assert log.outcome(failed=True) == TransferOutcome.UNKNOWN
    assert _rows(log) == ["0x1"]


@pytest.mark.parametrize(("parts", "expected"), [((3, 7), "0xb"), ((7, 3), "0xa")])
def test_hash_of_the_larger_part(parts: t.Tuple[int, int], expected: str) -> None:
    """A token sent in two transactions links the larger one."""
    log = TransferLog()
    log.expect(CHAIN, _olas(10))
    with record_transfers(log):
        confirm(_settler("0xa"), CHAIN, [_olas(parts[0])])
        assert _rows(log) == [None]
        confirm(_settler("0xb"), CHAIN, [_olas(parts[1])])
    assert _rows(log) == [expected]


def test_transfers_elsewhere_do_not_count() -> None:
    """Gas sent to a signer isn't part of what the user gets, but it was sent."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))
    with record_transfers(log):
        confirm(_settler(), CHAIN, [_olas(5, to=OTHER)])
    assert log.outcome(failed=False) == TransferOutcome.UNKNOWN
    assert _rows(log) == [None]


@pytest.mark.parametrize(
    ("receipt", "fee"),
    [
        ({"gasUsed": 2, "effectiveGasPrice": 10}, 20),
        ({"gasUsed": 2, "gasPrice": 10, "l1Fee": "0x5"}, 25),
        ({"gasUsed": 2, "effectiveGasPrice": 10, "l1Fee": 7}, 27),
        ({}, 0),
    ],
)
def test_fee_of_the_paying_account_lowers_the_native_due(
    receipt: t.Dict, fee: int
) -> None:
    """What the signer burns as gas can't be moved any more."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))
    log.expect(CHAIN, _native(100), payer=SIGNER)
    with record_transfers(log):
        confirm(_settler("0x1", receipt={"status": 1, **receipt}), CHAIN, [_olas(5)])
        confirm(_settler("0x2"), CHAIN, [_native(100 - fee)])
    assert log.outcome(failed=False) == TransferOutcome.SENT
    assert _rows(log) == ["0x1", "0x2"]


def test_fee_of_a_reverted_transaction_lowers_the_native_due() -> None:
    """A revert the action tolerates still burned gas of the emptied account."""
    log = TransferLog()
    log.expect(CHAIN, _native(1000), payer=SIGNER)
    reverted = {"status": 0, "gasUsed": 50, "effectiveGasPrice": 1}

    with record_transfers(log):
        with pytest.raises(TransactionReverted):
            confirm(_settler("0x1", receipt=reverted), CHAIN)
        confirm(_settler("0x2"), CHAIN, [_native(950)])

    assert log.outcome(failed=False) == TransferOutcome.SENT
    assert _rows(log) == ["0x2"]


def test_fee_of_another_account_does_not_lower_the_due() -> None:
    """A native amount that comes from a Safe is due in full."""
    log = TransferLog()
    log.expect(CHAIN, _native(100))
    receipt = {"status": 1, "gasUsed": 1, "effectiveGasPrice": 1}
    with record_transfers(log):
        confirm(_settler(receipt=receipt), CHAIN, [_native(99)])
    assert log.outcome(failed=False) == TransferOutcome.UNKNOWN


def test_lower_due_without_a_native_amount() -> None:
    """Nothing to lower is not an error."""
    log = TransferLog()
    log.lower_due(CHAIN, 5)
    assert log.transfers() == []


def test_log_is_only_current_inside_its_block() -> None:
    """Transactions outside a money action are recorded nowhere."""
    log = TransferLog()
    with record_transfers(log):
        assert current_transfer_log() is log
    confirm(_settler(), CHAIN)
    assert not log.sent_any


@pytest.mark.parametrize(
    "error",
    [
        TxNotConfirmedError("insufficient funds for gas", tx_hash="0x1"),
        TransactionReverted("code -32000", tx_hash="0x1"),
    ],
)
def test_sent_transaction_is_never_called_insufficient_funds(error: Exception) -> None:
    """The gas wrapper leaves errors about a sent transaction alone."""
    ledger_api = MagicMock()
    ledger_api.get_balance.return_value = 10**18
    with pytest.raises(type(error)):
        _raise_wrapped(ledger_api, error)
    with pytest.raises(InsufficientFundsException):
        _raise_wrapped(ledger_api, ChainInteractionError("insufficient funds for gas"))


def test_raised_due_needs_more_to_be_sent() -> None:
    """What arrived to be moved along counts, for listed tokens only."""
    log = TransferLog()
    log.expect(CHAIN, _olas(5))
    log.raise_due(CHAIN, OLAS.lower(), 2)
    log.raise_due(CHAIN, ZERO_ADDRESS, 9)
    log.add(CHAIN, "0x1", [_olas(6)])

    assert _rows(log) == [None]

    log.add(CHAIN, "0x2", [_olas(1)])
    assert _rows(log) == ["0x1"]
