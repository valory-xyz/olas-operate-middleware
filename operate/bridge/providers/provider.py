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
from dataclasses import dataclass

from aea.crypto.base import LedgerApi
from autonomy.chain.tx import TxSettler
from web3 import Web3
from web3.exceptions import TimeExhausted, TransactionNotFound

from operate.constants import (
    BRIDGE_GAS_ESTIMATE_MULTIPLIER,
    ON_CHAIN_INTERACT_RETRIES,
    ON_CHAIN_INTERACT_SLEEP,
    ON_CHAIN_INTERACT_TIMEOUT,
    ZERO_ADDRESS,
)
from operate.exceptions import InsufficientFundsException, ReplyRefusedError
from operate.ledger import (
    get_default_ledger_api,
    update_tx_with_gas_pricing,
)
from operate.operate_types import Chain, ChainAmounts
from operate.resource import LocalResource
from operate.serialization import BigInt
from operate.utils import same_address
from operate.utils.gas import wrap_gas_spike_as_insufficient_funds
from operate.wallet.master import MasterWalletManager

DEFAULT_MAX_QUOTE_RETRIES = 3
BRIDGE_TX_HARD_TIMEOUT_SECONDS = 1200
# Status only: failure_is_final still blocks a resend while the receipt is unreadable
BRIDGE_TX_UNREADABLE_TIMEOUT_SECONDS = 6 * 3600
PROVIDER_REQUEST_PREFIX = "r-"
MESSAGE_QUOTE_ZERO = "Zero-amount quote requested."
MESSAGE_QUOTE_FAILED = "Quote failed."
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
class ExecutionData(LocalResource):
    """ExecutionData"""

    elapsed_time: float
    message: t.Optional[str]
    timestamp: int
    from_tx_hash: t.Optional[str]
    to_tx_hash: t.Optional[str]
    provider_data: t.Optional[t.Dict]  # Provider-specific data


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
    # Most of the `from` token shown to the user, without network fees.
    max_from_amount: t.Optional[BigInt] = None


def require(condition: bool, reason: str) -> None:
    """Refuse a reply for `reason` unless the condition holds."""
    if not condition:
        raise ReplyRefusedError(reason)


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
        - _quote
        - _update_execution_status
        - _get_txs
        - saved_amount
        - _get_explorer_link

    Those that use an outside reply also extend _check_reply.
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

    def quote(
        self, provider_request: ProviderRequest, shown_to_user: bool = False
    ) -> None:
        """Quote the request, within what the user was shown unless this quote is shown too."""
        self._check_quotable(provider_request)
        limit = (
            provider_request.max_from_amount
            if shown_to_user
            else self.shown_limit(provider_request)
        )
        provider_request.max_from_amount = None if shown_to_user else limit
        start = time.time()
        try:
            self._quote(provider_request)
            if (
                provider_request.status == ProviderRequestStatus.QUOTE_DONE
                and not self.is_zero(provider_request)
            ):
                txs = self._matching_txs(provider_request)
                spent = self._from_amount(provider_request, txs)
                limit = BigInt(max(int(limit or 0), spent))
        except ReplyRefusedError:  # logged where it is raised
            provider_request.quote_data = self._failed_quote_data(
                start, MESSAGE_QUOTE_FAILED
            )
            provider_request.status = ProviderRequestStatus.QUOTE_FAILED
        except RuntimeError as e:
            self.logger.error(
                f"[PROVIDER] Failed to build txs for request "
                f"{provider_request.id}: {e}",
                exc_info=True,
            )
            provider_request.quote_data = self._failed_quote_data(
                start, f"{MESSAGE_REQUIREMENTS_QUOTE_FAILED} {e}"
            )
            provider_request.status = ProviderRequestStatus.QUOTE_FAILED
        finally:
            provider_request.max_from_amount = limit

    def shown_limit(self, provider_request: ProviderRequest) -> t.Optional[BigInt]:
        """Most of the `from` token shown to the user, by default that of the saved quote."""
        if provider_request.max_from_amount is not None:
            return provider_request.max_from_amount
        if (
            provider_request.quote_data is None
            or provider_request.status == ProviderRequestStatus.QUOTE_FAILED
            or self.is_zero(provider_request)
        ):
            return None
        saved = self.saved_amount(provider_request)
        return None if saved is None else BigInt(saved)

    def _is_unseen(self, provider_request: ProviderRequest) -> bool:
        """Whether the request was quoted, but no amount of it was shown to the user."""
        return (
            provider_request.status
            in (ProviderRequestStatus.QUOTE_DONE, ProviderRequestStatus.QUOTE_FAILED)
            and not self.is_zero(provider_request)
            and self.shown_limit(provider_request) is None
        )

    def fail_unseen(self, provider_request: ProviderRequest) -> bool:
        """Mark a request as failed if the amount shown for it isn't known."""
        if not self._is_unseen(provider_request):
            return False
        self.logger.warning(
            f"[PROVIDER] Request {provider_request.id} "
            f"({provider_request.provider_id}) isn't quoted again: "
            "the amount shown for it isn't known."
        )
        if provider_request.status != ProviderRequestStatus.QUOTE_FAILED:
            provider_request.status = ProviderRequestStatus.QUOTE_FAILED
            if provider_request.quote_data is not None:
                provider_request.quote_data.message = MESSAGE_QUOTE_FAILED
        return True

    @staticmethod
    def is_zero(provider_request: ProviderRequest) -> bool:
        """Whether the request moves nothing, so there is no quote to check."""
        quote_data = provider_request.quote_data
        return provider_request.params["to"]["amount"] == 0 or (
            quote_data is not None and quote_data.message == MESSAGE_QUOTE_ZERO
        )

    @abstractmethod
    def saved_amount(self, provider_request: ProviderRequest) -> t.Optional[int]:
        """Amount of the `from` token the saved quote spends, read without an RPC; None if it has none."""
        raise NotImplementedError()

    @abstractmethod
    def _quote(self, provider_request: ProviderRequest) -> None:
        """Update the request with the provider's quote."""
        raise NotImplementedError()

    def _from_amount(
        self, provider_request: ProviderRequest, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> int:
        """Amount of the `from` token the transactions spend, without network fees."""
        from_token = provider_request.params["from"]["token"]
        if from_token == ZERO_ADDRESS:
            return sum(int(tx.get("value", 0)) for _, tx in txs)

        # A bridge service either takes an approved amount or is sent it.
        total = 0
        for _, tx in txs:
            if not same_address(tx.get("to", ""), from_token):
                continue
            data = tx.get("data", "").lower()
            try:
                if data.startswith(ERC20_APPROVE_SELECTOR):
                    total += int(data[-64:], 16)
                elif data.startswith(ERC20_TRANSFER_SELECTOR):
                    total += int(data[10 + 64 : 10 + 64 + 64], 16)
            except Exception as e:
                raise RuntimeError("Malformed ERC20 transaction.") from e
        return total

    def _check_reply(
        self, provider_request: ProviderRequest, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> None:
        """Raise ReplyRefusedError unless the quote and its transactions match the request."""
        limit = provider_request.max_from_amount
        # The user is shown this quote, or an unknown amount was shown.
        if limit is None:
            return
        spent = self._from_amount(provider_request, txs)
        require(spent <= int(limit), f"it spends {spent}, more than the {limit} shown")

    def _matching_txs(
        self, provider_request: ProviderRequest
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Transactions of the quote, once they are known to match the request."""
        try:
            txs = self._get_txs(provider_request)
        except RuntimeError:  # has its own message
            raise
        except Exception as e:  # pylint: disable=broad-except
            raise self._refusal(provider_request, e) from e
        if self.is_zero(provider_request):
            return txs
        try:
            self._check_reply(provider_request, txs)
        except Exception as e:  # pylint: disable=broad-except
            raise self._refusal(provider_request, e) from e
        return txs

    def _refusal(
        self, provider_request: ProviderRequest, error: Exception
    ) -> ReplyRefusedError:
        """Log why a quote is refused; any other error means it could not be read."""
        refused = isinstance(error, ReplyRefusedError)
        reason = str(error) if refused else f"unreadable: {error!r}"
        self.logger.error(
            f"[PROVIDER] Refused the quote of {self._quote_source(provider_request)} "
            f"for {provider_request.id}: {reason}",
            exc_info=None if refused else error,
        )
        return ReplyRefusedError(reason)

    def _quote_source(self, provider_request: ProviderRequest) -> str:
        """Who gave the quote, for the log."""
        return provider_request.provider_id

    @abstractmethod
    def _get_txs(
        self, provider_request: ProviderRequest, *args: t.Any, **kwargs: t.Any
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Get the sorted list of transactions to execute the quote."""
        raise NotImplementedError()

    def get_txs(
        self, provider_request: ProviderRequest
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Sorted transactions for a sender other than ``execute``; refused if they don't match the request."""
        self._validate(provider_request)
        return self._matching_txs(provider_request)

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
            # as a per-request quote failure rather than crashing the whole
            # bridge_refill_requirements call.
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
            result[from_chain][from_address][from_token] = BigInt(
                self._from_amount(provider_request, txs)
            )

        return result

    def execute(self, provider_request: ProviderRequest) -> None:
        """Execute the request."""
        self.logger.info(f"[PROVIDER] Executing request {provider_request.id}.")

        self._validate(provider_request)

        if provider_request.status in (ProviderRequestStatus.QUOTE_FAILED,):
            self.logger.info(f"[PROVIDER] {MESSAGE_EXECUTION_FAILED_QUOTE_FAILED}.")
            self._fail_unsent(provider_request, MESSAGE_EXECUTION_FAILED_QUOTE_FAILED)
            return

        self._check_executable(provider_request)
        txs = self._txs_to_send(provider_request)
        if txs is None:
            return

        if not txs:
            self.logger.info(
                f"[PROVIDER] {MESSAGE_EXECUTION_SKIPPED} ({provider_request.status=})"
            )
            provider_request.execution_data = ExecutionData(
                elapsed_time=0,
                message=f"{MESSAGE_EXECUTION_SKIPPED} ({provider_request.status=})",
                timestamp=int(time.time()),
                from_tx_hash=None,
                to_tx_hash=None,
                provider_data=None,
            )
            provider_request.status = ProviderRequestStatus.EXECUTION_DONE
            return

        reason = self._precheck(  # pylint: disable=assignment-from-none
            provider_request, txs
        )
        if reason is not None:
            self._fail_unsent(provider_request, f"{MESSAGE_EXECUTION_FAILED} {reason}")
            return

        unsettled_tx_hash: t.Optional[str] = None
        try:
            self.logger.info(
                f"[PROVIDER] Executing transactions in request {provider_request.id}."
            )
            timestamp = time.time()
            chain = Chain(provider_request.params["from"]["chain"])
            from_address = provider_request.params["from"]["address"]
            wallet = self.wallet_manager.load(chain.ledger_type)
            from_ledger_api = self._from_ledger_api(provider_request)

            for index, (tx_label, tx) in enumerate(txs):
                self.logger.info(f"[PROVIDER] Executing transaction {tx_label}.")
                with wrap_gas_spike_as_insufficient_funds(
                    chain.value,
                    f"bridge transaction {tx_label}",
                    ledger_api=from_ledger_api,
                    signer_address=wallet.crypto.address,
                ):
                    tx_settler = TxSettler(
                        ledger_api=from_ledger_api,
                        crypto=wallet.crypto,
                        chain_type=chain,
                        timeout=ON_CHAIN_INTERACT_TIMEOUT,
                        retries=ON_CHAIN_INTERACT_RETRIES,
                        sleep=ON_CHAIN_INTERACT_SLEEP,
                        tx_builder=lambda: {
                            **tx,  # noqa: B023 # pylint: disable=cell-var-from-loop
                            "nonce": from_ledger_api.api.eth.get_transaction_count(
                                from_address
                            ),
                        },
                        gas_estimate_multiplier=BRIDGE_GAS_ESTIMATE_MULTIPLIER,
                    ).transact()

                    try:
                        tx_settler.settle()
                        self.logger.info(f"[PROVIDER] Transaction {tx_label} settled.")
                    except TimeExhausted as e:
                        if index < len(txs) - 1:
                            unsettled_tx_hash = tx_settler.tx_hash
                            raise
                        self.logger.warning(
                            f"[PROVIDER] Transaction {tx_label} settlement timed out: {e}."
                        )

            provider_request.execution_data = ExecutionData(
                elapsed_time=time.time() - timestamp,
                message=None,
                timestamp=int(timestamp),
                from_tx_hash=tx_settler.tx_hash,
                to_tx_hash=None,
                provider_data=None,
            )
            provider_request.status = ProviderRequestStatus.EXECUTION_PENDING
            self.logger.info(
                f"[PROVIDER] Finished executing request {provider_request.id}."
            )

        except InsufficientFundsException as e:
            self.logger.error(f"[PROVIDER] Insufficient gas executing request: {e}")
            provider_request.execution_data = ExecutionData(
                elapsed_time=time.time() - timestamp,
                message=f"{MESSAGE_EXECUTION_FAILED} {str(e)}",
                timestamp=int(time.time()),
                from_tx_hash=None,
                to_tx_hash=None,
                provider_data=e.to_error_fields(),
            )
            provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
            raise

        except Exception as e:  # pylint: disable=broad-except
            self.logger.error(f"[PROVIDER] Error executing request: {e}")
            provider_request.execution_data = ExecutionData(
                elapsed_time=time.time() - timestamp,
                message=f"{MESSAGE_EXECUTION_FAILED} {str(e)}",
                timestamp=int(time.time()),
                from_tx_hash=unsettled_tx_hash,
                to_tx_hash=None,
                provider_data=None,
            )
            provider_request.status = ProviderRequestStatus.EXECUTION_FAILED

    def _txs_to_send(
        self, provider_request: ProviderRequest
    ) -> t.Optional[t.List[t.Tuple[str, t.Dict]]]:
        """Transactions of the quote, or None if that failed the request."""
        try:
            return self._matching_txs(provider_request)
        except ReplyRefusedError:  # logged where it is raised
            self._fail_unsent(provider_request, MESSAGE_EXECUTION_FAILED_QUOTE_FAILED)
        except RuntimeError as e:
            self.logger.error(
                f"[PROVIDER] Failed to build txs for request "
                f"{provider_request.id}: {e}",
                exc_info=True,
            )
            self._fail_unsent(provider_request, f"{MESSAGE_EXECUTION_FAILED} {e}")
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
        if provider_request.execution_data:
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

    def failure_is_final(self, provider_request: ProviderRequest) -> bool:
        """Whether a failed request certainly delivered nothing, so resending it is safe.

        A failed mark can come from a status timeout, and a deposit that mined
        may still be delivered after one: only the provider's own terminal
        status or an origin transaction that never succeeded settles it.
        """
        execution_data = provider_request.execution_data
        if not execution_data or not execution_data.from_tx_hash:
            return True
        if self._reported_terminal_failure(provider_request):
            return True
        try:
            receipt = self._from_ledger_api(
                provider_request
            ).api.eth.get_transaction_receipt(execution_data.from_tx_hash)
        except TransactionNotFound:
            return True
        except Exception as e:  # pylint: disable=broad-except
            self.logger.warning(
                f"[PROVIDER] Cannot read receipt of {execution_data.from_tx_hash}: {e}"
            )
            return False
        return receipt["status"] != 1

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
