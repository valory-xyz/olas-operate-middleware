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

"""Operate app CLI module."""

import asyncio
import atexit
import functools
import multiprocessing
import os
import signal
import sys
import traceback
import typing as t
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from http import HTTPStatus
from pathlib import Path
from time import time
from types import FrameType
from typing import Annotated

import aiohttp
import autonomy.chain.tx
from aea.helpers.logging import setup_logger
from clea import group, params, run
from fastapi import APIRouter, FastAPI
from fastapi import Path as FastApiPath
from fastapi import Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import ValidationError
from uvicorn.config import Config
from uvicorn.server import Server

from operate import __version__, services
from operate.account.password_limiter import PasswordLimiter, TooManyAttempts
from operate.account.user import UserAccount
from operate.bridge.bridge_manager import BridgeManager
from operate.constants import (
    AGENT_CHAT_TIMEOUT_SECONDS,
    AGENT_CHAT_URL,
    FEED_PAGE_LIMIT_DEFAULT,
    FEED_PAGE_LIMIT_MAX,
    FUNDING_RUNS_DIR,
    KEYS_DIR,
    MIN_PASSWORD_LENGTH,
    MSG_INVALID_MNEMONIC,
    MSG_INVALID_PASSWORD,
    MSG_NEW_PASSWORD_MISSING,
    OPERATE,
    OPERATE_USER_PASSWORD_ENV_VAR,
    SERVICES_DIR,
    USER_JSON,
    VERSION_FILE,
    WALLETS_DIR,
    WALLET_RECOVERY_DIR,
)
from operate.exceptions import (
    AgentReleaseLookupError,
    BackupOwnerError,
    BackupOwnerInvalidError,
    EnvVariableNotAllowedError,
    RecoveryModuleNotEnabledError,
    RetiredStakingProgramError,
    SafeTransactionWouldRevertError,
    ServicePackageDownloadError,
    ServicePackageNotAllowedError,
)
from operate.funding_run.manager import (
    FundingRunConflictError,
    FundingRunError,
    FundingRunManager,
    FundingRunNotFoundError,
)
from operate.keys import KeysManager
from operate.ledger import get_default_rpc
from operate.ledger.profiles import DEFAULT_NEW_SAFE_FUNDS
from operate.migration import MigrationManager
from operate.operate_http.launch import (
    JsonWritesMiddleware,
    LaunchConfig,
    LaunchTokenMiddleware,
    detach_stdin,
    read_launch_config,
    require_token,
)
from operate.operate_http.request_log import RequestSummaryMiddleware
from operate.operate_http.route_checks import (
    ACCOUNT_NOT_FOUND_ERROR,
    INVALID_PASSWORD_ERROR,
    RouteCheck,
    USER_NOT_LOGGED_IN_ERROR,
    add_route_check_handler,
    add_too_many_attempts_handler,
    declares,
)
from operate.operate_types import (
    AccountStatus,
    Chain,
    ChainAmounts,
    ChatRequest,
    DeploymentStatus,
    FundRecoveryExecuteRequest,
    FundRecoveryScanRequest,
    LedgerType,
    PearlStore,
    Version,
)
from operate.quickstart.analyse_logs import analyse_logs
from operate.quickstart.claim_staking_rewards import claim_staking_rewards
from operate.quickstart.reset_configs import reset_configs
from operate.quickstart.reset_password import reset_password
from operate.quickstart.reset_staking import reset_staking
from operate.quickstart.run_service import run_service
from operate.quickstart.stop_service import stop_service
from operate.quickstart.terminate_on_chain_service import terminate_service
from operate.redaction import PASSWORD_KIND, install_redaction, register_held_value
from operate.services.agent_assets import AgentRelease, check_agent_release
from operate.services.deployment_runner import (
    PortInUseError,
    stop_deployment_manager,
)
from operate.services.fund_recovery_manager import FundRecoveryManager
from operate.services.funding_manager import FundingInProgressError, FundingManager
from operate.services.health_checker import HealthChecker
from operate.services.prestart_check import run_prestart_check
from operate.services.service import (
    Deployment,
    Service,
    changes_package_source,
    resulting_package_source,
)
from operate.settings import Settings
from operate.startup_files import (
    StartupFilesCheck,
    finished_wallet_signs,
    holds_account_data,
    make_upgrade_copy,
    move_unfinished_wallet,
    start_failure_of,
)
from operate.utils import (
    is_disk_full,
    kill_file,
    kill_route,
    operate_home,
    replace_file_text,
)
from operate.utils.gnosis import Transfer
from operate.utils.locks import KeyedLocks
from operate.utils.single_instance import AppSingleInstance, ParentWatchdog
from operate.validators import (
    SAFE_ID_PATTERN,
    SAFE_ID_RE,
    validated_safe_id,
)
from operate.wallet.master import (
    InsufficientFundsException,
    MasterWallet,
    MasterWalletManager,
)
from operate.wallet.wallet_recovery_manager import (
    WalletRecoveryError,
    WalletRecoveryManager,
)

T = t.TypeVar("T")

# TODO Backport to Open Autonomy
autonomy.chain.tx.ERRORS_TO_RETRY |= {"replacement transaction underpriced"}


DEFAULT_MAX_RETRIES = 3
MSG_INVALID_FUNDING_RUN = "Invalid funding run request."
TRY_TO_SHUTDOWN_PREVIOUS_INSTANCE = True

logger = setup_logger(name="operate")


def service_not_found_error(service_config_id: str) -> JSONResponse:
    """Service not found error response"""
    return JSONResponse(
        content={"error": f"Service {service_config_id} not found"},
        status_code=HTTPStatus.NOT_FOUND,
    )


def _log_backup_owner_refusal(context: str, e: BackupOwnerError) -> None:
    """Log a refused backup owner; an unreadable Safe is an error, with its traceback."""
    if e.http_status == HTTPStatus.BAD_REQUEST:
        logger.warning(f"{context} refused ({e.error_code}): {e}")
    else:
        logger.error(f"{context} failed ({e.error_code}): {e}", exc_info=e)


async def forward_chat_to_agent(text: str, client_id: str) -> Response:
    """Forward a chat message to the running agent and pass its answer through.

    :param text: the user's message.
    :param client_id: the id Pearl generated for the message.
    :return: the agent's status and body unchanged, or 503 / 504 if it cannot chat.
    """
    timeout = aiohttp.ClientTimeout(total=AGENT_CHAT_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                AGENT_CHAT_URL, json={"text": text, "client_id": client_id}
            ) as resp:
                # Agents released before chat answer the unknown route with these.
                if resp.status in (
                    HTTPStatus.BAD_REQUEST,
                    HTTPStatus.NOT_FOUND,
                    HTTPStatus.METHOD_NOT_ALLOWED,
                ):
                    logger.warning(f"Agent chat route answered {resp.status}.")
                    return JSONResponse(
                        content={"error": "The agent does not support chat."},
                        status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                    )
                return Response(
                    content=await resp.read(),
                    status_code=resp.status,
                    media_type=resp.headers.get(aiohttp.hdrs.CONTENT_TYPE),
                )
    # Before ClientError: aiohttp's timeout errors subclass both.
    except asyncio.TimeoutError:
        logger.warning(
            f"Agent chat did not answer within {AGENT_CHAT_TIMEOUT_SECONDS} seconds."
        )
        return JSONResponse(
            content={"error": "The agent did not reply in time."},
            status_code=HTTPStatus.GATEWAY_TIMEOUT,
        )
    except aiohttp.ClientError as e:
        logger.warning(f"Agent chat cannot be reached: {e!r}")
        return JSONResponse(
            content={"error": "The agent cannot be reached."},
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
        )


class ValidatedServiceRoute(APIRoute):
    """APIRoute that validates user-supplied path params before dispatch.

    Any route mounted on a router with ``route_class=ValidatedServiceRoute``
    has each entry in ``PATH_PARAM_PATTERNS`` checked against the path value
    of the same name; a value that fails its regex produces a 400 response
    before the handler runs. Path params not listed here are unaffected.

    The same :data:`SAFE_ID_PATTERN` is also declared per-handler via
    ``fastapi.Path(pattern=...)`` so CodeQL recognises a taint-sanitisation
    barrier at the function signature; this middleware exists to keep the
    400 + ``{"error": ...}`` response contract uniform across the API
    (FastAPI/pydantic's native rejection would otherwise emit a 422 with
    a verbose pydantic error envelope).
    """

    PATH_PARAM_PATTERNS: t.ClassVar[t.Mapping[str, t.Pattern[str]]] = {
        "service_config_id": SAFE_ID_RE,
        "achievement_id": SAFE_ID_RE,
    }

    @staticmethod
    def _invalid_response(param_name: str) -> JSONResponse:
        """Return a 400 response for a malformed path parameter."""
        return JSONResponse(
            content={"error": f"Invalid {param_name}."},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    def get_route_handler(self) -> t.Callable:  # type: ignore[type-arg]
        """Wrap the default handler with path-param validation."""
        original_handler = super().get_route_handler()

        async def custom_handler(request: Request) -> JSONResponse:
            for name, pattern in self.PATH_PARAM_PATTERNS.items():
                value = request.path_params.get(name)
                if value is not None and not pattern.fullmatch(value):
                    return self._invalid_response(name)
            return await original_handler(request)

        return custom_handler


class OperateApp:  # pylint: disable=too-many-instance-attributes
    """Operate app."""

    def __init__(
        self,
        home: t.Optional[Path] = None,
    ) -> None:
        """Initialize object."""
        self._path = operate_home(home)
        self._services = self._path / SERVICES_DIR
        self._keys = self._path / KEYS_DIR
        self.setup()
        unreadable_agents = StartupFilesCheck(self._path).run()
        self._backup_operate_if_new_version()

        # Taken out of the environment so no agent or other child process inherits it.
        self._password: t.Optional[str] = os.environ.pop(
            OPERATE_USER_PASSWORD_ENV_VAR, None
        )
        if self._password is not None:
            register_held_value(self._password, PASSWORD_KIND)
        self._password_limiter = PasswordLimiter(load_account=lambda: self.user_account)
        self._keys_manager: KeysManager = KeysManager(
            path=self._keys,
            logger=logger,
            password=self._password,
        )

        self._wallet_manager = MasterWalletManager(
            path=self._path / WALLETS_DIR,
            password=self.password,
        )
        self.settings: Settings = Settings(
            wallet_manager=self.wallet_manager, path=self._path
        )
        self._wallet_manager.setup()
        self._funding_manager = FundingManager(
            keys_manager=self._keys_manager,
            wallet_manager=self._wallet_manager,
            logger=logger,
        )
        self._funding_run_manager: t.Optional[FundingRunManager] = None
        # One set for the process: every request, the health checker and the
        # funding job build their own ServiceManager but share the master Safes.
        self._chain_tx_locks: KeyedLocks[str] = KeyedLocks()

        self._migration_manager = MigrationManager(self._path, logger)
        self._migration_manager.migrate_user_account()
        self._migration_manager.migrate_services(
            self.service_manager(), unreadable_agents
        )
        self._migration_manager.migrate_wallets(self.wallet_manager)
        self._migration_manager.migrate_qs_configs()
        self._migration_manager.migrate_pearl_store()

    @property
    def password_limiter(self) -> PasswordLimiter:
        """The limiter every HTTP route that checks the account password goes through."""
        return self._password_limiter

    @property
    def password(self) -> t.Optional[str]:
        """Get the password."""
        return self._password

    @password.setter
    def password(self, value: t.Optional[str]) -> None:
        """Set the password."""
        if value is not None:
            register_held_value(value, PASSWORD_KIND)
        self._password = value
        self._keys_manager.password = value
        self._wallet_manager.password = value
        self.settings.wallet_manager.password = value
        self._migration_manager.migrate_keys(self._keys_manager)

    def _backup_operate_if_new_version(self) -> None:
        """Copy the files that matter most for a new major or minor version, or if the version file is missing or damaged."""
        current_version = Version(__version__)
        version_file = self._path / VERSION_FILE
        try:
            found_version = self._stored_version(version_file)
        except OSError:
            # Without it, every start would look like an upgrade and make a copy
            logger.error(f"Could not read {version_file}; no backup.", exc_info=True)
            return
        if found_version is None:
            found_version = Version("0.10.21")  # first version with version file
        elif (current_version.major, current_version.minor) <= (
            found_version.major,
            found_version.minor,
        ):
            return

        backup_path = self._path.parent / f"{OPERATE}_v{found_version}_bak"
        if backup_path.exists():
            logger.info(f"Backup directory {backup_path} already exists.")
            backup_path = (
                self._path.parent / f"{OPERATE}_v{found_version}_bak_{int(time())}"
            )

        logger.info(f"Backing up existing {OPERATE} directory to {backup_path}")
        try:
            make_upgrade_copy(self._path, backup_path)
            logger.info("Backup completed.")
        except Exception:  # pylint: disable=broad-except
            logger.error("Backup failed; starting without it.", exc_info=True)

        # Recorded after a failed copy too: by the next start the upgrade has changed the files.
        try:
            replace_file_text(version_file, str(current_version))
        except OSError:
            logger.error(
                f"Could not record the new version in {version_file}.", exc_info=True
            )

    @staticmethod
    def _stored_version(version_file: Path) -> t.Optional[Version]:
        """The version recorded by the last start; None if it is missing or damaged."""
        try:
            text = version_file.read_text()
            if not text.strip():
                raise ValueError("The version file is empty.")
            return Version(text)
        except FileNotFoundError:
            return None
        except ValueError as e:
            # Only the type: the message can hold what the file says.
            logger.warning(
                f"Damaged {version_file}; treating it as missing: {type(e).__name__}."
            )
            return None

    def create_user_account(self, password: str) -> UserAccount:
        """Create a user account; raises if ``account_refusal`` gives a reason."""
        refusal = self.account_refusal
        if refusal is not None:
            raise FileExistsError(refusal)
        self.password = password
        return UserAccount.new(
            password=password,
            path=self._path / USER_JSON,
        )

    def create_wallet(
        self, ledger_type: LedgerType
    ) -> t.Tuple[MasterWallet, t.List[str]]:
        """Create the first wallet, also after a creation that stopped halfway; raises if one was finished before."""
        signs = finished_wallet_signs(self._path)
        if signs:
            raise FileExistsError(
                f"No wallet created: there is data of a finished one: {', '.join(signs)}."
            )
        move_unfinished_wallet(self._path)
        return self.wallet_manager.create(ledger_type=ledger_type)

    async def update_password(self, old_password: str, new_password: str) -> None:
        """Updates current password once the password limiter has checked ``old_password``, before any other password check can start."""
        if not await self.password_limiter.check(
            old_password,
            on_valid=functools.partial(
                self._change_password, old_password, new_password
            ),
        ):
            raise ValueError(MSG_INVALID_PASSWORD)

    def _change_password(self, old_password: str, new_password: str) -> None:
        """Updates current password; ``old_password`` is already checked, and the wallet accepts either password so an interrupted change can be retried."""
        if not new_password:
            raise ValueError(MSG_NEW_PASSWORD_MISSING)

        if not (
            self.wallet_manager.is_password_valid(old_password)
            or self.wallet_manager.is_password_valid(new_password)
        ):
            raise ValueError(MSG_INVALID_PASSWORD)

        # Both managers read their own ``password`` attribute as the
        # current-password attempt; pin both to old_password so an
        # already-migrated keystore or key file takes the fallback path
        # on a retry that follows a partially-applied previous attempt.
        self.wallet_manager.password = old_password
        self._keys_manager.password = old_password
        self.wallet_manager.update_password(new_password)
        broken = self._keys_manager.update_password(new_password)
        if broken:
            raise ValueError(
                "Some agent keys cannot be decrypted with the current or the "
                f"new password: {', '.join(broken)}"
            )
        self.user_account.force_update(new_password)

    def update_password_with_mnemonic(self, mnemonic: str, new_password: str) -> None:
        """Updates current password using the mnemonic.

        The seed-phrase flow is for users who no longer have the password
        agent EOA keys were encrypted with. The old agent EOA key files
        are unreadable, so we:

        1. Rewrite the master keystore + ``user.json`` with the new password.
        2. Mark every old agent EOA key file ``.lost`` for audit.
        3. Mint a replacement EOA per slot in each service's
           ``agent_addresses`` and rewrite the service config in place.

        Step 3 matches the contract that
        :class:`~operate.wallet.wallet_recovery_manager.WalletRecoveryManager`
        already enforces on the full-recovery path. Without it, a service
        whose ``agent_addresses`` still references a now-``.lost``
        address fails to start with ``FileNotFoundError`` inside
        ``_build_host``.

        Retry semantics: this flow is retryable but not orphan-free. A
        crash between step 2 and the end of step 3 leaves freshly minted
        keys on disk that the next retry will re-``.lost`` and then
        replace. Services still converge to a valid state; the cost is
        ``.lost`` clutter in the keys directory.
        """

        if not new_password:
            raise ValueError(MSG_NEW_PASSWORD_MISSING)

        mnemonic = mnemonic.strip().lower()
        if not self.wallet_manager.is_mnemonic_valid(mnemonic):
            raise ValueError(MSG_INVALID_MNEMONIC)

        self.wallet_manager.update_password_with_mnemonic(mnemonic, new_password)
        self.user_account.force_update(new_password)
        failed = self._keys_manager.discard_all()
        if failed:
            # Wallet + user.json are already on new_password by this point,
            # but the rotation loop hasn't run, so no agent keys were
            # minted. Re-running the seed-phrase flow is safe in this
            # narrow case: wallet/user updates are idempotent and
            # discard_all skips files already marked .lost.
            raise ValueError(
                "Could not mark the following agent keys as discarded; "
                "retry the seed-phrase recovery flow to finish the "
                f"discard step: {', '.join(failed)}"
            )

        # Replacement EOAs must be encrypted under new_password so the
        # service can decrypt them on start. Pin keys_manager explicitly
        # rather than relying on the login state at the caller.
        self._keys_manager.password = new_password
        all_services, all_loaded = self.service_manager().get_all_services()
        if not all_loaded:
            # ServiceManager already logged the per-service load failure;
            # surface it here too so the operator knows some services were
            # NOT rotated and will still hit FileNotFoundError on start.
            logger.warning(
                "Some service configs failed to load during agent EOA "
                "rotation; their agent_addresses still point at .lost "
                "key files and will fail to start. Fix the service "
                "configs and re-run the seed-phrase recovery flow."
            )
        for service in all_services:
            if not service.agent_addresses:
                continue
            service.agent_addresses = [
                self._keys_manager.create() for _ in service.agent_addresses
            ]
            service.store()

    def service_manager(
        self, skip_dependency_check: t.Optional[bool] = False
    ) -> services.manage.ServiceManager:
        """Load service manager."""
        return services.manage.ServiceManager(
            path=self._services,
            keys_manager=self.keys_manager,
            wallet_manager=self.wallet_manager,
            funding_manager=self.funding_manager,
            logger=logger,
            skip_dependency_check=skip_dependency_check,
            chain_tx_locks=self._chain_tx_locks,
        )

    @property
    def funding_manager(self) -> FundingManager:
        """Load funding manager."""
        return self._funding_manager

    @property
    def user_account(self) -> t.Optional[UserAccount]:
        """Load user account."""
        if (self._path / USER_JSON).exists():
            return UserAccount.load(self._path / USER_JSON)
        return None

    @property
    def account_status(self) -> AccountStatus:
        """Whether there is an account, or other data says that its file is missing."""
        if self.user_account is not None:
            return "ready"
        return "missing" if holds_account_data(self._path) else "none"

    @property
    def account_refusal(self) -> t.Optional[str]:
        """Why no account may be created here, if so."""
        refusals: t.Dict[AccountStatus, t.Optional[str]] = {
            "ready": "Account already exists.",
            "missing": "The account file is missing, but other account data exists.",
            "none": None,
        }
        return refusals[self.account_status]

    @property
    def keys_manager(self) -> KeysManager:
        """Load keys manager."""
        return self._keys_manager

    @property
    def wallet_manager(self) -> MasterWalletManager:
        """Load wallet manager."""
        return self._wallet_manager

    @property
    def wallet_recovery_manager(self) -> WalletRecoveryManager:
        """Load wallet recovery manager."""
        manager = WalletRecoveryManager(
            path=self._path / WALLET_RECOVERY_DIR,
            wallet_manager=self.wallet_manager,
            service_manager=self.service_manager(),
            logger=logger,
        )
        return manager

    @property
    def bridge_manager(self) -> BridgeManager:
        """Load bridge manager."""
        manager = BridgeManager(
            path=self._path / "bridge",
            wallet_manager=self.wallet_manager,
            logger=logger,
        )
        return manager

    @property
    def funding_run_manager(self) -> FundingRunManager:
        """Load the funding run manager.

        Cached, unlike `bridge_manager`: it owns the lock that serialises
        run mutations between API handlers and the background job.
        """
        if self._funding_run_manager is None:
            self._funding_run_manager = FundingRunManager(
                path=self._path / FUNDING_RUNS_DIR,
                wallet_manager=self.wallet_manager,
                bridge_manager=self.bridge_manager,
                funding_manager=self.funding_manager,
                service_manager=self.service_manager,
                logger=logger,
            )
        return self._funding_run_manager

    def setup(self) -> None:
        """Make the root directory."""
        self._path.mkdir(exist_ok=True)
        self._services.mkdir(exist_ok=True)
        self._keys.mkdir(exist_ok=True)

    @property
    def kill_file(self) -> Path:
        """The file holding this app's kill route secret."""
        return kill_file(self._path)

    @property
    def json(self) -> dict:
        """Json representation of the app."""
        return {
            "name": "Operate HTTP server",
            "version": (__version__),
            "home": str(self._path),
        }


def create_app(  # pylint: disable=too-many-locals, unused-argument, too-many-statements
    home: t.Optional[Path] = None,
    *,
    launch: LaunchConfig,
) -> FastAPI:
    """Create FastAPI object."""
    require_token(launch["token"])
    HEALTH_CHECKER_OFF = os.environ.get("HEALTH_CHECKER_OFF", "0") == "1"
    number_of_fails = int(
        os.environ.get(
            "HEALTH_CHECKER_TRIES", str(HealthChecker.NUMBER_OF_FAILS_DEFAULT)
        )
    )

    if HEALTH_CHECKER_OFF:
        logger.warning("Healthchecker is off!!!")
    operate = OperateApp(home=home)

    funding_job: t.Optional[asyncio.Task] = None
    funding_run_job: t.Optional[asyncio.Task] = None
    maintenance_task: t.Optional[asyncio.Task] = None
    health_checker = HealthChecker(
        operate.service_manager(), number_of_fails=number_of_fails, logger=logger
    )
    kill_route_id = uuid.uuid4().hex
    kill_endpoint = kill_route(kill_route_id)
    try:
        operate.kill_file.write_text(kill_route_id)
    except OSError as e:
        if not is_disk_full(e):
            raise
        # The next start can still stop this one through its port.
        logger.warning("Could not write the kill file: the disk is full.")
    thread_pool_executor = ThreadPoolExecutor(max_workers=12)
    # Only the event loop touches this, so asyncio.Lock needs no thread guard.
    service_update_locks: t.DefaultDict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def run_in_executor(fn: t.Callable[..., T], *args: t.Any) -> T:
        loop = asyncio.get_event_loop()
        future = loop.run_in_executor(thread_pool_executor, fn, *args)
        res = await future
        exception = future.exception()
        if exception is not None:  # pragma: no cover
            raise exception  # pragma: no cover
        return res

    def schedule_healthcheck_job(
        service_config_id: str,
    ) -> None:
        """Schedule a healthcheck job."""
        if not HEALTH_CHECKER_OFF:
            # dont start health checker if it's switched off
            health_checker.start_for_service(service_config_id)

    def schedule_funding_job() -> None:
        """Schedule the funding job."""
        cancel_funding_job()  # cancel previous job if any
        logger.info("Starting the funding job")

        loop = asyncio.get_event_loop()
        nonlocal funding_job
        funding_job = loop.create_task(
            operate.funding_manager.funding_job(
                service_manager=operate.service_manager(),
                loop=loop,
            )
        )

    def cancel_funding_job() -> None:
        """Cancel funding job."""
        nonlocal funding_job
        if funding_job is None:
            return

        status = funding_job.cancel()
        if status:
            funding_job = None  # pragma: no cover
        else:
            logger.info("Funding job cancellation failed")

    def cancel_funding_run_job() -> None:
        """Cancel the funding run job."""
        nonlocal funding_run_job
        if funding_run_job is not None:
            funding_run_job.cancel()
            funding_run_job = None

    def post_login_schedule() -> None:
        """Schedule that runs right after login."""
        # service_maintenance never raises; failures are logged inside.
        # Keep a reference to the task: the event loop only holds weak
        # references, so a fire-and-forget task may be garbage collected.
        nonlocal maintenance_task
        maintenance_task = asyncio.get_running_loop().create_task(
            run_in_executor(operate.service_manager().service_maintenance)
        )
        # Signing needs the keystore, so the run only advances once logged in.
        nonlocal funding_run_job
        cancel_funding_run_job()
        funding_run_job = asyncio.get_running_loop().create_task(
            operate.funding_run_manager.run_job()
        )

    def recover_stale_deployment_statuses() -> None:
        """Heal services left mid-transition by a crash before pausing them."""
        service_manager = operate.service_manager()
        for service in service_manager.get_all_services()[0]:
            service_config_id = service.service_config_id
            # A full disk must not stop a start that has nothing to reset
            if not Deployment.exists_at(service.path):
                continue
            try:
                deployment = service.deployment
                if deployment.recover_stale_transition_status():
                    logger.warning(
                        f"Recovered service {service_config_id} from a stale "
                        f"transitional deployment status (set to BUILT)."
                    )
            except Exception as e:  # pylint: disable=broad-except
                if is_disk_full(e):
                    raise
                logger.exception(
                    f"Could not check the deployment of {service_config_id}. but continue"
                )

    def pause_all_services_on_startup() -> None:
        logger.info("Stopping services on startup...")
        recover_stale_deployment_statuses()
        pause_all_services()
        logger.info("Stopping services on startup done.")

    def pause_all_services() -> None:
        logger.info("Pause all services")
        service_manager = operate.service_manager()
        if not service_manager.validate_services():
            logger.error(
                "Some services are not valid. Only pausing the valid services."
            )

        service_config_ids = [
            service.service_config_id
            for service in service_manager.get_all_services()[0]
        ]

        for service_config_id in service_config_ids:
            logger.info(f"Stopping service {service_config_id=}")
            if not operate.service_manager().exists(
                service_config_id=service_config_id
            ):
                continue
            try:
                deployment = (
                    operate.service_manager()
                    .load(service_config_id=service_config_id)
                    .deployment
                )
                if deployment.status == DeploymentStatus.DELETED:
                    continue
                logger.info(f"stopping service {service_config_id}")
                deployment.stop(force=True)
            except Exception:  # pylint: disable=broad-except
                logger.exception(
                    f"Deployment {service_config_id} stopping failed. but continue"
                )
            logger.info(f"Cancelling funding job for {service_config_id}")
            health_checker.stop_for_service(service_config_id=service_config_id)
        logger.info("Services paused")

    def pause_all_services_on_exit(signum: int, frame: t.Optional[FrameType]) -> None:
        logger.info("Stopping services on exit...")
        pause_all_services()
        logger.info("Stopping services on exit done.")

    signal.signal(signal.SIGINT, pause_all_services_on_exit)
    signal.signal(signal.SIGTERM, pause_all_services_on_exit)

    # on backend app started we assume there are now started agents, so we force to pause all
    pause_all_services_on_startup()
    operate.service_manager().remove_key_copies_of_stopped_services()

    # stop all services at  middleware exit
    atexit.register(pause_all_services)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async def stop_app():
            logger.info("Stopping services due to parent death...")
            stop_deployment_manager()
            await run_in_executor(pause_all_services)
            app._server.should_exit = True  # pylint: disable=protected-access
            logger.info("App stopped due to parent death.")

        watchdog = ParentWatchdog(on_parent_exit=stop_app)
        watchdog.start()

        yield  # --- app is running ---

        with suppress(Exception):
            cancel_funding_job()

        with suppress(Exception):
            cancel_funding_run_job()

        with suppress(Exception):
            await watchdog.stop()

    app = FastAPI(lifespan=lifespan)
    app.state.operate = operate
    add_route_check_handler(app)
    add_too_many_attempts_handler(app)

    # Sub-router carrying every endpoint that reads a ``service_config_id``
    # from the URL path. ``ValidatedServiceRoute`` rejects malformed values
    # before the handler runs, so individual handlers do not need to repeat
    # the check.
    service_router = APIRouter(route_class=ValidatedServiceRoute)

    # Starlette runs the last-added middleware first; the request summary is added last so it sees the final status.
    app.add_middleware(JsonWritesMiddleware)
    app.add_middleware(
        LaunchTokenMiddleware,
        token=launch["token"],
        token_free_path=kill_endpoint,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[launch["allowed_origin"]],
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def handle_internal_server_error(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Error {str(e)}\n{traceback.format_exc()}")
            return JSONResponse(
                content={"error": "Internal server error. Please check the logs."},
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        return response

    app.add_middleware(
        RequestSummaryMiddleware,
        logger=logger,
        hidden_paths=frozenset({kill_endpoint}),
    )

    @app.get(
        kill_endpoint,
        dependencies=declares(
            RouteCheck.PUBLIC,
            reason="its path is the secret in the kill file",
        ),
    )
    async def _kill_server(request: Request) -> JSONResponse:
        """Kill backend server from inside."""
        os.kill(os.getpid(), signal.SIGINT)
        return JSONResponse(content={})

    @app.get(
        "/shutdown",
        dependencies=declares(
            RouteCheck.PUBLIC,
            reason="stops this daemon, which Pearl does when it quits",
        ),
    )
    async def _shutdown(request: Request) -> JSONResponse:
        """Kill backend server from inside."""
        logger.info("Stopping services on demand...")
        await run_in_executor(pause_all_services)
        logger.info("Stopping services on demand done.")
        app._server.should_exit = True  # pylint: disable=protected-access
        await asyncio.sleep(0.3)
        return JSONResponse(content={"stopped": True})

    @app.get("/api")
    async def _get_api(request: Request) -> JSONResponse:
        """Get API info."""

        def _fn() -> JSONResponse:
            return JSONResponse(content=operate.json)

        return await run_in_executor(_fn)

    @app.get("/api/settings")
    async def _get_settings(request: Request) -> JSONResponse:
        """Get settings."""

        def _fn() -> JSONResponse:
            return JSONResponse(content=operate.settings.json)

        return await run_in_executor(_fn)

    # --- Pearl Store API ---
    # Backed by .operate/pearl_store.json so it migrates with the .operate folder.
    _pearl_store = PearlStore(
        path=operate._path,  # pylint: disable=protected-access
        data={},
    )

    @app.get("/api/store")
    async def _get_store(request: Request) -> JSONResponse:
        """Get the full pearl store."""
        data = await run_in_executor(PearlStore.read, _pearl_store.path)
        return JSONResponse(content={"data": data}, status_code=HTTPStatus.OK)

    store_write_checks = declares(
        RouteCheck.PUBLIC, reason="Pearl's own UI store, written before login"
    )

    @app.post(
        "/api/store",
        dependencies=store_write_checks,
    )
    async def _set_store_key(request: Request) -> JSONResponse:
        """Set a key in the pearl store (supports dot-notation)."""
        body = await request.json()
        key = body.get("key")
        if not isinstance(key, str) or not key:
            return JSONResponse(
                content={"error": "Missing or invalid 'key' field."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        if any(segment == "" for segment in key.split(".")):
            return JSONResponse(
                content={
                    "error": "Invalid key: segments must be non-empty "
                    "(no leading, trailing, or consecutive dots)."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        value = body.get("value")
        await run_in_executor(_pearl_store.set_key, key, value)
        return JSONResponse(content={"success": True}, status_code=HTTPStatus.OK)

    @app.delete(
        "/api/store/{key}",
        dependencies=store_write_checks,
    )
    async def _delete_store_key(key: str) -> JSONResponse:
        """Delete a key from the pearl store (supports dot-notation)."""
        await run_in_executor(_pearl_store.delete_key, key)
        return JSONResponse(content={"success": True}, status_code=HTTPStatus.OK)

    @app.get("/api/account")
    async def _get_account(request: Request) -> JSONResponse:
        """Get account information."""

        def _fn() -> JSONResponse:
            status = operate.account_status
            return JSONResponse(
                content={"is_setup": status == "ready", "status": status}
            )

        return await run_in_executor(_fn)

    @app.post(
        "/api/account",
        dependencies=declares(
            RouteCheck.PUBLIC, reason="creates the account, and refuses when one exists"
        ),
    )
    async def _setup_account(request: Request) -> t.Dict:
        """Setup account."""
        password = (await request.json()).get("password")

        # After the last await, so that no other request can create the account in between.
        refusal = operate.account_refusal
        if refusal is not None:
            return JSONResponse(
                content={"error": refusal}, status_code=HTTPStatus.CONFLICT
            )

        if not password or len(password) < MIN_PASSWORD_LENGTH:
            return JSONResponse(
                content={
                    "error": f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        operate.create_user_account(password=password)
        return JSONResponse(content={"error": None})

    @app.put("/api/account", dependencies=declares(RouteCheck.ACCOUNT_REQUIRED))
    async def _update_password(  # pylint: disable=too-many-return-statements
        request: Request,
    ) -> t.Dict:
        """Update password."""
        data = await request.json()
        old_password = data.get("old_password")
        new_password = data.get("new_password")
        mnemonic = data.get("mnemonic")

        if not old_password and not mnemonic:
            return JSONResponse(
                content={
                    "error": "Exactly one of 'old_password' or 'mnemonic' (seed phrase) is required.",
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        if old_password and mnemonic:
            return JSONResponse(
                content={
                    "error": "Exactly one of 'old_password' or 'mnemonic' (seed phrase) is required.",
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        if not new_password or len(new_password) < MIN_PASSWORD_LENGTH:
            return JSONResponse(
                content={
                    "error": f"New password must be at least {MIN_PASSWORD_LENGTH} characters long."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        try:
            if old_password:
                await operate.update_password(old_password, new_password)
                return JSONResponse(
                    content={"error": None, "message": "Password updated successfully."}
                )
            if mnemonic:
                await operate.password_limiter.run_then_reset(
                    functools.partial(
                        operate.update_password_with_mnemonic, mnemonic, new_password
                    )
                )
                return JSONResponse(
                    content={
                        "error": None,
                        "message": "Password updated successfully using seed phrase.",
                    }
                )

            return JSONResponse(  # pragma: no cover
                content={"error": "Password update failed."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except TooManyAttempts:
            raise
        except ValueError as e:
            logger.error(f"Password update error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={"error": f"Failed to update password: {str(e)}"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Password update error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={"error": "Failed to update password. Please check the logs."},
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.get(
        "/api/account/password_limiter",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED),
    )
    async def _password_limiter_status() -> JSONResponse:
        """Whether password checks are open, slowed or locked."""
        state, retry_after = operate.password_limiter.status()
        return JSONResponse(content={"state": state.value, "retry_after": retry_after})

    @app.post("/api/account/login", dependencies=declares(RouteCheck.ACCOUNT_REQUIRED))
    async def _validate_password(request: Request) -> t.Dict:
        """Validate password."""
        data = await request.json()
        if not await operate.password_limiter.check(data["password"]):
            return INVALID_PASSWORD_ERROR

        operate.password = data["password"]
        await run_in_executor(
            operate.wallet_manager.upgrade_mnemonic_encryption, data["password"]
        )
        schedule_funding_job()
        post_login_schedule()
        return JSONResponse(
            content={"message": "Login successful."},
            status_code=HTTPStatus.OK,
        )

    @app.get("/api/wallet")
    async def _get_wallets(request: Request) -> JSONResponse:
        """Get wallets."""

        def _fn() -> JSONResponse:
            wallets = []
            for wallet in operate.wallet_manager:
                wallets.append(wallet.json)
            return JSONResponse(content=wallets)

        return await run_in_executor(_fn)

    @app.post(
        "/api/wallet",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED, RouteCheck.LOGIN_REQUIRED),
    )
    async def _create_wallet(request: Request) -> t.List[t.Dict]:
        """Create wallet"""
        data = await request.json()
        ledger_type = LedgerType(data["ledger_type"])
        manager = operate.wallet_manager
        if manager.exists(ledger_type=ledger_type):
            return JSONResponse(
                content={
                    "wallet": manager.load(ledger_type=ledger_type).json,
                    "mnemonic": None,
                }
            )
        wallet, mnemonic = operate.create_wallet(ledger_type=ledger_type)
        return JSONResponse(content={"wallet": wallet.json, "mnemonic": mnemonic})

    @app.post(
        "/api/wallet/private_key",
        dependencies=declares(
            RouteCheck.ACCOUNT_REQUIRED,
            RouteCheck.LOGIN_REQUIRED,
            RouteCheck.PASSWORD_IN_BODY,
        ),
    )
    async def _get_private_key(request: Request) -> t.List[t.Dict]:
        """Get Master EOA private key."""
        data = await request.json()
        # TODO Should fail if not provided
        ledger_type = data.get("ledger_type", LedgerType.ETHEREUM.value)
        wallet = operate.wallet_manager.load(ledger_type=LedgerType(ledger_type))
        return JSONResponse(content={"private_key": wallet.crypto.private_key})

    @app.post(
        "/api/wallet/mnemonic",
        dependencies=declares(
            RouteCheck.ACCOUNT_REQUIRED,
            RouteCheck.LOGIN_REQUIRED,
            RouteCheck.PASSWORD_IN_BODY,
        ),
    )
    async def _get_mnemonic(request: Request) -> t.List[t.Dict]:
        """Get Master EOA mnemonic."""
        data = await request.json()
        password = data.get("password")

        try:
            ledger_type = LedgerType(data.get("ledger_type"))
            wallet = operate.wallet_manager.load(ledger_type=ledger_type)
            mnemonic = wallet.decrypt_mnemonic(password=password)
            if mnemonic is None:
                return JSONResponse(
                    content={"error": "Mnemonic file does not exist."},
                    status_code=HTTPStatus.NOT_FOUND,
                )
            return JSONResponse(content={"mnemonic": mnemonic})
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Failed to retrieve mnemonic: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "Failed to retrieve mnemonic. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.get("/api/wallet/extended")
    async def _get_wallet_safe(request: Request) -> JSONResponse:
        """Get wallets."""

        def _fn() -> JSONResponse:
            wallets = []
            for wallet in operate.wallet_manager:
                wallets.append(wallet.extended_json)
            return JSONResponse(content=wallets)

        return await run_in_executor(_fn)

    @app.get("/api/wallet/safe")
    async def _get_safes(request: Request) -> JSONResponse:
        """Create wallet safe"""

        def _fn() -> JSONResponse:
            all_safes = []
            for wallet in operate.wallet_manager:
                safes = []
                if wallet.safes is not None:
                    safes = list(wallet.safes.values())
                all_safes.append({wallet.ledger_type: safes})
            return JSONResponse(content=all_safes)

        return await run_in_executor(_fn)

    @app.get("/api/wallet/safe/{chain}")
    async def _get_safe(request: Request) -> JSONResponse:
        """Get safe address"""

        def _fn() -> JSONResponse:
            chain = Chain.from_string(request.path_params["chain"])
            ledger_type = chain.ledger_type
            manager = operate.wallet_manager
            if not manager.exists(ledger_type=ledger_type):
                return JSONResponse(
                    content={"error": "No Master EOA found for this chain."},
                    status_code=HTTPStatus.NOT_FOUND,
                )
            safes = manager.load(ledger_type=ledger_type).safes
            if safes is None or safes.get(chain) is None:
                return JSONResponse(
                    content={"error": "No Master Safe found for this chain."},
                    status_code=HTTPStatus.NOT_FOUND,
                )
            return JSONResponse(
                content={
                    "safe": safes[chain],
                },
            )

        return await run_in_executor(_fn)

    async def _password_error(data: t.Any) -> t.Optional[JSONResponse]:
        """Return an error response unless the request carries the account password.

        Safe owner changes are confirmed with the account password.
        """
        password = data.get("password") if isinstance(data, dict) else None
        if not password:
            return JSONResponse(
                content={"error": "'password' is required."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        if not await operate.password_limiter.check(password):
            return INVALID_PASSWORD_ERROR
        return None

    @app.post(
        "/api/wallet/safe",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED, RouteCheck.LOGIN_REQUIRED),
    )
    async def _create_safe(  # pylint: disable=too-many-return-statements
        request: Request,
    ) -> t.List[t.Dict]:
        """Create wallet safe"""

        data = await request.json()

        if "initial_funds" in data and "transfer_excess_assets" in data:
            return JSONResponse(
                content={
                    "error": "Only specify one of 'initial_funds' or 'transfer_excess_assets', but not both."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        chain = Chain(data["chain"])
        ledger_type = chain.ledger_type
        manager = operate.wallet_manager
        if not manager.exists(ledger_type=ledger_type):
            return JSONResponse(
                content={"error": "No Master EOA found for this chain."},
                status_code=HTTPStatus.NOT_FOUND,
            )

        wallet = manager.load(ledger_type=ledger_type)
        transfer_excess_assets = (
            str(data.get("transfer_excess_assets", "false")).lower() == "true"
        )
        try:
            result = wallet.create_safe_and_transfer_excess(
                chain=chain,
                backup_owner=data.get("backup_owner"),
                initial_funds=(
                    None
                    if transfer_excess_assets
                    else data.get("initial_funds", DEFAULT_NEW_SAFE_FUNDS[chain])
                ),
            )
        except BackupOwnerError as e:
            _log_backup_owner_refusal("POST /api/wallet/safe", e)
            return JSONResponse(content=e.to_response_body(), status_code=e.http_status)
        return JSONResponse(content=result, status_code=HTTPStatus.OK)

    @app.put(
        "/api/wallet/safe",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED, RouteCheck.LOGIN_REQUIRED),
    )
    async def _update_safe(  # pylint: disable=too-many-return-statements
        request: Request,
    ) -> t.List[t.Dict]:
        """Update wallet safe — single-chain or bulk (chain == "all")."""
        data = await request.json()

        if "chain" not in data:
            return JSONResponse(
                content={"error": "'chain' is required."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        # Normalise chain to a list; "all" means every chain in the wallet.
        chain_value = data["chain"]
        manager = operate.wallet_manager

        error = await _password_error(data)
        if error is not None:
            return error

        if chain_value == "all":
            backup_owner_raw = data.get("backup_owner")
            if not backup_owner_raw:
                return JSONResponse(
                    content={
                        "error": "'backup_owner' is required when chain is 'all'."
                    },
                    status_code=HTTPStatus.BAD_REQUEST,
                )

            if not manager.exists(ledger_type=LedgerType.ETHEREUM):
                return JSONResponse(
                    content={"error": "No Master EOA found."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )

            wallet = manager.load(ledger_type=LedgerType.ETHEREUM)

            try:
                backup_owner = wallet.checked_backup_owner(backup_owner_raw)
            except BackupOwnerInvalidError as e:
                _log_backup_owner_refusal("PUT /api/wallet/safe", e)
                return JSONResponse(
                    content=e.to_response_body(), status_code=e.http_status
                )

            # Guard: trying to set the same address that is already canonical.
            if (
                wallet.canonical_backup_owner is not None
                and wallet.canonical_backup_owner == backup_owner
            ):
                return JSONResponse(
                    content={"error": "Wallet Already Linked"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )

            # Apply to all chains.
            results = []
            all_succeeded = True
            for chain in list(wallet.safes):
                try:
                    wallet.update_backup_owner(
                        chain=chain,
                        backup_owner=backup_owner,
                    )
                    results.append(
                        {
                            "chain": chain.value,
                            "updated": True,
                            "message": "Backup owner updated successfully",
                        }
                    )
                except Exception as exc:  # pylint: disable=broad-except
                    results.append(
                        {
                            "chain": chain.value,
                            "updated": False,
                            "message": f"Failed: {exc}",
                        }
                    )
                    all_succeeded = False

            # Persist the canonical backup owner after all transactions complete.
            wallet.canonical_backup_owner = backup_owner
            try:
                wallet.store_confirmed()
            except Exception:
                logger.error(
                    f"Could not save the new backup owner {backup_owner}; its changes per chain: {results}"
                )
                raise

            return JSONResponse(
                content={
                    "canonical_backup_owner": backup_owner,
                    "results": results,
                    "all_succeeded": all_succeeded,
                }
            )

        # --- Single-chain path (original behaviour) ---
        chain = Chain(chain_value)
        ledger_type = chain.ledger_type
        if not manager.exists(ledger_type=ledger_type):
            return JSONResponse(
                content={"error": "No Master EOA found for this chain."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        wallet = manager.load(ledger_type=ledger_type)
        ledger_api = wallet.ledger_api(chain=chain)

        backup_owner = data.get("backup_owner")
        if backup_owner:
            backup_owner = ledger_api.api.to_checksum_address(backup_owner)

        backup_owner_updated = wallet.update_backup_owner(
            chain=chain,
            backup_owner=backup_owner,
        )
        message = (
            "Backup owner updated successfully"
            if backup_owner_updated
            else "Backup owner is already set to this address"
        )
        return JSONResponse(
            content={
                "wallet": wallet.json,
                "chain": chain.value,
                "backup_owner_updated": backup_owner_updated,
                "message": message,
            }
        )

    @app.post(
        "/api/wallet/safe/backup_owner/sync",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED, RouteCheck.LOGIN_REQUIRED),
    )
    async def _sync_backup_owner(
        request: Request,
    ) -> JSONResponse:  # pylint: disable=unused-variable
        """Sync canonical backup owner to all chains."""
        manager = operate.wallet_manager
        if not manager.exists(ledger_type=LedgerType.ETHEREUM):
            return JSONResponse(
                content={"error": "No Master EOA found."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        wallet = manager.load(ledger_type=LedgerType.ETHEREUM)
        if not wallet.canonical_backup_owner:
            return JSONResponse(
                content={"error": "No canonical backup owner is set."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        def _fn() -> JSONResponse:
            result = wallet.sync_backup_owner()
            return JSONResponse(content=result)

        return await run_in_executor(_fn)

    @app.get("/api/wallet/safe/backup_owner/status")
    async def _backup_owner_status(
        request: Request,
    ) -> JSONResponse:  # pylint: disable=unused-variable
        """Return per-chain backup owner status."""
        if operate.user_account is None:
            return ACCOUNT_NOT_FOUND_ERROR

        if operate.password is None:
            return USER_NOT_LOGGED_IN_ERROR

        manager = operate.wallet_manager
        if not manager.exists(ledger_type=LedgerType.ETHEREUM):
            return JSONResponse(
                content={"error": "No Master EOA found."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        def _fn() -> JSONResponse:
            wallet = manager.load(ledger_type=LedgerType.ETHEREUM)
            result = wallet.backup_owner_status()
            return JSONResponse(content=result)

        return await run_in_executor(_fn)

    @app.post(
        "/api/wallet/withdraw",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED, RouteCheck.PASSWORD_IN_BODY),
    )
    async def _wallet_withdraw(request: Request) -> JSONResponse:
        """Withdraw from Master Safe / master eoa"""

        data = await request.json()
        try:
            withdraw_assets = data.get("withdraw_assets", {})
            to = data["to"]
            wallet_manager = operate.wallet_manager
            transfer_txs: t.Dict[str, t.Dict[str, t.List[str]]] = {}

            # TODO: Ensure master wallet has enough funding.
            for chain_str, tokens in withdraw_assets.items():
                chain = Chain(chain_str)
                wallet = wallet_manager.load(chain.ledger_type)
                transfer_txs[chain_str] = {}

                transfers = [
                    Transfer(to=to, asset=asset, amount=int(amount))
                    for asset, amount in tokens.items()
                ]
                if not transfers:
                    continue

                txs = wallet.transfer_batch_from_safe_then_eoa(
                    chain=chain,
                    transfers=transfers,
                )
                # Backward compatibility: each asset reports the
                # transaction list of the (shared) batched withdrawal.
                for asset in tokens:
                    transfer_txs[chain_str][asset] = txs

        except InsufficientFundsException as e:
            logger.error(f"Insufficient funds: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "Failed to withdraw funds due to insufficient funds.",
                    "transfer_txs": transfer_txs,
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Failed to withdraw funds: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={
                    "error": "Failed to withdraw funds. Please check the logs.",
                    "transfer_txs": transfer_txs,
                },
            )

        return JSONResponse(
            content={
                "error": None,
                "message": "Funds withdrawn successfully.",
                "transfer_txs": transfer_txs,
            }
        )

    @app.get("/api/v2/services")
    async def _get_services(request: Request) -> JSONResponse:
        """Get all services."""

        def _fn() -> JSONResponse:
            return JSONResponse(
                content=[
                    service.json
                    for service in operate.service_manager().get_usable_services()
                ]
            )

        return await run_in_executor(_fn)

    @app.get("/api/v2/services/validate")
    async def _validate_services(request: Request) -> JSONResponse:
        """Validate all services."""

        def _fn() -> JSONResponse:
            return JSONResponse(
                content=operate.service_manager().get_services_validity()
            )

        return await run_in_executor(_fn)

    def deployment_payload(service: Service) -> t.Dict[str, t.Any]:
        """Build the deployment payload of a service."""
        deployment_json = service.deployment.json
        deployment_json["healthcheck"] = service.get_latest_healthcheck()
        deployment_json["agent_liveness"] = health_checker.get_liveness(
            service_config_id=service.service_config_id,
            service_path=service.path,
        )
        return deployment_json

    @app.get("/api/v2/services/deployment")
    async def _get_services_deployment(request: Request) -> JSONResponse:
        """Get a service deployment."""

        def _fn() -> JSONResponse:
            service_manager = operate.service_manager()
            return JSONResponse(
                content={
                    service.service_config_id: deployment_payload(service)
                    for service in service_manager.get_usable_services()
                }
            )

        return await run_in_executor(_fn)

    @service_router.get("/api/v2/service/{service_config_id}")
    async def _get_service(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Get a service."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(
                service_config_id=safe_id,
            )
            return JSONResponse(content=service.json)

        return await run_in_executor(_fn)

    @service_router.get("/api/v2/service/{service_config_id}/deployment")
    async def _get_service_deployment(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Get a service deployment."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(service_config_id=safe_id)
            return JSONResponse(content=deployment_payload(service))

        return await run_in_executor(_fn)

    @service_router.get("/api/v2/service/{service_config_id}/achievements")
    async def _get_service_achievements(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        include_acknowledged: bool = Query(False),  # noqa: B008
    ) -> JSONResponse:
        """Get the service achievements."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(service_config_id=safe_id)
            achievements_json = service.get_achievements_notifications(
                include_acknowledged=include_acknowledged,
            )
            return JSONResponse(content=achievements_json)

        return await run_in_executor(_fn)

    @service_router.post(
        "/api/v2/service/{service_config_id}/achievement/{achievement_id}/acknowledge",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _acknowledge_achievement(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        achievement_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Update a service."""
        manager = operate.service_manager()

        if not manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)
        safe_achievement_id = validated_safe_id(achievement_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(service_config_id=safe_id)
            try:
                service.acknowledge_achievement(
                    achievement_id=safe_achievement_id,
                )
            except KeyError:
                return JSONResponse(
                    content={
                        "error": f"Achievement {safe_achievement_id} does not exist for service {safe_id}."
                    },
                    status_code=HTTPStatus.NOT_FOUND,
                )
            except ValueError:
                return JSONResponse(
                    content={
                        "error": f"Achievement {safe_achievement_id} was already acknowledged for service {safe_id}."
                    },
                    status_code=HTTPStatus.BAD_REQUEST,
                )

            return JSONResponse(
                content={
                    "error": None,
                    "message": f"Acknowledged achievement_id {safe_achievement_id} for service {safe_id} successfully.",
                }
            )

        return await run_in_executor(_fn)

    @service_router.get("/api/v2/service/{service_config_id}/agent_performance")
    async def _get_agent_performance(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Get the service refill requirements."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(service_config_id=safe_id)
            return JSONResponse(content=service.get_agent_performance())

        return await run_in_executor(_fn)

    @service_router.get("/api/v2/service/{service_config_id}/feed")
    async def _get_feed(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        # Parsed by hand so a bad value answers 400 {"error"}, not pydantic's 422.
        before: t.Optional[str] = Query(None),  # noqa: B008
        limit: t.Optional[str] = Query(None),  # noqa: B008
    ) -> JSONResponse:
        """Get a page of the agent's feed, oldest entry first."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        try:
            before_id = None if before is None else int(before)
            page_size = FEED_PAGE_LIMIT_DEFAULT if limit is None else int(limit)
        except ValueError:
            return JSONResponse(
                content={"error": "'before' and 'limit' must be integers."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        if not 1 <= page_size <= FEED_PAGE_LIMIT_MAX:
            return JSONResponse(
                content={
                    "error": f"'limit' must be between 1 and {FEED_PAGE_LIMIT_MAX}."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(service_config_id=safe_id)
            return JSONResponse(
                content=service.get_feed_page(before=before_id, limit=page_size)
            )

        return await run_in_executor(_fn)

    @service_router.post(
        "/api/v2/service/{service_config_id}/chat",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _chat_with_agent(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        request: Request,
    ) -> Response:
        """Forward a chat message to the service's agent while it is deployed."""
        service_manager = operate.service_manager()

        if not service_manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        try:
            chat = ChatRequest.model_validate_json(await request.body())
        except ValidationError as ve:
            error = ve.errors()[0]
            field = ".".join(map(str, error["loc"]))
            return JSONResponse(
                content={
                    "error": f"'{field}': {error['msg']}" if field else error["msg"]
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        safe_id = validated_safe_id(service_config_id)

        def _deployment_status() -> DeploymentStatus:
            service = service_manager.load(service_config_id=safe_id)
            return service.deployment.status

        if await run_in_executor(_deployment_status) != DeploymentStatus.DEPLOYED:
            return JSONResponse(
                content={"error": "The agent is not running."},
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )

        return await forward_chat_to_agent(text=chat.text, client_id=chat.client_id)

    @service_router.get("/api/v2/service/{service_config_id}/funding_requirements")
    async def _get_funding_requirements(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Get the service refill requirements."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            content = operate.service_manager().funding_requirements(
                service_config_id=safe_id
            )
            return JSONResponse(content=content)

        return await run_in_executor(_fn)

    @service_router.get("/api/v2/service/{service_config_id}/prestart_check")
    async def _prestart_check(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Check that the hosts the service's package declares for its prestart check answer."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            service = operate.service_manager().load(service_config_id=safe_id)
            return JSONResponse(content=run_prestart_check(service))

        return await run_in_executor(_fn)

    # TODO deprecate
    @service_router.get("/api/v2/service/{service_config_id}/refill_requirements")
    async def _get_refill_requirements(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Get the service refill requirements."""
        if not operate.service_manager().exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> JSONResponse:
            return JSONResponse(
                content=operate.service_manager().refill_requirements(
                    service_config_id=safe_id
                )
            )

        return await run_in_executor(_fn)

    def _template_error(template: t.Any) -> t.Optional[JSONResponse]:
        """Return an error response unless the template is a JSON object."""
        if isinstance(template, dict):
            return None
        return JSONResponse(
            content={"error": "Service template must be a JSON object."},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    def _parse_agent_release(
        agent_release: t.Any,
    ) -> t.Union[AgentRelease, JSONResponse]:
        """The `AgentRelease` an `agent_release` names, or the 400 for a malformed one; `check_agent_release` decides whether it is trusted."""
        try:
            return AgentRelease.from_json(agent_release)
        except ValueError:
            return JSONResponse(
                content={
                    "error": "'agent_release' must name a supported agent release."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

    def _resulting_release(
        agent_release: t.Any, service_config_id: str
    ) -> t.Union[AgentRelease, JSONResponse]:
        """The `AgentRelease` an update ends on, or the 400 for a malformed one; a sent release is already checked, so a failure here is the stored one's."""
        try:
            return AgentRelease.from_json(agent_release)
        except ValueError as e:
            logger.warning(
                f"Stored agent_release of {service_config_id} is unusable: {e}"
            )
            return JSONResponse(
                content={
                    "error": "The service's stored 'agent_release' is unusable; send a well-formed 'agent_release' with this update."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

    def _service_rpc_error(template: t.Dict) -> t.Optional[JSONResponse]:
        """Return an error response unless each chain RPC in the template is that chain's configured RPC."""
        configurations = template.get("configurations", {})
        if not isinstance(configurations, dict):
            return JSONResponse(
                content={"error": "'configurations' must be a JSON object."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        for chain, config in configurations.items():
            rpc = config.get("rpc") if isinstance(config, dict) else None
            if rpc is None or rpc == "":
                continue
            try:
                expected: t.Optional[str] = get_default_rpc(Chain(chain))
            except (KeyError, ValueError):
                expected = None
            if (
                expected is None
                or not isinstance(rpc, str)
                or rpc.rstrip("/") != expected.rstrip("/")
            ):
                return JSONResponse(
                    content={
                        "error": f"'configurations.{chain}.rpc' must be the RPC configured for that chain."
                    },
                    status_code=HTTPStatus.BAD_REQUEST,
                )
        return None

    def _refusal(
        e: t.Union[ServicePackageNotAllowedError, EnvVariableNotAllowedError],
        service_config_id: t.Optional[str] = None,
    ) -> JSONResponse:
        """Return the 400 response for a service package or env variable the API refuses."""
        logger.warning(f"Service request refused ({service_config_id=}): {e}")
        return JSONResponse(
            content={"error": e.public_message, **e.to_error_fields()},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    def _package_download_error(e: ServicePackageDownloadError) -> JSONResponse:
        """Return the 502 response for a service package that failed to download, verify or read, or whose agent release lookup failed."""
        logger.error(
            f"Service package failed to download, verify or read: {e}\n{traceback.format_exc()}"
        )
        return JSONResponse(
            content={
                "error": "Failed to download the service package. Please check the logs.",
                **e.to_error_fields(),
            },
            status_code=HTTPStatus.BAD_GATEWAY,
        )

    async def _release_check_error(
        service_hash: t.Any,
        agent_release: AgentRelease,
        service_config_id: t.Optional[str] = None,
    ) -> t.Optional[JSONResponse]:
        """Return an error response unless the hash is a service of a trusted, accepted agent release."""
        try:
            await run_in_executor(check_agent_release, service_hash, agent_release)
        except ServicePackageNotAllowedError as e:
            return _refusal(e, service_config_id)
        except AgentReleaseLookupError as e:
            return _package_download_error(e)
        return None

    @app.post("/api/v2/service", dependencies=declares(RouteCheck.LOGIN_REQUIRED))
    async def _create_services_v2(request: Request) -> JSONResponse:
        """Create a service."""
        template = await request.json()
        error = _template_error(template)
        if error is not None:
            return error
        release = _parse_agent_release(template.get("agent_release"))
        if isinstance(release, JSONResponse):
            return release
        error = _service_rpc_error(template) or await _release_check_error(
            template.get("hash"), release
        )
        if error is not None:
            return error
        manager = operate.service_manager()
        try:
            output = manager.create(service_template=template, check_env=True)
        except EnvVariableNotAllowedError as e:
            return _refusal(e)
        except ServicePackageDownloadError as e:
            return _package_download_error(e)

        return JSONResponse(content=output.json)

    @service_router.post(
        "/api/v2/service/{service_config_id}",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _deploy_and_run_service(  # pylint: disable=too-many-return-statements
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Deploy a service."""
        logger.info("Deploy and run service")
        manager = operate.service_manager()

        if not manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> None:
            # Refuse before pausing, or a refused start leaves no agent running.
            manager.refuse_retired_staking_programs(service_config_id=safe_id)
            pause_all_services()
            # deploy_service_onchain_from_safe includes stake_service_on_chain_from_safe
            logger.info("Deploy onchain")
            manager.deploy_service_onchain_from_safe(service_config_id=safe_id)
            logger.info("Deploy locally")
            manager.deploy_service_locally(service_config_id=safe_id)
            logger.info("Deployed")

        try:
            await run_in_executor(_fn)
        except InsufficientFundsException as e:
            logger.error(
                f"Deploy failed. Insufficient funds: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Failed to deploy service due to insufficient funds.",
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except PortInUseError as e:
            logger.error(f"Deploy failed: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={"error": str(e)},
                status_code=HTTPStatus.CONFLICT,
            )
        except RecoveryModuleNotEnabledError as e:
            logger.error(f"Deploy failed: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={"error": str(e), **e.to_error_fields()},
                status_code=HTTPStatus.CONFLICT,
            )
        except RetiredStakingProgramError as e:
            logger.error(f"Deploy refused for {safe_id}: {e}")
            # The body is rebuilt from the program id, so no exception text leaks.
            return JSONResponse(
                content=e.to_response_body(),
                status_code=HTTPStatus.CONFLICT,
            )
        except SafeTransactionWouldRevertError as e:
            logger.error(f"Deploy failed: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "The on-chain transaction would revert, so it was not sent. Please check the logs.",
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.CONFLICT,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Deploy failed: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={"error": "Failed to deploy service. Please check the logs."},
            )

        schedule_healthcheck_job(service_config_id=safe_id)

        return JSONResponse(
            content=(
                operate.service_manager().load(service_config_id=service_config_id).json
            )
        )

    @service_router.put(
        "/api/v2/service/{service_config_id}",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    @service_router.patch(
        "/api/v2/service/{service_config_id}",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _update_service(  # pylint: disable=too-many-return-statements
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        request: Request,
    ) -> JSONResponse:
        """Update a service."""
        manager = operate.service_manager()

        if not manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        template = await request.json()
        partial_update = request.method != "PUT"
        error = _template_error(template)
        if error is not None:
            return error
        if "agent_release" in template:
            sent = _parse_agent_release(template["agent_release"])
            if isinstance(sent, JSONResponse):
                return sent
        error = _service_rpc_error(template)
        if error is not None:
            return error
        # Held across the GitHub check, so no other update moves this service in between.
        async with service_update_locks[service_config_id]:
            service = manager.load(service_config_id=service_config_id)
            if changes_package_source(service, template):
                resulting_hash, resulting_release = resulting_package_source(
                    service, template
                )
                release = _resulting_release(resulting_release, service_config_id)
                if isinstance(release, JSONResponse):
                    return release
                error = await _release_check_error(
                    resulting_hash, release, service_config_id
                )
                if error is not None:
                    return error
            allow_different_service_public_id = template.get(
                "allow_different_service_public_id", False
            )

            logger.info(
                f"_update_service {partial_update=} {allow_different_service_public_id=}"
            )

            try:
                output = manager.update(
                    service_config_id=service_config_id,
                    service_template=template,
                    allow_different_service_public_id=allow_different_service_public_id,
                    partial_update=partial_update,
                    check_env=True,
                )
            except EnvVariableNotAllowedError as e:
                return _refusal(e, service_config_id)
            except ServicePackageDownloadError as e:
                return _package_download_error(e)

            return JSONResponse(content=output.json)

    @service_router.post(
        "/api/v2/service/{service_config_id}/deployment/stop",
        dependencies=declares(
            RouteCheck.PUBLIC, reason="stopping a service needs no login"
        ),
    )
    async def _stop_service_locally(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Stop a service deployment."""

        # No authentication required to stop services.

        manager = operate.service_manager()

        if not manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        service = operate.service_manager().load(service_config_id=safe_id)
        service.remove_latest_healthcheck()
        deployment = service.deployment

        # Cancel first, or a job near its failure threshold restarts the service being
        # stopped; drop the record last, or `get_liveness` falls back to the live PID.
        health_checker.cancel_job_for_service(service_config_id=safe_id)
        try:
            await run_in_executor(deployment.stop)
        finally:
            health_checker.forget_service(service_config_id=safe_id)
        logger.info(f"Cancelling funding job for {service_config_id}")
        return JSONResponse(content=deployment.json)

    @service_router.post(
        "/api/v2/service/{service_config_id}/terminate_and_withdraw",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _terminate_and_withdraw(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Terminate the service and withdraw all the funds to Master Safe"""

        service_manager = operate.service_manager()
        wallet_manager = operate.wallet_manager

        if not service_manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        def _fn() -> None:
            pause_all_services()
            service = service_manager.load(service_config_id=safe_id)
            for chain in service.chain_configs:
                wallet = wallet_manager.load(Chain(chain).ledger_type)
                master_safe = wallet.safes[Chain(chain)]
                service_manager.terminate_service_on_chain_from_safe(
                    service_config_id=safe_id,
                    chain=chain,
                )
                service_manager.drain(
                    service_config_id=safe_id,
                    chain_str=chain,
                    withdrawal_address=master_safe,
                )

        try:
            await run_in_executor(_fn)
        except InsufficientFundsException as e:
            logger.error(
                f"Failed to terminate service and withdraw funds. Insufficient funds: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Failed to terminate service and withdraw funds due to insufficient funds.",
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                f"Terminate service and withdraw funds failed: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={
                    "error": "Failed to terminate service and withdraw funds. Please check the logs."
                },
            )

        return JSONResponse(
            content={
                "error": None,
                "message": "Terminate service and withdraw funds successful",
            }
        )

    @service_router.get("/api/v2/service/{service_config_id}/safe_withdrawable_balance")
    async def _safe_withdrawable_balance(
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
    ) -> JSONResponse:
        """Return per-chain, per-token withdrawable balances for the Agent Safe."""

        if operate.password is None:
            return USER_NOT_LOGGED_IN_ERROR

        service_manager = operate.service_manager()

        if not service_manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        try:
            service = service_manager.load(service_config_id=safe_id)

            def _get_balances() -> t.Dict[str, t.Any]:
                balances: t.Dict[str, t.Any] = {}
                for chain_str in service.chain_configs:
                    chain = Chain(chain_str)
                    balances[chain_str] = (
                        operate.funding_manager.get_safe_withdrawable_balance(
                            service=service,
                            chain=chain,
                        )
                    )
                return balances

            result = await run_in_executor(_get_balances)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                f"Failed to get withdrawable balance: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={
                    "error": "Failed to get withdrawable balance. Please check the logs."
                },
            )

        return JSONResponse(content=result)

    @service_router.post(
        "/api/v2/service/{service_config_id}/withdraw_safe",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _withdraw_safe(  # pylint: disable=too-many-return-statements
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        request: Request,
    ) -> JSONResponse:
        """Withdraw user-specified amounts from Agent Safe to Master Safe."""

        service_manager = operate.service_manager()

        if not service_manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        try:
            data = await request.json()
        except Exception:  # pylint: disable=broad-except
            return JSONResponse(
                content={"error": "Invalid JSON body."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        if not isinstance(data, dict):
            return JSONResponse(
                content={"error": "Request body must be a JSON object."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        amounts_by_chain = data.get("amounts", {})
        if not isinstance(amounts_by_chain, dict):
            return JSONResponse(
                content={"error": "'amounts' must be a JSON object."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        safe_id = validated_safe_id(service_config_id)

        try:
            service = service_manager.load(service_config_id=safe_id)

            succeeded_chains: t.List[str] = []

            for chain_str, token_amounts in amounts_by_chain.items():
                if not isinstance(token_amounts, dict):
                    raise ValueError(
                        f"Token amounts for chain '{chain_str}' must be a JSON object."
                    )
                chain = Chain(chain_str)

                await run_in_executor(
                    lambda _svc=service, _amounts=token_amounts, _chain=chain: (
                        operate.funding_manager.partial_withdraw_service_safe(
                            service=_svc, amounts=_amounts, chain=_chain
                        )
                    )
                )
                succeeded_chains.append(chain_str)

        except ValueError as e:
            error_msg = "Invalid withdrawal request."
            logger.error(
                f"Partial withdrawal failed (validation): {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": error_msg,
                    "detail": str(e),
                    "succeeded_chains": succeeded_chains,
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except InsufficientFundsException as e:
            logger.error(
                f"Partial withdrawal failed (insufficient gas): {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Partial withdrawal failed due to insufficient signer gas.",
                    "succeeded_chains": succeeded_chains,
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Partial withdrawal failed: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={
                    "error": "Failed to withdraw funds. Please check the logs.",
                    "succeeded_chains": succeeded_chains,
                },
            )

        return JSONResponse(
            content={
                "error": None,
                "message": "Funds withdrawn successfully.",
                "succeeded_chains": succeeded_chains,
            }
        )

    @service_router.post(
        "/api/v2/service/{service_config_id}/fund",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def fund_service(  # pylint: disable=too-many-return-statements
        service_config_id: Annotated[str, FastApiPath(pattern=SAFE_ID_PATTERN)],
        request: Request,
    ) -> JSONResponse:
        """Fund agent or service safe via Master Safe"""

        service_manager = operate.service_manager()

        if not service_manager.exists(service_config_id=service_config_id):
            return service_not_found_error(service_config_id=service_config_id)

        safe_id = validated_safe_id(service_config_id)

        try:
            data = await request.json()
            amounts = ChainAmounts(
                {
                    chain_str: {
                        address: {
                            asset: int(amount) for asset, amount in assets.items()
                        }
                        for address, assets in addresses.items()
                    }
                    for chain_str, addresses in data.items()
                }
            )
            # Off the event loop: funding waits on the Master EOA lock, which a
            # funding run can hold for a whole source leg.
            await run_in_executor(
                lambda: service_manager.fund_service(
                    service_config_id=safe_id, amounts=amounts
                )
            )
        except ValueError as e:
            logger.error(
                f"Failed to fund from Master Safe: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={"error": str(e)},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except InsufficientFundsException as e:
            logger.error(
                f"Failed to fund from Master Safe. Insufficient funds: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Failed to fund from Master Safe. Insufficient funds.",
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except FundingInProgressError as e:
            logger.error(
                f"Failed to fund from Master Safe: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={"error": str(e)},
                status_code=HTTPStatus.CONFLICT,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                f"Failed to fund from Master Safe: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={
                    "error": "Failed to fund from Master Safe. Please check the logs."
                },
            )

        return JSONResponse(
            content={"error": None, "message": "Funded from Master Safe successfully"}
        )

    def _funding_run_error(e: Exception) -> JSONResponse:
        """Map funding run errors onto the documented status codes.

        The body carries a fixed message per status: exception text can
        embed provider or RPC detail, so it goes to the log only.
        """
        if isinstance(e, BackupOwnerError):
            _log_backup_owner_refusal("Funding run", e)
            message = (
                MSG_INVALID_FUNDING_RUN
                if e.http_status == HTTPStatus.BAD_REQUEST
                else e.public_message
            )
            return JSONResponse(
                content={"error": message, "error_code": e.error_code},
                status_code=e.http_status,
            )
        for error_type, status, message in (
            (FundingRunError, HTTPStatus.BAD_REQUEST, MSG_INVALID_FUNDING_RUN),
            (FundingRunNotFoundError, HTTPStatus.NOT_FOUND, "Funding run not found."),
            (
                FundingRunConflictError,
                HTTPStatus.CONFLICT,
                "Funding run conflicts with the current run state.",
            ),
        ):
            if isinstance(e, error_type):
                logger.warning(f"Funding run request refused ({status}): {e}")
                return JSONResponse(content={"error": message}, status_code=status)
        logger.error(f"Funding run error: {e}\n{traceback.format_exc()}")
        return JSONResponse(
            content={"error": "Funding run failed. Please check the logs."},
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
        )

    @app.get("/api/funding_run/sources")
    async def _funding_run_sources(request: Request) -> JSONResponse:
        """Chains and tokens a funding run accepts deposits in."""
        if operate.password is None:
            return USER_NOT_LOGGED_IN_ERROR
        return JSONResponse(content={"sources": FundingRunManager.sources()})

    @app.post("/api/funding_run", dependencies=declares(RouteCheck.LOGIN_REQUIRED))
    async def _create_funding_run(request: Request) -> JSONResponse:
        """Create a funding run, or replace one still awaiting its deposit."""
        invalid_request = JSONResponse(
            content={"error": MSG_INVALID_FUNDING_RUN},
            status_code=HTTPStatus.BAD_REQUEST,
        )
        try:
            data = await request.json()
        except ValueError:
            return invalid_request
        if not isinstance(data, dict):
            return invalid_request
        source = data.get("source") or {}
        destination = data.get("destination") or {}
        if not isinstance(source, dict) or not isinstance(destination, dict):
            return invalid_request

        def _fn() -> JSONResponse:
            manager = operate.funding_run_manager
            funding_run = manager.create_run(
                mode=str(data.get("mode")),
                source_chain=str(source.get("chain")),
                source_token=str(source.get("token")),
                destination_chain=str(destination.get("chain")),
                service_config_id=data.get("service_config_id"),
                deposit_amounts=data.get("deposit_amounts"),
                backup_owner=data.get("backup_owner"),
            )
            return JSONResponse(content=manager.run_json(funding_run))

        try:
            return await run_in_executor(_fn)
        except Exception as e:  # pylint: disable=broad-except
            return _funding_run_error(e)

    @app.get("/api/funding_run/active")
    async def _active_funding_run(request: Request) -> JSONResponse:
        """The live run, a run completed moments ago, or null."""
        if operate.password is None:
            return USER_NOT_LOGGED_IN_ERROR

        def _fn() -> JSONResponse:
            manager = operate.funding_run_manager
            funding_run = manager.active_run()
            return JSONResponse(
                content=manager.run_json(funding_run) if funding_run else None
            )

        try:
            return await run_in_executor(_fn)
        except Exception as e:  # pylint: disable=broad-except
            return _funding_run_error(e)

    @app.get("/api/funding_run/completed_onboard")
    async def _completed_onboard_funding_runs(request: Request) -> JSONResponse:
        """The latest COMPLETED onboard run of each requested service."""
        if operate.password is None:
            return USER_NOT_LOGGED_IN_ERROR
        service_config_ids = request.query_params.getlist("service_config_id")
        if not service_config_ids:
            return JSONResponse(
                content={"error": MSG_INVALID_FUNDING_RUN},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        def _fn() -> JSONResponse:
            manager = operate.funding_run_manager
            return JSONResponse(
                content={"runs": manager.completed_onboard_runs(service_config_ids)}
            )

        try:
            return await run_in_executor(_fn)
        except Exception as e:  # pylint: disable=broad-except
            return _funding_run_error(e)

    async def _funding_run_action(
        run_id: str, action: t.Callable[[FundingRunManager, str], t.Any]
    ) -> JSONResponse:
        def _fn() -> JSONResponse:
            manager = operate.funding_run_manager
            return JSONResponse(content=manager.run_json(action(manager, run_id)))

        try:
            return await run_in_executor(_fn)
        except Exception as e:  # pylint: disable=broad-except
            return _funding_run_error(e)

    @app.post(
        "/api/funding_run/{run_id}/refresh_quote",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _refresh_funding_run_quote(run_id: str) -> JSONResponse:
        """Re-quote a run awaiting its deposit."""
        return await _funding_run_action(
            run_id, lambda manager, rid: manager.refresh_quote(rid)
        )

    @app.post(
        "/api/funding_run/{run_id}/retry",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _retry_funding_run(run_id: str) -> JSONResponse:
        """Resume a failed run at its failed step."""
        return await _funding_run_action(
            run_id, lambda manager, rid: manager.retry(rid)
        )

    @app.delete(
        "/api/funding_run/{run_id}", dependencies=declares(RouteCheck.LOGIN_REQUIRED)
    )
    async def _cancel_funding_run(run_id: str) -> JSONResponse:
        """Cancel a waiting run, or a FAILED one with nothing in flight."""
        return await _funding_run_action(
            run_id, lambda manager, rid: manager.cancel(rid)
        )

    @app.post(
        "/api/bridge/bridge_refill_requirements",
        dependencies=declares(RouteCheck.LOGIN_REQUIRED),
    )
    async def _bridge_refill_requirements(request: Request) -> JSONResponse:
        """Get the bridge refill requirements."""
        try:
            data = await request.json()
            output = operate.bridge_manager.bridge_refill_requirements(
                requests_params=data["bridge_requests"],
                force_update=data.get("force_update", False),
            )

            return JSONResponse(
                content=output,
                status_code=HTTPStatus.OK,
            )
        except ValueError as e:
            logger.error(f"Bridge refill requirements error: {e}")
            return JSONResponse(
                content={"error": "Invalid bridge request parameters."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                f"Bridge refill requirements error: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Failed to get bridge requirements. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.post("/api/bridge/execute", dependencies=declares(RouteCheck.LOGIN_REQUIRED))
    async def _bridge_execute(request: Request) -> JSONResponse:
        """Execute bridge transaction."""
        try:
            data = await request.json()
            output = operate.bridge_manager.execute_bundle(bundle_id=data["id"])

            return JSONResponse(
                content=output,
                status_code=HTTPStatus.OK,
            )
        except InsufficientFundsException as e:
            logger.error(
                f"Bridge execute failed. Insufficient funds: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Failed to execute bridge transaction due to insufficient funds.",
                    **e.to_error_fields(),
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except ValueError as e:
            logger.error(f"Bridge execute error: {e}")
            return JSONResponse(
                content={"error": "Invalid bundle ID or transaction failed."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Bridge execute error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "Failed to execute bridge transaction. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.get("/api/bridge/last_executed_bundle_id")
    async def _bridge_last_executed_bundle_id(request: Request) -> JSONResponse:
        """Get last executed bundle id."""

        def _fn() -> JSONResponse:
            content = {"id": operate.bridge_manager.last_executed_bundle_id()}
            return JSONResponse(content=content, status_code=HTTPStatus.OK)

        return await run_in_executor(_fn)

    @app.get("/api/bridge/status/{id}")
    async def _bridge_status(request: Request) -> JSONResponse:
        """Get bridge transaction status."""

        quote_bundle_id = request.path_params["id"]

        def _fn() -> JSONResponse:
            output = operate.bridge_manager.get_status_json(bundle_id=quote_bundle_id)
            return JSONResponse(
                content=output,
                status_code=HTTPStatus.OK,
            )

        try:
            return await run_in_executor(_fn)
        except ValueError as e:
            logger.error(f"Bridge status error: {e}")
            return JSONResponse(
                content={"error": "Invalid bundle ID."},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Bridge status error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "Failed to get bridge status. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.post(
        "/api/wallet/recovery/prepare",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED, RouteCheck.LOGOUT_REQUIRED),
    )
    async def _wallet_recovery_prepare(request: Request) -> JSONResponse:
        """Prepare wallet recovery."""
        data = await request.json()
        new_password = data.get("new_password")

        if not new_password or len(new_password) < MIN_PASSWORD_LENGTH:
            return JSONResponse(
                content={
                    "error": f"New password must be at least {MIN_PASSWORD_LENGTH} characters long."
                },
                status_code=HTTPStatus.BAD_REQUEST,
            )

        try:
            output = operate.wallet_recovery_manager.prepare_recovery(
                new_password=new_password
            )
            return JSONResponse(
                content=output,
                status_code=HTTPStatus.OK,
            )
        except (ValueError, WalletRecoveryError) as e:
            logger.error(f"_recovery_prepare error: {e}")
            return JSONResponse(
                content={"error": f"Failed to prepare recovery: {e}"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"_recovery_prepare error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={"error": "Failed to prepare recovery. Please check the logs."},
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.get("/api/wallet/recovery/funding_requirements")
    async def _get_recovery_funding_requirements(request: Request) -> JSONResponse:
        """Get recovery funding requirements."""

        def _fn() -> JSONResponse:
            output = operate.wallet_recovery_manager.recovery_requirements()
            return JSONResponse(
                content=output,
                status_code=HTTPStatus.OK,
            )

        try:
            return await run_in_executor(_fn)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(
                f"_recovery_funding_requirements error: {e}\n{traceback.format_exc()}"
            )
            return JSONResponse(
                content={
                    "error": "Failed to retrieve recovery funding requirements. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.get("/api/wallet/recovery/status")
    async def _get_recovery_status(request: Request) -> JSONResponse:
        """Get recovery status."""

        def _fn() -> JSONResponse:
            output = operate.wallet_recovery_manager.status()
            return JSONResponse(
                content=output,
                status_code=HTTPStatus.OK,
            )

        try:
            return await run_in_executor(_fn)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"_recovery_status error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "Failed to retrieve recovery status. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    @app.post(
        "/api/wallet/recovery/complete",
        dependencies=declares(RouteCheck.ACCOUNT_REQUIRED, RouteCheck.LOGOUT_REQUIRED),
    )
    async def _wallet_recovery_complete(request: Request) -> JSONResponse:
        """Complete wallet recovery."""
        data = await request.json()

        raise_if_inconsistent_owners = data.get("require_consistent_owners", True)

        try:
            # Replaces the account password, so it waits for any password check or change under way.
            await operate.password_limiter.run_exclusive_then_reset(
                functools.partial(
                    operate.wallet_recovery_manager.complete_recovery,
                    raise_if_inconsistent_owners=raise_if_inconsistent_owners,
                )
            )
            return JSONResponse(
                content=operate.wallet_manager.json,
                status_code=HTTPStatus.OK,
            )
        except KeyError as e:
            logger.error(f"_recovery_complete error: {e}")
            return JSONResponse(
                content={"error": f"Failed to complete recovery: {e}"},
                status_code=HTTPStatus.NOT_FOUND,
            )
        except (ValueError, WalletRecoveryError) as e:
            logger.error(f"_recovery_complete error: {e}")
            return JSONResponse(
                content={"error": f"Failed to complete recovery: {e}"},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"_recovery_complete error: {e}\n{traceback.format_exc()}")
            return JSONResponse(
                content={
                    "error": "Failed to complete recovery. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    # ---------------------------------------------------------------------------
    # Fund recovery endpoints
    # ---------------------------------------------------------------------------

    fund_recovery_checks = declares(
        RouteCheck.PUBLIC,
        reason="recovers funds after the .operate folder is lost, with no account on this device",
    )

    @app.post(
        "/api/fund_recovery/scan",
        dependencies=fund_recovery_checks,
    )
    async def _fund_recovery_scan(request: Request) -> JSONResponse:
        """Scan for on-chain funds recoverable from a BIP-39 mnemonic.

        Security: the mnemonic is NEVER logged, persisted, or transmitted beyond
        the lifetime of this request.
        """
        try:
            data = await request.json()
            req = FundRecoveryScanRequest(**data)
        except ValidationError as ve:
            first_msg = (
                ve.errors()[0]["msg"] if ve.errors() else "Invalid request body."
            )
            return JSONResponse(
                content={"error": first_msg},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception:  # pylint: disable=broad-except
            return JSONResponse(
                content={"error": "Invalid request body."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        mnemonic = req.mnemonic.strip().lower()

        # Validate mnemonic using BIP-39 word-list derivation check
        if not MasterWalletManager.is_valid_bip39_mnemonic(mnemonic):
            return JSONResponse(
                content={"error": "Invalid mnemonic"},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        try:
            manager = FundRecoveryManager()
            result = await run_in_executor(manager.scan, mnemonic)
            return JSONResponse(content=result.model_dump(), status_code=HTTPStatus.OK)
        except Exception as e:  # pylint: disable=broad-except
            # Log only the exception message — never the traceback, which may
            # capture local variables (including the mnemonic) in some
            # environments (e.g. cgitb, structured-logging handlers).
            logger.error(f"fund_recovery_scan error: {e}")
            return JSONResponse(
                content={"error": "Fund recovery scan failed. Please check the logs."},
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        finally:
            # Explicitly delete the mnemonic string from local scope
            mnemonic = ""
            del mnemonic

    @app.post(
        "/api/fund_recovery/execute",
        dependencies=fund_recovery_checks,
    )
    async def _fund_recovery_execute(request: Request) -> JSONResponse:
        """Execute the full fund recovery sequence from a BIP-39 mnemonic.

        Security: the mnemonic and derived private key are NEVER logged,
        persisted, or transmitted beyond the lifetime of this request.

        Returns HTTP 200 even on partial failure so the frontend can render
        total_funds_moved and offer a retry CTA.
        """
        try:
            data = await request.json()
            req = FundRecoveryExecuteRequest(**data)
        except ValidationError as ve:
            first_msg = (
                ve.errors()[0]["msg"] if ve.errors() else "Invalid request body."
            )
            return JSONResponse(
                content={"error": first_msg},
                status_code=HTTPStatus.BAD_REQUEST,
            )
        except Exception:  # pylint: disable=broad-except
            return JSONResponse(
                content={"error": "Invalid request body."},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        mnemonic = req.mnemonic.strip().lower()
        destination = req.destination_address.strip()

        # Validate mnemonic using BIP-39 word-list derivation check
        if not MasterWalletManager.is_valid_bip39_mnemonic(mnemonic):
            return JSONResponse(
                content={"error": "Invalid mnemonic"},
                status_code=HTTPStatus.BAD_REQUEST,
            )

        try:
            manager = FundRecoveryManager()
            result = await run_in_executor(manager.execute, mnemonic, destination)
            return JSONResponse(content=result.model_dump(), status_code=HTTPStatus.OK)
        except Exception as e:  # pylint: disable=broad-except
            # Log only the exception message — never the traceback, which may
            # capture local variables (including the mnemonic) in some
            # environments (e.g. cgitb, structured-logging handlers).
            logger.error(f"fund_recovery_execute error: {e}")
            return JSONResponse(
                content={
                    "error": "Fund recovery execution failed. Please check the logs."
                },
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        finally:
            # Explicitly delete the mnemonic string from local scope
            mnemonic = ""
            del mnemonic

    app.include_router(service_router)
    return app


@group(name="operate")
def _operate() -> None:
    """Operate - deploy autonomous services."""
    install_redaction()
    logger.info(f"Operate version: {__version__}")  # pragma: no cover


class _SelectorLoopServer(Server):
    """uvicorn Server that runs serve() on a SelectorEventLoop.

    Used on Windows to avoid the default ProactorEventLoop, which raises
    WSAECONNRESET(10054) whenever the Electron frontend closes an inbound
    localhost connection (page navigation, React Query refetch,
    AbortController on unmount). That produces thousands of misleading log
    lines that are asyncio teardown noise, not outbound RPC failures.
    SelectorEventLoop matches POSIX behaviour and swallows the same event
    silently. operate/ uses only blocking subprocess.Popen, so
    SelectorEventLoop's lack of asyncio subprocess support on Windows does
    not apply.

    Bypasses uvicorn's default ``setup_event_loop()`` (which would otherwise
    leave the Proactor policy in place) and ``asyncio.run()`` (which builds
    its own loop from the current policy). Keeping the loop choice in this
    Server subclass instead of mutating the global event-loop policy avoids
    the deprecation of ``asyncio.WindowsSelectorEventLoopPolicy`` in Python
    3.14+.
    """

    def run(self, sockets: t.Optional[t.List[t.Any]] = None) -> None:
        loop = asyncio.SelectorEventLoop()
        try:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self.serve(sockets=sockets))
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                asyncio.set_event_loop(None)
                loop.close()


@_operate.command(name="daemon")
def _daemon(
    host: Annotated[str, params.String(help="HTTP server host string")] = "localhost",
    port: Annotated[int, params.Integer(help="HTTP server port")] = 8000,
    ssl_keyfile: Annotated[str, params.String(help="Path to SSL key file")] = "",
    ssl_certfile: Annotated[
        str, params.String(help="Path to SSL certificate file")
    ] = "",
    home: Annotated[
        t.Optional[Path], params.Directory(long_flag="--home", help="Home directory")
    ] = None,
) -> None:
    """Launch operate daemon."""
    launch = read_launch_config(sys.stdin)
    detach_stdin()
    # Before create_app, which replaces the previous instance's kill file.
    if TRY_TO_SHUTDOWN_PREVIOUS_INSTANCE:
        app_single_instance = AppSingleInstance(port, kill_file=kill_file(home))
        app_single_instance.shutdown_previous_instance()

    try:
        app = create_app(home=home, launch=launch)
    except Exception as e:  # pylint: disable=broad-except
        failure = start_failure_of(e)
        if failure is None:
            raise
        logger.error(f"Cannot start: {failure}", exc_info=True)
        # Last, as Pearl reads the reason from the output's final line.
        print(failure.line, file=sys.stderr, flush=True)
        sys.exit(1)

    config_kwargs = {
        "app": app,
        "host": host,
        "port": port,
        "access_log": False,
    }

    # Use SSL certificates if ssl_keyfile and ssl_certfile are provided
    if ssl_keyfile and ssl_certfile:
        logger.info(f"Using SSL certificates: {ssl_certfile}")
        config_kwargs.update(
            {
                "ssl_keyfile": ssl_keyfile,
                "ssl_certfile": ssl_certfile,
                "ssl_version": 2,
            }
        )

    # On Windows, swap in _SelectorLoopServer (see its docstring for why).
    server_cls = _SelectorLoopServer if sys.platform == "win32" else Server
    server = server_cls(Config(**config_kwargs))
    app._server = server  # pylint: disable=protected-access
    server.run()


@_operate.command(name="quickstart")
def qs_start(
    config: Annotated[str, params.String(help="Quickstart config file path")],
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
    build_only: Annotated[
        bool,
        params.Boolean(
            help=(
                "Only build the service without running it; a host build can "
                "then be started only by the middleware"
            )
        ),
    ] = False,
    skip_dependency_check: Annotated[
        bool,
        params.Boolean(help="Will skip the dependencies check for minting the service"),
    ] = False,
    use_binary: Annotated[
        bool,
        params.Boolean(help="Will use the released binary to run the service"),
    ] = False,
) -> None:
    """Quickstart."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    run_service(
        operate=operate,
        config_path=config,
        build_only=build_only,
        skip_dependency_check=skip_dependency_check,
        use_binary=use_binary,
    )


@_operate.command(name="quickstop")
def qs_stop(
    config: Annotated[str, params.String(help="Quickstart config file path")],
    use_binary: Annotated[
        bool,
        params.Boolean(help="Will use the released binary to run the service"),
    ] = False,
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
) -> None:
    """Quickstop."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    stop_service(operate=operate, config_path=config, use_binary=use_binary)


@_operate.command(name="terminate")
def qs_terminate(
    config: Annotated[str, params.String(help="Quickstart config file path")],
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
) -> None:
    """Terminate service."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    terminate_service(operate=operate, config_path=config)


@_operate.command(name="claim")
def qs_claim(
    config: Annotated[str, params.String(help="Quickstart config file path")],
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
) -> None:
    """Quickclaim staking rewards."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    claim_staking_rewards(operate=operate, config_path=config)


@_operate.command(name="reset-configs")
def qs_reset_configs(
    config: Annotated[str, params.String(help="Quickstart config file path")],
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
) -> None:
    """Reset configs."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    reset_configs(operate=operate, config_path=config)


@_operate.command(name="reset-staking")
def qs_reset_staking(
    config: Annotated[str, params.String(help="Quickstart config file path")],
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
) -> None:
    """Reset staking."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    reset_staking(operate=operate, config_path=config)


@_operate.command(name="reset-password")
def qs_reset_password(
    attended: Annotated[
        str, params.String(help="Run in attended/unattended mode (default: true")
    ] = "true",
) -> None:
    """Reset password."""
    os.environ["ATTENDED"] = attended.lower()
    operate = OperateApp()
    operate.setup()
    reset_password(operate=operate)


@_operate.command(name="analyse-logs")
def qs_analyse_logs(  # pylint: disable=too-many-arguments
    config: Annotated[str, params.String(help="Quickstart config file path")],
    from_dir: Annotated[
        str,
        params.String(
            help="Path to the logs directory. If not provided, it is auto-detected.",
            default="",
        ),
    ],
    agent: Annotated[
        str,
        params.String(
            help="The agent name to analyze (default: 'aea_0').", default="aea_0"
        ),
    ],
    reset_db: Annotated[
        bool,
        params.Boolean(
            help="Use this flag to disable resetting the log database.", default=False
        ),
    ],
    start_time: Annotated[
        str,
        params.String(help="Start time in `YYYY-MM-DD H:M:S,MS` format.", default=""),
    ],
    end_time: Annotated[
        str, params.String(help="End time in `YYYY-MM-DD H:M:S,MS` format.", default="")
    ],
    log_level: Annotated[
        str,
        params.String(
            help="Logging level. (INFO, DEBUG, WARNING, ERROR, CRITICAL)",
            default="INFO",
        ),
    ],
    period: Annotated[int, params.Integer(help="Period ID.", default="")],
    round: Annotated[  # pylint: disable=redefined-builtin
        str, params.String(help="Round name.", default="")
    ],
    behaviour: Annotated[str, params.String(help="Behaviour name filter.", default="")],
    fsm: Annotated[
        bool, params.Boolean(help="Print only the FSM execution path.", default=False)
    ],
    include_regex: Annotated[
        str, params.String(help="Regex pattern to include in the result.", default="")
    ],
    exclude_regex: Annotated[
        str, params.String(help="Regex pattern to exclude from the result.", default="")
    ],
) -> None:
    """Analyse the logs of an agent."""
    operate = OperateApp()
    operate.setup()
    analyse_logs(
        operate=operate,
        config_path=config,
        from_dir=from_dir,
        agent=agent,
        reset_db=reset_db,
        start_time=start_time,
        end_time=end_time,
        log_level=log_level,
        period=period,
        round=round,
        behaviour=behaviour,
        fsm=fsm,
        include_regex=include_regex,
        exclude_regex=exclude_regex,
    )


PYTHON_INTERPRETER_FLAGS = frozenset(
    {
        "-b",
        "-B",
        "-E",
        "-h",
        "-i",
        "-I",
        "-O",
        "-OO",
        "-P",
        "-q",
        "-s",
        "-S",
        "-u",
        "-v",
        "-V",
        "-x",
        "--check-hash-based-pycs",
        "--help-env",
        "--help-xoptions",
        "--help-all",
    }
)

PYTHON_FLAGS_WITH_ARGUMENT = frozenset({"-W", "-X", "-c", "-m", "-d"})


def _strip_python_interpreter_flags(argv: list[str]) -> list[str]:
    """Remove interpreter flags before passing arguments to the CLI parser."""
    executable, *args = argv
    filtered_args: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in PYTHON_FLAGS_WITH_ARGUMENT:
            skip_next = True
            continue
        if arg in PYTHON_INTERPRETER_FLAGS:
            continue
        filtered_args.append(arg)
    return [executable, *filtered_args]


def main() -> None:
    """CLI entry point."""
    if "freeze_support" in multiprocessing.__dict__:
        multiprocessing.freeze_support()
    sys.argv = _strip_python_interpreter_flags(
        sys.argv
    )  # Because the CLI parser fails with them
    run(cli=_operate)


if __name__ == "__main__":  # pragma: no cover
    main()
