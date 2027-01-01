#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024 Valory AG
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
"""Provider."""

import copy
import enum
import logging
import time
import typing as t
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import rlp
from aea.crypto.base import LedgerApi
from autonomy.chain.exceptions import TxNotConfirmedError
from autonomy.chain.tx import TxSettler, already_known, is_refusal
from hexbytes import HexBytes
from web3 import Web3
from web3.exceptions import TransactionNotFound

from operate.constants import (
    BRIDGE_GAS_ESTIMATE_MULTIPLIER,
    ON_CHAIN_INTERACT_RETRIES,
    ON_CHAIN_INTERACT_SLEEP,
    ON_CHAIN_INTERACT_TIMEOUT,
    ZERO_ADDRESS,
)
from operate.exceptions import InsufficientFundsException
from operate.ledger import (
    get_default_ledger_api,
    update_tx_with_gas_pricing,
)
from operate.operate_types import Chain, ChainAmounts
from operate.resource import LocalResource
from operate.serialization import BigInt
from operate.utils.gas import wrap_gas_spike_as_insufficient_funds
from operate.utils.transactions import confirm
from operate.wallet.master import MasterWalletManager

DEFAULT_MAX_QUOTE_RETRIES = 3
BRIDGE_TX_HARD_TIMEOUT_SECONDS = 1200
# Status only: failure_state still blocks a resend while the receipt is unreadable
BRIDGE_TX_UNREADABLE_TIMEOUT_SECONDS = 6 * 3600
PROVIDER_REQUEST_PREFIX = "r-"
# Nonces are compared this many blocks back, so a node that lags behind the one
# that answered cannot make a mined transaction look replaced.
NONCE_SETTLED_BLOCKS = 5
MESSAGE_QUOTE_ZERO = "Zero-amount quote requested."
MESSAGE_EXECUTION_SKIPPED = "Execution skipped."
MESSAGE_EXECUTION_FAILED = "Execution failed:"
MESSAGE_EXECUTION_FAILED_ETA = f"{MESSAGE_EXECUTION_FAILED} ETA exceeded."
MESSAGE_EXECUTION_FAILED_QUOTE_FAILED = f"{MESSAGE_EXECUTION_FAILED} quote failed."
MESSAGE_EXECUTION_FAILED_REVERTED = f"{MESSAGE_EXECUTION_FAILED} transaction reverted."
MESSAGE_EXECUTION_FAILED_SETTLEMENT = (
    f"{MESSAGE_EXECUTION_FAILED} transaction settlement failed."
)
MESSAGE_REQUIREMENTS_QUOTE_FAILED = "Cannot compute requirements for failed quote."

# ERC-20 function selectors (first 4 bytes of the Keccak-256 hash of the function signature)
ERC20_APPROVE_SELECTOR = "0x095ea7b3"
ERC20_TRANSFER_SELECTOR = "0xa9059cbb"


@dataclass
class QuoteData(LocalResource):
    """QuoteData"""

    eta: t.Optional[int]
    elapsed_time: float
    message: t.Optional[str]
    timestamp: int
    provider_data: t.Optional[t.Dict]  # Provider-specific data


@dataclass
class SignedTx(LocalResource):
    """A transaction as signed, stored before it is sent."""

    label: str
    tx_hash: str
    raw_transaction: str = field(repr=False)


@dataclass
class ExecutionData(LocalResource):  # pylint: disable=too-many-instance-attributes
    """ExecutionData"""

    elapsed_time: float
    message: t.Optional[str]
    timestamp: int
    from_tx_hash: t.Optional[str]
    to_tx_hash: t.Optional[str]
    provider_data: t.Optional[t.Dict]  # Provider-specific data
    # In signing order; a repriced transaction has one entry per version.
    signed_txs: t.List[SignedTx] = field(default_factory=list)
    # How many transactions the request needs.
    tx_count: t.Optional[int] = None

    @classmethod
    def from_json(cls, obj: t.Dict) -> "ExecutionData":
        """Load, defaulting the transactions an older file does not carry."""
        return t.cast(ExecutionData, super().from_json({"signed_txs": [], **obj}))

    def versions_by_label(self) -> t.Dict[str, t.List[SignedTx]]:
        """The signed versions of each transaction, in sending order."""
        versions: t.Dict[str, t.List[SignedTx]] = {}
        for signed_tx in self.signed_txs:
            versions.setdefault(signed_tx.label, []).append(signed_tx)
        return versions


class FailureState(str, enum.Enum):
    """What the chain and the provider know about a failed request."""

    FINAL = "final"  # it can never deliver
    RESUMABLE = (
        "resumable"  # a stored transaction is missing, or the next was never signed
    )
    MISSING = "missing"  # no receipt, and nothing stored to send again
    UNDELIVERED = "undelivered"  # mined, and may still be delivered
    UNREADABLE = "unreadable"


class ProviderRequestStatus(str, enum.Enum):
    """ProviderRequestStatus"""

    CREATED = "CREATED"
    QUOTE_DONE = "QUOTE_DONE"
    QUOTE_FAILED = "QUOTE_FAILED"
    EXECUTION_PENDING = "EXECUTION_PENDING"
    EXECUTION_DONE = "EXECUTION_DONE"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    EXECUTION_UNKNOWN = "EXECUTION_UNKNOWN"

    def __str__(self) -> str:
        """__str__"""
        return self.value


@dataclass
class ProviderRequest(LocalResource):
    """ProviderRequest"""

    params: t.Dict
    provider_id: str
    id: str
    status: ProviderRequestStatus
    quote_data: t.Optional[QuoteData]
    execution_data: t.Optional[ExecutionData]
    fallback_provider_ids: t.Optional[t.List[str]] = None


def _nonce_of(signed_tx: SignedTx) -> int:
    raw = HexBytes(signed_tx.raw_transaction)
    is_typed = raw[0] < 0x80  # typed transactions start with (chain id, nonce)
    fields = rlp.decode(bytes(raw[1:] if is_typed else raw))
    return int.from_bytes(fields[1 if is_typed else 0], "big")


class Provider(ABC):
    """(Abstract) Provider.

    Expected usage:
        params = {...}

        1. request = provider.create_request(params)
        2. provider.quote(request)
        3. provider.requirements(request)
        4. provider.execute(request)
        5. provider.status_json(request)

    Derived classes must implement the following methods:
        - description
        - quote
        - _update_execution_status
        - _get_txs
        - _get_explorer_link
    """

    def __init__(
        self,
        wallet_manager: MasterWalletManager,
        provider_id: str,
        logger: logging.Logger,
    ) -> None:
        """Initialize the provider."""
        self.wallet_manager = wallet_manager
        self.provider_id = provider_id
        self.logger = logger

    def description(self) -> str:
        """Get a human-readable description of the provider."""
        return self.__class__.__name__

    def _validate(self, provider_request: ProviderRequest) -> None:
        """Validate that the request was created by this provider."""
        if provider_request.provider_id != self.provider_id:
            raise ValueError(
                f"Request provider id {provider_request.provider_id} does not match the provider id {self.provider_id}"
            )

    def can_handle_request(self, params: t.Dict) -> bool:
        """Returns 'true' if the provider can handle a request for 'params'."""

        if "from" not in params or "to" not in params:
            self.logger.error(
                "[PROVIDER] Invalid input: All requests must contain exactly one 'from' and one 'to' sender."
            )
            return False

        from_ = params["from"]
        to = params["to"]

        if (
            not isinstance(from_, t.Dict)
            or "chain" not in from_
            or "address" not in from_
            or "token" not in from_
        ):
            self.logger.error(
                "[PROVIDER] Invalid input: 'from' must contain 'chain', 'address', and 'token'."
            )
            return False

        if (
            not isinstance(to, t.Dict)
            or "chain" not in to
            or "address" not in to
            or "token" not in to
            or "amount" not in to
        ):
            self.logger.error(
                "[PROVIDER] Invalid input: 'to' must contain 'chain', 'address', 'token', and 'amount'."
            )
            return False

        return True

    def create_request(
        self,
        params: t.Dict,
        fallback_provider_ids: t.Optional[t.List[str]] = None,
    ) -> ProviderRequest:
        """Create a request."""

        if not self.can_handle_request(params):
            raise ValueError("Invalid input: Cannot process request.")

        w3 = Web3()
        params = copy.deepcopy(params)
        params["from"]["address"] = w3.to_checksum_address(params["from"]["address"])
        params["from"]["token"] = w3.to_checksum_address(params["from"]["token"])
        params["to"]["address"] = w3.to_checksum_address(params["to"]["address"])
        params["to"]["token"] = w3.to_checksum_address(params["to"]["token"])
        params["to"]["amount"] = int(params["to"]["amount"])

        return ProviderRequest(
            params=params,
            provider_id=self.provider_id,
            id=f"{PROVIDER_REQUEST_PREFIX}{uuid.uuid4()}",
            quote_data=None,
            execution_data=None,
            status=ProviderRequestStatus.CREATED,
            fallback_provider_ids=fallback_provider_ids,
        )

    def min_output(self, provider_request: ProviderRequest) -> int:
        """Least amount of the `to` token a quoted request delivers."""
        return int(provider_request.params["to"]["amount"])

    def _from_ledger_api(self, provider_request: ProviderRequest) -> LedgerApi:
        """Get the from ledger api."""
        from_chain = provider_request.params["from"]["chain"]
        return get_default_ledger_api(Chain(from_chain))

    def _to_ledger_api(self, provider_request: ProviderRequest) -> LedgerApi:
        """Get the from ledger api."""
        to_chain = provider_request.params["to"]["chain"]
        return get_default_ledger_api(Chain(to_chain))

    def _check_quotable(self, provider_request: ProviderRequest) -> None:
        """Raise unless the request can be (re-)quoted."""
        self._validate(provider_request)
        if provider_request.status not in (
            ProviderRequestStatus.CREATED,
            ProviderRequestStatus.QUOTE_DONE,
            ProviderRequestStatus.QUOTE_FAILED,
        ):
            raise RuntimeError(
                f"Cannot quote request {provider_request.id} with status {provider_request.status}."
            )
        if provider_request.execution_data:
            raise RuntimeError(
                f"Cannot quote request {provider_request.id}: execution already present."
            )

    @staticmethod
    def _set_zero_quote(provider_request: ProviderRequest) -> None:
        provider_request.quote_data = QuoteData(
            eta=0,
            elapsed_time=0,
            message=MESSAGE_QUOTE_ZERO,
            provider_data=None,
            timestamp=int(time.time()),
        )
        provider_request.status = ProviderRequestStatus.QUOTE_DONE

    @staticmethod
    def _failed_quote_data(
        start: float, message: str, provider_data: t.Optional[t.Dict] = None
    ) -> QuoteData:
        return QuoteData(
            eta=None,
            elapsed_time=time.time() - start,
            message=message,
            provider_data=provider_data,
            timestamp=int(time.time()),
        )

    @staticmethod
    def _begin_status_update(
        provider_request: ProviderRequest,
    ) -> t.Optional[t.Tuple[ExecutionData, str]]:
        """Execution data and tx hash of a request awaiting its outcome; marks a hashless one failed."""
        if provider_request.status not in (
            ProviderRequestStatus.EXECUTION_PENDING,
            ProviderRequestStatus.EXECUTION_UNKNOWN,
        ):
            return None
        execution_data = provider_request.execution_data
        if not execution_data:
            raise RuntimeError(
                f"Cannot update request {provider_request.id}: execution data not present."
            )
        if not execution_data.from_tx_hash:
            execution_data.message = (
                f"{MESSAGE_EXECUTION_FAILED} missing transaction hash."
            )
            provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
            return None
        return execution_data, execution_data.from_tx_hash

    @abstractmethod
    def quote(self, provider_request: ProviderRequest) -> None:
        """Update the request with the quote."""
        raise NotImplementedError()

    @abstractmethod
    def _get_txs(
        self, provider_request: ProviderRequest, *args: t.Any, **kwargs: t.Any
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Get the sorted list of transactions to execute the quote."""
        raise NotImplementedError()

    def get_txs(
        self, provider_request: ProviderRequest
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Get the sorted list of transactions to execute the quote.

        Public so an external sender (e.g. a gas-abstracted UserOperation)
        can batch them instead of sending each through ``execute``.
        """
        self._validate(provider_request)
        return self._get_txs(provider_request)

    def record_external_execution(
        self, provider_request: ProviderRequest, from_tx_hash: str
    ) -> None:
        """Mark a request as executed by a sender other than ``execute``.

        Status tracking and the explorer link then work exactly as after
        ``execute``.
        """
        self._validate(provider_request)
        if provider_request.status != ProviderRequestStatus.QUOTE_DONE:
            raise RuntimeError(
                f"Cannot record execution for request {provider_request.id} with status {provider_request.status}."
            )
        provider_request.execution_data = ExecutionData(
            elapsed_time=0,
            message=None,
            timestamp=int(time.time()),
            from_tx_hash=from_tx_hash,
            to_tx_hash=None,
            provider_data=None,
        )
        provider_request.status = ProviderRequestStatus.EXECUTION_PENDING

    def requirements(  # pylint: disable=too-many-locals
        self, provider_request: ProviderRequest
    ) -> ChainAmounts:
        """Gets the requirements to execute the quote, with updated gas estimation."""
        self.logger.info(f"[PROVIDER] Requirements for request {provider_request.id}.")

        self._validate(provider_request)

        from_chain = provider_request.params["from"]["chain"]
        from_address = provider_request.params["from"]["address"]
        from_token = provider_request.params["from"]["token"]
        from_ledger_api = self._from_ledger_api(provider_request)

        try:
            txs = self._get_txs(provider_request)
        except RuntimeError as e:
            # A stored quote can become un-buildable between quote() and
            # requirements() — e.g., persisted provider_data missing fields,
            # an API contract change, or an SDK version skew. Surface this
            # as a per-request quote failure.
            self.logger.error(
                f"[PROVIDER] Failed to build txs for request "
                f"{provider_request.id}: {e}",
                exc_info=True,
            )
            provider_request.status = ProviderRequestStatus.QUOTE_FAILED
            if provider_request.quote_data is not None:
                provider_request.quote_data.message = (
                    f"{MESSAGE_REQUIREMENTS_QUOTE_FAILED} {e}"
                )
            return ChainAmounts(
                {
                    from_chain: {
                        from_address: {
                            ZERO_ADDRESS: BigInt(0),
                            from_token: BigInt(0),
                        }
                    }
                }
            )

        if not txs:
            return ChainAmounts(
                {
                    from_chain: {
                        from_address: {
                            ZERO_ADDRESS: BigInt(0),
                            from_token: BigInt(0),
                        }
                    }
                }
            )

        total_native = BigInt(0)
        total_gas_fees = BigInt(0)
        total_token = BigInt(0)

        for tx_label, tx in txs:
            self.logger.debug(
                f"[PROVIDER] Processing transaction {tx_label} for request {provider_request.id}."
            )
            update_tx_with_gas_pricing(tx, from_ledger_api)
            gas_key = "gasPrice" if "gasPrice" in tx else "maxFeePerGas"
            gas_fees = BigInt(tx.get(gas_key, 0) * tx["gas"])
            tx_value = BigInt(int(tx.get("value", 0)))
            total_gas_fees += gas_fees
            total_native += tx_value + gas_fees

            self.logger.debug(
                f"[PROVIDER] Transaction {gas_key}={tx.get(gas_key, 0)} maxPriorityFeePerGas={tx.get('maxPriorityFeePerGas', -1)} gas={tx['gas']} {gas_fees=} {tx_value=}"
            )
            self.logger.debug(f"[PROVIDER] {from_ledger_api.api.eth.gas_price=}")
            self.logger.debug(
                f"[PROVIDER] {from_ledger_api.api.eth.get_block('latest').baseFeePerGas=}"
            )

            # TODO Move the requirements logic to be implemented by each provider.
            #
            # The following code parses the required ERC20 token amount. The typical case is that the bridge
            # transactions fall into one of these cases:
            #     a. ERC20.approve + Bridge.deposit (bridge-specific tx), or
            #     b. ERC20.transfer
            #
            # Thus, the logic below assumes that there is only either an ERC20.approve OR ERC20.transfer (but not both).
            # However, since the set of transactions is bridge-dependent, this might not always be the case, and
            # is suggested that the requirements() logic be implemented per-provider.
            if tx.get("to", "").lower() == from_token.lower():
                data = tx.get("data", "").lower()
                try:
                    if data.startswith(ERC20_APPROVE_SELECTOR):
                        amount_hex = data[-64:]
                        amount = BigInt(amount_hex, 16)
                        total_token += amount
                    elif data.startswith(ERC20_TRANSFER_SELECTOR):
                        amount_hex = data[10 + 64 : 10 + 64 + 64]
                        amount = BigInt(amount_hex, 16)
                        total_token += amount
                except Exception as e:
                    raise RuntimeError("Malformed ERC20 transaction.") from e

        self.logger.info(
            f"[PROVIDER] Total gas fees for request {provider_request.id}: {total_gas_fees} native units."
        )

        result = ChainAmounts(
            {
                from_chain: {
                    from_address: {
                        ZERO_ADDRESS: total_native,
                    }
                }
            }
        )

        if from_token != ZERO_ADDRESS:
            result[from_chain][from_address][from_token] = total_token

        return result

    def execute(
        self,
        provider_request: ProviderRequest,
        on_signed: t.Optional[t.Callable[[], None]] = None,
    ) -> None:
        """Execute the request, or go on with one whose transactions are partly stored.

        ``on_signed`` is called with every signed transaction already in the
        request and before it is sent; an error it raises prevents the send.
        """
        self.logger.info(f"[PROVIDER] Executing request {provider_request.id}.")

        self._validate(provider_request)

        if provider_request.status in (ProviderRequestStatus.QUOTE_FAILED,):
            self.logger.info(f"[PROVIDER] {MESSAGE_EXECUTION_FAILED_QUOTE_FAILED}.")
            self._fail_unsent(provider_request, MESSAGE_EXECUTION_FAILED_QUOTE_FAILED)
            return

        self._check_executable(provider_request)
        started = time.time()
        execution_data = provider_request.execution_data
        if execution_data is None:
            txs = self._get_txs(provider_request)
            reason = (
                self._precheck(provider_request, txs)  # pylint: disable=E1128
                if txs
                else None
            )
            if reason is not None:
                self._fail_unsent(
                    provider_request, f"{MESSAGE_EXECUTION_FAILED} {reason}"
                )
                return
            execution_data = ExecutionData(
                elapsed_time=0,
                message=None,
                timestamp=int(started),
                from_tx_hash=None,
                to_tx_hash=None,
                provider_data=None,
                tx_count=len(txs),
            )
            provider_request.execution_data = execution_data
        else:
            execution_data.timestamp = int(started)
            stored = execution_data.versions_by_label()
            txs = (
                [(label, {}) for label in stored]
                if len(stored) == execution_data.tx_count
                else self._get_txs(provider_request)
            )

        if not txs:
            message = f"{MESSAGE_EXECUTION_SKIPPED} ({provider_request.status=})"
            self.logger.info(f"[PROVIDER] {message}")
            execution_data.message = message
            provider_request.status = ProviderRequestStatus.EXECUTION_DONE
            return

        try:
            self._send_txs(provider_request, execution_data, txs, on_signed)
        except Exception as e:  # pylint: disable=broad-except
            self.logger.error(f"[PROVIDER] Error executing request: {e}")
            # Once something was sent, the request did not fail for lack of funds.
            unfunded = (
                isinstance(e, InsufficientFundsException)
                and not execution_data.signed_txs
            )
            execution_data.elapsed_time = time.time() - started
            execution_data.message = f"{MESSAGE_EXECUTION_FAILED} {str(e)}"
            execution_data.timestamp = int(time.time())
            provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
            if unfunded:
                execution_data.provider_data = t.cast(
                    InsufficientFundsException, e
                ).to_error_fields()
                raise
            return

        execution_data.elapsed_time = time.time() - started
        execution_data.message = None
        provider_request.status = ProviderRequestStatus.EXECUTION_PENDING
        self.logger.info(
            f"[PROVIDER] Finished executing request {provider_request.id}."
        )

    def _send_txs(
        self,
        provider_request: ProviderRequest,
        execution_data: ExecutionData,
        txs: t.List[t.Tuple[str, t.Dict]],
        on_signed: t.Optional[t.Callable[[], None]],
    ) -> None:
        """Send the transactions in order, each once the one before it succeeded."""
        chain = Chain(provider_request.params["from"]["chain"])
        stored = execution_data.versions_by_label()
        for index, (tx_label, tx) in enumerate(txs):
            self.logger.info(f"[PROVIDER] Executing transaction {tx_label}.")
            settler = (
                self._send_stored(provider_request, stored[tx_label])
                if tx_label in stored
                else self._sign_and_send(
                    provider_request, execution_data, tx_label, tx, on_signed
                )
            )
            execution_data.from_tx_hash = settler.tx_hash
            try:
                confirm(settler, chain)
                self.logger.info(f"[PROVIDER] Transaction {tx_label} settled.")
            except TxNotConfirmedError as e:
                if index < len(txs) - 1:
                    raise
                self.logger.warning(
                    f"[PROVIDER] Transaction {tx_label} is not confirmed yet: {e}"
                )

    def _settler(self, provider_request: ProviderRequest, **kwargs: t.Any) -> TxSettler:
        chain = Chain(provider_request.params["from"]["chain"])
        return TxSettler(
            ledger_api=self._from_ledger_api(provider_request),
            crypto=self.wallet_manager.load(chain.ledger_type).crypto,
            chain_type=chain,
            timeout=ON_CHAIN_INTERACT_TIMEOUT,
            retries=ON_CHAIN_INTERACT_RETRIES,
            sleep=ON_CHAIN_INTERACT_SLEEP,
            gas_estimate_multiplier=BRIDGE_GAS_ESTIMATE_MULTIPLIER,
            **kwargs,
        )

    def _sign_and_send(  # pylint: disable=too-many-arguments
        self,
        provider_request: ProviderRequest,
        execution_data: ExecutionData,
        tx_label: str,
        tx: t.Dict,
        on_signed: t.Optional[t.Callable[[], None]],
    ) -> TxSettler:
        """Store a transaction once it is signed, then send it."""
        from_ = provider_request.params["from"]
        ledger_api = self._from_ledger_api(provider_request)
        earlier = list(execution_data.signed_txs), execution_data.from_tx_hash

        def _store(signed: t.Dict) -> None:
            execution_data.signed_txs.append(
                SignedTx(
                    label=tx_label,
                    tx_hash=signed["hash"],
                    raw_transaction=Web3.to_hex(HexBytes(signed["raw_transaction"])),
                )
            )
            execution_data.from_tx_hash = signed["hash"]
            if on_signed is not None:
                on_signed()

        settler = self._settler(
            provider_request,
            tx_builder=lambda: {
                **tx,
                "nonce": ledger_api.api.eth.get_transaction_count(from_["address"]),
            },
            on_signed=_store,
        )
        try:
            with wrap_gas_spike_as_insufficient_funds(
                from_["chain"],
                f"bridge transaction {tx_label}",
                ledger_api=ledger_api,
                signer_address=settler.crypto.address,
            ):
                return settler.transact()
        except Exception:
            # transact() raises only if nothing was sent: there is nothing to look up.
            execution_data.signed_txs, execution_data.from_tx_hash = earlier
            raise

    def _send_stored(
        self, provider_request: ProviderRequest, versions: t.List[SignedTx]
    ) -> TxSettler:
        """Send a stored transaction again, unless one of its versions was mined."""
        eth = self._from_ledger_api(provider_request).api.eth
        settler = self._settler(provider_request, tx_builder=dict)
        mined = self._mined(eth, versions)
        if mined is not None:
            settler.tx_hash = mined[0]
            return settler
        latest = versions[-1]
        settler.tx_hash = latest.tx_hash
        try:
            eth.send_raw_transaction(HexBytes(latest.raw_transaction))
        except Exception as e:  # pylint: disable=broad-except
            if is_refusal(e) and not already_known(str(e)):
                raise
            self.logger.warning(
                f"[PROVIDER] Transaction {latest.tx_hash} may be sent already: {e}"
            )
        return settler

    @staticmethod
    def _mined(
        eth: t.Any, versions: t.List[SignedTx]
    ) -> t.Optional[t.Tuple[str, bool]]:
        """Hash of the version that was mined, and whether it succeeded."""
        for version in versions:
            try:
                receipt = eth.get_transaction_receipt(version.tx_hash)
            except TransactionNotFound:
                continue
            return version.tx_hash, receipt["status"] == 1
        return None

    @staticmethod
    def _check_executable(provider_request: ProviderRequest) -> None:
        if provider_request.status not in (ProviderRequestStatus.QUOTE_DONE,):
            raise RuntimeError(
                f"Cannot execute request {provider_request.id} with status {provider_request.status}."
            )
        if not provider_request.quote_data:
            raise RuntimeError(
                f"Cannot execute request {provider_request.id}: quote data not present."
            )
        if (
            provider_request.execution_data
            and not provider_request.execution_data.signed_txs
        ):
            raise RuntimeError(
                f"Cannot execute request {provider_request.id}: execution data already present."
            )

    @staticmethod
    def _fail_unsent(provider_request: ProviderRequest, message: str) -> None:
        provider_request.execution_data = ExecutionData(
            elapsed_time=0,
            message=message,
            timestamp=int(time.time()),
            from_tx_hash=None,
            to_tx_hash=None,
            provider_data=None,
        )
        provider_request.status = ProviderRequestStatus.EXECUTION_FAILED

    def _precheck(  # pylint: disable=unused-argument
        self, provider_request: ProviderRequest, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> t.Optional[str]:
        """Why the transactions must not be sent, or None to send them."""
        return None

    @abstractmethod
    def _update_execution_status(self, provider_request: ProviderRequest) -> None:
        """Update the execution status."""
        raise NotImplementedError()

    @abstractmethod
    def _get_explorer_link(self, provider_request: ProviderRequest) -> t.Optional[str]:
        """Get the explorer link for a transaction."""
        raise NotImplementedError()

    def failure_state(self, provider_request: ProviderRequest) -> FailureState:
        """Say whether a failed request may still deliver, and what Retry can do.

        A failed mark can come from a status timeout, and a deposit that mined
        may still be delivered after one: only the provider's own terminal
        status or an origin transaction that can never succeed settles it.
        """
        execution_data = provider_request.execution_data
        if not execution_data or not execution_data.from_tx_hash:
            return FailureState.FINAL
        if self._reported_terminal_failure(provider_request):
            return FailureState.FINAL
        eth = self._from_ledger_api(provider_request).api.eth
        try:
            if execution_data.signed_txs:
                sender = provider_request.params["from"]["address"]
                return self._stored_state(eth, sender, execution_data)
            receipt = eth.get_transaction_receipt(execution_data.from_tx_hash)
        except TransactionNotFound:
            return FailureState.MISSING
        except Exception as e:  # pylint: disable=broad-except
            self.logger.warning(
                f"[PROVIDER] Cannot look up {execution_data.from_tx_hash}: {e}"
            )
            return FailureState.UNREADABLE
        return (
            FailureState.UNDELIVERED if receipt["status"] == 1 else FailureState.FINAL
        )

    def _stored_state(
        self, eth: t.Any, sender: str, execution_data: ExecutionData
    ) -> FailureState:
        # Read before the receipts: a transaction mined in between is then found.
        next_nonce = eth.get_transaction_count(
            sender, max(0, eth.block_number - NONCE_SETTLED_BLOCKS)
        )
        by_label = execution_data.versions_by_label()
        last_hash = execution_data.from_tx_hash
        for versions in by_label.values():
            mined = self._mined(eth, versions)
            if mined is None:
                replaced = all(_nonce_of(v) < next_nonce for v in versions)
                return FailureState.FINAL if replaced else FailureState.RESUMABLE
            last_hash, succeeded = mined
            if not succeeded:
                return FailureState.FINAL
        if len(by_label) != execution_data.tx_count:
            return FailureState.RESUMABLE
        execution_data.from_tx_hash = last_hash
        return FailureState.UNDELIVERED

    def _reported_terminal_failure(  # pylint: disable=unused-argument
        self, provider_request: ProviderRequest
    ) -> bool:
        """Whether the provider itself reported that the request will never be delivered."""
        return False

    def status_json(self, provider_request: ProviderRequest) -> t.Dict:
        """JSON representation of the status."""
        self._validate(provider_request)

        if provider_request.execution_data and provider_request.quote_data:
            self._update_execution_status(provider_request)
            tx_hash = None
            if provider_request.execution_data.from_tx_hash:
                tx_hash = provider_request.execution_data.from_tx_hash

            result: t.Dict[str, t.Any] = {
                "eta": provider_request.quote_data.eta,
                "explorer_link": self._get_explorer_link(provider_request),
                "message": provider_request.execution_data.message,
                "status": provider_request.status.value,
                "tx_hash": tx_hash,
            }
            if provider_request.execution_data.provider_data:
                result.update(provider_request.execution_data.provider_data)
            return result
        if provider_request.quote_data:
            return {
                "eta": provider_request.quote_data.eta,
                "message": provider_request.quote_data.message,
                "status": provider_request.status.value,
            }

        return {"message": None, "status": provider_request.status.value}

    @staticmethod
    def _tx_timestamp(tx_hash: str, ledger_api: LedgerApi) -> int:
        receipt = ledger_api.api.eth.get_transaction_receipt(tx_hash)
        block = ledger_api.api.eth.get_block(receipt.blockNumber)
        return block.timestamp

    def _bridge_tx_likely_failed(self, provider_request: ProviderRequest) -> bool:
        """Whether the source tx reverted, was dropped, or is overdue after mining."""

        execution_data = provider_request.execution_data
        if not execution_data or not execution_data.from_tx_hash:
            return True

        from_tx_hash = execution_data.from_tx_hash
        age_seconds = time.time() - execution_data.timestamp
        eta = provider_request.quote_data.eta if provider_request.quote_data else None

        limit, reason = BRIDGE_TX_HARD_TIMEOUT_SECONDS, "not seen"
        try:
            receipt = self._from_ledger_api(
                provider_request
            ).api.eth.get_transaction_receipt(from_tx_hash)
        except TransactionNotFound:
            receipt = None
        except Exception as e:  # pylint: disable=broad-except
            self.logger.warning(
                f"[PROVIDER] Cannot read receipt of {from_tx_hash}: {e}"
            )
            receipt = None
            limit, reason = BRIDGE_TX_UNREADABLE_TIMEOUT_SECONDS, "receipt unreadable"

        if receipt is not None:
            if receipt["status"] != 1:
                self.logger.warning(
                    f"[PROVIDER] Transaction {from_tx_hash} mined but reverted."
                )
                return True
            # A mined leg may still be delivered, so it only times out well past its ETA
            limit = max(BRIDGE_TX_HARD_TIMEOUT_SECONDS, 2 * (eta or 0))
            reason = "mined but not delivered"

        if age_seconds <= limit:
            return False
        self.logger.warning(
            f"[PROVIDER] Transaction {from_tx_hash} {reason} after {int(age_seconds // 60)} min - likely failed."
        )
        return True
