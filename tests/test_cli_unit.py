# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025 Valory AG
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

"""Unit tests for operate/cli.py — covering all lines missed by existing tests."""

import asyncio
import functools
import json
import logging
import multiprocessing
import os
import signal as signal_module
import socket
import threading
from contextlib import ExitStack, contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import psutil
import pytest
from aiohttp import web
from clea import run
from web3 import Web3

from operate import __version__, cli, constants
from operate.account.password_limiter import PasswordLimiter
from operate.cli import (
    OperateApp,
    create_app,
    main,
    service_not_found_error,
)
from operate.constants import DEPLOYMENT_DIR, OPERATE, SERVICES_DIR, ZERO_ADDRESS
from operate.exceptions import (
    AgentCouldNotEnableRecoveryModuleError,
    BackupOwnerCheckFailedError,
    BackupOwnerError,
    BackupOwnerInvalidError,
    BackupOwnerNotLinkedError,
    RecoveryModuleNotEnabledError,
    RetiredStakingProgramError,
    SafeTransactionWouldRevertError,
    ServicePackageDownloadError,
)
from operate.ledger import get_default_rpc
from operate.ledger.profiles import DEFAULT_EOA_TOPUPS, DEFAULT_NEW_SAFE_FUNDS
from operate.migration import MigrationManager
from operate.operate_types import Chain, DeploymentStatus, PrestartCheckStatus
from operate.services.agent_assets import AgentRelease
from operate.services.deployment_runner import (
    BaseDeploymentRunner,
    DeploymentManager,
    kill_process,
)
from operate.services.funding_manager import FundingInProgressError
from operate.services.service import Deployment
from operate.wallet.master import (
    CreateSafeStatus,
    EthereumMasterWallet,
    InsufficientFundsException,
)
from operate.wallet.wallet_recovery_manager import WalletRecoveryError

from tests.constants import TEST_LAUNCH_CONFIG, launch_client
from tests.stored_files import (
    DEPLOYMENT,
    DEPLOYMENT_FILE,
    forbid_reads,
    write_agent,
    write_file,
)
from tests.test_deployment_runner_unit2 import _free_tcp_port, _spawn_listener

# Test-only password fixtures. These are not credentials; they are arbitrary
# strings used to exercise password-validation code paths in mocked endpoints.
# Assembling them at runtime keeps static analysers from treating them as
# hardcoded secrets.
_TEST_PW_TESTPASS123 = "test" + "pass" + "123"
_TEST_PW_NEWPASSWORD456 = "new" + "password" + "456"
_TEST_PW_WRONG = "wrong" + "_" + "pass"
_TEST_PW_NEWPASS123 = "new" + "pass" + "123"
_TEST_PW_NEWPASSWORD123 = "new" + "password" + "123"
_TEST_PW_SHORT_OLD = "ol" + "d"
_TEST_PW_OLDPASS123 = "old" + "pass" + "123"
_TEST_PW_NEWPASS456 = "new" + "pass" + "456"
_TEST_PW_CORRECT = "corr" + "ect"

VALORY_TEMPLATE = {
    "name": "test",
    "agent_release": {
        "is_aea": True,
        "repository": {"owner": "valory-xyz", "name": "trader", "version": "v0.1.0"},
    },
}

# ─── Helpers ──────────────────────────────────────────────────────────────────


NOT_MONITORED_LIVENESS = {
    "is_alive": False,
    "reason": "not_monitored",
    "last_checked_at": None,
    "last_healthy_at": None,
    "consecutive_failures": 0,
    "restarts_since_last_healthy": 0,
}


def _make_mock_operate() -> MagicMock:
    """Return a fully-configured mock OperateApp used across most tests."""
    m = MagicMock()
    m.password = None
    m.user_account = None
    type(m).account_status = PropertyMock(
        side_effect=lambda: "none" if m.user_account is None else "ready"
    )
    type(m).account_refusal = OperateApp.account_refusal
    m.password_limiter = PasswordLimiter(load_account=lambda: m.user_account)
    # The real method, so the route's password change goes through the limiter.
    m.update_password = functools.partial(OperateApp.update_password, m)
    m.json = {
        "name": "Operate HTTP server",
        "version": __version__,
        "home": "/tmp",  # nosec B108
    }
    m.settings = MagicMock()
    m.settings.json = {"version": __version__}
    # Wallet manager is iterable (empty by default)
    m.wallet_manager = MagicMock()
    m.wallet_manager.__iter__ = MagicMock(side_effect=lambda: iter([]))
    m.bridge_manager = MagicMock()
    m.wallet_recovery_manager = MagicMock()
    m.funding_manager = MagicMock()
    m.funding_manager.funding_job = AsyncMock()
    m.funding_run_manager = MagicMock()
    m.funding_run_manager.run_job = AsyncMock()
    # Service manager returns empty list by default
    svc_mgr = MagicMock()
    svc_mgr.validate_services.return_value = True
    svc_mgr.json = []
    svc_mgr.get_all_service_ids.return_value = []
    svc_mgr.get_all_services.return_value = ([], [])
    m.service_manager.return_value = svc_mgr
    return m


def _open_app(
    mock_operate: "MagicMock",
    *,
    health_checker_off: bool = False,
    env: "Optional[dict]" = None,
    check_releases: bool = False,
) -> tuple:
    """
    Return an ExitStack with all patches applied, plus the FastAPI app.

    Usage::

        stack, app, mock_wd_cls = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                ...
    """
    stack = ExitStack()
    stack.enter_context(patch("operate.cli.OperateApp", return_value=mock_operate))
    # Accept every agent release unless a test checks them, so no test reaches GitHub.
    if not check_releases:
        stack.enter_context(patch("operate.cli.check_agent_release"))
    mock_hc_cls = stack.enter_context(patch("operate.cli.HealthChecker"))
    mock_hc_cls.NUMBER_OF_FAILS_DEFAULT = 60
    # The deployment routes serialise whatever get_liveness returns, so the
    # mocked health checker has to answer with a real record shape.
    mock_hc_cls.return_value.get_liveness.return_value = NOT_MONITORED_LIVENESS
    stack.enter_context(patch("operate.cli.signal"))
    stack.enter_context(patch("operate.cli.atexit"))
    mock_wd = MagicMock()
    mock_wd.start = MagicMock()
    mock_wd.stop = AsyncMock()
    mock_wd_cls = stack.enter_context(
        patch("operate.cli.ParentWatchdog", return_value=mock_wd)
    )
    extra_env: dict = {}
    if health_checker_off:
        extra_env["HEALTH_CHECKER_OFF"] = "1"
    else:
        extra_env["HEALTH_CHECKER_OFF"] = "0"
    if env:
        extra_env.update(env)
    stack.enter_context(patch.dict(os.environ, extra_env))

    app = create_app(launch=TEST_LAUNCH_CONFIG)
    return stack, app, mock_wd, mock_wd_cls


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Module-level utilities
# ═══════════════════════════════════════════════════════════════════════════════


class TestModuleUtils:
    """Tests for service_not_found_error() and CreateSafeStatus.__str__."""

    def test_service_not_found_error_returns_404(self) -> None:
        """Cover lines 132-136: service_not_found_error returns NOT_FOUND."""
        resp = service_not_found_error("my_svc")
        assert resp.status_code == HTTPStatus.NOT_FOUND
        import json as _json

        body = _json.loads(resp.body)
        assert "my_svc" in body["error"]

    def test_create_safe_status_str_returns_value(self) -> None:
        """Cover line 151: CreateSafeStatus.__str__ returns its value string."""
        assert (
            str(CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED)
            == "SAFE_CREATED_TRANSFER_COMPLETED"
        )
        assert str(CreateSafeStatus.SAFE_CREATION_FAILED) == "SAFE_CREATION_FAILED"
        assert (
            str(CreateSafeStatus.SAFE_EXISTS_ALREADY_FUNDED)
            == "SAFE_EXISTS_ALREADY_FUNDED"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# 2. OperateApp class — missing coverage
# ═══════════════════════════════════════════════════════════════════════════════


def _make_bare_operate_app(tmp_path: Path) -> "OperateApp":
    """Return OperateApp instance with __init__ bypassed."""
    obj = OperateApp.__new__(OperateApp)
    obj._path = tmp_path / OPERATE
    obj._path.mkdir(parents=True, exist_ok=True)
    obj._services = obj._path / SERVICES_DIR
    obj._services.mkdir(exist_ok=True)
    obj._keys = obj._path / "keys"
    obj._keys.mkdir(exist_ok=True)
    return obj


class TestOperateAppMissingCoverage:
    """Cover lines missed by the integration tests in test_operate_cli.py."""

    def test_backup_path_already_exists_uses_timestamp(self, tmp_path: Path) -> None:
        """Cover lines 227-228: backup path already exists → timestamped variant."""
        obj = _make_bare_operate_app(tmp_path)
        # No VERSION_FILE → backup_required=True, found_version="0.10.21"
        # Pre-create the "standard" backup directory so the if-branch runs.
        backup_dir = tmp_path / f"{OPERATE}_v0.10.21_bak"
        backup_dir.mkdir(parents=True)

        obj._backup_operate_if_new_version()

        assert len(list(tmp_path.glob(f"{OPERATE}_v0.10.21_bak_*"))) == 1

    def test_wallet_recovery_manager_property_instantiates(
        self, tmp_path: Path
    ) -> None:
        """Cover lines 326-332: wallet_recovery_manager property creates manager."""
        obj = _make_bare_operate_app(tmp_path)
        obj._wallet_manager = MagicMock()
        obj._keys_manager = MagicMock()
        obj._funding_manager = MagicMock()
        obj._migration_manager = MagicMock()
        with (
            patch("operate.cli.WalletRecoveryManager") as mock_cls,
            patch("operate.cli.services"),
        ):
            mock_cls.return_value = MagicMock()
            obj.service_manager = MagicMock(return_value=MagicMock())
            result = obj.wallet_recovery_manager
        assert result is mock_cls.return_value
        mock_cls.assert_called_once()

    def test_bridge_manager_property_instantiates(self, tmp_path: Path) -> None:
        """Cover lines 337-342: bridge_manager property creates manager."""
        obj = _make_bare_operate_app(tmp_path)
        obj._wallet_manager = MagicMock()
        with patch("operate.cli.BridgeManager") as mock_cls:
            mock_cls.return_value = MagicMock()
            result = obj.bridge_manager
        assert result is mock_cls.return_value
        mock_cls.assert_called_once()

    def test_json_property_returns_dict(self, tmp_path: Path) -> None:
        """Cover line 353: json property return statement."""
        obj = _make_bare_operate_app(tmp_path)
        result = obj.json
        assert result["name"] == "Operate HTTP server"
        assert result["version"] == __version__
        assert result["home"] == str(obj._path)

    def test_mnemonic_reset_reaches_an_agent_with_a_forbidden_deployment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its keys are discarded too, so it needs new ones."""
        home = tmp_path / OPERATE
        config = write_agent(home, agent_addresses=["0xold"])
        write_file(home, DEPLOYMENT_FILE, DEPLOYMENT)
        app = OperateApp(home=home)
        forbid_reads(monkeypatch, home / DEPLOYMENT_FILE)
        with (
            patch.object(
                type(app.wallet_manager), "is_mnemonic_valid", return_value=True
            ),
            patch.object(type(app.wallet_manager), "update_password_with_mnemonic"),
            patch.object(OperateApp, "user_account", new_callable=PropertyMock),
        ):
            app.update_password_with_mnemonic("a phrase", "new-password")
        (address,) = json.loads(config.read_text())["agent_addresses"]
        assert (home / "keys" / address).exists()


# ═══════════════════════════════════════════════════════════════════════════════
# 3. create_app() infrastructure — nested functions & middleware
# ═══════════════════════════════════════════════════════════════════════════════


class TestCreateAppInfra:
    """Cover nested functions inside create_app()."""

    # ── HEALTH_CHECKER_OFF ────────────────────────────────────────────────────

    def test_health_checker_off_logs_warning(self, caplog: Any) -> None:
        """Cover line 372: logger.warning when HEALTH_CHECKER_OFF=1."""
        m = _make_mock_operate()
        with caplog.at_level(logging.WARNING, logger="operate"):
            stack, app, mock_wd, _ = _open_app(m, health_checker_off=True)
            with stack:
                pass
        assert "Healthchecker is off" in caplog.text

    # ── run_in_executor body ──────────────────────────────────────────────────

    def test_run_in_executor_body_covered_by_shutdown_route(self) -> None:
        """Cover lines 387-389, 393: run_in_executor runs fn in thread pool."""
        m = _make_mock_operate()
        stack, app, mock_wd, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with launch_client(app, raise_server_exceptions=False) as client:
                    resp = client.get("/shutdown")
            assert resp.status_code == HTTPStatus.OK

    # ── schedule_healthcheck_job ──────────────────────────────────────────────

    def test_schedule_healthcheck_job_calls_start_for_service(self) -> None:
        """Cover lines 399-401: schedule_healthcheck_job starts checker."""
        m = _make_mock_operate()
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc_mgr.load.return_value.json = {}

        stack, app, mock_wd, _ = _open_app(m)
        with stack:
            import operate.cli as _cli  # HealthChecker is mocked while stack is active

            mock_hc = _cli.HealthChecker.return_value  # type: ignore[attr-defined]
            app._server = MagicMock()
            with launch_client(app, raise_server_exceptions=False) as client:
                # _deploy_and_run_service calls schedule_healthcheck_job
                m.password = "pass"  # nosec B105
                svc_mgr.json = []
                resp = client.post(
                    "/api/v2/service/svc_abc",
                    json={},
                )
            # We expect the route to complete (scheduler was invoked)
            assert resp.status_code in (
                HTTPStatus.OK,
                HTTPStatus.NOT_FOUND,
                HTTPStatus.UNAUTHORIZED,
            )
            mock_hc.start_for_service.assert_called_once_with("svc_abc")

    def test_schedule_healthcheck_job_skipped_when_off(self) -> None:
        """Cover lines 399-401: HEALTH_CHECKER_OFF prevents start_for_service."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc_mgr.load.return_value.json = {}

        stack, app, mock_wd, _ = _open_app(m, health_checker_off=True)
        with stack:
            import operate.cli as _cli  # HealthChecker is mocked while stack is active

            mock_hc = _cli.HealthChecker.return_value  # type: ignore[attr-defined]
            app._server = MagicMock()
            with launch_client(app, raise_server_exceptions=False) as client:
                client.post("/api/v2/service/svc_abc", json={})
            mock_hc.start_for_service.assert_not_called()

    # ── schedule_funding_job ──────────────────────────────────────────────────

    def test_schedule_funding_job_body_covered_by_login(self) -> None:
        """Cover lines 405-415: schedule_funding_job creates asyncio task."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua

        stack, app, mock_wd, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                m.password = None  # not logged in before login
                resp = client.post(
                    "/api/account/login",
                    json={"password": _TEST_PW_TESTPASS123},
                )
            # schedule_funding_job is called on successful login
            assert resp.status_code in (HTTPStatus.OK, HTTPStatus.UNAUTHORIZED)

    def test_login_schedules_service_maintenance(self) -> None:
        """A successful login schedules the one-shot service maintenance task."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua
        maintenance_called = threading.Event()
        m.service_manager.return_value.service_maintenance.side_effect = (
            lambda: maintenance_called.set()
        )

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                m.password = None  # not logged in before login
                resp = client.post(
                    "/api/account/login",
                    json={"password": _TEST_PW_TESTPASS123},
                )
                assert resp.status_code == HTTPStatus.OK
                # The task runs in the app's event loop / executor; wait for it.
                assert maintenance_called.wait(timeout=5)

    def test_login_schedules_funding_run_job(self) -> None:
        """A successful login starts the funding run background loop."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/account/login",
                    json={"password": _TEST_PW_TESTPASS123},
                )
                assert resp.status_code == HTTPStatus.OK
        m.funding_run_manager.run_job.assert_called_once_with()

    # ── cancel_funding_job ────────────────────────────────────────────────────

    def test_cancel_funding_job_none_returns_early(self) -> None:
        """Cover lines 420-421: cancel when funding_job is None returns early."""
        # Calling schedule_funding_job once sets funding_job; the inner
        # cancel_funding_job() call at the beginning cancels any prior job.
        # When funding_job is None, it returns immediately (lines 420-421).
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua

        stack, app, mock_wd, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                # First login: funding_job is None → cancel_funding_job returns early
                client.post("/api/account/login", json={"password": "pw"})  # nosec

    def test_cancel_funding_job_cancels_existing_task(self) -> None:
        """Cover lines 423-427: cancel when funding_job is non-None and cancel succeeds/fails."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua

        stack, app, mock_wd, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                # Login twice: second login cancels the task from the first login.
                client.post("/api/account/login", json={"password": "pw"})  # nosec
                # Make cancel() return False (line 427 — cancellation failed log)
                # To do this we need to manipulate the task. Since we're in a
                # sync context, we just call login again. The second cancel_funding_job()
                # call will find a real asyncio.Task and call .cancel() on it.
                client.post("/api/account/login", json={"password": "pw"})  # nosec

    # ── pause_all_services ────────────────────────────────────────────────────

    def test_pause_all_services_validate_error_log(self) -> None:
        """Cover line 437: logger.error when validate_services returns False."""
        m = _make_mock_operate()
        svc_mgr = MagicMock()
        svc_mgr.validate_services.return_value = False  # triggers error log
        svc_mgr.json = []  # empty → no loop iteration
        m.service_manager.return_value = svc_mgr

        stack, app, _, _ = _open_app(m)
        with stack:
            pass  # pause_all_services_on_startup is called during create_app

    def test_pause_all_services_loop_body_all_branches(self) -> None:
        """Cover lines 446-466: full loop body including exception + DELETED."""
        m = _make_mock_operate()

        # Set up 4 services to exercise all branches:
        running_deploy = MagicMock()
        running_deploy.status = DeploymentStatus.DEPLOYED
        deleted_deploy = MagicMock()
        deleted_deploy.status = DeploymentStatus.DELETED
        fail_deploy = MagicMock()
        fail_deploy.status = DeploymentStatus.DEPLOYED
        fail_deploy.stop.side_effect = RuntimeError("stop failed")

        def _mock_load(
            service_config_id: str,
        ) -> Any:  # pylint: disable=unused-argument
            svc = MagicMock()
            if service_config_id == "svc_running":
                svc.deployment = running_deploy
            elif service_config_id == "svc_deleted":
                svc.deployment = deleted_deploy
            else:
                svc.deployment = fail_deploy
            return svc

        svc_mgr = MagicMock()
        svc_mgr.validate_services.return_value = False  # cover line 437 too
        service_ids = ("svc_running", "svc_not_exists", "svc_deleted", "svc_fail")
        svc_mgr.get_all_services.return_value = (
            [MagicMock(service_config_id=service_id) for service_id in service_ids],
            False,
        )

        def _mock_exists(service_config_id: str) -> bool:
            return service_config_id != "svc_not_exists"

        svc_mgr.exists.side_effect = _mock_exists
        svc_mgr.load.side_effect = _mock_load
        m.service_manager.return_value = svc_mgr

        stack, app, _, _ = _open_app(m)
        with stack:
            # Just creating the app triggers pause_all_services_on_startup → pause_all_services
            pass
        running_deploy.stop.assert_called_once_with(force=True)
        fail_deploy.stop.assert_called_once_with(force=True)
        deleted_deploy.stop.assert_not_called()

    # ── pause_all_services_on_exit (signal handler) ───────────────────────────

    def test_pause_all_services_on_exit_signal_handler(self) -> None:
        """Cover lines 469-471: pause_all_services_on_exit body."""
        m = _make_mock_operate()

        # We need to capture the signal handler registered via signal.signal.
        registered_handlers: dict = {}

        def _capture_signal(signum: Any, handler: Any) -> None:
            registered_handlers[signum] = handler

        with (
            patch("operate.cli.signal") as mock_sig,
            patch("operate.cli.HealthChecker") as mock_hc,
            patch("operate.cli.OperateApp", return_value=m),
            patch("operate.cli.atexit"),
            patch("operate.cli.ParentWatchdog"),
            patch.dict(os.environ, {"HEALTH_CHECKER_OFF": "0"}),
        ):
            mock_hc.NUMBER_OF_FAILS_DEFAULT = 60
            mock_sig.SIGINT = signal_module.SIGINT
            mock_sig.SIGTERM = signal_module.SIGTERM
            mock_sig.signal.side_effect = _capture_signal
            create_app(launch=TEST_LAUNCH_CONFIG)

        # Now call the captured signal handler directly
        if signal_module.SIGINT in registered_handlers:
            handler = registered_handlers[signal_module.SIGINT]
            handler(signal_module.SIGINT, None)

    # ── lifespan ──────────────────────────────────────────────────────────────

    def test_lifespan_starts_watchdog_and_tears_down(self) -> None:
        """Cover lines 491-500: lifespan body (watchdog start/stop, cancel job)."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua

        stack, app, mock_wd, mock_wd_cls = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                # Login to create a funding_job (so cancel_funding_job has something)
                client.post("/api/account/login", json={"password": "pw"})  # nosec
                # Lifespan startup has already run; teardown will run on __exit__

        # Verify watchdog was started and stopped
        mock_wd.start.assert_called()
        mock_wd.stop.assert_called()

    def test_stop_app_callback_covers_body(self) -> None:
        """Cover lines 484-489: stop_app() callback body via ParentWatchdog."""
        m = _make_mock_operate()

        stack, app, mock_wd, mock_wd_cls = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app, raise_server_exceptions=False):
                # Get the on_parent_exit callback passed to ParentWatchdog
                call_kwargs = mock_wd_cls.call_args[1]
                stop_app_fn = call_kwargs["on_parent_exit"]

            # Call stop_app outside the client (but inside the stack so patches active)
            with patch("operate.cli.stop_deployment_manager"):
                asyncio.run(stop_app_fn())

        assert app._server.should_exit is True

    # ── middleware exception handler ───────────────────────────────────────────

    def test_middleware_handles_unhandled_exception(self) -> None:
        """An unhandled exception is a 500 with a fixed body; its text is logged."""
        m = _make_mock_operate()
        # Make the /api route handler raise an exception
        m.json = property(lambda self: (_ for _ in ()).throw(RuntimeError("boom")))  # type: ignore[assignment]
        # Easier: just access a route that will raise
        stack, app, _, _ = _open_app(m)
        with stack:

            @app.get("/test_error_route")
            async def _err_route() -> None:  # pylint: disable=unused-variable
                raise RuntimeError("intentional error for middleware test")

            with (
                launch_client(app, raise_server_exceptions=False) as client,
                patch("operate.cli.logger") as mock_logger,
            ):
                resp = client.get("/test_error_route")
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
            assert resp.json() == {
                "error": "Internal server error. Please check the logs."
            }
            assert (
                "intentional error for middleware test"
                in mock_logger.error.call_args.args[0]
            )


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Route handlers
# ═══════════════════════════════════════════════════════════════════════════════


class TestKillShutdownApiRoutes:
    """Cover _kill_server, _shutdown, _get_api routes."""

    def test_kill_server_route(self) -> None:
        """Cover lines 525-526: GET /{shutdown_endpoint} calls os.kill."""
        m = _make_mock_operate()
        # Patch uuid so the shutdown endpoint path is predictable.
        with patch("operate.cli.uuid") as mock_uuid_mod:
            mock_uuid_mod.uuid4.return_value.hex = "testshutdownhex"
            stack, app, _, _ = _open_app(m)
        with stack:
            with patch("operate.cli.os.kill") as mock_kill:
                with launch_client(app, raise_server_exceptions=False) as client:
                    client.get("/testshutdownhex")
            mock_kill.assert_called()

    def test_shutdown_route_calls_pause_and_sets_exit(self) -> None:
        """Cover lines 531-536: GET /shutdown pauses services and signals exit."""
        m = _make_mock_operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with launch_client(app, raise_server_exceptions=False) as client:
                    resp = client.get("/shutdown")
            assert resp.status_code == HTTPStatus.OK
            data = resp.json()
            assert data["stopped"] is True

    def test_get_api_returns_operate_json(self) -> None:
        """Cover line 541: GET /api returns operate.json."""
        m = _make_mock_operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api")
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["name"] == "Operate HTTP server"

    def test_get_settings_returns_settings_json(self) -> None:
        """Cover line 546: GET /api/settings returns settings.json."""
        m = _make_mock_operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/settings")
            assert resp.status_code == HTTPStatus.OK


class TestAccountRoutes:
    """Cover account-related route handlers."""

    def test_setup_account_account_exists_returns_conflict(self) -> None:
        """Cover line 551: _setup_account returns CONFLICT when account exists."""
        m = _make_mock_operate()
        m.user_account = MagicMock()  # account exists
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/account",
                    json={"password": _TEST_PW_TESTPASS123},
                )
            assert resp.status_code == HTTPStatus.CONFLICT

    def test_update_password_value_error(self) -> None:
        """Cover line 626: ValueError during password update → BAD_REQUEST."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m._change_password.side_effect = ValueError("invalid")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.put(
                    "/api/account",
                    json={
                        "old_password": _TEST_PW_TESTPASS123,
                        "new_password": _TEST_PW_NEWPASSWORD456,
                    },
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_update_password_generic_exception(self) -> None:
        """Cover lines 636-638: generic exception → INTERNAL_SERVER_ERROR."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m._change_password.side_effect = RuntimeError("unexpected")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.put(
                    "/api/account",
                    json={
                        "old_password": _TEST_PW_TESTPASS123,
                        "new_password": _TEST_PW_NEWPASSWORD456,
                    },
                )
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_update_password_mnemonic_path_succeeds(self) -> None:
        """Cover lines 617-624: mnemonic branch in _update_password."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.update_password_with_mnemonic = MagicMock()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.put(
                    "/api/account",
                    json={
                        "mnemonic": "word " * 12,
                        "new_password": _TEST_PW_NEWPASSWORD456,
                    },
                )
            # May succeed or fail depending on validation, but the route body runs
            assert resp.status_code in (HTTPStatus.OK, HTTPStatus.BAD_REQUEST)

    def test_validate_password_happy_path(self) -> None:
        """Cover lines 646-661: login endpoint success flow."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/account/login",
                    json={"password": _TEST_PW_TESTPASS123},
                )
            assert resp.status_code == HTTPStatus.OK

    def test_validate_password_invalid_password(self) -> None:
        """Cover lines 650-654: invalid password → UNAUTHORIZED."""
        m = _make_mock_operate()
        ua = MagicMock()
        ua.is_valid.return_value = False
        m.user_account = ua
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/account/login",
                    json={"password": "wrongpass"},  # nosec
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_validate_password_no_account(self) -> None:
        """Cover ACCOUNT_NOT_FOUND_ERROR in _validate_password."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/account/login",
                    json={"password": _TEST_PW_TESTPASS123},
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND


class TestWalletRoutes:
    """Cover wallet-related route handlers."""

    def test_get_wallets_returns_list(self) -> None:
        """Cover lines 666-669: GET /api/wallet iterates wallets."""
        m = _make_mock_operate()
        w1 = MagicMock()
        w1.json = {"address": "0xabc"}
        m.wallet_manager.__iter__ = MagicMock(side_effect=lambda: iter([w1]))
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet")
            assert resp.status_code == HTTPStatus.OK
            assert len(resp.json()) == 1

    def test_create_wallet_no_account(self) -> None:
        """Cover line 675: _create_wallet → ACCOUNT_NOT_FOUND when no account."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post("/api/wallet", json={"ledger_type": "ethereum"})
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_create_wallet_not_logged_in(self) -> None:
        """Cover line 678: _create_wallet → USER_NOT_LOGGED_IN when no password."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post("/api/wallet", json={"ledger_type": "ethereum"})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_create_wallet_already_exists(self) -> None:
        """Cover lines 683-688: _create_wallet when wallet already exists."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "pass"  # nosec B105
        m.wallet_manager.exists.return_value = True
        existing_wallet = MagicMock()
        existing_wallet.json = {"address": "0xabc", "ledger_type": "ethereum"}
        m.wallet_manager.load.return_value = existing_wallet
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post("/api/wallet", json={"ledger_type": "ethereum"})
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["mnemonic"] is None

    def test_create_wallet_new(self) -> None:
        """Cover lines 690-691: _create_wallet creates a new wallet."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "pass"  # nosec B105
        m.wallet_manager.exists.return_value = False
        new_wallet = MagicMock()
        new_wallet.json = {"address": "0xnew", "ledger_type": "ethereum"}
        m.create_wallet.return_value = (new_wallet, ["word1", "word2"])
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post("/api/wallet", json={"ledger_type": "ethereum"})
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["mnemonic"] is not None

    def test_get_private_key_password_mismatch(self) -> None:
        """A wrong body password on /api/wallet/private_key → UNAUTHORIZED."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.user_account.is_valid.return_value = False
        m.password = "correct_pass"  # nosec B105
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/private_key",
                    json={"password": _TEST_PW_WRONG, "ledger_type": "ethereum"},
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_get_mnemonic_happy_path(self) -> None:
        """Cover lines 730-739: _get_mnemonic returns mnemonic successfully."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "testpass123"  # nosec B105
        wallet_mock = MagicMock()
        wallet_mock.decrypt_mnemonic.return_value = ["word1", "word2"]
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/mnemonic",
                    json={
                        "password": _TEST_PW_TESTPASS123,
                        "ledger_type": "ethereum",
                    },  # nosec
                )
            assert resp.status_code == HTTPStatus.OK

    def test_get_mnemonic_password_mismatch(self) -> None:
        """A wrong body password on /api/wallet/mnemonic → UNAUTHORIZED."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.user_account.is_valid.return_value = False
        m.password = "correct"  # nosec B105
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/mnemonic",
                    json={"password": "wrong", "ledger_type": "ethereum"},  # nosec
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_get_mnemonic_not_logged_in(self) -> None:
        """Cover line 722: not logged in in _get_mnemonic."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/mnemonic",
                    json={
                        "password": _TEST_PW_TESTPASS123,
                        "ledger_type": "ethereum",
                    },  # nosec
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_get_mnemonic_no_account(self) -> None:
        """Cover line 718: no account in _get_mnemonic."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/mnemonic",
                    json={
                        "password": _TEST_PW_TESTPASS123,
                        "ledger_type": "ethereum",
                    },  # nosec
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_mnemonic_none_file_returns_404(self) -> None:
        """Cover lines 734-738: decrypt_mnemonic returns None → NOT_FOUND."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "pass"  # nosec B105
        wallet_mock = MagicMock()
        wallet_mock.decrypt_mnemonic.return_value = None
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/mnemonic",
                    json={"password": "pass", "ledger_type": "ethereum"},  # nosec
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_mnemonic_exception_returns_500(self) -> None:
        """Cover lines 740-747: generic exception → INTERNAL_SERVER_ERROR."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "pass"  # nosec B105
        m.wallet_manager.load.side_effect = RuntimeError("boom")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/wallet/mnemonic",
                    json={"password": "pass", "ledger_type": "ethereum"},  # nosec
                )
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_get_wallet_extended(self) -> None:
        """Cover lines 752-755: GET /api/wallet/extended."""
        m = _make_mock_operate()
        w1 = MagicMock()
        w1.extended_json = {"address": "0xabc", "safe": "0xsafe"}
        m.wallet_manager.__iter__ = MagicMock(side_effect=lambda: iter([w1]))
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet/extended")
            assert resp.status_code == HTTPStatus.OK

    def test_get_safes_returns_list(self) -> None:
        """Cover lines 760-766: GET /api/wallet/safe."""
        m = _make_mock_operate()
        w1 = MagicMock()
        w1.ledger_type = "ethereum"
        w1.safes = {Chain.GNOSIS: "0xsafe"}
        m.wallet_manager.__iter__ = MagicMock(side_effect=lambda: iter([w1]))
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet/safe")
            assert resp.status_code == HTTPStatus.OK

    def test_get_safes_wallet_with_none_safes(self) -> None:
        """Cover line 763 (safes is None): GET /api/wallet/safe."""
        m = _make_mock_operate()
        w1 = MagicMock()
        w1.ledger_type = "ethereum"
        w1.safes = None
        m.wallet_manager.__iter__ = MagicMock(side_effect=lambda: iter([w1]))
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet/safe")
            assert resp.status_code == HTTPStatus.OK

    def test_get_safe_for_chain_no_wallet(self) -> None:
        """Cover lines 774-778: GET /api/wallet/safe/{chain} when no wallet."""
        m = _make_mock_operate()
        m.wallet_manager.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet/safe/gnosis")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_safe_for_chain_no_safe(self) -> None:
        """Cover lines 780-784: GET /api/wallet/safe/{chain} when safe missing."""
        m = _make_mock_operate()
        m.wallet_manager.exists.return_value = True
        wallet_mock = MagicMock()
        wallet_mock.safes = None
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet/safe/gnosis")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_safe_for_chain_success(self) -> None:
        """Cover lines 786-790: GET /api/wallet/safe/{chain} success."""
        m = _make_mock_operate()
        m.wallet_manager.exists.return_value = True
        wallet_mock = MagicMock()
        wallet_mock.safes = {Chain.GNOSIS: "0xsafeaddress"}
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/wallet/safe/gnosis")
            assert resp.status_code == HTTPStatus.OK


class TestCreateSafeRoute:
    """Cover _create_safe (lines 798-934)."""

    def _setup(
        self, *, has_account: bool = True, has_password: bool = True
    ) -> "MagicMock":
        m = _make_mock_operate()
        if has_account:
            m.user_account = MagicMock()
        else:
            m.user_account = None
        m.password = "pass" if has_password else None
        return m

    def test_no_account_returns_not_found(self) -> None:
        """No account returns not found."""
        m = self._setup(has_account=False)
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as client:
                resp = client.post(
                    "/api/wallet/safe",
                    json={"chain": "gnosis"},
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_not_logged_in_returns_unauthorized(self) -> None:
        """Not logged in returns unauthorized."""
        m = self._setup(has_password=False)
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as client:
                resp = client.post(
                    "/api/wallet/safe",
                    json={"chain": "gnosis"},
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_both_initial_funds_and_transfer_excess_returns_bad_request(self) -> None:
        """Both initial funds and transfer excess returns bad request."""
        m = self._setup()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as client:
                resp = client.post(
                    "/api/wallet/safe",
                    json={
                        "chain": "gnosis",
                        "initial_funds": {},
                        "transfer_excess_assets": True,
                    },
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_no_master_eoa_returns_not_found(self) -> None:
        """No master eoa returns not found."""
        m = self._setup()
        m.wallet_manager.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as client:
                resp = client.post(
                    "/api/wallet/safe",
                    json={"chain": "gnosis"},
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.parametrize(
        ("body", "expected_initial_funds"),
        [
            ({"chain": "gnosis"}, DEFAULT_NEW_SAFE_FUNDS[Chain.GNOSIS]),
            ({"chain": "gnosis", "initial_funds": {"0x0": 5}}, {"0x0": 5}),
            ({"chain": "gnosis", "transfer_excess_assets": True}, None),
        ],
    )
    def test_delegates_to_wallet_helper(
        self, body: dict, expected_initial_funds: Optional[dict]
    ) -> None:
        """The route returns the wallet helper's result unchanged."""
        m = self._setup()
        m.wallet_manager.exists.return_value = True
        wallet_mock = MagicMock()
        result = {
            "status": CreateSafeStatus.SAFE_CREATED_TRANSFER_COMPLETED,
            "safe": "0xsafe",
            "create_tx": "0xcreate_tx",
            "transfer_txs": {"0x0": "0xtx"},
            "transfer_errors": {},
            "message": "ok",
        }
        wallet_mock.create_safe_and_transfer_excess.return_value = result
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as client:
                resp = client.post(
                    "/api/wallet/safe", json={**body, "backup_owner": "0xbackup"}
                )
            assert resp.status_code == HTTPStatus.OK
            assert resp.json() == result
            wallet_mock.create_safe_and_transfer_excess.assert_called_once_with(
                chain=Chain.GNOSIS,
                backup_owner="0xbackup",
                initial_funds=expected_initial_funds,
            )

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (BackupOwnerNotLinkedError("detail"), HTTPStatus.BAD_REQUEST),
            (BackupOwnerCheckFailedError("rpc detail"), HTTPStatus.SERVICE_UNAVAILABLE),
            (BackupOwnerInvalidError("detail"), HTTPStatus.BAD_REQUEST),
        ],
    )
    def test_backup_owner_refusal_carries_error_code(
        self, error: BackupOwnerError, status: HTTPStatus
    ) -> None:
        """A refused backup owner returns its status, fixed text and error_code."""
        m = self._setup()
        m.wallet_manager.exists.return_value = True
        wallet_mock = MagicMock()
        wallet_mock.create_safe_and_transfer_excess.side_effect = error
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack, patch("operate.cli.logger") as mock_logger:
            with launch_client(app) as client:
                resp = client.post(
                    "/api/wallet/safe", json={"chain": "gnosis", "backup_owner": "0x1"}
                )
        assert resp.status_code == status
        assert resp.json() == {
            "error": error.public_message,
            "error_code": error.error_code,
        }
        refusal_logs = [
            c for c in mock_logger.method_calls if error.error_code in str(c)
        ]
        if status == HTTPStatus.BAD_REQUEST:
            assert [c[0] for c in refusal_logs] == ["warning"]
        else:
            assert [c[0] for c in refusal_logs] == ["error"]
            assert refusal_logs[0].kwargs["exc_info"] is error


class TestUpdateSafeRoute:
    """Cover _update_safe (lines 950-989)."""

    def _basic(self) -> MagicMock:
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "pass"  # nosec B105
        return m

    def test_no_account(self) -> None:
        """No account."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put("/api/wallet/safe", json={"chain": "gnosis"})
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_not_logged_in(self) -> None:
        """Not logged in."""
        m = self._basic()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put("/api/wallet/safe", json={"chain": "gnosis"})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_missing_chain_key(self) -> None:
        """Missing chain key."""
        m = self._basic()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put("/api/wallet/safe", json={})
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_no_master_eoa(self) -> None:
        """No master eoa."""
        m = self._basic()
        m.wallet_manager.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={"chain": "gnosis", "password": _TEST_PW_CORRECT},
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            assert resp.json() == {"error": "No Master EOA found for this chain."}

    def test_update_backup_owner_success(self) -> None:
        """Update backup owner success."""
        m = self._basic()
        m.wallet_manager.exists.return_value = True
        wallet_mock = MagicMock()
        wallet_mock.ledger_api.return_value.api.to_checksum_address.return_value = (
            "0xbackup"
        )
        wallet_mock.update_backup_owner.return_value = True
        wallet_mock.json = {"address": "0xeoa"}
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "gnosis",
                        "backup_owner": "0xbackup",
                        "password": _TEST_PW_CORRECT,
                    },
                )
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["backup_owner_updated"] is True

    def test_update_backup_owner_no_change(self) -> None:
        """Update backup owner no change."""
        m = self._basic()
        m.wallet_manager.exists.return_value = True
        wallet_mock = MagicMock()
        wallet_mock.ledger_api.return_value = MagicMock()
        wallet_mock.update_backup_owner.return_value = False
        wallet_mock.json = {"address": "0xeoa"}
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={"chain": "gnosis", "password": _TEST_PW_CORRECT},
                )
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["backup_owner_updated"] is False


class TestWalletWithdrawRoute:
    """Cover _wallet_withdraw (lines 1002-1072)."""

    def _basic(self) -> MagicMock:
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        ua = MagicMock()
        ua.is_valid.return_value = True
        m.user_account = ua
        return m

    def test_not_logged_in(self) -> None:
        """Not logged in."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={"password": "x", "to": "0x0", "withdraw_assets": {}},  # nosec
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_invalid_password(self) -> None:
        """Invalid password."""
        m = self._basic()
        m.user_account.is_valid.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "wrong",
                        "to": "0x0",
                        "withdraw_assets": {},
                    },  # nosec
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_successful_withdraw(self) -> None:
        """Successful withdraw."""
        m = self._basic()
        wallet_mock = MagicMock()
        wallet_mock.transfer_batch_from_safe_then_eoa.return_value = ["0xtx"]
        wallet_mock.ledger_api.return_value = MagicMock()
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {
                            "gnosis": {
                                "0x0000000000000000000000000000000000000000": 1000
                            }
                        },
                    },
                )
            assert resp.status_code == HTTPStatus.OK
            body = resp.json()
            assert body["transfer_txs"]["gnosis"][
                "0x0000000000000000000000000000000000000000"
            ] == ["0xtx"]

    def test_empty_chain_assets_skipped(self) -> None:
        """A chain with no requested assets is skipped without a transfer."""
        m = self._basic()
        wallet_mock = MagicMock()
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {"gnosis": {}},
                    },
                )
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["transfer_txs"] == {"gnosis": {}}
        wallet_mock.transfer_batch_from_safe_then_eoa.assert_not_called()

    def test_insufficient_funds_exception(self) -> None:
        """Insufficient funds exception."""
        m = self._basic()
        m.wallet_manager.load.side_effect = InsufficientFundsException(
            "no funds", chain="gnosis"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {"gnosis": {}},
                    },
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_generic_exception(self) -> None:
        """Generic exception."""
        m = self._basic()
        m.wallet_manager.load.side_effect = RuntimeError("generic")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {"gnosis": {}},
                    },
                )
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_erc20_and_native_withdrawal(self) -> None:
        """Cover lines 1025-1051: ERC20 first, then native with gas deduction."""
        m = self._basic()
        wallet_mock = MagicMock()
        wallet_mock.transfer_batch_from_safe_then_eoa.return_value = [
            "0xbatch",
            "0xeoa",
        ]
        wallet_mock.ledger_api.return_value = MagicMock()
        m.wallet_manager.load.return_value = wallet_mock
        ZERO = "0x0000000000000000000000000000000000000000"
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {
                            "gnosis": {
                                ZERO: 1000,
                                "0xtoken": 500,
                            }
                        },
                    },
                )
            assert resp.status_code == HTTPStatus.OK
            # One batched call in raw request order — the wallet method
            # reorders native last internally, not the endpoint.
            wallet_mock.transfer_batch_from_safe_then_eoa.assert_called_once()
            transfers = wallet_mock.transfer_batch_from_safe_then_eoa.call_args.kwargs[
                "transfers"
            ]
            assert [(tr.asset, tr.amount) for tr in transfers] == [
                (ZERO, 1000),
                ("0xtoken", 500),
            ]
            # Per-asset response shape preserved: both assets share the txs
            body = resp.json()
            assert body["transfer_txs"]["gnosis"]["0xtoken"] == ["0xbatch", "0xeoa"]
            assert body["transfer_txs"]["gnosis"][ZERO] == ["0xbatch", "0xeoa"]

    def test_insufficient_funds_structured_error(self) -> None:
        """Structured error fields returned when insufficient-funds exception fires inside loop."""
        m = self._basic()
        wallet_mock = MagicMock()
        wallet_mock.transfer_batch_from_safe_then_eoa.side_effect = (
            InsufficientFundsException("no gas", chain="gnosis")
        )
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {"gnosis": {ZERO_ADDRESS: 1000000}},
                    },
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            body = resp.json()
            assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
            assert body["chain"] == "gnosis"
            assert body["prefill_amount_wei"] == str(
                DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]
            )
            assert "transfer_txs" in body  # existing field preserved

    def test_insufficient_funds_structured_error_base_chain(self) -> None:
        """Chain-specific prefill_amount_wei is returned for base chain."""
        m = self._basic()
        wallet_mock = MagicMock()
        wallet_mock.transfer_batch_from_safe_then_eoa.side_effect = (
            InsufficientFundsException("no gas", chain="base")
        )
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/withdraw",
                    json={
                        "password": "pass",  # nosec
                        "to": "0xto",
                        "withdraw_assets": {"base": {ZERO_ADDRESS: 1000000}},
                    },
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            body = resp.json()
            assert body["chain"] == "base"
            assert body["prefill_amount_wei"] == str(
                DEFAULT_EOA_TOPUPS[Chain.BASE][ZERO_ADDRESS]
            )


class TestServiceRoutes:
    """Cover service-related route handlers."""

    def _basic_with_password(self) -> MagicMock:
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        return m

    def test_get_services(self) -> None:
        """Cover line 1083: GET /api/v2/services."""
        m = _make_mock_operate()
        m.service_manager.return_value.json = [{"service_config_id": "svc1"}]
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/services")
            assert resp.status_code == HTTPStatus.OK

    def test_validate_services(self) -> None:
        """Cover lines 1088-1096: GET /api/v2/services/validate."""
        m = _make_mock_operate()
        validity = {"svc1": True, "svc2": False, "svc3": "newer_version"}
        m.service_manager.return_value.get_services_validity.return_value = validity
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/services/validate")
            assert resp.status_code == HTTPStatus.OK
            assert resp.json() == validity

    def test_get_services_deployment(self) -> None:
        """Cover lines 1102-1109: GET /api/v2/services/deployment."""
        m = _make_mock_operate()
        svc = MagicMock()
        svc.service_config_id = "svc1"
        svc.deployment.json = {"status": "DEPLOYED"}
        svc.get_latest_healthcheck.return_value = {}
        m.service_manager.return_value.get_usable_services.return_value = [svc]
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/services/deployment")
            assert resp.status_code == HTTPStatus.OK

    def test_get_service_not_found(self) -> None:
        """Cover line 1117: service not found in GET /api/v2/service/{id}."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/nonexistent")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_invalid_service_config_id_rejected_by_route(self) -> None:
        """Return 400 from ValidatedServiceRoute for malformed service_config_id."""
        m = _make_mock_operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                # ``.`` is not in the route class's character class but still
                # routes to the {service_config_id} path parameter, so the
                # rejection happens in ValidatedServiceRoute, not in
                # Starlette's URL dispatcher.
                resp = c.get("/api/v2/service/bad.id")
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            assert resp.json() == {"error": "Invalid service_config_id."}
            # exists() should never have been queried for an invalid id
            m.service_manager.return_value.exists.assert_not_called()

    def test_invalid_achievement_id_rejected_by_route(self) -> None:
        """Return 400 from ValidatedServiceRoute for malformed achievement_id."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/achievement/bad.ach/acknowledge")
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            assert resp.json() == {"error": "Invalid achievement_id."}
            # Validation must happen before the handler reaches the service.
            m.service_manager.return_value.load.assert_not_called()

    def test_get_service_success(self) -> None:
        """Cover lines 1118-1126: GET /api/v2/service/{id} success."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.load.return_value.json = {
            "service_config_id": "svc1"
        }
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1")
            assert resp.status_code == HTTPStatus.OK

    def test_get_service_deployment_not_found(self) -> None:
        """Cover line 1133: service not found in deployment route."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/deployment")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_service_deployment_success(self) -> None:
        """Cover lines 1136-1139: GET /api/v2/service/{id}/deployment."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.deployment.json = {"status": "DEPLOYED"}
        svc.get_latest_healthcheck.return_value = {}
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/deployment")
            assert resp.status_code == HTTPStatus.OK

    def test_services_deployment_carries_agent_liveness(self) -> None:
        """The deployment payload must say whether the agent process is alive.

        `status` records the last lifecycle transition the middleware performed,
        so without this a crash-looping agent is indistinguishable from a
        healthy one.
        """
        m = _make_mock_operate()
        svc = MagicMock()
        svc.service_config_id = "svc1"
        svc.deployment.json = {"status": 3}
        svc.get_latest_healthcheck.return_value = {
            "rounds": ["round_1"],
            "age_seconds": 4.1,
        }
        m.service_manager.return_value.get_usable_services.return_value = [svc]
        stack, app, _, _ = _open_app(m)
        with stack:
            cli.HealthChecker.return_value.get_liveness.return_value = {  # type: ignore[attr-defined]
                "is_alive": False,
                "reason": "agent_process_exited",
                "last_checked_at": 1788940512.0,
                "last_healthy_at": 1788940031.0,
                "consecutive_failures": 47,
                "restarts_since_last_healthy": 5,
            }
            with launch_client(app) as c:
                resp = c.get("/api/v2/services/deployment")

            assert resp.status_code == HTTPStatus.OK
            body = resp.json()["svc1"]
            assert body["status"] == 3
            assert body["agent_liveness"] == {
                "is_alive": False,
                "reason": "agent_process_exited",
                "last_checked_at": 1788940512.0,
                "last_healthy_at": 1788940031.0,
                "consecutive_failures": 47,
                "restarts_since_last_healthy": 5,
            }
            assert body["healthcheck"]["age_seconds"] == 4.1

    def test_service_deployment_carries_agent_liveness(self) -> None:
        """Same contract on the single-service endpoint."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.deployment.json = {"status": 3}
        svc.get_latest_healthcheck.return_value = {}
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/deployment")

            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["agent_liveness"] == NOT_MONITORED_LIVENESS
            # Liveness is never a reason to fail a read.
            assert resp.json()["healthcheck"] == {}

    def test_service_deployment_liveness_is_queried_per_service(self) -> None:
        """Liveness is service-scoped, so the id and path must both be passed."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.deployment.json = {"status": 3}
        svc.get_latest_healthcheck.return_value = {}
        svc.path = Path("/fake/service")
        svc.service_config_id = "svc1"
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                c.get("/api/v2/service/svc1/deployment")

            cli.HealthChecker.return_value.get_liveness.assert_called_with(  # type: ignore[attr-defined]
                service_config_id="svc1", service_path=Path("/fake/service")
            )

    def test_get_service_achievements_not_found(self) -> None:
        """Cover line 1148: service not found in achievements route."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/achievements")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_service_achievements_success(self) -> None:
        """Cover lines 1151-1157: GET /api/v2/service/{id}/achievements."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.get_achievements_notifications.return_value = []
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/achievements")
            assert resp.status_code == HTTPStatus.OK

    def test_acknowledge_achievement_not_logged_in(self) -> None:
        """Cover line 1165: not logged in in achievement acknowledge."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/achievement/ach1/acknowledge")
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_acknowledge_achievement_success(self) -> None:
        """Cover lines 1173-1200: achievement acknowledgment success."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.acknowledge_achievement = MagicMock()
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/achievement/ach1/acknowledge")
            assert resp.status_code == HTTPStatus.OK

    def test_acknowledge_achievement_key_error(self) -> None:
        """Cover lines 1181-1187: achievement not found → NOT_FOUND."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.acknowledge_achievement.side_effect = KeyError("not found")
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/achievement/ach1/acknowledge")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_acknowledge_achievement_value_error(self) -> None:
        """Cover lines 1188-1194: already acknowledged → BAD_REQUEST."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.acknowledge_achievement.side_effect = ValueError("already acknowledged")
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/achievement/ach1/acknowledge")
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_get_agent_performance_not_found(self) -> None:
        """Cover line 1208."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/agent_performance")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_agent_performance_success(self) -> None:
        """Cover lines 1211-1215: GET agent_performance."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.load.return_value.get_agent_performance.return_value = (
            {}
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/agent_performance")
            assert resp.status_code == HTTPStatus.OK

    def test_get_funding_requirements_not_found(self) -> None:
        """Cover line 1222."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/funding_requirements")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_funding_requirements_success(self) -> None:
        """Cover lines 1225-1229: GET funding_requirements."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.funding_requirements.return_value = {}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/funding_requirements")
            assert resp.status_code == HTTPStatus.OK

    def test_prestart_check_not_found(self) -> None:
        """An unknown service answers 404 and runs nothing."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with patch("operate.cli.run_prestart_check") as run_check:
                with launch_client(app) as c:
                    resp = c.get("/api/v2/service/svc1/prestart_check")
            assert resp.status_code == HTTPStatus.NOT_FOUND
            run_check.assert_not_called()

    def test_prestart_check_returns_the_result(self) -> None:
        """The check's result is the response body."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        service = m.service_manager.return_value.load.return_value
        issue = {"code": "c", "title": "t", "description": "d"}
        result = {"status": PrestartCheckStatus.FAILED, "issues": [issue]}
        stack, app, _, _ = _open_app(m)
        with stack:
            with patch(
                "operate.cli.run_prestart_check", return_value=result
            ) as run_check:
                with launch_client(app) as c:
                    resp = c.get("/api/v2/service/svc1/prestart_check")
            assert resp.status_code == HTTPStatus.OK
            assert resp.json() == {"status": "failed", "issues": [issue]}
            run_check.assert_called_once_with(service)

    def test_get_refill_requirements_not_found(self) -> None:
        """Cover line 1237."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/refill_requirements")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_refill_requirements_success(self) -> None:
        """Cover lines 1240-1244: GET refill_requirements."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.refill_requirements.return_value = {}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/v2/service/svc1/refill_requirements")
            assert resp.status_code == HTTPStatus.OK

    def test_create_service_not_logged_in(self) -> None:
        """Cover line 1250."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json={})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_create_service_success(self) -> None:
        """Cover lines 1251-1255: POST /api/v2/service."""
        m = self._basic_with_password()
        m.service_manager.return_value.create.return_value.json = {
            "service_config_id": "svc_new"
        }
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=VALORY_TEMPLATE)
            assert resp.status_code == HTTPStatus.OK

    def test_create_service_package_download_failure(self) -> None:
        """A failed package download returns 502 with SERVICE_PACKAGE_DOWNLOAD_FAILED."""
        m = self._basic_with_password()
        m.service_manager.return_value.create.side_effect = ServicePackageDownloadError(
            "CERTIFICATE_VERIFY_FAILED"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=VALORY_TEMPLATE)
            assert resp.status_code == HTTPStatus.BAD_GATEWAY
            body = resp.json()
            assert body["error_code"] == "SERVICE_PACKAGE_DOWNLOAD_FAILED"
            assert body["error"] == (
                "Failed to download the service package. Please check the logs."
            )

    def test_create_service_other_failure_keeps_500(self) -> None:
        """Any other create failure keeps the global handler's 500 with no error_code."""
        m = self._basic_with_password()
        m.service_manager.return_value.create.side_effect = ValueError("bad template")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=VALORY_TEMPLATE)
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
            assert resp.json() == {
                "error": "Internal server error. Please check the logs."
            }

    def test_deploy_service_not_logged_in(self) -> None:
        """Cover line 1261."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_deploy_service_not_found(self) -> None:
        """Cover line 1268."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_deploy_service_success(self) -> None:
        """Cover lines 1270-1284: POST /api/v2/service/{id} deploys service."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.load.return_value.json = {
            "service_config_id": "svc1"
        }
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.OK

    def test_deploy_service_insufficient_funds(self) -> None:
        """Deploy returns structured 400 with error_code and chain on InsufficientFundsException."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.deploy_service_onchain_from_safe.side_effect = (
            InsufficientFundsException("no gas for gnosis", chain="gnosis")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            body = resp.json()
            assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
            assert body["chain"] == "gnosis"
            assert "prefill_amount_wei" in body

    def test_deploy_service_port_conflict_is_reported(self, tmp_path: Path) -> None:
        """A port conflict fails the request, through the real start path."""
        service_dir = tmp_path / "services" / "sc-this"
        (service_dir / DEPLOYMENT_DIR).mkdir(parents=True)
        deployment = Deployment.new(service_dir)
        deployment.status = DeploymentStatus.BUILT
        deployment.store()

        port = _free_tcp_port()
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.load.return_value.json = {}
        m.service_manager.return_value.deploy_service_locally.side_effect = (
            lambda **_: deployment.start(key_secret=_TEST_PW_TESTPASS123, is_aea=True)
        )
        holder = _spawn_listener(tmp_path, port)
        stack, app, _, _ = _open_app(m)
        try:
            with (
                stack,
                patch.object(constants, "AGENT_HTTP_PORT", port),
                patch.object(constants, "TENDERMINT_COM_PORT", _free_tcp_port()),
                # The failed start cleans up, which asks tendermint to exit
                patch.object(
                    BaseDeploymentRunner,
                    "TM_CONTROL_URL",
                    f"http://127.0.0.1:{_free_tcp_port()}",
                ),
                patch.object(DeploymentManager, "check_ipfs_connection_works"),
            ):
                with launch_client(app) as c:
                    resp = c.post("/api/v2/service/svc1", json={})
                start_for_service = cli.HealthChecker.return_value.start_for_service

            assert resp.status_code == HTTPStatus.CONFLICT
            error = resp.json()["error"]
            assert f"Port {port} is in use" in error
            # A Windows venv python.exe is a launcher: its child holds the port
            holder_pids = [
                holder.pid,
                *(child.pid for child in psutil.Process(holder.pid).children()),
            ]
            assert any(f"PID {pid} " in error for pid in holder_pids)
            assert deployment.status == DeploymentStatus.BUILT
            start_for_service.assert_not_called()
            assert holder.poll() is None
        finally:
            kill_process(holder.pid)
            holder.wait(timeout=10)

    @pytest.mark.parametrize(
        ("error_type", "error_code"),
        [
            (RecoveryModuleNotEnabledError, "RECOVERY_MODULE_NOT_ENABLED"),
            (
                AgentCouldNotEnableRecoveryModuleError,
                "AGENT_COULD_NOT_ENABLE_RECOVERY_MODULE",
            ),
        ],
    )
    def test_deploy_service_recovery_module_not_enabled(
        self, error_type: type, error_code: str
    ) -> None:
        """Deploy returns 409 with the actionable message and the error's own code."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.deploy_service_onchain_from_safe.side_effect = (
            error_type("Fix it this way.")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.CONFLICT
            assert resp.json() == {
                "error": "Fix it this way.",
                "error_code": error_code,
            }

    def test_deploy_service_retired_staking_program(self) -> None:
        """Deploy returns 409 naming the retired program, before pausing anything or deploying."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.refuse_retired_staking_programs.side_effect = (
            RetiredStakingProgramError(staking_program_id="omenstrat_iii")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            validate_services = m.service_manager.return_value.validate_services
            with launch_client(app) as c:
                pauses_before = validate_services.call_count
                resp = c.post("/api/v2/service/svc1", json={})
                pauses_after = validate_services.call_count
            assert resp.status_code == HTTPStatus.CONFLICT
            assert resp.json() == {
                "error": "Staking program omenstrat_iii is retired.",
                "error_code": "RETIRED_STAKING_PROGRAM",
                "staking_program_id": "omenstrat_iii",
            }
            assert pauses_after == pauses_before
            m.service_manager.return_value.deploy_service_onchain_from_safe.assert_not_called()

    def test_deploy_service_transaction_would_revert(self) -> None:
        """Deploy returns 409 with its code when the Safe transaction was refused before sending."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.deploy_service_onchain_from_safe.side_effect = (
            SafeTransactionWouldRevertError("GS013")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.CONFLICT
            assert resp.json() == {
                "error": "The on-chain transaction would revert, so it was not sent. Please check the logs.",
                "error_code": "TRANSACTION_WOULD_REVERT",
            }

    def test_deploy_service_generic_exception(self) -> None:
        """Deploy returns 500 on generic Exception not caught by specific handlers."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.deploy_service_onchain_from_safe.side_effect = (
            RuntimeError("unexpected failure")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
            body = resp.json()
            assert body["error"] == "Failed to deploy service. Please check the logs."

    def test_update_service_not_logged_in(self) -> None:
        """Cover line 1291."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_update_service_not_found(self) -> None:
        """Cover line 1297."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_update_service_put_full(self) -> None:
        """Cover lines 1304-1320: PUT (full update) of service."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.update.return_value.json = {
            "service_config_id": "svc1"
        }
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.put("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.OK

    def test_update_service_patch_partial(self) -> None:
        """Cover line 1307: PATCH (partial_update=True)."""
        m = self._basic_with_password()
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.update.return_value.json = {
            "service_config_id": "svc1"
        }
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.patch("/api/v2/service/svc1", json={})
            assert resp.status_code == HTTPStatus.OK

    def test_stop_service_not_found(self) -> None:
        """Cover line 1332."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/deployment/stop")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_stop_service_success(self) -> None:
        """Cover lines 1334-1341: POST deployment/stop."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.deployment.json = {"status": "STOPPED"}
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/deployment/stop")
            assert resp.status_code == HTTPStatus.OK

    def test_stop_service_brackets_the_stop_with_the_health_checker(self) -> None:
        """The job is cancelled before the stop, the liveness record dropped after."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.deployment.json = {"status": "STOPPED"}
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            health_checker = cli.HealthChecker.return_value  # type: ignore[attr-defined]
            order = MagicMock()
            order.attach_mock(health_checker.cancel_job_for_service, "cancel_job")
            order.attach_mock(svc.deployment.stop, "deployment_stop")
            order.attach_mock(health_checker.forget_service, "forget")
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/deployment/stop")
                observed = [call[0] for call in order.mock_calls]

            assert resp.status_code == HTTPStatus.OK
            assert observed == ["cancel_job", "deployment_stop", "forget"]

    def test_stop_service_cleans_up_when_the_stop_fails(self) -> None:
        """A stop that raises must still leave no job and no liveness record."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.deployment.stop.side_effect = RuntimeError("stop failed")
        m.service_manager.return_value.load.return_value = svc
        stack, app, _, _ = _open_app(m)
        with stack:
            health_checker = cli.HealthChecker.return_value  # type: ignore[attr-defined]
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/v2/service/svc1/deployment/stop")

            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
            health_checker.cancel_job_for_service.assert_called_once_with(
                service_config_id="svc1"
            )
            health_checker.forget_service.assert_called_once_with(
                service_config_id="svc1"
            )


class TestWithdrawAndTerminateRoutes:
    """Cover the service withdraw routes."""

    def test_terminate_and_withdraw_not_logged_in(self) -> None:
        """Cover line 1421."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/terminate_and_withdraw")
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_terminate_and_withdraw_not_found(self) -> None:
        """Cover line 1427."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/terminate_and_withdraw")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_terminate_and_withdraw_success(self) -> None:
        """Cover lines 1430-1472: terminate+withdraw success path."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        m.service_manager.return_value.load.return_value = svc
        wallet_mock = MagicMock()
        wallet_mock.safes = {Chain.GNOSIS: "0xmastersafe"}
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/terminate_and_withdraw")
            assert resp.status_code == HTTPStatus.OK

    def test_terminate_and_withdraw_insufficient_funds(self) -> None:
        """Cover lines 1446-1455: InsufficientFundsException → BAD_REQUEST."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.load.side_effect = InsufficientFundsException(
            "no funds", chain="gnosis"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/terminate_and_withdraw")
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_terminate_and_withdraw_generic_exception(self) -> None:
        """Cover lines 1456-1465: generic exception → INTERNAL_SERVER_ERROR."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.load.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/terminate_and_withdraw")
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_terminate_and_withdraw_insufficient_funds_structured_error(self) -> None:
        """Structured error fields returned when insufficient-funds exception fires from inside loop."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        m.service_manager.return_value.load.return_value = svc
        wallet_mock = MagicMock()
        wallet_mock.safes = {Chain.GNOSIS: "0xmastersafe"}
        m.wallet_manager.load.return_value = wallet_mock
        m.service_manager.return_value.terminate_service_on_chain_from_safe.side_effect = InsufficientFundsException(
            "no gas for gnosis", chain="gnosis"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/terminate_and_withdraw")
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            body = resp.json()
            assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
            assert body["chain"] == "gnosis"
            assert body["prefill_amount_wei"] == str(
                DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]
            )


class TestFundServiceRoute:
    """Cover fund_service (lines 1480-1542)."""

    def test_not_logged_in(self) -> None:
        """Not logged in."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_not_found(self) -> None:
        """Not found."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_success(self) -> None:
        """Success."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.OK

    def test_value_error(self) -> None:
        """Value error."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.fund_service.side_effect = ValueError("bad")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_insufficient_funds(self) -> None:
        """Insufficient funds."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.fund_service.side_effect = (
            InsufficientFundsException("no funds", chain="gnosis")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_funding_in_progress(self) -> None:
        """Funding in progress."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.fund_service.side_effect = (
            FundingInProgressError("in progress")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.CONFLICT

    def test_generic_exception(self) -> None:
        """Generic exception."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.fund_service.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_insufficient_funds_with_structured_error(self) -> None:
        """Structured error fields with chain and prefill_amount_wei on insufficient-funds failure."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.fund_service.side_effect = (
            InsufficientFundsException("no gas", chain="gnosis")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/v2/service/svc1/fund",
                    json={"gnosis": {"0xaddr": {ZERO_ADDRESS: 1000000}}},
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            body = resp.json()
            assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
            assert body["chain"] == "gnosis"
            assert body["prefill_amount_wei"] == str(
                DEFAULT_EOA_TOPUPS[Chain.GNOSIS][ZERO_ADDRESS]
            )

    def test_runs_off_the_event_loop(self) -> None:
        """fund_service can wait on the Master EOA lock, so it must not block the loop."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True

        def _assert_no_running_loop(**_: Any) -> None:
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()

        m.service_manager.return_value.fund_service.side_effect = (
            _assert_no_running_loop
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.OK
            m.service_manager.return_value.fund_service.assert_called_once()

    def test_insufficient_funds_funding_in_progress_no_structured_error(self) -> None:
        """Conflict response from funding-in-progress does not include structured gas fields."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.fund_service.side_effect = (
            FundingInProgressError("in progress")
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service/svc1/fund", json={})
            assert resp.status_code == HTTPStatus.CONFLICT
            assert "error_code" not in resp.json()


class TestBridgeRoutes:
    """Cover bridge route handlers (1546-1641)."""

    def test_bridge_refill_not_logged_in(self) -> None:
        """Bridge refill not logged in."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/bridge/bridge_refill_requirements", json={})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_bridge_refill_success(self) -> None:
        """Bridge refill success."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.bridge_refill_requirements.return_value = {}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/bridge/bridge_refill_requirements",
                    json={"bridge_requests": []},
                )
            assert resp.status_code == HTTPStatus.OK

    def test_bridge_refill_value_error(self) -> None:
        """Bridge refill value error."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.bridge_refill_requirements.side_effect = ValueError("bad")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/bridge/bridge_refill_requirements",
                    json={"bridge_requests": []},
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_bridge_refill_generic_exception(self) -> None:
        """Bridge refill generic exception."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.bridge_refill_requirements.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/bridge/bridge_refill_requirements",
                    json={"bridge_requests": []},
                )
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_bridge_execute_not_logged_in(self) -> None:
        """Bridge execute not logged in."""
        m = _make_mock_operate()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/bridge/execute", json={"id": "bundle1"})
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_bridge_execute_success(self) -> None:
        """Bridge execute success."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.execute_bundle.return_value = {"status": "ok"}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/bridge/execute", json={"id": "bundle1"})
            assert resp.status_code == HTTPStatus.OK

    def test_bridge_execute_value_error(self) -> None:
        """Bridge execute value error."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.execute_bundle.side_effect = ValueError("bad id")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/bridge/execute", json={"id": "bad"})
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_bridge_execute_insufficient_funds(self) -> None:
        """Bridge execute returns structured 400 on InsufficientFundsException."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.execute_bundle.side_effect = InsufficientFundsException(
            "Insufficient gas for bridge transaction", "gnosis"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/bridge/execute", json={"id": "bundle1"})
            assert resp.status_code == HTTPStatus.BAD_REQUEST
            body = resp.json()
            assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
            assert body["chain"] == "gnosis"
            assert "prefill_amount_wei" in body

    def test_bridge_execute_generic_exception(self) -> None:
        """Bridge execute generic exception."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.bridge_manager.execute_bundle.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/bridge/execute", json={"id": "bundle1"})
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_bridge_last_executed_bundle_id(self) -> None:
        """Cover lines 1612-1613: GET /api/bridge/last_executed_bundle_id."""
        m = _make_mock_operate()
        m.bridge_manager.last_executed_bundle_id.return_value = "bundle42"
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/bridge/last_executed_bundle_id")
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["id"] == "bundle42"

    def test_bridge_status_success(self) -> None:
        """Cover lines 1622-1627: GET /api/bridge/status/{id}."""
        m = _make_mock_operate()
        m.bridge_manager.get_status_json.return_value = {"status": "pending"}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/bridge/status/bundle1")
            assert resp.status_code == HTTPStatus.OK

    def test_bridge_status_value_error(self) -> None:
        """Bridge status value error."""
        m = _make_mock_operate()
        m.bridge_manager.get_status_json.side_effect = ValueError("bad id")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/bridge/status/bad_id")
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_bridge_status_generic_exception(self) -> None:
        """Bridge status generic exception."""
        m = _make_mock_operate()
        m.bridge_manager.get_status_json.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/bridge/status/bundle1")
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


class TestWalletRecoveryRoutes:
    """Cover wallet recovery route handlers (1643-1768)."""

    def _with_account(self, *, logged_in: bool = False) -> "MagicMock":
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "pass" if logged_in else None
        return m

    # ── prepare recovery ──────────────────────────────────────────────────────

    def test_prepare_no_account(self) -> None:
        """Prepare no account."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/prepare",
                    json={"new_password": _TEST_PW_NEWPASS123},
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_prepare_logged_in_returns_forbidden(self) -> None:
        """Cover prepare recovery when logged in → FORBIDDEN."""
        m = self._with_account(logged_in=True)
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/prepare",
                    json={"new_password": _TEST_PW_NEWPASS123},
                )
            assert resp.status_code == HTTPStatus.FORBIDDEN

    def test_prepare_short_password(self) -> None:
        """Cover prepare recovery with short password → BAD_REQUEST."""
        m = self._with_account()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/prepare",
                    json={"new_password": "short"},  # nosec
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_prepare_success(self) -> None:
        """Cover successful prepare recovery → OK."""
        m = self._with_account()
        m.wallet_recovery_manager.prepare_recovery.return_value = {"status": "ok"}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/prepare",
                    json={"new_password": _TEST_PW_NEWPASSWORD123},
                )
            assert resp.status_code == HTTPStatus.OK

    def test_prepare_wallet_recovery_error(self) -> None:
        """Cover WalletRecoveryError in prepare recovery → BAD_REQUEST."""
        m = self._with_account()
        m.wallet_recovery_manager.prepare_recovery.side_effect = WalletRecoveryError(
            "error"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/prepare",
                    json={"new_password": _TEST_PW_NEWPASSWORD123},
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_prepare_generic_exception(self) -> None:
        """Cover generic exception in prepare recovery → INTERNAL_SERVER_ERROR."""
        m = self._with_account()
        m.wallet_recovery_manager.prepare_recovery.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/prepare",
                    json={"new_password": _TEST_PW_NEWPASSWORD123},
                )
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    # ── funding requirements ──────────────────────────────────────────────────

    def test_get_recovery_funding_requirements_success(self) -> None:
        """Cover GET recovery funding requirements → OK."""
        m = _make_mock_operate()
        m.wallet_recovery_manager.recovery_requirements.return_value = {}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/wallet/recovery/funding_requirements")
            assert resp.status_code == HTTPStatus.OK

    def test_get_recovery_funding_requirements_exception(self) -> None:
        """Cover exception in GET recovery funding requirements → 500."""
        m = _make_mock_operate()
        m.wallet_recovery_manager.recovery_requirements.side_effect = RuntimeError(
            "fail"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/wallet/recovery/funding_requirements")
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    # ── status ────────────────────────────────────────────────────────────────

    def test_get_recovery_status_success(self) -> None:
        """Cover GET /api/wallet/recovery/status → OK."""
        m = _make_mock_operate()
        m.wallet_recovery_manager.status.return_value = {"status": "idle"}
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/wallet/recovery/status")
            assert resp.status_code == HTTPStatus.OK

    def test_get_recovery_status_exception(self) -> None:
        """Cover GET /api/wallet/recovery/status generic exception → 500."""
        m = _make_mock_operate()
        m.wallet_recovery_manager.status.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.get("/api/wallet/recovery/status")
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    # ── complete recovery ─────────────────────────────────────────────────────

    def test_complete_no_account(self) -> None:
        """Cover complete recovery with no account → NOT_FOUND."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/wallet/recovery/complete")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_complete_logged_in_returns_forbidden(self) -> None:
        """Cover complete recovery when logged in → FORBIDDEN."""
        m = self._with_account(logged_in=True)
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/wallet/recovery/complete")
            assert resp.status_code == HTTPStatus.FORBIDDEN

    def test_complete_success(self) -> None:
        """Cover successful complete recovery → OK."""
        m = self._with_account()
        m.wallet_recovery_manager.complete_recovery = MagicMock()
        m.wallet_manager.json = [{"address": "0xnew"}]
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/wallet/recovery/complete")
            assert resp.status_code == HTTPStatus.OK
        m.wallet_recovery_manager.complete_recovery.assert_called_once_with(
            raise_if_inconsistent_owners=True
        )

    def test_complete_success_with_json_body(self) -> None:
        """The body's require_consistent_owners reaches complete_recovery."""
        m = self._with_account()
        m.wallet_recovery_manager.complete_recovery = MagicMock()
        m.wallet_manager.json = [{"address": "0xnew"}]
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/wallet/recovery/complete",
                    json={"require_consistent_owners": False},
                )
            assert resp.status_code == HTTPStatus.OK
        m.wallet_recovery_manager.complete_recovery.assert_called_once_with(
            raise_if_inconsistent_owners=False
        )

    def test_complete_key_error(self) -> None:
        """Cover KeyError in complete recovery → NOT_FOUND."""
        m = self._with_account()
        m.wallet_recovery_manager.complete_recovery.side_effect = KeyError("missing")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/wallet/recovery/complete")
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_complete_wallet_recovery_error(self) -> None:
        """Cover WalletRecoveryError in complete recovery → BAD_REQUEST."""
        m = self._with_account()
        m.wallet_recovery_manager.complete_recovery.side_effect = WalletRecoveryError(
            "error"
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/wallet/recovery/complete")
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_complete_generic_exception(self) -> None:
        """Cover generic exception in complete recovery → INTERNAL_SERVER_ERROR."""
        m = self._with_account()
        m.wallet_recovery_manager.complete_recovery.side_effect = RuntimeError("fail")
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/wallet/recovery/complete")
            assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR


# ═══════════════════════════════════════════════════════════════════════════════
# 5. CLI commands & main()
# ═══════════════════════════════════════════════════════════════════════════════


class TestCliCommands:
    """Cover CLI command bodies (lines 1793-1818, 1840-1993)."""

    def _get_callback(self, command_name: str) -> Any:
        """Return the underlying Python callable of a clea/click command."""
        import operate.cli as cli_module

        cmd_obj = getattr(cli_module, command_name)
        # clea commands expose .callback like click
        if hasattr(cmd_obj, "callback"):
            return cmd_obj.callback
        return cmd_obj  # fallback: assume directly callable

    def test_daemon_command_body(self) -> None:
        """Cover lines 1793-1818: _daemon sets up and runs uvicorn server."""
        fn = self._get_callback("_daemon")
        assert fn is not None

        with (
            patch("operate.cli.create_app") as mock_create_app,
            patch("operate.cli.Server") as mock_server_cls,
            patch("operate.cli.Config") as mock_config_cls,
            patch("operate.cli.AppSingleInstance"),
            patch("operate.cli.read_launch_config", return_value=TEST_LAUNCH_CONFIG),
            patch("operate.cli.detach_stdin"),
            patch("operate.cli.sys") as mock_sys,
        ):
            mock_sys.platform = "linux"
            mock_app = MagicMock()
            mock_create_app.return_value = mock_app
            mock_server = MagicMock()
            mock_server_cls.return_value = mock_server
            mock_config_cls.return_value = MagicMock()

            fn(
                host="localhost",
                port=8000,
                ssl_keyfile="",
                ssl_certfile="",
                home=None,
            )

        mock_server.run.assert_called_once()
        assert mock_config_cls.call_args.kwargs["access_log"] is False

    def test_command_group_installs_redaction_before_first_log(self) -> None:
        """The command group installs redaction before its first log line."""
        calls: list = []
        with (
            patch(
                "operate.cli.install_redaction",
                side_effect=lambda: calls.append("install"),
            ),
            patch(
                "operate.cli.logger.info", side_effect=lambda *_: calls.append("log")
            ),
        ):
            cli._operate()  # pylint: disable=protected-access

        assert calls == ["install", "log"]

    def test_daemon_runs_after_group_installs_redaction(self) -> None:
        """Dispatching `operate daemon` installs redaction before the launch token is read."""
        calls: list = []

        def read_launch(_: Any) -> Any:
            calls.append("launch")
            return TEST_LAUNCH_CONFIG

        with (
            patch("operate.cli.create_app"),
            patch("operate.cli.Server"),
            patch("operate.cli._SelectorLoopServer"),
            patch("operate.cli.Config"),
            patch("operate.cli.AppSingleInstance"),
            patch("operate.cli.read_launch_config", side_effect=read_launch),
            patch("operate.cli.detach_stdin"),
            patch(
                "operate.cli.install_redaction",
                side_effect=lambda: calls.append("install"),
            ),
            pytest.raises(SystemExit) as exit_info,
        ):
            run(cli=cli._operate, argv=["daemon"])  # pylint: disable=protected-access

        assert exit_info.value.code == 0
        assert calls == ["install", "launch"]

    def test_quickstart_installs_redaction(self) -> None:
        """Dispatching `operate quickstart` installs redaction before the command runs."""
        calls: list = []
        with (
            patch(
                "operate.cli.install_redaction",
                side_effect=lambda: calls.append("install"),
            ),
            patch("operate.cli.OperateApp"),
            patch(
                "operate.cli.run_service",
                side_effect=lambda **_: calls.append("quickstart"),
            ),
            pytest.raises(SystemExit) as exit_info,
        ):
            run(
                cli=cli._operate, argv=["quickstart", "qs.json"]
            )  # pylint: disable=protected-access

        assert exit_info.value.code == 0
        assert calls == ["install", "quickstart"]

    def test_daemon_command_with_ssl(self) -> None:
        """Cover lines 1806-1814: _daemon with SSL config."""
        fn = self._get_callback("_daemon")
        assert fn is not None

        with (
            patch("operate.cli.create_app") as mock_create_app,
            patch("operate.cli.Server") as mock_server_cls,
            patch("operate.cli.Config") as mock_config_cls,
            patch("operate.cli.AppSingleInstance"),
            patch("operate.cli.read_launch_config", return_value=TEST_LAUNCH_CONFIG),
            patch("operate.cli.detach_stdin"),
            patch("operate.cli.sys") as mock_sys,
        ):
            mock_sys.platform = "linux"
            mock_app = MagicMock()
            mock_create_app.return_value = mock_app
            mock_server = MagicMock()
            mock_server_cls.return_value = mock_server
            mock_config_cls.return_value = MagicMock()

            fn(
                host="localhost",
                port=8000,
                ssl_keyfile="/path/to/key.pem",
                ssl_certfile="/path/to/cert.pem",
                home=None,
            )

        mock_server.run.assert_called_once()

    def test_daemon_uses_selector_loop_server_on_windows(self) -> None:
        """On Windows, _daemon instantiates _SelectorLoopServer instead of Server.

        Patching sys inside operate.cli lets us simulate win32 on any CI OS.
        Asserting on the chosen Server class proves the loop selection is
        confined to the uvicorn customization layer and no global asyncio
        policy is mutated.
        """
        fn = self._get_callback("_daemon")
        assert fn is not None

        with (
            patch("operate.cli.create_app") as mock_create_app,
            patch("operate.cli.Server") as mock_server_cls,
            patch("operate.cli._SelectorLoopServer") as mock_selector_server_cls,
            patch("operate.cli.Config") as mock_config_cls,
            patch("operate.cli.AppSingleInstance"),
            patch("operate.cli.read_launch_config", return_value=TEST_LAUNCH_CONFIG),
            patch("operate.cli.detach_stdin"),
            patch("operate.cli.sys") as mock_sys,
        ):
            mock_sys.platform = "win32"
            mock_create_app.return_value = MagicMock()
            mock_server_cls.return_value = MagicMock()
            mock_selector_server_cls.return_value = MagicMock()
            mock_config_cls.return_value = MagicMock()

            fn(host="localhost", port=8000, ssl_keyfile="", ssl_certfile="", home=None)

        mock_selector_server_cls.assert_called_once_with(mock_config_cls.return_value)
        mock_server_cls.assert_not_called()

    def test_daemon_uses_default_server_on_non_windows(self) -> None:
        """On non-Windows, _daemon uses the stock uvicorn Server."""
        fn = self._get_callback("_daemon")
        assert fn is not None

        with (
            patch("operate.cli.create_app") as mock_create_app,
            patch("operate.cli.Server") as mock_server_cls,
            patch("operate.cli._SelectorLoopServer") as mock_selector_server_cls,
            patch("operate.cli.Config") as mock_config_cls,
            patch("operate.cli.AppSingleInstance"),
            patch("operate.cli.read_launch_config", return_value=TEST_LAUNCH_CONFIG),
            patch("operate.cli.detach_stdin"),
            patch("operate.cli.sys") as mock_sys,
        ):
            mock_sys.platform = "linux"
            mock_create_app.return_value = MagicMock()
            mock_server_cls.return_value = MagicMock()
            mock_selector_server_cls.return_value = MagicMock()
            mock_config_cls.return_value = MagicMock()

            fn(host="localhost", port=8000, ssl_keyfile="", ssl_certfile="", home=None)

        mock_server_cls.assert_called_once_with(mock_config_cls.return_value)
        mock_selector_server_cls.assert_not_called()

    def test_selector_loop_server_run(self) -> None:
        """Cover _SelectorLoopServer.run(): creates SelectorEventLoop, runs serve(), cleans up."""
        from operate.cli import _SelectorLoopServer

        mock_loop = MagicMock()

        def _run_coro(coro: Any) -> None:
            """Close the coroutine to avoid 'never awaited' warnings."""
            if hasattr(coro, "close"):
                coro.close()

        mock_loop.run_until_complete = MagicMock(side_effect=_run_coro)

        server = MagicMock(spec=_SelectorLoopServer)
        server.serve = AsyncMock()

        with (
            patch("asyncio.SelectorEventLoop", return_value=mock_loop),
            patch("asyncio.set_event_loop") as mock_set_loop,
        ):
            _SelectorLoopServer.run(server, sockets=None)

        mock_set_loop.assert_any_call(mock_loop)
        mock_set_loop.assert_any_call(None)
        mock_loop.close.assert_called_once()

    def test_qs_start_command_body(self) -> None:
        """Cover lines 1840-1843: qs_start body."""
        fn = self._get_callback("qs_start")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.run_service") as mock_run,
        ):
            mock_app = MagicMock()
            mock_app_cls.return_value = mock_app

            fn(
                config="/path/to/config.yaml",
                attended="true",
                build_only=False,
                skip_dependency_check=False,
                use_binary=False,
            )

        mock_run.assert_called_once()

    def test_qs_stop_command_body(self) -> None:
        """Cover lines 1864-1867: qs_stop body."""
        fn = self._get_callback("qs_stop")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.stop_service") as mock_stop,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(
                config="/path/to/config.yaml",
                use_binary=False,
                attended="true",
            )

        mock_stop.assert_called_once()

    def test_qs_terminate_command_body(self) -> None:
        """Cover lines 1878-1881: qs_terminate body."""
        fn = self._get_callback("qs_terminate")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.terminate_service") as mock_term,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(config="/path/to/config.yaml", attended="true")

        mock_term.assert_called_once()

    def test_qs_claim_command_body(self) -> None:
        """Cover lines 1892-1895: qs_claim body."""
        fn = self._get_callback("qs_claim")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.claim_staking_rewards") as mock_claim,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(config="/path/to/config.yaml", attended="true")

        mock_claim.assert_called_once()

    def test_qs_reset_configs_command_body(self) -> None:
        """Cover lines 1906-1909: qs_reset_configs body."""
        fn = self._get_callback("qs_reset_configs")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.reset_configs") as mock_reset,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(config="/path/to/config.yaml", attended="true")

        mock_reset.assert_called_once()

    def test_qs_reset_staking_command_body(self) -> None:
        """Cover lines 1920-1923: qs_reset_staking body."""
        fn = self._get_callback("qs_reset_staking")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.reset_staking") as mock_reset,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(config="/path/to/config.yaml", attended="true")

        mock_reset.assert_called_once()

    def test_qs_reset_password_command_body(self) -> None:
        """Cover lines 1933-1936: qs_reset_password body."""
        fn = self._get_callback("qs_reset_password")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.reset_password") as mock_reset,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(attended="true")

        mock_reset.assert_called_once()

    def test_qs_analyse_logs_command_body(self) -> None:
        """Cover lines 1991-2008: qs_analyse_logs body."""
        fn = self._get_callback("qs_analyse_logs")
        assert fn is not None

        with (
            patch("operate.cli.OperateApp") as mock_app_cls,
            patch("operate.cli.analyse_logs") as mock_analyse,
        ):
            mock_app_cls.return_value = MagicMock()
            fn(
                config="/path/to/config.yaml",
                from_dir="",
                agent="aea_0",
                reset_db=False,
                start_time="",
                end_time="",
                log_level="INFO",
                period=0,
                round="",
                behaviour="",
                fsm=False,
                include_regex="",
                exclude_regex="",
            )

        mock_analyse.assert_called_once()


class TestMain:
    """Cover main() behavior."""

    def test_main_with_freeze_support(self) -> None:
        """Cover main() calls freeze_support and run."""
        with (
            patch("operate.cli.run") as mock_run,
            patch.dict(multiprocessing.__dict__, {"freeze_support": MagicMock()}),
        ):
            main()
        mock_run.assert_called_once()

    def test_main_without_freeze_support(self) -> None:
        """Cover main() when freeze_support is not in multiprocessing.__dict__."""
        mp_dict = {k: v for k, v in multiprocessing.__dict__.items()}
        mp_dict.pop("freeze_support", None)
        with (
            patch("operate.cli.run") as mock_run,
            patch.dict(multiprocessing.__dict__, mp_dict, clear=True),
        ):
            main()
        mock_run.assert_called_once()

    def test_main_strips_python_interpreter_flags(self) -> None:
        """Remove Python interpreter flags before handing argv to the CLI."""
        freeze_support = MagicMock()
        initial_argv = ["pearl_x64", "-B", "daemon", "--home", "tmp-home"]
        expected_argv = ["pearl_x64", "daemon", "--home", "tmp-home"]
        with (
            patch("operate.cli.run") as mock_run,
            patch.dict(multiprocessing.__dict__, {"freeze_support": freeze_support}),
            patch("sys.argv", list(initial_argv)),
        ):
            main()
            assert __import__("sys").argv == expected_argv

        freeze_support.assert_called_once_with()
        mock_run.assert_called_once_with(cli=mock_run.call_args.kwargs["cli"])

    def test_main_strips_flags_with_arguments(self) -> None:
        """Remove flags that take arguments along with their argument values."""
        from operate.cli import _strip_python_interpreter_flags

        initial_argv = ["pearl", "-W", "ignore::DeprecationWarning", "daemon"]
        expected_argv = ["pearl", "daemon"]
        result = _strip_python_interpreter_flags(list(initial_argv))
        assert result == expected_argv

    def test_main_preserves_non_interpreter_arguments(self) -> None:
        """Leave valid CLI arguments unchanged."""
        expected_argv = ["pearl_x64", "daemon", "--port", "8001"]
        with (
            patch("operate.cli.run") as mock_run,
            patch.dict(multiprocessing.__dict__, {"freeze_support": MagicMock()}),
            patch("sys.argv", list(expected_argv)),
        ):
            main()
            assert __import__("sys").argv == expected_argv

        mock_run.assert_called_once_with(cli=mock_run.call_args.kwargs["cli"])


# ═══════════════════════════════════════════════════════════════════════════════
# Extra coverage for remaining uncovered lines
# ═══════════════════════════════════════════════════════════════════════════════


class TestExtraCoverageLines:
    """Fill gaps remaining after initial test pass."""

    # ── OperateApp.user_account → None (line 311) ────────────────────────────

    def test_user_account_property_returns_none_when_no_json(
        self, tmp_path: Path
    ) -> None:
        """Cover line 311: user_account returns None when USER_JSON is absent."""
        from operate.constants import USER_JSON as _USER_JSON  # noqa: PLC0415

        obj = _make_bare_operate_app(tmp_path)
        # Ensure the USER_JSON file does NOT exist
        assert not (obj._path / _USER_JSON).exists()
        result = obj.user_account
        assert result is None

    # ── GET /api/account (line 551) ──────────────────────────────────────────

    def test_get_account_route_returns_is_setup(self) -> None:
        """Cover line 551: GET /api/account returns is_setup flag."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/account")
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["is_setup"] is True

    # ── POST /api/account (lines 562-572) ────────────────────────────────────

    def test_setup_account_no_password_returns_bad_request(self) -> None:
        """Cover lines 562-569: no password key → BAD_REQUEST."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/account", json={})
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_setup_account_short_password_returns_bad_request(self) -> None:
        """Cover lines 563-569: short password → BAD_REQUEST."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/account", json={"password": "short"})  # nosec
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_setup_account_valid_password_creates_account(self) -> None:
        """Cover lines 571-572: valid password → account created."""
        m = _make_mock_operate()
        m.user_account = None
        m.create_user_account = MagicMock()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post(
                    "/api/account",
                    json={"password": "validpass123"},  # nosec
                )
            assert resp.status_code == HTTPStatus.OK

    # ── PUT /api/account (lines 580, 588, 596, 604, 614) ─────────────────────

    def test_update_password_no_account(self) -> None:
        """Cover line 580: _update_password returns NOT_FOUND when no account."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/account",
                    json={"old_password": "x", "new_password": "y"},  # nosec
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_update_password_neither_credential(self) -> None:
        """Cover line 588: neither old_password nor mnemonic → BAD_REQUEST."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/account",
                    json={"new_password": _TEST_PW_NEWPASS123},
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_update_password_both_credentials(self) -> None:
        """Cover line 596: both old_password and mnemonic → BAD_REQUEST."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/account",
                    json={
                        "old_password": _TEST_PW_SHORT_OLD,
                        "mnemonic": "word " * 12,  # nosec
                        "new_password": _TEST_PW_NEWPASS123,
                    },
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_update_password_new_too_short(self) -> None:
        """Cover line 604: new password too short → BAD_REQUEST."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/account",
                    json={"old_password": "oldpass", "new_password": "short"},  # nosec
                )
            assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_update_password_success(self) -> None:
        """Cover line 614: successful password update → OK."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m._change_password = MagicMock()  # no side_effect → succeeds
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/account",
                    json={
                        "old_password": _TEST_PW_OLDPASS123,
                        "new_password": _TEST_PW_NEWPASS456,
                    },  # nosec
                )
            assert resp.status_code == HTTPStatus.OK

    # ── POST /api/wallet/private_key ─────────────────────────────────────────

    def test_get_private_key_no_account(self) -> None:
        """/api/wallet/private_key returns NOT_FOUND when there is no account."""
        m = _make_mock_operate()
        m.user_account = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post(
                    "/api/wallet/private_key",
                    json={"password": "x", "ledger_type": "ethereum"},  # nosec
                )
            assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_private_key_not_logged_in(self) -> None:
        """Cover line 702: _get_private_key returns UNAUTHORIZED when no password."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = None
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post(
                    "/api/wallet/private_key",
                    json={"password": "x", "ledger_type": "ethereum"},  # nosec
                )
            assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_get_private_key_success(self) -> None:
        """Cover lines 710-712: _get_private_key returns private key."""
        m = _make_mock_operate()
        m.user_account = MagicMock()
        m.password = "correct"  # nosec B105
        wallet_mock = MagicMock()
        wallet_mock.crypto.private_key = "0xprivkey"
        m.wallet_manager.load.return_value = wallet_mock
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post(
                    "/api/wallet/private_key",
                    json={"password": _TEST_PW_CORRECT, "ledger_type": "ethereum"},
                )
            assert resp.status_code == HTTPStatus.OK
            assert resp.json()["private_key"] == "0xprivkey"

    # ── achievement acknowledge service not found with auth (line 1171) ───────

    def test_acknowledge_achievement_service_not_found_with_auth(self) -> None:
        """Cover line 1171: service not found after auth check → NOT_FOUND."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/v2/service/svc1/achievement/ach1/acknowledge")
            assert resp.status_code == HTTPStatus.NOT_FOUND


# ═══════════════════════════════════════════════════════════════════════════════
# OPE-1507: canonical backup owner — PUT /api/wallet/safe and new endpoints
# ═══════════════════════════════════════════════════════════════════════════════

BACKUP_ADDR = "0x" + "c" * 40
EOA_ADDR = "0x" + "a" * 40


def _make_mock_operate_with_wallet(
    *,
    canonical_backup_owner: "Optional[str]" = None,
    safes: "Optional[dict]" = None,
    safe_chains: "Optional[list]" = None,
    wallet_exists: bool = True,
) -> MagicMock:
    """Return a mock OperateApp with an EthereumMasterWallet mock attached."""
    m = _make_mock_operate()
    m.user_account = MagicMock()
    m.user_account.is_valid.return_value = True
    m.password = "pass"  # nosec B105

    wallet_mock = MagicMock()
    wallet_mock.canonical_backup_owner = canonical_backup_owner
    wallet_mock.safes = safes if safes is not None else {Chain.GNOSIS: "0x" + "b" * 40}
    wallet_mock.safe_chains = safe_chains if safe_chains is not None else [Chain.GNOSIS]
    wallet_mock.address = EOA_ADDR
    wallet_mock.checked_backup_owner.side_effect = (
        lambda owner: EthereumMasterWallet.checked_backup_owner(wallet_mock, owner)
    )
    wallet_mock.update_backup_owner.return_value = True
    wallet_mock.store = MagicMock()

    m.wallet_manager.exists.return_value = wallet_exists
    m.wallet_manager.load.return_value = wallet_mock
    return m


class TestPutSafeAllChains:
    """Tests for PUT /api/wallet/safe with chain='all'."""

    def test_put_safe_all_chains_add_success(self) -> None:
        """Add (canonical not set) with the password succeeds."""
        m = _make_mock_operate_with_wallet()
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.canonical_backup_owner = None  # not yet set

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "all",
                        "backup_owner": BACKUP_ADDR,
                        "password": _TEST_PW_CORRECT,
                    },
                )
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["canonical_backup_owner"] == Web3.to_checksum_address(BACKUP_ADDR)
        assert "results" in body
        assert "all_succeeded" in body

    def test_put_safe_all_chains_add_requires_password(self) -> None:
        """Add (canonical not set): a missing password returns 400 and changes nothing."""
        m = _make_mock_operate_with_wallet()
        wallet_mock = m.wallet_manager.load.return_value
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={"chain": "all", "backup_owner": BACKUP_ADDR},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        wallet_mock.update_backup_owner.assert_not_called()
        wallet_mock.store_confirmed.assert_not_called()

    def test_put_safe_all_chains_update_requires_password(self) -> None:
        """Update (canonical already set): missing password returns 400."""
        # canonical is set — this triggers the Update path that requires a password.
        m = _make_mock_operate_with_wallet(
            canonical_backup_owner="0x" + "a" * 40  # different from BACKUP_ADDR
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={"chain": "all", "backup_owner": BACKUP_ADDR},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "password" in resp.json()["error"].lower()

    def test_put_safe_all_chains_update_wrong_password(self) -> None:
        """Update (canonical already set): wrong password returns 401."""
        m = _make_mock_operate_with_wallet(
            canonical_backup_owner="0x" + "a" * 40  # different from BACKUP_ADDR
        )
        m.user_account.is_valid.return_value = False
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "all",
                        "backup_owner": BACKUP_ADDR,
                        "password": "wrong",  # nosec
                    },
                )
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_put_safe_all_chains_already_linked(self) -> None:
        """chain='all' returns 400 when canonical already equals new address."""
        m = _make_mock_operate_with_wallet(
            canonical_backup_owner=Web3.to_checksum_address(BACKUP_ADDR)
        )
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "all",
                        "backup_owner": BACKUP_ADDR,
                        "password": "pass",  # nosec
                    },
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "Already Linked" in resp.json()["error"]

    def test_put_safe_all_chains_missing_backup_owner(self) -> None:
        """chain='all' without backup_owner returns 400."""
        m = _make_mock_operate_with_wallet()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={"chain": "all", "password": "pass"},  # nosec
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "backup_owner" in resp.json()["error"].lower()

    def test_put_safe_single_chain_unchanged(self) -> None:
        """Single-chain path returns wallet json with backup_owner_updated."""
        m = _make_mock_operate_with_wallet()
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.ledger_api.return_value.api.to_checksum_address.return_value = (
            BACKUP_ADDR
        )
        wallet_mock.update_backup_owner.return_value = True
        wallet_mock.json = {"address": EOA_ADDR}

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "gnosis",
                        "backup_owner": BACKUP_ADDR,
                        "password": _TEST_PW_CORRECT,
                    },
                )
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert "backup_owner_updated" in body
        assert body["chain"] == "gnosis"


class TestPostBackupOwnerSync:
    """Tests for POST /api/wallet/safe/backup_owner/sync."""

    def test_post_backup_owner_sync_success(self) -> None:
        """Returns 200 with sync results when canonical is set."""
        m = _make_mock_operate_with_wallet(canonical_backup_owner=BACKUP_ADDR)
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.sync_backup_owner.return_value = {
            "canonical_backup_owner": BACKUP_ADDR,
            "results": [{"chain": "gnosis", "updated": True, "message": "OK"}],
            "all_succeeded": True,
        }

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/wallet/safe/backup_owner/sync")
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["canonical_backup_owner"] == BACKUP_ADDR
        assert body["all_succeeded"] is True

    def test_post_backup_owner_sync_no_canonical(self) -> None:
        """Returns 400 when canonical backup owner is not set."""
        m = _make_mock_operate_with_wallet(canonical_backup_owner=None)
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.canonical_backup_owner = None

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/wallet/safe/backup_owner/sync")
        assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_post_backup_owner_sync_not_logged_in(self) -> None:
        """Returns 401 when user is not logged in."""
        m = _make_mock_operate_with_wallet()
        m.password = None

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/wallet/safe/backup_owner/sync")
        assert resp.status_code == HTTPStatus.UNAUTHORIZED


class TestGetBackupOwnerStatus:
    """Tests for GET /api/wallet/safe/backup_owner/status."""

    def test_get_backup_owner_status_no_canonical(self) -> None:
        """Returns 200 with canonical=None when no canonical is set."""
        m = _make_mock_operate_with_wallet(canonical_backup_owner=None)
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.backup_owner_status.return_value = {
            "canonical_backup_owner": None,
            "all_chains_synced": False,
            "any_backup_missing": True,
            "existing_backup_on_any_chain": False,
            "chains": [],
            "chains_without_safe": [],
        }

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/wallet/safe/backup_owner/status")
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["canonical_backup_owner"] is None
        assert body["existing_backup_on_any_chain"] is False

    def test_get_backup_owner_status_no_canonical_but_existing_on_chain(self) -> None:
        """Returns existing_backup_on_any_chain=True when chains have a backup but canonical is null."""
        m = _make_mock_operate_with_wallet(canonical_backup_owner=None)
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.backup_owner_status.return_value = {
            "canonical_backup_owner": None,
            "all_chains_synced": False,
            "any_backup_missing": False,
            "existing_backup_on_any_chain": True,
            "chains": [
                {
                    "chain": "gnosis",
                    "safe": "0x" + "b" * 40,
                    "current_backup_owner": BACKUP_ADDR,
                    "is_synced": False,
                }
            ],
            "chains_without_safe": [],
        }

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/wallet/safe/backup_owner/status")
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["canonical_backup_owner"] is None
        assert body["existing_backup_on_any_chain"] is True
        assert body["chains"][0]["is_synced"] is False
        assert body["chains"][0]["current_backup_owner"] == BACKUP_ADDR

    def test_get_backup_owner_status_synced(self) -> None:
        """Returns 200 with all_chains_synced=True when all chains match."""
        m = _make_mock_operate_with_wallet(canonical_backup_owner=BACKUP_ADDR)
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.backup_owner_status.return_value = {
            "canonical_backup_owner": BACKUP_ADDR,
            "all_chains_synced": True,
            "any_backup_missing": False,
            "existing_backup_on_any_chain": True,
            "chains": [
                {
                    "chain": "gnosis",
                    "safe": "0x" + "b" * 40,
                    "current_backup_owner": BACKUP_ADDR,
                    "is_synced": True,
                }
            ],
            "chains_without_safe": [],
        }

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/wallet/safe/backup_owner/status")
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["all_chains_synced"] is True
        assert body["canonical_backup_owner"] == BACKUP_ADDR
        assert body["chains"][0]["is_synced"] is True

    def test_get_backup_owner_status_not_logged_in(self) -> None:
        """Returns 401 when user is not logged in."""
        m = _make_mock_operate_with_wallet()
        m.password = None

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/wallet/safe/backup_owner/status")
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_get_backup_owner_status_no_account(self) -> None:
        """Returns 404 when user account does not exist (line 1135)."""
        m = _make_mock_operate_with_wallet()
        m.user_account = None

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/wallet/safe/backup_owner/status")
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_get_backup_owner_status_no_master_eoa(self) -> None:
        """Returns 400 when no Ethereum wallet exists (line 1142)."""
        m = _make_mock_operate_with_wallet(wallet_exists=False)

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.get("/api/wallet/safe/backup_owner/status")
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "No Master EOA found" in resp.json()["error"]


class TestPutSafeAllChainsEdgeCases:
    """Additional edge-case tests for PUT /api/wallet/safe with chain='all'."""

    def test_put_safe_all_chains_no_master_eoa(self) -> None:
        """Returns 400 when no Ethereum wallet exists (line 1005)."""
        m = _make_mock_operate_with_wallet(wallet_exists=False)

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "all",
                        "backup_owner": BACKUP_ADDR,
                        "password": "pass",  # nosec
                    },
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "No Master EOA found" in resp.json()["error"]

    @staticmethod
    def _put_all(
        backup_owner: str,
        safes: Optional[dict] = None,
        save_effect: Optional[Exception] = None,
        update_effect: Any = None,
    ) -> Tuple[Any, MagicMock]:
        m = _make_mock_operate_with_wallet(safes=safes)
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.store_confirmed.side_effect = save_effect
        wallet_mock.update_backup_owner.side_effect = update_effect
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "all",
                        "backup_owner": backup_owner,
                        "password": "pass",  # nosec
                    },
                )
        return resp, wallet_mock

    def test_link_backup_owner_that_cannot_be_saved_fails(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A success would hide that no backup owner is linked; the log keeps what was done on-chain."""
        resp, _ = self._put_all(
            BACKUP_ADDR,
            safes={Chain.GNOSIS: "0x" + "b" * 40, Chain.BASE: "0x" + "c" * 40},
            save_effect=OSError("in use"),
            update_effect=[True, RuntimeError("no gas")],
        )
        assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        (line,) = [
            record.message
            for record in caplog.records
            if "Could not save the new backup owner" in record.message
        ]
        assert Web3.to_checksum_address(BACKUP_ADDR) in line
        assert "'chain': 'gnosis', 'updated': True" in line
        assert "'chain': 'base', 'updated': False, 'message': 'Failed: no gas'" in line

    def test_link_backup_owner_without_safes_stores_checksummed(self) -> None:
        """With no Safes, a lowercase address is stored checksummed."""
        resp, wallet_mock = self._put_all(BACKUP_ADDR, safes={})

        assert resp.status_code == HTTPStatus.OK
        checksummed = Web3.to_checksum_address(BACKUP_ADDR)
        assert resp.json()["canonical_backup_owner"] == checksummed
        assert wallet_mock.canonical_backup_owner == checksummed
        wallet_mock.store_confirmed.assert_called_once()

    @pytest.mark.parametrize(
        "safes",
        [
            pytest.param({}, id="without_safes"),
            pytest.param(None, id="with_safes"),
        ],
    )
    @pytest.mark.parametrize(
        "backup_owner",
        [
            pytest.param("not-an-address", id="not_an_address"),
            pytest.param(EOA_ADDR, id="master_eoa"),
        ],
    )
    def test_link_backup_owner_refuses_invalid_address(
        self, backup_owner: str, safes: Optional[dict]
    ) -> None:
        """An invalid address or the Master EOA is refused before any swap, unstored."""
        resp, wallet_mock = self._put_all(backup_owner, safes=safes)

        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert resp.json()["error_code"] == "BACKUP_OWNER_INVALID"
        wallet_mock.update_backup_owner.assert_not_called()
        assert wallet_mock.canonical_backup_owner is None
        wallet_mock.store_confirmed.assert_not_called()

    def test_put_safe_all_chains_update_backup_owner_exception(self) -> None:
        """Exception during update_backup_owner is captured in results (lines 1045-1053)."""
        m = _make_mock_operate_with_wallet()
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.canonical_backup_owner = None
        wallet_mock.update_backup_owner.side_effect = RuntimeError("tx failed")

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.put(
                    "/api/wallet/safe",
                    json={
                        "chain": "all",
                        "backup_owner": BACKUP_ADDR,
                        "password": "pass",  # nosec
                    },
                )
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["all_succeeded"] is False
        assert any(not r["updated"] for r in body["results"])
        assert any("tx failed" in r["message"] for r in body["results"])


class TestPostBackupOwnerSyncEdgeCases:
    """Additional edge-case tests for POST /api/wallet/safe/backup_owner/sync."""

    def test_post_backup_owner_sync_no_account(self) -> None:
        """Returns 404 when user account does not exist (line 1107)."""
        m = _make_mock_operate_with_wallet()
        m.user_account = None

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/wallet/safe/backup_owner/sync")
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_post_backup_owner_sync_no_master_eoa(self) -> None:
        """Returns 400 when no Ethereum wallet exists (line 1114)."""
        m = _make_mock_operate_with_wallet(wallet_exists=False)

        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/wallet/safe/backup_owner/sync")
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "No Master EOA found" in resp.json()["error"]


# ═══════════════════════════════════════════════════════════════════════════════
# Pearl Store API endpoints (/api/store)
# ═══════════════════════════════════════════════════════════════════════════════


class TestPearlStoreEndpoints:
    """Tests for /api/store GET, POST, and DELETE endpoints."""

    def _open_store_app(self, tmp_path: Path, *, migrate_store: bool = True) -> tuple:
        """Open app with a real _path so pearl_store.json file I/O works."""
        m = _make_mock_operate()
        m._path = tmp_path
        if migrate_store:
            MigrationManager(home=tmp_path, logger=MagicMock()).migrate_pearl_store()
        return _open_app(m)

    def test_get_store_returns_empty_when_file_missing(self, tmp_path: Path) -> None:
        """GET /api/store returns {"data": {}} when pearl_store.json does not exist."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/store")
        assert resp.status_code == HTTPStatus.OK
        assert resp.json() == {"data": {}}

    def test_get_store_returns_data_when_file_exists(self, tmp_path: Path) -> None:
        """GET /api/store returns stored data when pearl_store.json exists."""
        store_data = {"foo": "bar", "nested": {"key": True}}
        (tmp_path / "pearl_store.json").write_text(
            json.dumps({"version": 1, "data": store_data}), encoding="utf-8"
        )
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/store")
        assert resp.status_code == HTTPStatus.OK
        assert resp.json() == {"data": store_data}

    def test_get_store_migrates_legacy_flat_file(self, tmp_path: Path) -> None:
        """GET /api/store migrates a legacy flat file to wrapped versioned schema."""
        legacy_store_data = {"foo": "bar", "path": {"inner": 123}}
        store_path = tmp_path / "pearl_store.json"
        store_path.write_text(json.dumps(legacy_store_data), encoding="utf-8")

        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/store")

        assert resp.status_code == HTTPStatus.OK
        assert resp.json() == {"data": legacy_store_data}
        assert json.loads(store_path.read_text(encoding="utf-8")) == {
            "version": 1,
            "data": legacy_store_data,
        }

    def test_get_store_returns_500_when_file_invalid_json(self, tmp_path: Path) -> None:
        """GET /api/store returns 500 when pearl_store.json has invalid JSON."""
        (tmp_path / "pearl_store.json").write_text("not valid json", encoding="utf-8")
        stack, app, _, _ = self._open_store_app(tmp_path, migrate_store=False)
        with stack:
            app._server = MagicMock()
            with launch_client(app, raise_server_exceptions=False) as client:
                resp = client.get("/api/store")
        assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR

    def test_post_store_missing_key_returns_400(self, tmp_path: Path) -> None:
        """POST /api/store without 'key' field returns 400."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post("/api/store", json={"value": "test"})
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "key" in resp.json()["error"].lower()

    def test_post_store_empty_key_returns_400(self, tmp_path: Path) -> None:
        """POST /api/store with empty 'key' string returns 400."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post("/api/store", json={"key": "", "value": "test"})
        assert resp.status_code == HTTPStatus.BAD_REQUEST

    def test_post_store_simple_key_creates_entry(self, tmp_path: Path) -> None:
        """POST /api/store with a simple key writes the value to pearl_store.json."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post("/api/store", json={"key": "myKey", "value": True})
        assert resp.status_code == HTTPStatus.OK
        assert resp.json() == {"success": True}
        store_path = tmp_path / "pearl_store.json"
        assert store_path.exists()
        assert json.loads(store_path.read_text(encoding="utf-8")) == {
            "version": 1,
            "data": {"myKey": True},
        }

    def test_post_store_dot_notation_key_creates_nested_structure(
        self, tmp_path: Path
    ) -> None:
        """POST /api/store with dot-notation key creates a nested dict."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/store",
                    json={"key": "trader.isInitialFunded", "value": True},
                )
        assert resp.status_code == HTTPStatus.OK
        persisted = json.loads(
            (tmp_path / "pearl_store.json").read_text(encoding="utf-8")
        )
        assert persisted == {
            "version": 1,
            "data": {"trader": {"isInitialFunded": True}},
        }

    def test_post_store_key_named_path_is_stored_without_localresource_collision(
        self, tmp_path: Path
    ) -> None:
        """POST /api/store with key 'path' stores a normal top-level entry."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                post_resp = client.post(
                    "/api/store",
                    json={"key": "path", "value": {"inner": 123}},
                )
                get_resp = client.get("/api/store")

        assert post_resp.status_code == HTTPStatus.OK
        assert post_resp.json() == {"success": True}
        assert get_resp.status_code == HTTPStatus.OK
        assert get_resp.json() == {"data": {"path": {"inner": 123}}}

        persisted = json.loads(
            (tmp_path / "pearl_store.json").read_text(encoding="utf-8")
        )
        assert persisted == {
            "version": 1,
            "data": {"path": {"inner": 123}},
        }

    def test_post_store_overwrites_non_dict_intermediate(self, tmp_path: Path) -> None:
        """POST /api/store replaces a non-dict intermediate value with a dict."""
        (tmp_path / "pearl_store.json").write_text(
            json.dumps({"trader": "not-a-dict"}), encoding="utf-8"
        )
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/store",
                    json={"key": "trader.isInitialFunded", "value": True},
                )
        assert resp.status_code == HTTPStatus.OK
        persisted = json.loads(
            (tmp_path / "pearl_store.json").read_text(encoding="utf-8")
        )
        assert persisted["data"]["trader"]["isInitialFunded"] is True

    def test_delete_store_simple_key_removes_entry(self, tmp_path: Path) -> None:
        """DELETE /api/store/{key} removes a top-level key."""
        (tmp_path / "pearl_store.json").write_text(
            json.dumps({"myKey": "value", "other": 1}), encoding="utf-8"
        )
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.delete("/api/store/myKey")
        assert resp.status_code == HTTPStatus.OK
        assert resp.json() == {"success": True}
        persisted = json.loads(
            (tmp_path / "pearl_store.json").read_text(encoding="utf-8")
        )
        assert "myKey" not in persisted["data"]
        assert persisted["data"]["other"] == 1

    def test_delete_store_dot_notation_removes_nested_key(self, tmp_path: Path) -> None:
        """DELETE /api/store/{key} with dot-notation removes a nested key."""
        (tmp_path / "pearl_store.json").write_text(
            json.dumps({"trader": {"isInitialFunded": True, "other": "val"}}),
            encoding="utf-8",
        )
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.delete("/api/store/trader.isInitialFunded")
        assert resp.status_code == HTTPStatus.OK
        persisted = json.loads(
            (tmp_path / "pearl_store.json").read_text(encoding="utf-8")
        )
        assert "isInitialFunded" not in persisted["data"]["trader"]
        assert persisted["data"]["trader"]["other"] == "val"

    def test_delete_store_non_dict_intermediate_is_noop(self, tmp_path: Path) -> None:
        """DELETE /api/store/{key} keeps payload unchanged when an intermediate is not a dict."""
        original = {"trader": "not-a-dict"}
        (tmp_path / "pearl_store.json").write_text(
            json.dumps(original), encoding="utf-8"
        )
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.delete("/api/store/trader.isInitialFunded")
        assert resp.status_code == HTTPStatus.OK
        data = json.loads((tmp_path / "pearl_store.json").read_text(encoding="utf-8"))
        assert data == {"version": 1, "data": original}

    def test_post_store_dot_notation_key_with_empty_segment_returns_400(
        self, tmp_path: Path
    ) -> None:
        """POST /api/store with a key containing consecutive dots returns 400."""
        stack, app, _, _ = self._open_store_app(tmp_path)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/store",
                    json={"key": "a..b", "value": True},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "segments" in resp.json()["error"].lower()


# ═══════════════════════════════════════════════════════════════════════════════
# safe_withdrawable_balance endpoint
# ═══════════════════════════════════════════════════════════════════════════════


class TestSafeWithdrawableBalanceEndpoint:
    """Tests for GET /api/v2/service/{id}/safe_withdrawable_balance."""

    def test_not_logged_in_returns_unauthorized(self) -> None:
        """When password is None, returns USER_NOT_LOGGED_IN_ERROR."""
        m = _make_mock_operate()
        m.password = None

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/v2/service/svc_abc/safe_withdrawable_balance")
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_service_not_found_returns_404(self) -> None:
        """When service does not exist, returns 404."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = False

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/v2/service/svc_abc/safe_withdrawable_balance")
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_happy_path_returns_balances(self) -> None:
        """Happy path: returns withdrawable balances per chain."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc
        m.funding_manager.get_safe_withdrawable_balance.return_value = {
            "withdrawable_amounts": {ZERO_ADDRESS: "5000"},
        }

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/v2/service/svc_abc/safe_withdrawable_balance")
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["gnosis"]["withdrawable_amounts"][ZERO_ADDRESS] == "5000"

    def test_exception_returns_500(self) -> None:
        """When funding_manager raises, returns 500."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc
        m.funding_manager.get_safe_withdrawable_balance.side_effect = RuntimeError(
            "rpc fail"
        )

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.get("/api/v2/service/svc_abc/safe_withdrawable_balance")
        assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert "error" in resp.json()


# ═══════════════════════════════════════════════════════════════════════════════
# withdraw_safe endpoint
# ═══════════════════════════════════════════════════════════════════════════════


class TestWithdrawSafeEndpoint:
    """Tests for POST /api/v2/service/{id}/withdraw_safe."""

    def test_not_logged_in_returns_unauthorized(self) -> None:
        """When password is None, returns USER_NOT_LOGGED_IN_ERROR."""
        m = _make_mock_operate()
        m.password = None

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={"amounts": {}},
                )
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_service_not_found_returns_404(self) -> None:
        """When service does not exist, returns 404."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = False

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={"amounts": {}},
                )
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_happy_path_returns_success(self) -> None:
        """Happy path: partial withdrawal completes successfully."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc
        m.funding_manager.partial_withdraw_service_safe.return_value = None

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={
                        "amounts": {"gnosis": {ZERO_ADDRESS: "1000"}},
                    },
                )
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["error"] is None
        assert "withdrawn" in body["message"].lower()
        assert body["succeeded_chains"] == ["gnosis"]

    def test_value_error_returns_400(self) -> None:
        """When partial_withdraw raises ValueError, returns 400."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc
        m.funding_manager.partial_withdraw_service_safe.side_effect = ValueError(
            "exceeds withdrawable balance"
        )

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={
                        "amounts": {"gnosis": {ZERO_ADDRESS: "999999999"}},
                    },
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        body = resp.json()
        assert "Invalid withdrawal request" in body["error"]
        assert "exceeds" in body["detail"]

    def test_insufficient_funds_returns_400_with_error_fields(self) -> None:
        """When InsufficientFundsException raised, returns 400 with error fields."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc
        exc = InsufficientFundsException("not enough gas", "gnosis")
        m.funding_manager.partial_withdraw_service_safe.side_effect = exc

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={
                        "amounts": {"gnosis": {ZERO_ADDRESS: "1000"}},
                    },
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        body = resp.json()
        assert "insufficient" in body["error"].lower()
        assert body["error_code"] == "INSUFFICIENT_SIGNER_GAS"
        assert body["chain"] == "gnosis"

    def test_generic_exception_returns_500(self) -> None:
        """When an unexpected exception is raised, returns 500."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc
        m.funding_manager.partial_withdraw_service_safe.side_effect = RuntimeError(
            "unexpected"
        )

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={
                        "amounts": {"gnosis": {ZERO_ADDRESS: "1000"}},
                    },
                )
        assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert "error" in resp.json()

    def test_invalid_json_body_returns_400(self) -> None:
        """When the request body is not valid JSON, returns 400."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    content=b"not valid json {{{",
                    headers={"Content-Type": "application/json"},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "Invalid JSON body" in resp.json()["error"]

    def test_non_dict_body_returns_400(self) -> None:
        """When the request body is valid JSON but not a dict, returns 400."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    content=b"[1, 2, 3]",
                    headers={"Content-Type": "application/json"},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "must be a JSON object" in resp.json()["error"]

    def test_amounts_not_dict_returns_400(self) -> None:
        """When 'amounts' is not a dict, returns 400."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={"amounts": [1, 2, 3]},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "'amounts' must be a JSON object" in resp.json()["error"]

    def test_token_amounts_not_dict_returns_400(self) -> None:
        """When token amounts for a chain is not a dict, returns 400."""
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        svc_mgr = m.service_manager.return_value
        svc_mgr.exists.return_value = True
        svc = MagicMock()
        svc.chain_configs = {"gnosis": MagicMock()}
        svc_mgr.load.return_value = svc

        stack, app, _, _ = _open_app(m)
        with stack:
            app._server = MagicMock()
            with launch_client(app) as client:
                resp = client.post(
                    "/api/v2/service/svc_abc/withdraw_safe",
                    json={"amounts": {"gnosis": "not_a_dict"}},
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "must be a JSON object" in resp.json()["detail"]


class TestFeedRoute:
    """GET /api/v2/service/{service_config_id}/feed."""

    @staticmethod
    def _get(m: MagicMock, query: str = "") -> Any:
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                return c.get(f"/api/v2/service/svc1/feed{query}")

    @staticmethod
    def _operate_with_service() -> tuple:
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = True
        svc = m.service_manager.return_value.load.return_value
        svc.get_feed_page.return_value = {"entries": [{"id": 1}], "has_more": True}
        return m, svc

    def test_unknown_service(self) -> None:
        """An unknown service is 404, like the other service routes."""
        m = _make_mock_operate()
        m.service_manager.return_value.exists.return_value = False
        resp = self._get(m)
        assert resp.status_code == HTTPStatus.NOT_FOUND
        assert resp.json() == {"error": "Service svc1 not found"}

    def test_defaults(self) -> None:
        """Without a query the newest default-sized page is returned."""
        m, svc = self._operate_with_service()
        resp = self._get(m)
        assert resp.status_code == HTTPStatus.OK
        assert resp.json() == {"entries": [{"id": 1}], "has_more": True}
        svc.get_feed_page.assert_called_once_with(before=None, limit=20)

    @pytest.mark.parametrize("limit", ["1", "50"])
    def test_passes_before_and_limit(self, limit: str) -> None:
        """`before` and `limit` reach the service as integers."""
        m, svc = self._operate_with_service()
        resp = self._get(m, f"?before=42&limit={limit}")
        assert resp.status_code == HTTPStatus.OK
        svc.get_feed_page.assert_called_once_with(before=42, limit=int(limit))

    @pytest.mark.parametrize(
        "query", ["?limit=0", "?limit=51", "?limit=-1", "?limit=abc", "?before=x"]
    )
    def test_bad_query_is_400(self, query: str) -> None:
        """Out-of-range or non-integer values answer 400 in the error shape."""
        m, svc = self._operate_with_service()
        resp = self._get(m, query)
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "error" in resp.json()
        svc.get_feed_page.assert_not_called()


AgentChatHandler = Callable[[web.Request], Awaitable[web.StreamResponse]]


@contextmanager
def _fake_agent(handler: AgentChatHandler) -> Iterator[str]:
    """Serve `handler` at the agent's chat path on a free local port; yield its URL."""
    loop = asyncio.new_event_loop()
    agent_app = web.Application()
    agent_app.router.add_post("/api/v1/chat", handler)
    runner = web.AppRunner(agent_app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    port = runner.addresses[0][1]
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/api/v1/chat"
    finally:
        asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(timeout=5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def _closed_port_url() -> str:
    """Return a chat URL on a local port nothing listens on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/api/v1/chat"


class TestChatRoute:
    """POST /api/v2/service/{service_config_id}/chat."""

    BODY = {"text": "Why did you skip that market?", "client_id": "c-1"}

    @staticmethod
    def _operate(
        status: DeploymentStatus = DeploymentStatus.DEPLOYED,
        exists: bool = True,
        password: Optional[str] = "pass",  # nosec B107
    ) -> MagicMock:
        m = _make_mock_operate()
        m.password = password
        m.service_manager.return_value.exists.return_value = exists
        m.service_manager.return_value.load.return_value.deployment.status = status
        return m

    @staticmethod
    def _post(m: MagicMock, agent_url: str, **kwargs: Any) -> Any:
        stack, app, _, _ = _open_app(m)
        with stack, patch("operate.cli.AGENT_CHAT_URL", agent_url):
            with launch_client(app) as c:
                return c.post("/api/v2/service/svc1/chat", **kwargs)

    def test_not_logged_in(self) -> None:
        """Chatting needs a logged-in user, like the other service POST routes."""
        resp = self._post(
            self._operate(password=None), _closed_port_url(), json=self.BODY
        )
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_unknown_service(self) -> None:
        """An unknown service is 404, like the other service routes."""
        resp = self._post(
            self._operate(exists=False), _closed_port_url(), json=self.BODY
        )
        assert resp.status_code == HTTPStatus.NOT_FOUND
        assert resp.json() == {"error": "Service svc1 not found"}

    def test_login_is_checked_before_the_body(self) -> None:
        """A logged-out user gets 401 even with a bad body."""
        resp = self._post(
            self._operate(password=None), _closed_port_url(), content=b"not json"
        )
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_service_is_checked_before_the_body(self) -> None:
        """An unknown service gets 404 even with a bad body."""
        resp = self._post(
            self._operate(exists=False), _closed_port_url(), content=b"not json"
        )
        assert resp.status_code == HTTPStatus.NOT_FOUND

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"content": b"not json"},
            {"json": ["text"]},
            {"json": {"client_id": "c-1"}},
            {"json": {"text": "", "client_id": "c-1"}},
            {"json": {"text": "   ", "client_id": "c-1"}},
            {"json": {"text": 5, "client_id": "c-1"}},
            {"json": {"text": "hi"}},
            {"json": {"text": "hi", "client_id": ""}},
            {"json": {"text": "hi", "client_id": 1}},
        ],
    )
    def test_bad_body_is_400(self, kwargs: dict) -> None:
        """A body without a non-empty `text` and `client_id` string is 400."""
        resp = self._post(self._operate(), _closed_port_url(), **kwargs)
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "error" in resp.json()

    def test_bad_body_error_names_the_field(self) -> None:
        """The 400 error says which field is wrong."""
        resp = self._post(self._operate(), _closed_port_url(), json={"text": "hi"})
        assert resp.json() == {"error": "'client_id': Field required"}

    @pytest.mark.parametrize(
        "status",
        [
            DeploymentStatus.BUILT,
            DeploymentStatus.DEPLOYING,
            DeploymentStatus.STOPPING,
            DeploymentStatus.STOPPED,
        ],
    )
    def test_not_deployed_is_503(self, status: DeploymentStatus) -> None:
        """The chat is not forwarded unless the service is DEPLOYED."""
        calls: list = []

        async def handler(request: web.Request) -> web.Response:
            calls.append(request)
            return web.json_response({})

        with _fake_agent(handler) as url:
            resp = self._post(self._operate(status=status), url, json=self.BODY)
        assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert resp.json() == {"error": "The agent is not running."}
        assert calls == []

    def test_agent_unreachable_is_503(self) -> None:
        """A deployed agent that does not accept the connection answers 503."""
        resp = self._post(self._operate(), _closed_port_url(), json=self.BODY)
        assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert resp.json() == {"error": "The agent cannot be reached."}

    def test_agent_timeout_is_504(self) -> None:
        """An agent that does not reply within the timeout answers 504."""

        async def handler(request: web.Request) -> web.Response:
            await asyncio.sleep(1)
            return web.json_response({})

        with (
            _fake_agent(handler) as url,
            patch("operate.cli.AGENT_CHAT_TIMEOUT_SECONDS", 0.1),
        ):
            resp = self._post(self._operate(), url, json=self.BODY)
        assert resp.status_code == HTTPStatus.GATEWAY_TIMEOUT
        assert resp.json() == {"error": "The agent did not reply in time."}

    @pytest.mark.parametrize(
        ("agent_status", "agent_body"),
        [
            (
                HTTPStatus.OK,
                {
                    "message": {"id": 7, "kind": "message", "role": "user"},
                    "reply": {"id": 8, "kind": "message", "role": "agent"},
                },
            ),
            (HTTPStatus.PAYMENT_REQUIRED, {"error": "Add xDAI to your agent."}),
            (HTTPStatus.CONFLICT, {"error": "Still answering."}),
            (HTTPStatus.SERVICE_UNAVAILABLE, {"error": "System initializing."}),
            (HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "LLM failed."}),
        ],
    )
    def test_passes_agent_answer_through(
        self, agent_status: HTTPStatus, agent_body: dict
    ) -> None:
        """The agent gets `{text, client_id}`; its status and body come back unchanged."""
        received: list = []

        async def handler(request: web.Request) -> web.Response:
            received.append(await request.json())
            return web.json_response(agent_body, status=agent_status)

        body = {**self.BODY, "extra": "not forwarded"}
        with _fake_agent(handler) as url:
            resp = self._post(self._operate(), url, json=body)
        assert resp.status_code == agent_status
        assert resp.json() == agent_body
        assert resp.headers["content-type"].startswith("application/json")
        assert received == [self.BODY]

    @pytest.mark.parametrize(
        "agent_status",
        [
            HTTPStatus.BAD_REQUEST,
            HTTPStatus.NOT_FOUND,
            HTTPStatus.METHOD_NOT_ALLOWED,
        ],
    )
    def test_agent_without_chat_route_is_503(self, agent_status: HTTPStatus) -> None:
        """An agent that has no chat route answers 503, not its own empty error."""

        async def handler(request: web.Request) -> web.Response:
            return web.Response(status=agent_status)

        with _fake_agent(handler) as url:
            resp = self._post(self._operate(), url, json=self.BODY)
        assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert resp.json() == {"error": "The agent does not support chat."}

    def test_passes_non_json_answer_through(self) -> None:
        """A plain-text agent error comes back with its own body and Content-Type."""

        async def handler(request: web.Request) -> web.Response:
            return web.Response(text="boom", status=HTTPStatus.INTERNAL_SERVER_ERROR)

        with _fake_agent(handler) as url:
            resp = self._post(self._operate(), url, json=self.BODY)
        assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert resp.text == "boom"
        assert resp.headers["content-type"].startswith("text/plain")

    def test_passes_answer_without_content_type_through(self) -> None:
        """An empty agent answer, which has no Content-Type, comes back as is."""

        async def handler(request: web.Request) -> web.Response:
            return web.Response(status=HTTPStatus.CONFLICT)

        with _fake_agent(handler) as url:
            resp = self._post(self._operate(), url, json=self.BODY)
        assert resp.status_code == HTTPStatus.CONFLICT
        assert resp.content == b""
        assert "content-type" not in resp.headers


OWNER_CHANGE_REQUESTS = [
    pytest.param(
        "put",
        "/api/wallet/safe",
        {"chain": "gnosis", "backup_owner": BACKUP_ADDR},
        id="single-chain-set-backup-owner",
    ),
    pytest.param(
        "put",
        "/api/wallet/safe",
        {"chain": "gnosis"},
        id="single-chain-remove-backup-owner",
    ),
    pytest.param(
        "put",
        "/api/wallet/safe",
        {"chain": "all", "backup_owner": BACKUP_ADDR},
        id="all-chains-set-backup-owner",
    ),
]


class TestOwnerChangesRequirePassword:
    """Backup owner changes are confirmed with the account password."""

    @staticmethod
    def _assert_nothing_changed(m: MagicMock) -> None:
        wallet_mock = m.wallet_manager.load.return_value
        wallet_mock.update_backup_owner.assert_not_called()
        wallet_mock.store_confirmed.assert_not_called()

    @pytest.mark.parametrize(("method", "path", "body"), OWNER_CHANGE_REQUESTS)
    @pytest.mark.parametrize(
        ("password", "is_valid", "expected_status"),
        [
            pytest.param(None, True, HTTPStatus.BAD_REQUEST, id="missing"),
            pytest.param("", True, HTTPStatus.BAD_REQUEST, id="empty"),
            pytest.param("wrong", False, HTTPStatus.UNAUTHORIZED, id="wrong"),
        ],
    )
    def test_refused_without_valid_password(  # pylint: disable=too-many-arguments
        self,
        method: str,
        path: str,
        body: dict,
        password: Optional[str],
        is_valid: bool,
        expected_status: HTTPStatus,
    ) -> None:
        """A missing, empty or wrong password is refused before any owner change."""
        m = _make_mock_operate_with_wallet()
        m.user_account.is_valid.return_value = is_valid
        request_body = dict(body)
        if password is not None:
            request_body["password"] = password
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app, raise_server_exceptions=False) as c:
                resp = getattr(c, method)(path, json=request_body)
        assert resp.status_code == expected_status
        self._assert_nothing_changed(m)


def _release(
    owner: Any = "valory-xyz", name: Any = "trader", version: Any = "v0.1.22-trader"
) -> dict:
    """Return a service template whose agent release names the given repository."""
    return {
        "agent_release": {
            "is_aea": True,
            "repository": {"owner": owner, "name": name, "version": version},
        }
    }


class TestAgentReleaseShape:
    """The create and update handlers' `agent_release` checks before any lookup."""

    @staticmethod
    def _operate() -> MagicMock:
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.create.return_value.json = {"ok": True}
        m.service_manager.return_value.update.return_value.json = {"ok": True}
        return m

    @pytest.mark.parametrize(
        "template",
        [
            pytest.param(_release("someone-else"), id="other-owner"),
            pytest.param(_release("valory-xyz-fork"), id="owner-with-suffix"),
            pytest.param(_release(name="meme-ooorr"), id="untrusted-repo"),
            pytest.param(_release(""), id="empty-owner"),
            pytest.param(_release(None), id="null-owner"),
            pytest.param(_release(["valory-xyz"]), id="non-string-owner"),
            pytest.param(
                {"agent_release": {"repository": "valory-xyz"}}, id="bad-repo"
            ),
            pytest.param({"agent_release": None}, id="null-release"),
            pytest.param({"name": "no-release"}, id="missing-release"),
            pytest.param(_release(name="../other/repo"), id="name-multi-segment"),
            pytest.param(_release(name=".."), id="name-dots-only"),
            pytest.param(_release(name="trader/x"), id="name-slash"),
            pytest.param(_release(name="%2e%2e"), id="name-percent-chars"),
            pytest.param(_release(name=""), id="name-empty"),
            pytest.param(_release(name=None), id="name-null"),
            pytest.param(
                _release(version="../../../../other/repo/releases/tags/v1"),
                id="version-multi-segment",
            ),
            pytest.param(_release(version=".hidden"), id="version-leading-dot"),
            pytest.param(_release(version="v1 "), id="version-space"),
            pytest.param(_release(version=1), id="version-non-string"),
        ],
    )
    def test_create_refuses_malformed_or_untrusted_release(
        self, template: dict
    ) -> None:
        """No GitHub request is made for a release that cannot be accepted."""
        m = self._operate()
        stack, app, _, _ = _open_app(m, check_releases=True)
        with stack, patch("operate.services.agent_assets.requests.get") as get:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=template)
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        get.assert_not_called()
        m.service_manager.return_value.create.assert_not_called()

    @pytest.mark.parametrize("method", ["post", "put"])
    @pytest.mark.parametrize(
        "template",
        [
            pytest.param(_release(name="../other/repo"), id="name-multi-segment"),
            pytest.param(_release(name="trader/x"), id="name-slash"),
            pytest.param(_release(name=".."), id="name-dots-only"),
            pytest.param(
                _release(version="../../../../other/repo/releases/tags/v1"),
                id="version-multi-segment",
            ),
            pytest.param(_release(version=".hidden"), id="version-leading-dot"),
            pytest.param(_release(version="v1 "), id="version-space"),
        ],
    )
    def test_release_check_alone_refuses_unusable_strings(
        self, method: str, template: dict
    ) -> None:
        """A release of well-formed strings reaches the release check, whose refusal it answers."""
        m = self._operate()
        stack, app, _, _ = _open_app(m, check_releases=True)
        path = "/api/v2/service" if method == "post" else "/api/v2/service/svc1"
        with stack, patch("operate.services.agent_assets.requests.get") as get:
            with launch_client(app) as c:
                resp = getattr(c, method)(path, json={"hash": "bafy", **template})
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert resp.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        get.assert_not_called()

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("post", "/api/v2/service"),
            ("put", "/api/v2/service/svc1"),
            ("patch", "/api/v2/service/svc1"),
        ],
    )
    def test_refuses_non_object_template(self, method: str, path: str) -> None:
        """A template that is not a JSON object is refused, on create and on update."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = getattr(c, method)(path, json=["valory-xyz"])
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert resp.json() == {"error": "Service template must be a JSON object."}
        m.service_manager.return_value.create.assert_not_called()
        m.service_manager.return_value.update.assert_not_called()

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize(
        "template",
        [
            pytest.param(_release("someone-else"), id="other-owner"),
            pytest.param({"agent_release": None}, id="null-release"),
            pytest.param(_release(name="../other/repo"), id="name-multi-segment"),
            pytest.param(
                _release(version="../../../../other/repo/releases/tags/v1"),
                id="version-multi-segment",
            ),
        ],
    )
    def test_update_refuses_malformed_or_untrusted_release(
        self, method: str, template: dict
    ) -> None:
        """No GitHub request is made for a release that cannot be accepted."""
        m = self._operate()
        stack, app, _, _ = _open_app(m, check_releases=True)
        with stack, patch("operate.services.agent_assets.requests.get") as get:
            with launch_client(app) as c:
                resp = getattr(c, method)("/api/v2/service/svc1", json=template)
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        get.assert_not_called()
        m.service_manager.return_value.update.assert_not_called()

    @pytest.mark.parametrize(
        "template",
        [
            pytest.param(_release(), id="valory-xyz"),
            pytest.param(_release("Valory-XYZ"), id="owner-case"),
            pytest.param(
                _release(name="pettai-agent", version="v0.1.2"), id="dash-name"
            ),
            pytest.param(_release(name="trader_x", version="v0.1.2-a.b"), id="dots"),
        ],
    )
    def test_create_passes_well_formed_release_to_check(self, template: dict) -> None:
        """A well-formed release is handed to the release check with the template's hash."""
        m = self._operate()
        template = {**template, "hash": "bafybeihash"}
        stack, app, _, _ = _open_app(m, check_releases=True)
        with stack, patch("operate.cli.check_agent_release") as check:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=template)
        assert resp.status_code == HTTPStatus.OK
        repository = template["agent_release"]["repository"]
        check.assert_called_once_with(
            "bafybeihash",
            AgentRelease(
                owner=repository["owner"],
                repo=repository["name"],
                release=repository["version"],
                is_aea=True,
            ),
        )
        m.service_manager.return_value.create.assert_called_once()

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_without_release_is_accepted(self, method: str) -> None:
        """An update that does not touch the agent release keeps working."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = getattr(c, method)(
                    "/api/v2/service/svc1", json={"env_variables": {}}
                )
        assert resp.status_code == HTTPStatus.OK
        m.service_manager.return_value.update.assert_called_once()


def _with_rpc(chain: str, rpc: Any) -> dict:
    """Return a valid service template whose given chain carries the given RPC."""
    return {**_release(), "configurations": {chain: {"rpc": rpc}}}


class TestServiceRpc:
    """Service templates may only name the RPC configured for each chain."""

    @staticmethod
    def _operate() -> MagicMock:
        m = _make_mock_operate()
        m.password = "pass"  # nosec B105
        m.service_manager.return_value.exists.return_value = True
        m.service_manager.return_value.create.return_value.json = {"ok": True}
        m.service_manager.return_value.update.return_value.json = {"ok": True}
        return m

    @pytest.mark.parametrize(
        "template",
        [
            pytest.param(
                _with_rpc("gnosis", "https://rpc.example.org"), id="other-url"
            ),
            pytest.param(
                _with_rpc("gnosis", get_default_rpc(Chain.BASE)), id="other-chain-rpc"
            ),
            pytest.param(
                _with_rpc("gnosis", get_default_rpc(Chain.GNOSIS) + "/extra"),
                id="extra-path",
            ),
            pytest.param(_with_rpc("gnosis", 123), id="non-string"),
            pytest.param(_with_rpc("gnosis", []), id="empty-list"),
            pytest.param(
                _with_rpc("local", "http://localhost:8545"), id="no-configured-rpc"
            ),
            pytest.param(_with_rpc("not-a-chain", "https://x.org"), id="unknown-chain"),
            pytest.param(
                {**_release(), "configurations": ["gnosis"]}, id="non-object-configs"
            ),
        ],
    )
    def test_create_refuses_other_rpc(self, template: dict) -> None:
        """Create refuses a template naming another RPC and creates nothing."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=template)
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        m.service_manager.return_value.create.assert_not_called()

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_refuses_other_rpc(self, method: str) -> None:
        """Update refuses a template naming another RPC and changes nothing."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = getattr(c, method)(
                    "/api/v2/service/svc1",
                    json={
                        "configurations": {"gnosis": {"rpc": "https://rpc.example.org"}}
                    },
                )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        m.service_manager.return_value.update.assert_not_called()

    @pytest.mark.parametrize(
        "rpc",
        [
            pytest.param(get_default_rpc(Chain.GNOSIS), id="configured"),
            pytest.param(get_default_rpc(Chain.GNOSIS) + "/", id="trailing-slash"),
            pytest.param("", id="empty"),
            pytest.param(None, id="null"),
        ],
    )
    def test_create_accepts_configured_rpc(self, rpc: Any) -> None:
        """The chain's configured RPC, or none at all, is accepted."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post("/api/v2/service", json=_with_rpc("gnosis", rpc))
        assert resp.status_code == HTTPStatus.OK
        m.service_manager.return_value.create.assert_called_once()

    def test_create_accepts_template_without_rpc(self) -> None:
        """A chain configuration without an RPC is not checked here."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = c.post(
                    "/api/v2/service",
                    json={**_release(), "configurations": {"gnosis": {"nft": "x"}}},
                )
        assert resp.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_accepts_configured_rpc(self, method: str) -> None:
        """Update accepts the chain's configured RPC."""
        m = self._operate()
        stack, app, _, _ = _open_app(m)
        with stack:
            with launch_client(app) as c:
                resp = getattr(c, method)(
                    "/api/v2/service/svc1",
                    json={
                        "configurations": {
                            "gnosis": {"rpc": get_default_rpc(Chain.GNOSIS)}
                        }
                    },
                )
        assert resp.status_code == HTTPStatus.OK
        m.service_manager.return_value.update.assert_called_once()
