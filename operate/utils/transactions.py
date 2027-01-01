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

"""The one confirm step of every transaction, and the record of what a money action sent."""

import typing as t
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum

from aea.helpers.logging import setup_logger
from autonomy.chain.exceptions import ChainTimeoutError, TxNotConfirmedError
from autonomy.chain.tx import TxSettler

from operate.constants import ZERO_ADDRESS
from operate.exceptions import TransactionReverted
from operate.operate_types import Chain, to_checksum_if_address

logger = setup_logger(name="operate.utils.transactions")


class Transfer(t.NamedTuple):
    """A single transfer instruction; ``asset == ZERO_ADDRESS`` is native."""

    to: str
    asset: str
    amount: int


class SentTransaction(t.NamedTuple):
    """A transaction that was sent and is not known to have reverted."""

    tx_hash: str
    amounts: t.Dict[str, int]
    confirmed: bool


class TransferOutcome(str, Enum):
    """What is known about a money action."""

    SENT = "sent"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"


class TransferLog:
    """What a money action has to move, and every transaction it sent."""

    def __init__(self) -> None:
        """Initialize an empty log."""
        self._due: t.Dict[t.Tuple[str, str], int] = {}
        self._destinations: t.Set[str] = set()
        self._fee_payers: t.Set[t.Tuple[str, str]] = set()
        self._sent: t.Dict[str, t.List[SentTransaction]] = {}

    def expect(
        self, chain: Chain, transfer: Transfer, payer: t.Optional[str] = None
    ) -> None:
        """Add a due transfer. Fees that ``payer`` burns lower the native amount due."""
        key = (chain.value, to_checksum_if_address(transfer.asset))
        self._due[key] = self._due.get(key, 0) + int(transfer.amount)
        self._destinations.add(transfer.to.lower())
        if payer is not None:
            self._fee_payers.add((chain.value, payer.lower()))

    def lower_due(self, chain: Chain, amount: int) -> None:
        """Lower the native amount due by what can't be moved, such as fees."""
        key = (chain.value, ZERO_ADDRESS)
        if key in self._due:
            self._due[key] = max(0, self._due[key] - amount)

    def raise_due(self, chain: Chain, token: str, amount: int) -> None:
        """Raise the amount due of a listed token by what arrived to be moved with it."""
        key = (chain.value, to_checksum_if_address(token))
        if key in self._due:
            self._due[key] += amount

    def add(self, chain: Chain, tx_hash: str, transfers: t.Iterable[Transfer]) -> None:
        """Record a transaction that may be out there."""
        amounts: t.Dict[str, int] = {}
        for to, asset, amount in transfers:
            if to.lower() in self._destinations:
                token = to_checksum_if_address(asset)
                amounts[token] = amounts.get(token, 0) + int(amount)
        self._sent.setdefault(chain.value, []).append(
            SentTransaction(tx_hash=tx_hash, amounts=amounts, confirmed=False)
        )

    def confirm(self, chain: Chain, tx_hash: str) -> None:
        """Mark a transaction as mined and successful."""
        self._sent[chain.value] = [
            tx._replace(confirmed=True) if tx.tx_hash == tx_hash else tx
            for tx in self._sent[chain.value]
        ]

    def drop(self, chain: Chain, tx_hash: str) -> None:
        """Forget a transaction that reverted."""
        self._sent[chain.value] = [
            tx for tx in self._sent[chain.value] if tx.tx_hash != tx_hash
        ]

    def pay_fee(self, chain: Chain, payer: str, fee: int) -> None:
        """Lower the native amount due if it comes from the account that paid a fee."""
        if (chain.value, payer.lower()) in self._fee_payers:
            self.lower_due(chain, fee)

    @property
    def sent_any(self) -> bool:
        """Whether any transaction may have moved something."""
        return any(self._sent.values())

    def outcome(self, failed: bool) -> TransferOutcome:
        """Say what is known, given whether the action ended with an error."""
        if not failed and all(
            self._moved(chain, token) >= amount
            for (chain, token), amount in self._due.items()
        ):
            return TransferOutcome.SENT
        return TransferOutcome.UNKNOWN if self.sent_any else TransferOutcome.NOT_SENT

    def transfers(self) -> t.List[t.Dict[str, t.Optional[str]]]:
        """One entry per chain and token that was due, with its transaction if it moved in full."""
        return [
            {"chain": chain, "token": token, "tx_hash": self._hash(chain, token)}
            for chain, token in self._due
        ]

    def _moved(self, chain: str, token: str) -> int:
        return sum(tx.amounts.get(token, 0) for tx in self._sent.get(chain, []))

    def _hash(self, chain: str, token: str) -> t.Optional[str]:
        moved = [tx for tx in self._sent.get(chain, []) if tx.amounts.get(token, 0) > 0]
        if not moved or self._moved(chain, token) < self._due[(chain, token)]:
            return None
        return max(moved, key=lambda tx: tx.amounts[token]).tx_hash


_current_log: ContextVar[t.Optional[TransferLog]] = ContextVar(
    "transfer_log", default=None
)


@contextmanager
def record_transfers(log: TransferLog) -> t.Iterator[TransferLog]:
    """Record every transaction sent in this block, in this thread, in ``log``."""
    token = _current_log.set(log)
    try:
        yield log
    finally:
        _current_log.reset(token)


def current_transfer_log() -> TransferLog:
    """The log of the running money action, or one that nobody reads."""
    return _current_log.get() or TransferLog()


def fee_of(receipt: t.Any) -> int:
    """The fee of a mined transaction, with the L1 part that OP-stack chains add."""
    price = receipt.get("effectiveGasPrice") or receipt.get("gasPrice") or 0
    l1_fee = receipt.get("l1Fee") or 0
    if isinstance(l1_fee, str):
        l1_fee = int(l1_fee, 16)
    return int(receipt["gasUsed"]) * int(price) + int(l1_fee)


def confirm(
    settler: TxSettler, chain: Chain, transfers: t.Iterable[Transfer] = ()
) -> TxSettler:
    """Wait for a sent transaction; raise ``TxNotConfirmedError`` if it may still land, ``TransactionReverted`` if it reverted."""
    tx_hash = t.cast(str, settler.tx_hash)
    log = current_transfer_log()
    log.add(chain, tx_hash, transfers)
    try:
        settled = settler.settle()
    except TxNotConfirmedError:
        raise
    except ChainTimeoutError as e:
        raise TxNotConfirmedError(str(e), tx_hash=tx_hash) from e

    receipt = settled.tx_receipt
    if receipt is not None:
        try:
            log.pay_fee(chain, settler.crypto.address, fee_of(receipt))
        except (KeyError, TypeError, ValueError) as e:
            logger.warning(
                f"Could not read the fee of {tx_hash} on {chain.value}, so the "
                f"native amount due still includes it: {e!r}"
            )
    if receipt is not None and receipt.get("status") == 0:
        log.drop(chain, tx_hash)
        raise TransactionReverted(
            f"Transaction {tx_hash} reverted on-chain.", tx_hash=tx_hash
        )
    log.confirm(chain, tx_hash)
    return settled
