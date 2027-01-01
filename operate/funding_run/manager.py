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

"""Funding run manager.

A funding run turns one deposit of a user-chosen token on a user-chosen chain
into the tokens Pearl needs on the destination chain:

    RECEIVE -> source leg (BRIDGE + NATIVE) -> SWAP per token
            -> SAFE_AND_TRANSFER -> CLEAR_DELEGATION (USDC sources only)

It is a persisted state machine advanced by one background loop. Every
transition is stored before its side effect, and a step with a recorded
UserOp hash, tx hash or Relay requestId is reconciled, never blindly resent.

Price limit and retry: see docs/wallet-and-funding.md.
"""

import asyncio
import copy
import re
import threading
import time
import typing as t
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from logging import Logger
from pathlib import Path

from web3 import Web3
from web3.exceptions import TransactionNotFound

from operate.bridge.bridge_manager import (
    BridgeManager,
    DEFAULT_BUNDLE_VALIDITY_PERIOD,
)
from operate.bridge.providers.provider import (
    FailureState,
    ProviderRequest,
    ProviderRequestStatus,
)
from operate.constants import ZERO_ADDRESS
from operate.exceptions import (
    BackupOwnerChangedError,
    BackupOwnerCheckFailedError,
    BackupOwnerError,
    BackupOwnerInvalidError,
    BackupOwnerNotLinkedError,
)
from operate.funding_run.models import (
    CompletedOnboardRun,
    FUNDING_RUN_PREFIX,
    FundingRun,
    FundingRunMode,
    FundingRunPointer,
    FundingRunStatus,
    FundingRunStep,
    FundingStepKind,
    FundingStepStatus,
    POINTER_VERSION,
)
from operate.ledger import get_default_ledger_api
from operate.ledger.profiles import (
    CLEAR_DELEGATION_GAS_RESERVE,
    DEFAULT_EOA_TOPUPS,
    EXPLORER_URL,
    FUNDING_RUN_BUFFER_BPS,
    FUNDING_RUN_UNROUTABLE,
    FUNDING_SOURCES,
    GAS_ABSTRACTION_USDC_CAP,
    USDC,
    erc20_tokens_excluding_native_face,
    get_asset_decimals,
    get_asset_name,
    get_asset_symbol,
)
from operate.operate_types import Chain, LedgerType
from operate.serialization import BigInt
from operate.services.funding_manager import FundingManager
from operate.validators import SAFE_ID_RE
from operate.wallet.gas_abstraction import (
    Call,
    GasAbstractedSender,
    GasAbstractionError,
    RECEIPT_TIMEOUT,
    UserOperationReverted,
    is_gas_abstracted,
)
from operate.wallet.master import (
    CreateSafeStatus,
    EthereumMasterWallet,
    MasterWalletManager,
)

if t.TYPE_CHECKING:  # pragma: no cover
    from operate.services.manage import ServiceManager  # pylint: disable=unused-import

NATIVE = ZERO_ADDRESS
FUNDING_RUN_ID_RE = re.compile(
    rf"{FUNDING_RUN_PREFIX}[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}"
)
RUN_JOB_INTERVAL = 10
# How long GET /active keeps returning a finished run, so the app can still
# show the success modal after a restart.
RECENT_COMPLETION_WINDOW = 5 * 60
LOCK_TIMEOUT = 30
# Consecutive monitor failures before the run shows QUOTE_FAILED.
MONITOR_FAILURE_LIMIT = 3
# Fixed text: the exception may carry an RPC URL with its API key.
MESSAGE_MONITOR_FAILED = "Unable to check the deposit or refresh the quote."
# User-facing copy: the app shows it as the failure title. The detail is
# only logged.
MESSAGE_QUOTE_FAILED = "Couldn't get a quote"
MESSAGE_TRANSFER_FAILED = "Couldn't finish the transfer"
MESSAGE_SAFE_CREATION_FAILED = "Couldn't create your Pearl Wallet"
# Conservative destination gas budgets for the Safe step, priced at the
# current gas price when quoting.
SAFE_CREATION_GAS = 1_000_000
SAFE_TRANSFER_GAS = 100_000
SLOW_STEP_MIN_SECONDS = 600
CLEAR_DELEGATION_RETRY_SECONDS = 600
MESSAGE_AWAITING_CONFIRMATION = (
    "The transfer was sent but the bridge has not confirmed it yet. "
    "Try again in a few minutes."
)
# Past this, a UserOp that is neither included nor dropped fails the leg, so
# the user can act. Retry re-checks it before replacing it.
USER_OP_RESOLUTION_TIMEOUT = 6 * RECEIPT_TIMEOUT

MESSAGE_PRICE_ABOVE_SHOWN = (
    "The price went up, so Pearl stopped before swapping. Your funds are safe."
)
ERROR_PRICE_ABOVE_SHOWN = "PRICE_ABOVE_SHOWN"
ACCEPTED_AMOUNT_RE = re.compile(r"[0-9]{1,78}")
# A node may show what a step delivered later than the provider reports it.
BALANCE_SYNC_SECONDS = 120

STEP_RECEIVE = "receive"
STEP_BRIDGE = "bridge"
STEP_NATIVE = "native"
STEP_SAFE = "safe"
STEP_CLEAR_DELEGATION = "clear_delegation"
SWAP_STEP_PREFIX = "swap:"
SOURCE_LEG_KINDS = (FundingStepKind.BRIDGE, FundingStepKind.NATIVE)
USER_OP_LANDED = "landed"
USER_OP_PENDING = "pending"
USER_OP_DROPPED = "dropped"
USER_OP_UNKNOWN = "unknown"


class FundingRunError(ValueError):
    """Invalid funding run request (HTTP 400)."""


class FundingRunNotFoundError(KeyError):
    """Unknown funding run id (HTTP 404)."""


class FundingRunConflictError(RuntimeError):
    """The request conflicts with the run's state or another run (HTTP 409)."""


class _QuoteError(RuntimeError):
    """A quote cannot be trusted; the run goes to QUOTE_FAILED."""

    def __init__(self, detail: str, message: str = MESSAGE_QUOTE_FAILED) -> None:
        """Keep the logged detail apart from the user-facing message."""
        super().__init__(detail, message)
        self.detail = detail
        self.message = message


Route = t.Tuple[str, str, str, str]


@dataclass
class _Shown:
    """What the amount shown to the user was made of."""

    buffer: int
    prices: t.Dict[Route, int]


def _route(request: ProviderRequest) -> Route:
    from_, to = request.params["from"], request.params["to"]
    return from_["chain"], from_["token"], to["chain"], to["token"]


def _is_unsent(request: ProviderRequest) -> bool:
    """Whether a request is still to be sent, in full or from a stored transaction on."""
    return (
        request.execution_data is None
        or request.status == ProviderRequestStatus.QUOTE_DONE
    )


def _now() -> int:
    return int(time.time())


def _chain_name(chain: Chain) -> str:
    return chain.value.replace("_", " ").title()


class FundingRunManager:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """Owns the funding run lifecycle."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        path: Path,
        wallet_manager: MasterWalletManager,
        bridge_manager: BridgeManager,
        funding_manager: FundingManager,
        service_manager: t.Callable[[], "ServiceManager"],
        logger: Logger,
        gas_abstracted_sender: t.Optional[
            t.Callable[[EthereumMasterWallet], GasAbstractedSender]
        ] = None,
    ) -> None:
        """Initialize the manager."""
        self.path = path
        self.path.mkdir(parents=True, exist_ok=True)
        self.wallet_manager = wallet_manager
        self.bridge_manager = bridge_manager
        self.funding_manager = funding_manager
        self.service_manager = service_manager
        self.logger = logger
        self._sender_factory = gas_abstracted_sender or (
            lambda wallet: GasAbstractedSender(wallet, logger)
        )
        # Serialises run mutations between API handlers and the background
        # loop. Reads (GET /active) go to disk without it.
        self._lock = threading.RLock()
        self._monitor_failures = 0

    # --- persistence --------------------------------------------------------

    def _pointer(self) -> FundingRunPointer:
        if not FundingRunPointer.exists_at(self.path):
            FundingRunPointer(path=self.path).store()
        pointer = t.cast(FundingRunPointer, FundingRunPointer.load(self.path))
        if pointer.version < POINTER_VERSION:
            pointer = self._backfill_completed_onboard(pointer)
        return pointer

    def _backfill_completed_onboard(
        self, pointer: FundingRunPointer
    ) -> FundingRunPointer:
        """Index the COMPLETED onboard runs finished before the index existed."""
        # A read must not wait out a lock holder's RPC calls; the next
        # _pointer() call made under the lock runs the backfill instead.
        if not self._lock.acquire(  # pylint: disable=consider-using-with
            blocking=False
        ):
            return pointer
        try:
            pointer = t.cast(FundingRunPointer, FundingRunPointer.load(self.path))
            if pointer.version >= POINTER_VERSION:
                return pointer
            latest: t.Dict[str, t.Tuple[int, int]] = {}
            for path in self.path.glob(f"{FUNDING_RUN_PREFIX}*.json"):
                if not FUNDING_RUN_ID_RE.fullmatch(path.stem):
                    continue
                try:
                    run = t.cast(FundingRun, FundingRun.load(path))
                except Exception:  # pylint: disable=broad-except
                    self.logger.exception(f"[FUNDING RUN] Cannot index {path.name}")
                    continue
                if not self._is_completed_onboard(run):
                    continue
                service_config_id = t.cast(str, run.service_config_id)
                order = (run.finished_at or 0, run.created_at)
                if order > latest.get(service_config_id, (-1, -1)):
                    latest[service_config_id] = order
                    pointer.completed_onboard[service_config_id] = run.id
            pointer.version = POINTER_VERSION
            pointer.store()
            return pointer
        finally:
            self._lock.release()

    @staticmethod
    def _is_completed_onboard(run: FundingRun) -> bool:
        return (
            run.status == FundingRunStatus.COMPLETED
            and run.mode == FundingRunMode.ONBOARD
            and run.service_config_id is not None
        )

    def _run_path(self, run_id: str) -> Path:
        return self.path / f"{run_id}.json"

    def load(self, run_id: str) -> FundingRun:
        """Load a run by id."""
        # Ids come from the URL path: only accept ids this manager could mint.
        if not FUNDING_RUN_ID_RE.fullmatch(run_id):
            raise FundingRunNotFoundError(run_id)
        path = self._run_path(run_id)
        if not path.exists():
            raise FundingRunNotFoundError(run_id)
        return t.cast(FundingRun, FundingRun.load(path))

    @staticmethod
    def _store(run: FundingRun) -> None:
        run.store()

    def _set_active(self, run: t.Optional[FundingRun]) -> None:
        pointer = self._pointer()
        pointer.active_run_id = run.id if run else None
        if run:
            pointer.last_run_id = run.id
        pointer.store()

    def _finish(self, run: FundingRun, status: FundingRunStatus) -> None:
        run.status = status
        run.price_stop = None
        run.finished_at = _now()
        self._store(run)
        pointer = self._pointer()
        if pointer.active_run_id == run.id:
            pointer.active_run_id = None
        pointer.last_run_id = run.id
        if self._is_completed_onboard(run):
            pointer.completed_onboard[t.cast(str, run.service_config_id)] = run.id
        pointer.store()
        if status == FundingRunStatus.COMPLETED and self._has_step(
            run, STEP_CLEAR_DELEGATION
        ):
            self._queue_clear(run)

    @staticmethod
    def _safe_and_transfer_step() -> FundingRunStep:
        """The hidden step that creates the Master Safe and sweeps funds into it."""
        return FundingRunStep(
            id=STEP_SAFE,
            kind=FundingStepKind.SAFE_AND_TRANSFER,
            status=FundingStepStatus.PENDING,
            visible=False,
        )

    def _queue_clear(self, run: FundingRun) -> None:
        """Have the background loop clear the run's source-chain delegation."""
        pointer = self._pointer()
        if run.id not in pointer.pending_clear_run_ids:
            pointer.pending_clear_run_ids.append(run.id)
            pointer.store()

    def active_run(self) -> t.Optional[FundingRun]:
        """The single non-terminal run, else a run completed moments ago."""
        pointer = self._pointer()
        if pointer.active_run_id:
            return self.load(pointer.active_run_id)
        if pointer.last_run_id and self._run_path(pointer.last_run_id).exists():
            run = self.load(pointer.last_run_id)
            if (
                run.status == FundingRunStatus.COMPLETED
                and run.finished_at is not None
                and _now() - run.finished_at <= RECENT_COMPLETION_WINDOW
            ):
                return run
        return None

    def completed_onboard_runs(
        self, service_config_ids: t.Sequence[str]
    ) -> t.List[CompletedOnboardRun]:
        """The latest COMPLETED onboard run of each given service that has one."""
        index = self._pointer().completed_onboard
        runs: t.List[CompletedOnboardRun] = []
        for service_config_id in dict.fromkeys(service_config_ids):
            run_id = index.get(service_config_id)
            if run_id is None:
                continue
            try:
                run = self.load(run_id)
            except Exception:  # pylint: disable=broad-except
                self.logger.exception(f"[FUNDING RUN] Cannot load indexed {run_id}")
                continue
            if not self._is_completed_onboard(run) or run.finished_at is None:
                continue
            runs.append(
                CompletedOnboardRun(
                    service_config_id=service_config_id,
                    run_id=run.id,
                    finished_at=run.finished_at,
                )
            )
        return runs

    # --- wallet helpers -----------------------------------------------------

    def _wallet(self) -> EthereumMasterWallet:
        return t.cast(
            EthereumMasterWallet, self.wallet_manager.load(LedgerType.ETHEREUM)
        )

    @staticmethod
    def sources() -> t.Dict[str, t.List[str]]:
        """The v1 source matrix: chain -> accepted tokens."""
        return {chain.value: list(tokens) for chain, tokens in FUNDING_SOURCES.items()}

    # --- create / replace / cancel ------------------------------------------

    def create_run(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        mode: str,
        source_chain: str,
        source_token: str,
        destination_chain: str,
        service_config_id: t.Optional[str] = None,
        deposit_amounts: t.Optional[t.Dict[str, t.Any]] = None,
        backup_owner: t.Optional[str] = None,
    ) -> FundingRun:
        """Create a run, replacing an AWAITING_DEPOSIT/QUOTE_FAILED one."""
        run_mode, source, token, destination = self._validate(
            mode, source_chain, source_token, destination_chain
        )
        if run_mode == FundingRunMode.DEPOSIT and not deposit_amounts:
            raise FundingRunError("'deposit_amounts' is required in deposit mode.")
        if run_mode == FundingRunMode.ONBOARD:
            if not service_config_id:
                raise FundingRunError(
                    "'service_config_id' is required in onboard mode."
                )
            # It is joined into a filesystem path by ServiceManager.
            if not isinstance(service_config_id, str) or not SAFE_ID_RE.fullmatch(
                service_config_id
            ):
                raise FundingRunError("Invalid 'service_config_id'.")
        # Conflicts first, on every path.
        with self._locked():
            self._replaceable_run()
        # A deposit with nothing to add completes without a Safe step.
        creates_safe = destination not in self._wallet().safes and (
            run_mode == FundingRunMode.ONBOARD
            or (
                run_mode == FundingRunMode.DEPOSIT
                and any(self._deposit_targets(destination, deposit_amounts).values())
            )
        )
        if (
            not creates_safe
            and backup_owner is not None
            and not Web3.is_address(backup_owner)
        ):
            raise FundingRunError(f"Invalid backup_owner {backup_owner}.")

        if creates_safe:
            # Resolved unlocked: it reads Safe owners over RPC.
            # Stored resolved, so the Safe step can tell if the linked one changed.
            backup_owner = self._wallet().resolve_new_safe_backup_owner(backup_owner)
        else:
            backup_owner = None

        with self._locked():
            current = self._replaceable_run()
            gross, net, netted = self._targets(
                run_mode, destination, service_config_id, deposit_amounts
            )
            exact_token = self._exact_token(run_mode, source, destination, token, net)
            if token not in FUNDING_SOURCES.get(source, []) and (
                exact_token is None or run_mode == FundingRunMode.SIGNER_GAS
            ):
                raise FundingRunError(
                    f"Unsupported funding source {source_token} on {source_chain}."
                )
            token = exact_token or token
            run = FundingRun(
                path=Path(),
                id=f"{FUNDING_RUN_PREFIX}{uuid.uuid4()}",
                mode=run_mode,
                status=FundingRunStatus.AWAITING_DEPOSIT,
                source_chain=source.value,
                source_token=token,
                destination_chain=destination.value,
                created_at=_now(),
                service_config_id=(
                    service_config_id if run_mode == FundingRunMode.ONBOARD else None
                ),
                backup_owner=backup_owner,
                gross_targets={k: BigInt(v) for k, v in gross.items()},
                net_targets={k: BigInt(v) for k, v in net.items() if v > 0},
                exact=exact_token is not None,
            )
            run.path = self._run_path(run.id)

            if current and current.status in (
                FundingRunStatus.AWAITING_DEPOSIT,
                FundingRunStatus.QUOTE_FAILED,
            ):
                self._finish(current, FundingRunStatus.CANCELLED)

            if not run.net_targets:
                if (
                    run_mode == FundingRunMode.ONBOARD
                    and destination not in self._wallet().safes
                ):
                    # The Master EOA covers onboarding, but the agent cannot
                    # start until the Safe exists and holds the funds.
                    run.steps = [self._safe_and_transfer_step()]
                    run.status = FundingRunStatus.PROCESSING
                    self._store(run)
                    self._set_active(run)
                    return run
                # Nothing is missing: the app says so instead of asking for funds.
                self._finish(run, FundingRunStatus.COMPLETED)
                return run

            run.receive_baseline = self._receive_baseline(run, netted)
            run.prior_received = BigInt(self._received(run))
            self._quote(run)
            self._store(run)
            self._set_active(run)
            self._monitor_failures = 0
            return run

    @staticmethod
    def _validate(
        mode: str, source_chain: str, source_token: str, destination_chain: str
    ) -> t.Tuple[FundingRunMode, Chain, str, Chain]:
        try:
            run_mode = FundingRunMode(mode)
            source = Chain(source_chain)
            destination = Chain(destination_chain)
        except ValueError as e:
            raise FundingRunError(str(e)) from e
        allowed = FUNDING_SOURCES.get(source, [])
        token = next((a for a in allowed if a.lower() == source_token.lower()), None)
        if token is None:
            # Accepted later only if it is the run's single required token.
            if not isinstance(source_token, str) or not Web3.is_address(source_token):
                raise FundingRunError(
                    f"Unsupported funding source {source_token} on {source_chain}."
                )
            token = Web3.to_checksum_address(source_token)
        if destination not in DEFAULT_EOA_TOPUPS:
            raise FundingRunError(f"Unsupported destination chain {destination_chain}.")
        return run_mode, source, token, destination

    def _targets(
        self,
        mode: FundingRunMode,
        destination: Chain,
        service_config_id: t.Optional[str],
        deposit_amounts: t.Optional[t.Dict[str, t.Any]],
    ) -> t.Tuple[t.Dict[str, int], t.Dict[str, int], t.Dict[str, int]]:
        """Gross targets per mode, and the net targets to deliver.

        Also returns, per token, the Master EOA balance already netted.
        """
        if mode == FundingRunMode.ONBOARD:
            service_manager = self.service_manager()
            if not service_manager.exists(service_config_id=service_config_id):
                raise FundingRunError(f"Service {service_config_id} not found.")
            service = service_manager.load(service_config_id=service_config_id)
            if service.home_chain != destination.value:
                raise FundingRunError(
                    f"Onboarding destination must be the service home chain {service.home_chain}."
                )
            # funding_requirements is already net of balances; covered tokens
            # come back as zero entries.
            targets, eoa_used = self.funding_manager.destination_targets(service)
            return targets, targets, eoa_used

        if mode == FundingRunMode.DEPOSIT:
            # Amounts to add: funds already held are never used.
            gross = self._deposit_targets(destination, deposit_amounts)
            return gross, dict(gross), {}

        reserve = int(DEFAULT_EOA_TOPUPS[destination][NATIVE])
        balance = int(self._wallet().get_balance(destination, NATIVE, from_safe=False))
        return (
            {NATIVE: reserve},
            {NATIVE: max(0, reserve - balance)},
            {NATIVE: balance},
        )

    @staticmethod
    def _deposit_targets(
        destination: Chain, deposit_amounts: t.Any
    ) -> t.Dict[str, int]:
        """Validate the user's deposit_amounts into per-token amounts to add."""
        if not isinstance(deposit_amounts, dict):
            raise FundingRunError("'deposit_amounts' must be an object.")
        try:
            gross = {
                Web3.to_checksum_address(token): int(amount)
                for token, amount in deposit_amounts.items()
            }
        except (TypeError, ValueError, OverflowError) as e:
            raise FundingRunError(f"Invalid deposit_amounts: {e}") from e
        if any(amount < 0 for amount in gross.values()):
            raise FundingRunError("deposit_amounts must not be negative.")
        # The Safe step only sweeps these assets into the Master Safe.
        depositable = {NATIVE} | {
            Web3.to_checksum_address(token)
            for token in erc20_tokens_excluding_native_face(destination)
        }
        unsupported = set(gross) - depositable
        if unsupported:
            raise FundingRunError(
                f"Unsupported deposit tokens on {destination.value}: "
                f"{', '.join(sorted(unsupported))}."
            )
        return gross

    def _exact_token(  # pylint: disable=too-many-arguments
        self,
        mode: FundingRunMode,
        source: Chain,
        destination: Chain,
        token: str,
        net: t.Dict[str, int],
    ) -> t.Optional[str]:
        """The single target the deposit already is, if nothing needs converting."""
        targets = [k for k, v in net.items() if v > 0]
        if (
            source != destination
            or len(targets) != 1
            or targets[0].lower() != token.lower()
        ):
            return None
        if mode == FundingRunMode.SIGNER_GAS:
            return targets[0]
        # A native target may include the Master EOA reserve, which must not
        # land in the Safe.
        if targets[0] == NATIVE or source not in self._wallet().safes:
            return None
        return targets[0]

    @staticmethod
    def _deposits_to_safe(run: FundingRun) -> bool:
        """Exact runs deposit straight into the Master Safe, bar signer gas."""
        return bool(run.exact) and run.mode != FundingRunMode.SIGNER_GAS

    def _receive_baseline(
        self, run: FundingRun, netted: t.Dict[str, int]
    ) -> t.Optional[BigInt]:
        """Source-token balance that must not count as received.

        Only same-chain runs need one: "received" is measured on the wallet's
        own balance, part of which was netted against the targets already or,
        in deposit mode, must not pay for the deposit.
        """
        if run.source_chain != run.destination_chain:
            return None
        source = Chain(run.source_chain)
        if self._deposits_to_safe(run):
            return BigInt(
                self._wallet().get_balance(source, run.source_token, from_safe=True)
            )
        balance = int(
            self._wallet().get_balance(source, run.source_token, from_safe=False)
        )
        if run.mode == FundingRunMode.DEPOSIT:
            return BigInt(balance)
        used = sum(
            int(amount)
            for token, amount in netted.items()
            if token.lower() == run.source_token.lower()
        )
        if run.source_token == NATIVE:
            # The reserve is never a deposit; the quote asks for its shortfall.
            used = max(used, int(DEFAULT_EOA_TOPUPS[source][NATIVE]))
        return BigInt(min(balance, used))

    def cancel(self, run_id: str) -> FundingRun:
        """Cancel a run that is waiting, or FAILED with nothing still in flight.

        A FAILED run whose step keeps failing would otherwise block every
        later run.
        """
        with self._locked():
            run = self.load(run_id)
            self._require(
                run,
                FundingRunStatus.AWAITING_DEPOSIT,
                FundingRunStatus.QUOTE_FAILED,
                FundingRunStatus.FAILED,
            )
            self._require_no_deposit(run)
            failed = run.status == FundingRunStatus.FAILED
            if failed and self._in_flight(run):
                raise FundingRunConflictError(
                    f"Funding run {run.id} still has a transfer in flight."
                )
            # Funds stay in the Master EOA, on whichever chain the run left
            # them, and count toward the next quote.
            self._finish(run, FundingRunStatus.CANCELLED)
            if failed and self._has_step(run, STEP_CLEAR_DELEGATION):
                # The source leg may have delegated the Master EOA.
                self._queue_clear(run)
            return run

    def _replaceable_run(self) -> t.Optional[FundingRun]:
        """The active run a new one may replace; raise if it may not."""
        current = self.active_run()
        if current and current.status in (
            FundingRunStatus.PROCESSING,
            FundingRunStatus.FAILED,
        ):
            raise FundingRunConflictError(
                f"Funding run {current.id} is {current.status}."
            )
        if current:
            self._require_no_deposit(current)
        return current

    def _require_no_deposit(self, run: FundingRun) -> None:
        """Refuse to drop a waiting run that received a deposit, read live."""
        if run.status not in (
            FundingRunStatus.AWAITING_DEPOSIT,
            FundingRunStatus.QUOTE_FAILED,
        ):
            return
        received = self._received(run)
        if received <= int(run.prior_received or 0):
            return
        # Stored so /active shows the deposit before the next tick.
        run.received_amount = BigInt(received)
        self._store(run)
        raise FundingRunConflictError(
            f"Funding run {run.id} has already received a deposit."
        )

    def _in_flight(self, run: FundingRun) -> bool:
        """Whether a FAILED run may still deliver funds somewhere."""
        if run.user_op_hash and not run.source_tx_hash:
            try:
                state = self._user_op_state(run, check_dropped=True)
            except UserOperationReverted:
                state = USER_OP_DROPPED  # included, but delivered nothing
            if state in (USER_OP_PENDING, USER_OP_UNKNOWN):
                return True
        steps = [s for s in run.steps if s.kind != FundingStepKind.CLEAR_DELEGATION]
        for step in steps:
            requests = run.requests_of(step)
            states = [self._retry_state(run, step, r) for r in requests]
            if FailureState.UNDELIVERED in states or FailureState.UNREADABLE in states:
                return True
            if not any(states):
                self._track(run, step)
            if any(
                r.execution_data is not None
                and r.status
                not in (
                    ProviderRequestStatus.EXECUTION_DONE,
                    ProviderRequestStatus.EXECUTION_FAILED,
                )
                for r in requests
            ):
                return True
        return False

    def refresh_quote(self, run_id: str) -> FundingRun:
        """Re-quote a run waiting for its deposit, or one stopped by its price."""
        with self._locked():
            run = self.load(run_id)
            if run.price_stop is not None:
                self._refresh_price_stop(run)
                self._store(run)
                return run
            self._require(
                run, FundingRunStatus.AWAITING_DEPOSIT, FundingRunStatus.QUOTE_FAILED
            )
            if run.exact and run.status == FundingRunStatus.AWAITING_DEPOSIT:
                return run  # exact runs are never re-quoted
            self._quote(run)
            self._store(run)
            return run

    def retry(self, run_id: str, accepted_amount: t.Optional[str] = None) -> FundingRun:
        """Resume a FAILED run at its failed step; a price stop needs ``accepted_amount``."""
        accepted = self._parse_accepted_amount(accepted_amount)
        with self._locked():
            run = self.load(run_id)
            self._require(run, FundingRunStatus.FAILED)
            if run.price_stop is not None:
                return self._retry_price_stop(run, accepted)
            if (
                any(
                    s.status == FundingStepStatus.FAILED
                    for s in self._source_steps(run)
                )
                and run.user_op_hash
                and not run.source_tx_hash
            ):
                try:
                    state = self._user_op_state(run, check_dropped=True)
                except UserOperationReverted:
                    state = USER_OP_DROPPED  # included, but delivered nothing
                if state in (USER_OP_PENDING, USER_OP_UNKNOWN):
                    # It may still land on the requests already quoted.
                    return self._resume_user_op(run)
            plan = self._plan_retry(run)
            if plan is None:
                return self._keep_failed(run, MESSAGE_AWAITING_CONFIRMATION)
            resumed, outdated = plan
            fresh = self._requote(run, outdated)
            if fresh is None:
                return self._keep_failed(run, MESSAGE_QUOTE_FAILED)
            source_requoted = any(r in run.source_requests for r in outdated)
            self._replace_requests(run, fresh)
            for request in resumed:
                request.status = ProviderRequestStatus.QUOTE_DONE
            if source_requoted:
                run.user_op_hash = None
                run.user_op_nonce = None
                run.user_op_block = None
                run.source_tx_hash = None
            for step in run.steps:
                if step.status == FundingStepStatus.FAILED:
                    self._reset_step(step)
            linked = self._wallet().canonical_backup_owner
            error_code = run.error.get("error_code") if run.error else None
            # A changed, refused or unlinked backup owner gives way to the linked one.
            if error_code == BackupOwnerChangedError.error_code or (
                error_code
                in (
                    BackupOwnerInvalidError.error_code,
                    BackupOwnerNotLinkedError.error_code,
                )
                and linked
            ):
                run.backup_owner = linked
            return self._resume(run)

    def _resume(self, run: FundingRun) -> FundingRun:
        run.sending_request_ids = []
        run.error = None
        run.price_stop = None
        run.status = FundingRunStatus.PROCESSING
        self._store(run)
        return run

    def _plan_retry(
        self, run: FundingRun
    ) -> t.Optional[t.Tuple[t.List[ProviderRequest], t.List[ProviderRequest]]]:
        """The failed requests to resume and to re-quote, or None if one may still deliver."""
        resumed: t.List[ProviderRequest] = []
        outdated: t.List[ProviderRequest] = []
        for step in run.steps:
            if step.status != FundingStepStatus.FAILED or step.kind not in (
                *SOURCE_LEG_KINDS,
                FundingStepKind.SWAP,
            ):
                continue
            requests = run.requests_of(step)
            states = [self._retry_state(run, step, r) for r in requests]
            if not any(states):
                self._track(run, step)
            for request, state in zip(requests, states):
                if state == FailureState.RESUMABLE:
                    resumed.append(request)
                elif state == FailureState.FINAL:
                    outdated.append(request)
                elif state is not None:
                    return None
        if any(r in run.source_requests for r in outdated):
            # A source leg that never landed also takes the hidden
            # clearing-reserve request with it.
            visible = {i for s in self._source_steps(run) for i in s.request_ids}
            outdated += [
                r
                for r in run.source_requests
                if r.id not in visible
                and (
                    r.execution_data is None
                    or (
                        r.status == ProviderRequestStatus.EXECUTION_FAILED
                        and self._failure_state(r) == FailureState.FINAL
                    )
                )
            ]
        return resumed, outdated

    def _failure_state(self, request: ProviderRequest) -> FailureState:
        return self.bridge_manager.provider_for(request).failure_state(request)

    def _retry_state(
        self, run: FundingRun, step: FundingRunStep, request: ProviderRequest
    ) -> t.Optional[FailureState]:
        """What is known about a failed request, or None if it did not fail after all."""
        execution_data = request.execution_data
        if execution_data is None:
            return FailureState.FINAL
        if request.status == ProviderRequestStatus.QUOTE_DONE:
            # Its sending was cut short.
            request.status = ProviderRequestStatus.EXECUTION_FAILED
        if request.status != ProviderRequestStatus.EXECUTION_FAILED:
            return None
        state = self._failure_state(request)
        if execution_data.signed_txs and state != FailureState.UNDELIVERED:
            # The provider cannot know about a deposit that is not on the chain.
            return state
        self._recheck(run, step)
        if request.status != ProviderRequestStatus.EXECUTION_FAILED:
            return None
        return self._failure_state(request)

    def _resume_user_op(self, run: FundingRun) -> FundingRun:
        """Go back to waiting for the stored UserOp instead of replacing it."""
        for step in self._source_steps(run):
            if step.status == FundingStepStatus.FAILED:
                self._reset_step(step)
                step.status = FundingStepStatus.PROCESSING
                step.started_at = _now()
        run.error = None
        run.status = FundingRunStatus.PROCESSING
        self._store(run)
        return run

    def _recheck(self, run: FundingRun, step: FundingRunStep) -> None:
        """Track a step with a fresh lookup of its failed requests.

        Providers never re-read a request once it is marked failed, and that
        mark can come from a status timeout rather than from the provider.
        """
        for request in run.requests_of(step):
            if (
                request.status == ProviderRequestStatus.EXECUTION_FAILED
                and request.execution_data is not None
                and request.execution_data.from_tx_hash
            ):
                request.status = ProviderRequestStatus.EXECUTION_UNKNOWN
        self._track(run, step)

    def _keep_failed(self, run: FundingRun, message: str) -> FundingRun:
        run.error = {
            "step_id": t.cast(t.Dict[str, str], run.error)["step_id"],
            "message": message,
        }
        self._store(run)
        return run

    @staticmethod
    def _reset_step(step: FundingRunStep) -> None:
        step.status = FundingStepStatus.PENDING
        step.message = None
        step.is_slow = None
        step.started_at = None
        step.finished_at = None

    def _requote(
        self, run: FundingRun, old: t.List[ProviderRequest]
    ) -> t.Optional[t.Dict[str, ProviderRequest]]:
        """Fresh requests by the id they replace, or None unless all got a quote."""
        if not old:
            return {}
        swap_ids = {r.id for r in run.swap_requests}
        for request in old:
            if request.id in swap_ids:
                self._remember_price(run, request)
        fresh = self.bridge_manager.quote_requests(
            [self._unswept_params(run, r) for r in old]
        ).provider_requests
        failed = [r for r in fresh if r.status != ProviderRequestStatus.QUOTE_DONE]
        for request in failed:
            self.logger.warning(
                f"[FUNDING RUN] {run.id} got no new quote: "
                f"{request.quote_data.message if request.quote_data else None}"
            )
        return None if failed else {o.id: n for o, n in zip(old, fresh)}

    @staticmethod
    def _unswept_params(run: FundingRun, request: ProviderRequest) -> t.Dict:
        """Params as quoted before the sweep, so a retry sweeps the current balance."""
        params = copy.deepcopy(request.params)
        if "amount" in params["from"] and run.unswept_to_amount is not None:
            del params["from"]["amount"]
            params["to"]["amount"] = int(run.unswept_to_amount)
        return params

    def _replace_requests(
        self, run: FundingRun, mapping: t.Dict[str, ProviderRequest]
    ) -> None:
        run.source_requests = [mapping.get(r.id, r) for r in run.source_requests]
        run.swap_requests = [mapping.get(r.id, r) for r in run.swap_requests]
        for amounts in (run.start_prices, run.extra_costs):
            for old_id, request in mapping.items():
                if old_id in amounts:
                    amounts[request.id] = amounts.pop(old_id)
        for step in run.steps:
            if not any(i in mapping for i in step.request_ids):
                continue
            step.request_ids = [
                mapping[i].id if i in mapping else i for i in step.request_ids
            ]
            step.tx_hash = None
            step.explorer_link = None
            if step.kind != FundingStepKind.CLEAR_DELEGATION:
                self._reset_step(step)

    @staticmethod
    def _require(run: FundingRun, *statuses: FundingRunStatus) -> None:
        if run.status not in statuses:
            raise FundingRunConflictError(
                f"Funding run {run.id} is {run.status}; expected one of "
                f"{', '.join(str(s) for s in statuses)}."
            )

    @contextmanager
    def _locked(self) -> t.Iterator[None]:
        if not self._lock.acquire(timeout=LOCK_TIMEOUT):
            raise FundingRunConflictError("A funding run is being processed.")
        try:
            yield
        finally:
            self._lock.release()

    # --- price limit --------------------------------------------------------

    def _price(self, request: ProviderRequest) -> int:
        """What a request pays for its quote, in its from token and without gas."""
        # requirements() marks a request it cannot build as failed.
        request = copy.deepcopy(request)
        price = self._leg_input(request, request.params["from"]["token"])
        if request.status == ProviderRequestStatus.QUOTE_FAILED:
            raise _QuoteError(f"Cannot build the transactions of {request.id}.")
        return price

    def _remember_price(self, run: FundingRun, request: ProviderRequest) -> None:
        """Hold a run that started before prices were stored against its own quote."""
        if request.id in run.start_prices or request.execution_data is not None:
            return
        try:
            run.start_prices[request.id] = BigInt(self._price(request))
        except Exception as e:  # pylint: disable=broad-except
            # A start price of zero makes the next quote ask the user.
            run.start_prices[request.id] = BigInt(0)
            self.logger.error(
                f"[FUNDING RUN] {run.id} has no start price for {request.id}, so "
                f"its next price needs the user's yes: {e}"
            )

    def _shown(self, run: FundingRun) -> t.Optional[_Shown]:
        """The amount shown, if the deposit covers it."""
        if (
            run.exact
            or run.required_amount is None
            or run.received_amount < self._raw_required(run)
        ):
            return None
        return _Shown(
            buffer=int(run.buffer_amount or 0),
            prices={
                _route(r): self._price(r)
                for r in run.source_requests + run.swap_requests
            },
        )

    def _fix_limit(self, run: FundingRun, shown: _Shown) -> None:
        """Hold every later price against what was shown when the deposit arrived."""
        run.shown_buffer = BigInt(shown.buffer)
        run.start_prices = {
            r.id: BigInt(shown.prices.get(_route(r), 0)) for r in run.source_requests
        }
        for request in run.swap_requests:
            # A source leg that pays for a swap already contains its new price.
            price = (
                shown.prices.get(_route(request), 0)
                if self._paying_leg(run, request) is None
                else self._price(request)
            )
            run.start_prices[request.id] = BigInt(price)

    @staticmethod
    def _paying_leg(
        run: FundingRun, request: ProviderRequest
    ) -> t.Optional[ProviderRequest]:
        """The source request that delivers what `request` pays with."""
        from_ = request.params["from"]
        return next(
            (
                r
                for r in run.source_requests
                if r.params["to"]["chain"] == from_["chain"]
                and r.params["to"]["token"] == from_["token"]
            ),
            None,
        )

    def _in_source_units(
        self, run: FundingRun, request: ProviderRequest, amount: int
    ) -> int:
        """`amount` of what a request pays with, at the rate it was bought, rounded up."""
        leg = self._paying_leg(run, request) if request in run.swap_requests else None
        if leg is None or amount == 0:
            return amount
        # Exact input: the quote promises what arrives, not params' to.amount.
        delivered = (
            self.bridge_manager.provider_for(leg).min_output(leg)
            if "amount" in leg.params["from"]
            else int(leg.params["to"]["amount"])
        )
        return -(-amount * self._price(leg) // delivered)

    def _gas_reserve(self, run: FundingRun, requests: t.List[ProviderRequest]) -> int:
        """Part of the paying balance that the requests' gas needs."""
        if requests[0].params["from"]["token"] == NATIVE:
            return sum(
                self._source_amount(r, NATIVE) - self._leg_input(r, NATIVE)
                for r in copy.deepcopy(requests)
            )
        if requests[0] in run.source_requests:
            return int(run.usdc_gas_cap or 0)
        return 0

    def _paying_balance(self, chain: str, token: str) -> int:
        return int(self._wallet().get_balance(Chain(chain), token, from_safe=False))

    def _extra_costs(
        self,
        run: FundingRun,
        requests: t.List[ProviderRequest],
        prices: t.Dict[str, int],
    ) -> t.Dict[str, BigInt]:
        """What each request costs more than when its amount was shown, in source units."""
        extra = {}
        for request in requests:
            price = prices[request.id]
            rise = price - int(run.start_prices.setdefault(request.id, BigInt(price)))
            extra[request.id] = BigInt(
                self._in_source_units(run, request, max(0, rise))
            )
        return extra

    def _may_send(
        self,
        run: FundingRun,
        steps: t.List[FundingRunStep],
        requests: t.List[ProviderRequest],
    ) -> bool:
        """Whether the requests fit the amount shown and the wallet; else stop or wait."""
        prices = {r.id: self._price(r) for r in requests}
        costs = {**run.extra_costs, **self._extra_costs(run, requests, prices)}
        limit = run.buffer_amount if run.shown_buffer is None else run.shown_buffer
        fits = sum(map(int, costs.values())) <= int(limit or 0)

        from_ = requests[0].params["from"]
        spendable = self._paying_balance(
            from_["chain"], from_["token"]
        ) - self._gas_reserve(run, requests)
        covered = spendable >= sum(prices.values())
        if fits and covered:
            run.extra_costs = costs
            return True
        last_done = max(
            (
                s.finished_at or 0
                for s in run.steps
                if s.status == FundingStepStatus.DONE
            ),
            default=0,
        )
        waits = fits and _now() - last_done <= BALANCE_SYNC_SECONDS
        self.logger.info(
            f"[FUNDING RUN] {run.id} {'waits' if waits else 'stops'} before "
            f"{list(prices)}: {prices=}, {spendable=}, "
            f"{costs=}, {limit=}"
        )
        if waits:
            return False
        self._stop_for_price(run, steps, requests)
        return False

    def _stop_for_price(
        self,
        run: FundingRun,
        steps: t.List[FundingRunStep],
        requests: t.List[ProviderRequest],
    ) -> None:
        from_ = requests[0].params["from"]
        run.price_stop = {
            "chain": from_["chain"],
            "token": from_["token"],
            "new_amount": str(sum(self._price(r) for r in requests)),
            "balance": str(self._paying_balance(from_["chain"], from_["token"])),
            "gas_reserve": str(self._gas_reserve(run, requests)),
            "quoted_at": str(
                min(r.quote_data.timestamp for r in requests if r.quote_data)
            ),
        }
        for step in steps:
            step.status = FundingStepStatus.FAILED
            step.message = MESSAGE_PRICE_ABOVE_SHOWN
            step.finished_at = _now()

    def _stopped(
        self, run: FundingRun
    ) -> t.Tuple[t.List[FundingRunStep], t.List[ProviderRequest]]:
        """The steps a price stop failed, and the requests they did not send."""
        steps = [s for s in run.steps if s.status == FundingStepStatus.FAILED]
        if steps[0].kind in SOURCE_LEG_KINDS:
            return steps, [r for r in run.source_requests if r.execution_data is None]
        return steps, [r for s in steps for r in run.requests_of(s)]

    def _refresh_price_stop(self, run: FundingRun) -> bool:
        """Get the stopped part's new price; the run stays stopped."""
        steps, requests = self._stopped(run)
        fresh = self._requote(run, requests)
        t.cast(t.Dict[str, str], run.error)["message"] = (
            MESSAGE_QUOTE_FAILED if fresh is None else MESSAGE_PRICE_ABOVE_SHOWN
        )
        if fresh is None:
            t.cast(t.Dict[str, str], run.price_stop)["quoted_at"] = str(_now())
            return False
        self._replace_requests(run, fresh)
        self._stop_for_price(run, steps, list(fresh.values()))
        return True

    def _refresh_available_amount(self, run: FundingRun) -> None:
        """Show what was added for the stopped part since the last look."""
        stop = t.cast(t.Dict[str, str], run.price_stop)
        try:
            balance = str(self._paying_balance(stop["chain"], stop["token"]))
        except Exception as e:  # pylint: disable=broad-except
            self.logger.warning(f"[FUNDING RUN] {run.id} balance lookup failed: {e}")
            return
        if balance != stop["balance"]:
            stop["balance"] = balance
            self._store(run)

    @staticmethod
    def _parse_accepted_amount(accepted_amount: t.Any) -> t.Optional[int]:
        if accepted_amount is None:
            return None
        if (
            not isinstance(accepted_amount, str)
            or not ACCEPTED_AMOUNT_RE.fullmatch(accepted_amount)
            or int(accepted_amount) == 0
        ):
            raise FundingRunError("'accepted_amount' must be a positive whole number.")
        return int(accepted_amount)

    def _retry_price_stop(
        self, run: FundingRun, accepted: t.Optional[int]
    ) -> FundingRun:
        """Go on up to the accepted amount, or only show a fresh price without one."""
        _, requests = self._stopped(run)
        quoted_at = min(r.quote_data.timestamp for r in requests if r.quote_data)
        if accepted is None or _now() > quoted_at + DEFAULT_BUNDLE_VALIDITY_PERIOD:
            quoted = self._refresh_price_stop(run)
            if accepted is None or not quoted:
                self._store(run)
                return run
        steps, requests = self._stopped(run)
        prices = [self._price(r) for r in requests]
        for request, price in zip(requests, prices):
            run.start_prices[request.id] = BigInt(price)
            run.extra_costs.pop(request.id, None)
        run.start_prices[requests[0].id] = BigInt(accepted - sum(prices[1:]))
        # The rise used up the buffer: from here on, the accepted amount is the limit.
        run.shown_buffer = BigInt(sum(int(v) for v in run.extra_costs.values()))
        for step in steps:
            self._reset_step(step)
        return self._resume(run)

    # --- quoting ------------------------------------------------------------

    @staticmethod
    def _params(  # pylint: disable=too-many-arguments
        from_chain: Chain,
        from_token: str,
        to_chain: Chain,
        to_token: str,
        amount: int,
        address: str,
        explicit_deposit: bool = False,
    ) -> t.Dict:
        params: t.Dict[str, t.Any] = {
            "from": {
                "chain": from_chain.value,
                "address": address,
                "token": from_token,
            },
            "to": {
                "chain": to_chain.value,
                "address": address,
                "token": to_token,
                "amount": int(amount),
            },
        }
        if explicit_deposit:
            params["explicit_deposit"] = True
        return params

    @staticmethod
    def _native_price(chain: Chain) -> int:
        pricing = get_default_ledger_api(chain).try_get_gas_pricing() or {}
        price = int(pricing.get("maxFeePerGas", pricing.get("gasPrice", 0)))
        if price <= 0:
            # A zero price would quote the destination gas as free.
            raise _QuoteError(f"Unable to retrieve gas pricing on {chain.value}.")
        return price

    def _destination_overhead(self, run: FundingRun, n_assets: int) -> int:
        """Destination native for the Safe step and the Master EOA reserve."""
        if run.mode == FundingRunMode.SIGNER_GAS:
            return 0
        destination = Chain(run.destination_chain)
        gas = SAFE_TRANSFER_GAS * (n_assets + 1)
        if run.mode == FundingRunMode.ONBOARD:
            # refill_requirements asks for the EOA reserve; Safe creation gas is unbudgeted (docs/api.md)
            return gas * self._native_price(destination)
        wallet = self._wallet()
        if destination not in wallet.safes:
            gas += SAFE_CREATION_GAS
        balance = int(wallet.get_balance(destination, NATIVE, from_safe=False))
        if run.source_chain == run.destination_chain and run.source_token == NATIVE:
            # The deposit itself lands here: it is already counted as received
            # and must not also count as covering the reserve.
            balance -= self._received(run)
        reserve = int(DEFAULT_EOA_TOPUPS[destination][NATIVE])
        return gas * self._native_price(destination) + max(0, reserve - balance)

    def _source_amount(self, request: ProviderRequest, token: str) -> int:
        requirements = self.bridge_manager.provider_for(request).requirements(request)
        chain = request.params["from"]["chain"]
        address = request.params["from"]["address"]
        try:
            return int(requirements[chain][address][token])
        except KeyError as e:
            raise _QuoteError(f"No {token} requirement for {request.id}.") from e

    def _quote(self, run: FundingRun) -> None:
        """Quote the run, or mark it QUOTE_FAILED."""
        try:
            self._quote_plan(run)
        except _QuoteError as e:
            self._set_quote_failed(run, e.detail, e.message)

    def _quote_plan(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self, run: FundingRun
    ) -> None:
        """Walk back from the net targets to one source-chain amount."""
        if run.exact:
            (amount,) = (int(v) for v in run.net_targets.values())
            self._apply_quote(run, amount)
            return
        source = Chain(run.source_chain)
        destination = Chain(run.destination_chain)
        token = run.source_token
        eoa = self._wallet().address
        gas_abstracted = is_gas_abstracted(source, token)
        carrier = USDC.get(destination) if token == USDC.get(source) else None
        carrier = carrier or NATIVE

        targets = {k: int(v) for k, v in run.net_targets.items() if int(v) > 0}
        unroutable = {
            address.lower() for address in FUNDING_RUN_UNROUTABLE.get(destination, [])
        }
        for target in targets:
            if target.lower() in unroutable:
                raise _QuoteError(
                    f"No route into {target} on {destination.value}.",
                    f"{get_asset_name(destination, target)} can't be delivered "
                    f"to {_chain_name(destination)} yet",
                )
        # A swap paid in the carrier can leave some of it, which is one more transfer.
        spare_carrier = carrier != NATIVE and carrier not in targets
        native_needed = targets.pop(NATIVE, 0)
        carrier_needed = targets.pop(carrier, 0) if carrier != NATIVE else 0

        # (a) Destination swaps into each target token.
        swap_params = [
            self._params(
                destination,
                self.bridge_manager.swap_source_token(destination, carrier, target),
                destination,
                target,
                amount,
                eoa,
            )
            for target, amount in targets.items()
        ]
        swaps = (
            self.bridge_manager.quote_requests(swap_params).provider_requests
            if swap_params
            else []
        )
        if self._quote_failed(run, swaps):
            return
        for request in swaps:
            native_needed += self._source_amount(request, NATIVE)
            if request.params["from"]["token"] != NATIVE:
                carrier_needed += self._source_amount(request, carrier)
        # requirements() marks a request whose txs cannot be built as failed.
        if self._quote_failed(run, swaps):
            return

        if swaps or native_needed or carrier_needed:
            leaves_carrier = spare_carrier and any(
                r.params["from"]["token"] == carrier for r in swaps
            )
            native_needed += self._destination_overhead(
                run, len(targets) + 1 + int(leaves_carrier)
            )

        clear_reserve = (
            CLEAR_DELEGATION_GAS_RESERVE.get(source, 0) if gas_abstracted else 0
        )
        if source == destination:
            # The native request already lands on the source chain.
            native_needed += clear_reserve
            clear_reserve = 0

        # (b) The source leg; same-token same-chain amounts need no request.
        direct = 0
        leg: t.List[t.Tuple[FundingStepKind, t.Dict]] = []
        if carrier != NATIVE and carrier_needed:
            if source == destination and token == carrier:
                direct += carrier_needed
            else:
                leg.append(
                    (
                        FundingStepKind.BRIDGE,
                        self._params(
                            source,
                            token,
                            destination,
                            carrier,
                            carrier_needed,
                            eoa,
                            gas_abstracted,
                        ),
                    )
                )
        if native_needed:
            if source == destination and token == NATIVE:
                direct += native_needed
            else:
                kind = (
                    FundingStepKind.NATIVE
                    if carrier != NATIVE
                    else FundingStepKind.BRIDGE
                )
                leg.append(
                    (
                        kind,
                        self._params(
                            source,
                            token,
                            destination,
                            NATIVE,
                            native_needed,
                            eoa,
                            gas_abstracted,
                        ),
                    )
                )
        # (b2) Source native for the final delegation-clearing transaction.
        if clear_reserve:
            leg.append(
                (
                    FundingStepKind.CLEAR_DELEGATION,
                    self._params(
                        source, token, source, NATIVE, clear_reserve, eoa, True
                    ),
                )
            )

        source_requests = (
            self.bridge_manager.quote_requests([p for _, p in leg]).provider_requests
            if leg
            else []
        )
        if self._quote_failed(run, source_requests):
            return

        # (c) Required = source-leg inputs + direct amounts + buffer + gas allowance.
        amounts = {r.id: self._source_amount(r, token) for r in source_requests}
        required = direct + sum(amounts.values())
        if self._quote_failed(run, source_requests):
            return
        leg_kinds = [k for k, _ in leg]
        buffer = self._buffer(required, leg_kinds, swaps)
        required += buffer
        if gas_abstracted and source_requests:
            run.usdc_gas_cap = BigInt(
                self._usdc_gas_cap(source, source_requests, amounts)
            )
            required += run.usdc_gas_cap

        self._apply_quote(
            run, required, buffer, leg_kinds, source_requests, swaps, gas_abstracted
        )
        run.direct_amount = BigInt(direct)

    def _apply_quote(  # pylint: disable=too-many-arguments
        self,
        run: FundingRun,
        required: int,
        buffer: int = 0,
        leg_kinds: t.Sequence[FundingStepKind] = (),
        source_requests: t.Sequence[ProviderRequest] = (),
        swaps: t.Sequence[ProviderRequest] = (),
        gas_abstracted: bool = False,
    ) -> None:
        run.source_requests = list(source_requests)
        run.swap_requests = list(swaps)
        run.required_amount = BigInt(required)
        run.buffer_amount = BigInt(buffer) if buffer else None
        run.quoted_at = _now()
        run.quote_message = None
        run.eta_seconds = max(
            [r.quote_data.eta or 0 for r in source_requests if r.quote_data] or [0]
        ) + sum(r.quote_data.eta or 0 for r in swaps if r.quote_data)
        run.steps = self._plan_steps(
            run, list(leg_kinds), run.source_requests, run.swap_requests, gas_abstracted
        )
        run.received_amount = BigInt(self._received(run))
        if run.status == FundingRunStatus.QUOTE_FAILED:
            run.status = FundingRunStatus.AWAITING_DEPOSIT

    @staticmethod
    def _buffer(
        amount: int,
        leg_kinds: t.List[FundingStepKind],
        swaps: t.List[ProviderRequest],
    ) -> int:
        """Room on `amount` for the worst-case price move of each step kind present."""
        bps = 0
        if any(kind in SOURCE_LEG_KINDS for kind in leg_kinds):
            bps += FUNDING_RUN_BUFFER_BPS["bridge"]
        if swaps:
            bps += FUNDING_RUN_BUFFER_BPS["swap"]
        return -(-amount * bps // 10_000)

    def _usdc_gas_cap(
        self,
        source: Chain,
        source_requests: t.List[ProviderRequest],
        amounts: t.Dict[str, int],
    ) -> int:
        """Cap for the paymaster's pre-charge, priced by the leg's own source-chain native quote."""
        priced = next(
            (
                r
                for r in source_requests
                if r.params["to"]["chain"] == source.value
                and r.params["to"]["token"] == NATIVE
            ),
            None,
        )
        if priced is None:
            return GAS_ABSTRACTION_USDC_CAP[source]
        try:
            return self._sender_factory(self._wallet()).usdc_gas_cap(
                source,
                usdc_amount=amounts[priced.id],
                native_amount=int(priced.params["to"]["amount"]),
            )
        except Exception as e:  # pylint: disable=broad-except
            raise _QuoteError(
                f"Unable to size the USDC gas cap on {source.value}: {e}"
            ) from e

    def _quote_failed(self, run: FundingRun, requests: t.List[ProviderRequest]) -> bool:
        failed = [r for r in requests if r.status == ProviderRequestStatus.QUOTE_FAILED]
        if not failed:
            return False
        self._set_quote_failed(
            run,
            next(
                (
                    r.quote_data.message
                    for r in failed
                    if r.quote_data and r.quote_data.message
                ),
                "Quote failed.",
            ),
        )
        return True

    def _set_quote_failed(
        self, run: FundingRun, detail: str, message: str = MESSAGE_QUOTE_FAILED
    ) -> None:
        run.status = FundingRunStatus.QUOTE_FAILED
        run.quoted_at = _now()
        run.quote_message = message
        self.logger.warning(f"[FUNDING RUN] Quote failed for {run.id}: {detail}")

    def _plan_steps(
        self,
        run: FundingRun,
        leg_kinds: t.List[FundingStepKind],
        source_requests: t.List[ProviderRequest],
        swaps: t.List[ProviderRequest],
        gas_abstracted: bool,
    ) -> t.List[FundingRunStep]:
        steps = [
            FundingRunStep(
                id=STEP_RECEIVE,
                kind=FundingStepKind.RECEIVE,
                status=FundingStepStatus.PENDING,
                visible=True,
                token=run.source_token,
                amount=run.required_amount,
            )
        ]
        clear_request_ids: t.List[str] = []
        for kind, request in zip(leg_kinds, source_requests):
            if kind == FundingStepKind.CLEAR_DELEGATION:
                clear_request_ids.append(request.id)
                continue
            steps.append(
                FundingRunStep(
                    id=STEP_BRIDGE if kind == FundingStepKind.BRIDGE else STEP_NATIVE,
                    kind=kind,
                    status=FundingStepStatus.PENDING,
                    visible=True,
                    token=request.params["to"]["token"],
                    amount=BigInt(request.params["to"]["amount"]),
                    request_ids=[request.id],
                    eta_seconds=request.quote_data.eta if request.quote_data else None,
                )
            )
        for request in swaps:
            token = request.params["to"]["token"]
            steps.append(
                FundingRunStep(
                    id=f"{SWAP_STEP_PREFIX}{token}",
                    kind=FundingStepKind.SWAP,
                    status=FundingStepStatus.PENDING,
                    visible=True,
                    token=token,
                    amount=BigInt(request.params["to"]["amount"]),
                    request_ids=[request.id],
                    eta_seconds=request.quote_data.eta if request.quote_data else None,
                )
            )
        if not run.exact and (
            run.mode != FundingRunMode.SIGNER_GAS
            # Signer gas never creates a Safe, but sweeps into an existing one.
            or Chain(run.destination_chain) in self._wallet().safes
        ):
            steps.append(self._safe_and_transfer_step())
        if gas_abstracted and source_requests:
            steps.append(
                FundingRunStep(
                    id=STEP_CLEAR_DELEGATION,
                    kind=FundingStepKind.CLEAR_DELEGATION,
                    status=FundingStepStatus.PENDING,
                    visible=False,
                    request_ids=clear_request_ids,
                )
            )
        return steps

    # --- monitoring ----------------------------------------------------------

    def _received(self, run: FundingRun) -> int:
        """Source-token balance of the deposit wallet, above the baseline if any."""
        source = Chain(run.source_chain)
        wallet = self._wallet()
        balance = int(
            wallet.get_balance(
                source, run.source_token, from_safe=self._deposits_to_safe(run)
            )
        )
        if run.receive_baseline is not None:
            return max(0, balance - int(run.receive_baseline))
        if run.source_token == NATIVE and source in wallet.safes:
            balance -= int(DEFAULT_EOA_TOPUPS[source][NATIVE])
        return max(0, balance)

    def _monitor(self, run: FundingRun) -> None:
        stale = (
            run.quoted_at is None
            or _now() > run.quoted_at + DEFAULT_BUNDLE_VALIDITY_PERIOD
        )
        run.received_amount = BigInt(self._received(run))
        failed = run.status == FundingRunStatus.QUOTE_FAILED
        if failed and not stale:
            self._store(run)
            return

        shown = self._shown(run)
        if stale and (failed or not run.exact):
            self._quote(run)
        if self._deposit_covered(run):
            if not run.exact:
                shown = shown or self._shown(run)
                # The buffer absorbs a rise; the raw quote decides.
                self._quote(run)
            if self._deposit_covered(run):
                if shown is not None:
                    self._fix_limit(run, shown)
                receive = run.step(STEP_RECEIVE)
                receive.status = FundingStepStatus.DONE
                receive.started_at = receive.started_at or run.created_at
                receive.finished_at = _now()
                receive.amount = run.received_amount
                run.status = FundingRunStatus.PROCESSING
                self.logger.info(
                    f"[FUNDING RUN] {run.id} deposit received; processing."
                )
        self._store(run)

    @staticmethod
    def _raw_required(run: FundingRun) -> int:
        """The required amount without its buffer."""
        return int(t.cast(BigInt, run.required_amount)) - int(run.buffer_amount or 0)

    def _deposit_covered(self, run: FundingRun) -> bool:
        if (
            run.status != FundingRunStatus.AWAITING_DEPOSIT
            or run.required_amount is None
        ):
            return False
        return run.received_amount >= self._raw_required(run)

    # --- execution -----------------------------------------------------------

    @staticmethod
    def _has_step(run: FundingRun, step_id: str) -> bool:
        return any(step.id == step_id for step in run.steps)

    def _fail(
        self,
        run: FundingRun,
        step: FundingRunStep,
        detail: str,
        error_code: t.Optional[str] = None,
    ) -> None:
        step.status = FundingStepStatus.FAILED
        step.message = detail
        step.finished_at = _now()
        # A hidden step fails through the last visible step before it.
        reported = step
        if not step.visible:
            visible = [s for s in run.steps[: run.steps.index(step)] if s.visible]
            reported = visible[-1] if visible else step
        error = {
            "step_id": reported.id,
            "message": self._failure_message(run, step, error_code),
        }
        if error_code:
            error["error_code"] = error_code
        run.error = error
        run.status = FundingRunStatus.FAILED
        self._store(run)
        self.logger.error(f"[FUNDING RUN] {run.id} step {step.id} failed: {detail}")

    @staticmethod
    def _failure_message(
        run: FundingRun, step: FundingRunStep, error_code: t.Optional[str] = None
    ) -> str:
        """User-facing copy for a failed step."""
        if step.kind == FundingStepKind.SAFE_AND_TRANSFER and error_code:
            return MESSAGE_SAFE_CREATION_FAILED
        if step.message in (MESSAGE_AWAITING_CONFIRMATION, MESSAGE_PRICE_ABOVE_SHOWN):
            return step.message
        destination = Chain(run.destination_chain)
        if step.kind == FundingStepKind.BRIDGE:
            return f"Couldn't bridge to {_chain_name(destination)}"
        if step.kind in (FundingStepKind.NATIVE, FundingStepKind.SWAP):
            symbol = get_asset_symbol(destination, t.cast(str, step.token))
            if symbol:
                return f"Couldn't get {symbol}"
        return MESSAGE_TRANSFER_FAILED

    def _track(self, run: FundingRun, step: FundingRunStep) -> None:
        """Refresh a step from the provider status of its requests."""
        requests = run.requests_of(step)
        statuses = []
        for request in requests:
            if request.execution_data is None:
                statuses.append(request.status)
                continue
            status = self.bridge_manager.provider_for(request).status_json(request)
            step.tx_hash = step.tx_hash or status.get("tx_hash")
            step.explorer_link = status.get("explorer_link") or step.explorer_link
            statuses.append(request.status)
        if statuses and all(
            s == ProviderRequestStatus.EXECUTION_DONE for s in statuses
        ):
            step.status = FundingStepStatus.DONE
            step.finished_at = step.finished_at or _now()
            step.is_slow = None
        elif any(s == ProviderRequestStatus.EXECUTION_FAILED for s in statuses):
            step.status = FundingStepStatus.FAILED
            step.message = next(
                (
                    r.execution_data.message
                    for r in requests
                    if r.execution_data and r.execution_data.message
                ),
                "Execution failed.",
            )
        elif any(r.execution_data is not None for r in requests):
            step.status = FundingStepStatus.PROCESSING

    def _advance(self, run: FundingRun) -> None:
        """Move a PROCESSING run forward by at most one side effect."""
        for step in run.steps:
            if step.status == FundingStepStatus.DONE:
                continue
            if step.kind == FundingStepKind.CLEAR_DELEGATION:
                break  # never blocks completion
            error_code = None
            try:
                if step.kind in SOURCE_LEG_KINDS:
                    self._advance_source_leg(run)
                elif step.kind == FundingStepKind.SWAP:
                    self._advance_swap(run, step)
                elif step.kind == FundingStepKind.SAFE_AND_TRANSFER:
                    self._advance_safe(run, step)
            except BackupOwnerError as e:
                if isinstance(e, BackupOwnerCheckFailedError):
                    self.logger.exception(
                        f"[FUNDING RUN] {run.id} step {step.id} raised"
                    )
                step.status = FundingStepStatus.FAILED
                step.message = str(e)
                error_code = e.error_code
            except Exception as e:  # pylint: disable=broad-except
                # Surface it as a retryable failure: left uncaught, the step
                # would sit in PROCESSING with no error and no way out.
                self.logger.exception(f"[FUNDING RUN] {run.id} step {step.id} raised")
                message = str(e) or type(e).__name__
                if step.kind in SOURCE_LEG_KINDS:
                    self._fail_source_steps(run, message)
                else:
                    step.status = FundingStepStatus.FAILED
                    step.message = message
            failed = next(
                (s for s in run.steps if s.status == FundingStepStatus.FAILED), None
            )
            if run.price_stop is not None:
                error_code = ERROR_PRICE_ABOVE_SHOWN
                step = t.cast(FundingRunStep, failed)
            if failed is not None and failed.kind != FundingStepKind.CLEAR_DELEGATION:
                self._fail(
                    run,
                    failed,
                    failed.message or "Step failed.",
                    error_code if failed is step else None,
                )
            self._store(run)
            return

        self._finish(run, FundingRunStatus.COMPLETED)
        self.logger.info(f"[FUNDING RUN] {run.id} completed.")
        self._clear_delegation(run)

    def _source_steps(self, run: FundingRun) -> t.List[FundingRunStep]:
        return [s for s in run.steps if s.kind in SOURCE_LEG_KINDS]

    def _fail_source_steps(self, run: FundingRun, message: str) -> None:
        """The source leg is one UserOp or send: it fails as a whole."""
        for step in self._source_steps(run):
            step.status = FundingStepStatus.FAILED
            step.message = message

    def _advance_source_leg(self, run: FundingRun) -> None:
        source = Chain(run.source_chain)
        steps = self._source_steps(run)
        unsent = [r for r in run.source_requests if _is_unsent(r)]

        if run.user_op_hash and not run.source_tx_hash:
            self._reconcile_user_op(run)
            return

        if run.sending_request_ids:
            cut_short = [r for r in unsent if r.id in run.sending_request_ids]
            interrupted = {r.id for r in cut_short}
            run.sending_request_ids = []
            if interrupted:
                # The process stopped mid-send: never resend blindly, the user
                # retries explicitly once the outcome is visible.
                for request in cut_short:
                    if request.execution_data is not None:
                        request.status = ProviderRequestStatus.EXECUTION_FAILED
                for step in steps:
                    if interrupted & set(step.request_ids):
                        step.status = FundingStepStatus.FAILED
                        step.message = "Interrupted before the transfer was confirmed."
                return

        if unsent:
            quoted = [r for r in unsent if r.execution_data is None]
            quoted_ids = {r.id for r in quoted}
            # A swept leg passed the check before the leftover was added to it.
            swept = any("amount" in r.params["from"] for r in quoted)
            if (
                quoted
                and not swept
                and not self._may_send(
                    run, [s for s in steps if quoted_ids & set(s.request_ids)], quoted
                )
            ):
                return
            if len(quoted) == len(run.source_requests):
                self._sweep_leftover(run)
                unsent = list(run.source_requests)
            unsent_ids = {r.id for r in unsent}
            for step in steps:
                if unsent_ids & set(step.request_ids):
                    step.status = FundingStepStatus.PROCESSING
                    step.started_at = _now()
            self._store(run)
            if is_gas_abstracted(source, run.source_token):
                self._send_user_op(run, unsent)
            else:
                for request in unsent:
                    run.sending_request_ids = [request.id]
                    self._store(run)
                    self._execute(run, request)
                    run.sending_request_ids = []
                    self._store(run)
            return

        for step in steps:
            self._track(run, step)
            self._mark_slow(step)

    def _execute(self, run: FundingRun, request: ProviderRequest) -> None:
        self.bridge_manager.execute_request(
            request, lambda: self._store_signed(run, request)
        )

    def _store_signed(self, run: FundingRun, request: ProviderRequest) -> None:
        """Store the run, and raise unless the file holds the transaction just signed."""
        self._store(run)
        stored_run = self.load(run.id)
        stored = next(
            r
            for r in stored_run.source_requests + stored_run.swap_requests
            if r.id == request.id
        )
        if stored.execution_data != request.execution_data:
            raise OSError(f"Funding run {run.id} was not written.")

    @staticmethod
    def _leftover_token(run: FundingRun) -> str:
        """Destination token that unused funds arrive in: what a later swap pays with."""
        if run.exact:
            return run.source_token
        return next(
            (
                r.params["from"]["token"]
                for r in run.swap_requests
                if r.params["from"]["token"] != NATIVE
            ),
            NATIVE,
        )

    def _sweep_leftover(self, run: FundingRun) -> None:
        """Have the leg delivering the leftover token spend everything received."""
        destination = Chain(run.destination_chain)
        token = run.source_token
        leg = next(
            (
                r
                for r in run.source_requests
                if r.params["to"]["chain"] == destination.value
                and r.params["to"]["token"] == self._leftover_token(run)
            ),
            None,
        )
        # A leg that already carries from.amount was swept before a retry.
        if leg is None or "amount" in leg.params["from"]:
            return
        # Funds held before the run only ever pay for the raw quote.
        surplus = self._received(run) - max(
            self._needed(run), int(run.prior_received or 0)
        )
        if token == NATIVE:
            # Leaves the quoted gas once more, in case gas costs more at send time.
            surplus -= sum(
                self._source_amount(r, NATIVE) - self._leg_input(r, NATIVE)
                for r in run.source_requests
            )
        if surplus <= 0:
            return
        params = copy.deepcopy(leg.params)
        params["from"]["amount"] = self._leg_input(leg, token) + surplus
        if token == NATIVE:
            # A 1:1 native bridge sends to.amount; Relay ignores it on exact input.
            params["to"]["amount"] = params["from"]["amount"]
        (fresh,) = self.bridge_manager.quote_requests([params]).provider_requests
        promised = int(leg.params["to"]["amount"])
        if fresh.status != ProviderRequestStatus.QUOTE_DONE:
            reason = fresh.quote_data.message if fresh.quote_data else "quote failed"
        elif self.bridge_manager.provider_for(fresh).min_output(fresh) < promised:
            reason = f"it would deliver less than {promised}"
        else:
            run.unswept_to_amount = BigInt(promised)
            self._replace_requests(run, {leg.id: fresh})
            return
        # The requested tokens still arrive; the leftover stays behind.
        self.logger.warning(
            f"[FUNDING RUN] {run.id} leftover of {surplus} not swept: {reason}"
        )

    def _needed(self, run: FundingRun) -> int:
        """What the unsent source leg takes, at prices a retry may have changed."""
        if run.direct_amount is None:
            return self._raw_required(run)
        return (
            int(run.direct_amount)
            + int(run.usdc_gas_cap or 0)
            + sum(self._source_amount(r, run.source_token) for r in run.source_requests)
        )

    def _leg_input(self, request: ProviderRequest, token: str) -> int:
        """Source-token amount a request spends, without the gas it pays."""
        if token != NATIVE:
            return self._source_amount(request, token)
        txs = self.bridge_manager.provider_for(request).get_txs(request)
        return sum(int(tx.get("value", 0)) for _, tx in txs)

    def _send_user_op(self, run: FundingRun, requests: t.List[ProviderRequest]) -> None:
        source = Chain(run.source_chain)
        sender = self._sender_factory(self._wallet())
        calls = [
            Call(
                target=tx["to"],
                value=int(tx.get("value", 0)),
                data=tx.get("data", "0x"),
            )
            for request in requests
            for _, tx in self.bridge_manager.provider_for(request).get_txs(request)
        ]
        try:
            prepared = sender.prepare_batch(source, calls, run.usdc_gas_cap)
        except GasAbstractionError as e:
            self._fail_source_steps(run, str(e))
            return
        run.user_op_hash = prepared.user_op_hash
        run.user_op_nonce = prepared.nonce
        run.user_op_block = prepared.block_number
        run.delegation_auth_nonce = prepared.authorization_nonce
        run.sending_request_ids = [r.id for r in requests]
        self._store(run)
        try:
            sender.submit(source, prepared)
        except GasAbstractionError as e:
            # Retry checks the bundler really dropped it before replacing it.
            self._fail_source_steps(run, str(e))
            return
        try:
            self._record_source_tx(
                run, sender.wait_for_tx_hash(source, run.user_op_hash)
            )
        except UserOperationReverted as e:
            self._fail_source_steps(run, str(e))
        except GasAbstractionError as e:
            # Reconciled against the bundler on the next tick.
            self.logger.warning(f"[FUNDING RUN] UserOp {run.user_op_hash}: {e}")

    def _record_source_tx(self, run: FundingRun, tx_hash: str) -> None:
        run.source_tx_hash = tx_hash
        # A run stored without them batched every request not yet executed.
        batched = run.sending_request_ids or [r.id for r in run.source_requests]
        run.sending_request_ids = []
        for request in run.source_requests:
            if request.execution_data is None and request.id in batched:
                self.bridge_manager.provider_for(request).record_external_execution(
                    request, tx_hash
                )
        self._store(run)

    def _user_op_state(self, run: FundingRun, check_dropped: bool) -> str:
        """Record the stored UserOp's receipt if it has one, and say where it stands.

        Raises UserOperationReverted if it was included and reverted. A lookup
        error is USER_OP_UNKNOWN: the UserOp may still land.
        """
        source = Chain(run.source_chain)
        sender = self._sender_factory(self._wallet())
        op_hash = t.cast(str, run.user_op_hash)
        try:
            receipt = sender.get_user_op_receipt(source, op_hash)
            if receipt is None and check_dropped:
                # Asked before the nonce: a UserOp leaving the bundler because
                # it was just included is then seen as a used nonce.
                known = sender.user_op_known(source, op_hash)
                if sender.user_op_nonce_used(source, t.cast(int, run.user_op_nonce)):
                    # Only funding runs send UserOps from the Master EOA, so
                    # this one was included; the bundler may just not return
                    # its receipt (e.g. it only searches recent blocks).
                    receipt = sender.find_user_op_event(
                        source, op_hash, t.cast(int, run.user_op_block)
                    )
                    if receipt is None:
                        return USER_OP_UNKNOWN
                elif not known:
                    return USER_OP_DROPPED
        except Exception as e:  # pylint: disable=broad-except
            self.logger.warning(f"[FUNDING RUN] UserOp {op_hash} lookup failed: {e}")
            return USER_OP_UNKNOWN
        if receipt is None:
            return USER_OP_PENDING
        self._record_source_tx(run, sender.tx_hash_of(receipt))
        return USER_OP_LANDED

    def _reconcile_user_op(self, run: FundingRun) -> None:
        steps = self._source_steps(run)
        started = min((s.started_at or _now()) for s in steps)
        # Bundlers may not list a pending UserOp: only ask once it is overdue.
        overdue = _now() - started > RECEIPT_TIMEOUT
        try:
            state = self._user_op_state(run, check_dropped=overdue)
        except UserOperationReverted as e:
            self._fail_source_steps(run, str(e))
            return
        if state == USER_OP_DROPPED:
            self._fail_source_steps(
                run, f"UserOperation {run.user_op_hash} was not included."
            )
        elif state != USER_OP_LANDED:
            if _now() - started > USER_OP_RESOLUTION_TIMEOUT:
                self._fail_source_steps(run, MESSAGE_AWAITING_CONFIRMATION)
                return
            for step in steps:
                self._mark_slow(step)

    def _advance_swap(self, run: FundingRun, step: FundingRunStep) -> None:
        (request,) = run.requests_of(step)
        if not _is_unsent(request):
            self._track(run, step)
            self._mark_slow(step)
            return
        if step.status == FundingStepStatus.PROCESSING:
            if request.execution_data is not None:
                request.status = ProviderRequestStatus.EXECUTION_FAILED
            step.status = FundingStepStatus.FAILED
            step.message = "Interrupted before the swap was confirmed."
            return
        if request.execution_data is None:
            if (
                request.quote_data is None
                or _now()
                > request.quote_data.timestamp + DEFAULT_BUNDLE_VALIDITY_PERIOD
            ):
                self._remember_price(run, request)
                self.bridge_manager.provider_for(request).quote(request)
            if request.status == ProviderRequestStatus.QUOTE_FAILED:
                step.status = FundingStepStatus.FAILED
                step.message = (
                    request.quote_data.message
                    if request.quote_data
                    else "Quote failed."
                )
                return
            if not self._may_send(run, [step], [request]):
                return
        step.status = FundingStepStatus.PROCESSING
        step.started_at = _now()
        self._store(run)
        self._execute(run, request)

    def _advance_safe(self, run: FundingRun, step: FundingRunStep) -> None:
        destination = Chain(run.destination_chain)
        step.status = FundingStepStatus.PROCESSING
        step.started_at = _now()
        self._store(run)
        wallet = self._wallet()
        try:
            result = wallet.create_safe_and_transfer_excess(
                chain=destination, backup_owner=run.backup_owner
            )
        except BackupOwnerNotLinkedError as e:
            if wallet.canonical_backup_owner is None:
                raise
            raise BackupOwnerChangedError(str(e)) from e
        if (
            result["status"] == CreateSafeStatus.SAFE_CREATION_FAILED
            or result["transfer_errors"]
        ):
            step.status = FundingStepStatus.FAILED
            step.message = result["message"]
            return
        tx_hash = result["create_tx"] or next(
            iter(result["transfer_txs"].values()), None
        )
        step.tx_hash = tx_hash
        if tx_hash:
            step.explorer_link = EXPLORER_URL[destination]["tx"].format(tx_hash=tx_hash)
        step.status = FundingStepStatus.DONE
        step.finished_at = _now()

    @staticmethod
    def _mark_slow(step: FundingRunStep) -> None:
        """Flag a step running well past its ETA ("Taking longer than usual")."""
        if step.status != FundingStepStatus.PROCESSING or step.started_at is None:
            return
        threshold = max(SLOW_STEP_MIN_SECONDS, 2 * (step.eta_seconds or 0))
        step.is_slow = _now() - step.started_at > threshold

    # --- delegation clearing --------------------------------------------------

    def _clear_delegation(self, run: FundingRun) -> None:
        """Reset the source-chain delegation; failures never fail the run."""
        if not self._has_step(run, STEP_CLEAR_DELEGATION) or run.delegation_cleared:
            return
        step = run.step(STEP_CLEAR_DELEGATION)
        source = Chain(run.source_chain)
        try:
            sent = step.status == FundingStepStatus.PROCESSING and step.tx_hash
            if (
                sent
                and self._sender_factory(self._wallet()).delegation_of(source) is None
            ):
                self._delegation_cleared(run, step)
                return
            if (
                step.started_at
                and step.status != FundingStepStatus.PENDING
                and _now() - step.started_at < CLEAR_DELEGATION_RETRY_SECONDS
            ):
                return
            if step.request_ids:
                self._track(run, step)
                # The clearing gas is still being swapped in on the source
                # chain. A failed swap does not stop the attempt: the Master
                # EOA may hold native anyway. Nor does one never sent, from a
                # FAILED run that was cancelled.
                if any(
                    r.execution_data is not None
                    and r.status
                    not in (
                        ProviderRequestStatus.EXECUTION_DONE,
                        ProviderRequestStatus.EXECUTION_FAILED,
                    )
                    for r in run.requests_of(step)
                ):
                    step.status = FundingStepStatus.PENDING
                    self._store(run)
                    return
            sender = self._sender_factory(self._wallet())
            step.status = FundingStepStatus.PROCESSING
            step.started_at = _now()
            self._store(run)
            if sender.delegation_of(source) is not None:
                run.clear_delegation_tx_hash = self._wallet().clear_delegation(source)
                step.tx_hash = run.clear_delegation_tx_hash
            if sender.delegation_of(source) is not None:
                if not self._is_mined(source, t.cast(str, step.tx_hash)):
                    self._store(run)  # confirmed on a later tick
                    return
                raise GasAbstractionError("Delegation still present after clearing.")
            self._delegation_cleared(run, step)
        except Exception as e:  # pylint: disable=broad-except
            # Custody is unaffected either way; retried in the background.
            step.status = FundingStepStatus.FAILED
            step.message = str(e)
            self._store(run)
            self.logger.warning(
                f"[FUNDING RUN] Clearing delegation for {run.id} failed: {e}"
            )

    def _delegation_cleared(self, run: FundingRun, step: FundingRunStep) -> None:
        step.status = FundingStepStatus.DONE
        step.finished_at = _now()
        run.delegation_cleared = True
        self._store(run)
        pointer = self._pointer()
        if run.id in pointer.pending_clear_run_ids:
            pointer.pending_clear_run_ids.remove(run.id)
            pointer.store()

    @staticmethod
    def _is_mined(chain: Chain, tx_hash: str) -> bool:
        try:
            get_default_ledger_api(chain).api.eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            return False
        return True

    # --- background loop ------------------------------------------------------

    def reconcile(self) -> None:
        """Start-up reconciliation of pending delegation clearing."""
        with self._lock:
            self._retry_pending_clears(now=True)

    def _retry_pending_clears(self, now: bool = False) -> None:
        """Retry clearing for each terminal run whose delegation may remain."""
        for run_id in list(self._pointer().pending_clear_run_ids):
            try:
                run = self.load(run_id)
                if now:
                    run.step(STEP_CLEAR_DELEGATION).started_at = None
                # The clearing tx takes a Master EOA nonce.
                with self.funding_manager.master_eoa_lock:
                    self._clear_delegation(run)
            except FundingRunNotFoundError:
                continue
            except Exception:  # pylint: disable=broad-except
                # One broken run must not stop clearing for the others.
                self.logger.exception(
                    f"[FUNDING RUN] Pending clearing for {run_id} failed"
                )

    def _monitor_safely(self, run: FundingRun) -> None:
        """Monitor a waiting run; repeated failures surface as QUOTE_FAILED."""
        try:
            self._monitor(run)
            self._monitor_failures = 0
        except Exception:  # pylint: disable=broad-except
            self._monitor_failures += 1
            self.logger.exception(f"[FUNDING RUN] Monitoring {run.id} failed")
            if self._monitor_failures < MONITOR_FAILURE_LIMIT:
                return
            # Drop whatever the failed attempt changed in memory.
            run = self.load(run.id)
            self._set_quote_failed(run, MESSAGE_MONITOR_FAILED)
            self._store(run)

    def tick(self) -> None:
        """Advance the active run and retry pending delegation clearing."""
        with self._lock:
            run = self.active_run()
            if run is not None and not run.status.is_terminal:
                if run.status in (
                    FundingRunStatus.AWAITING_DEPOSIT,
                    FundingRunStatus.QUOTE_FAILED,
                ):
                    self._monitor_safely(run)
                elif run.status == FundingRunStatus.PROCESSING:
                    with self.funding_manager.master_eoa_lock:
                        self._advance(run)
                elif run.price_stop is not None:
                    self._refresh_available_amount(run)
            self._retry_pending_clears()

    async def run_job(self, loop: t.Optional[asyncio.AbstractEventLoop] = None) -> None:
        """Background loop advancing the run, started after login."""
        loop = loop or asyncio.get_event_loop()
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                await loop.run_in_executor(executor, self.reconcile)
            except Exception:  # pylint: disable=broad-except
                self.logger.exception("[FUNDING RUN] Reconciliation failed")
            while True:
                try:
                    await loop.run_in_executor(executor, self.tick)
                except Exception:  # pylint: disable=broad-except
                    self.logger.exception("[FUNDING RUN] Tick failed")
                await asyncio.sleep(RUN_JOB_INTERVAL)

    # --- API representation ----------------------------------------------------

    @staticmethod
    def _step_amount(step: FundingRunStep, prior: int) -> t.Optional[str]:
        if step.amount is None:
            return None
        if step.kind == FundingStepKind.RECEIVE:
            return str(max(0, int(step.amount) - prior))
        return str(step.amount)

    def run_json(self, run: FundingRun) -> t.Dict[str, t.Any]:
        """The run object returned by every /api/funding_run route."""
        source = Chain(run.source_chain)
        destination = Chain(run.destination_chain)
        required = run.required_amount
        received = int(run.received_amount)
        prior = int(run.prior_received or 0)
        # Once the deposit is accepted, the unused buffer is no longer owed.
        waiting = not any(
            s.id == STEP_RECEIVE and s.status == FundingStepStatus.DONE
            for s in run.steps
        )
        quote = None
        if required is not None and run.quoted_at is not None:
            quote = {
                "required_amount": str(max(0, int(required) - prior)),
                "received_amount": str(max(0, received - prior)),
                "outstanding_amount": str(
                    max(0, int(required) - received) if waiting else 0
                ),
                "eta_seconds": run.eta_seconds,
                "quoted_at": run.quoted_at,
                "next_refresh_at": run.quoted_at + DEFAULT_BUNDLE_VALIDITY_PERIOD,
                "exact": bool(run.exact),
                "leftover_symbol": get_asset_symbol(
                    destination, self._leftover_token(run)
                ),
            }
        return {
            "id": run.id,
            "mode": run.mode.value,
            "status": run.status.value,
            "source": {
                "chain": source.value,
                "token": run.source_token,
                "symbol": get_asset_name(source, run.source_token),
                "decimals": get_asset_decimals(source, run.source_token),
                "deposit_address": (
                    self._wallet().safes[source]
                    if self._deposits_to_safe(run)
                    else self._wallet().address
                ),
            },
            "destination": {
                "chain": destination.value,
                "wallet": (
                    "master_eoa"
                    if run.mode == FundingRunMode.SIGNER_GAS
                    else "master_safe"
                ),
            },
            "service_config_id": run.service_config_id,
            "backup_owner": run.backup_owner,
            "quote": quote,
            "quote_message": run.quote_message,
            "to_receive": [
                {
                    "token": token,
                    "symbol": get_asset_symbol(destination, token),
                    "amount": str(amount),
                }
                for token, amount in run.net_targets.items()
            ],
            "steps": [
                {
                    "id": step.id,
                    "kind": step.kind.value,
                    "status": step.status.value,
                    "token": step.token,
                    "amount": self._step_amount(step, prior),
                    "tx_hash": step.tx_hash,
                    "explorer_link": step.explorer_link,
                    "started_at": step.started_at,
                    "finished_at": step.finished_at,
                    "is_slow": bool(step.is_slow),
                    "visible": step.visible,
                }
                for step in run.steps
            ],
            "error": run.error,
            "price_stop": self._price_stop_json(run),
        }

    def _price_stop_json(self, run: FundingRun) -> t.Optional[t.Dict[str, t.Any]]:
        stop = run.price_stop
        if stop is None:
            return None
        chain, token = Chain(stop["chain"]), stop["token"]
        new_amount = int(stop["new_amount"])
        available = max(0, int(stop["balance"]) - int(stop["gas_reserve"]))
        return {
            "chain": chain.value,
            "token": token,
            "symbol": get_asset_symbol(chain, token),
            "decimals": get_asset_decimals(chain, token),
            "deposit_address": self._wallet().address,
            "new_amount": str(new_amount),
            "available_amount": str(available),
            "missing_amount": str(max(0, new_amount - available)),
            "next_refresh_at": int(stop["quoted_at"]) + DEFAULT_BUNDLE_VALIDITY_PERIOD,
        }
