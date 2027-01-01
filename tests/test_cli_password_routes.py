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

"""Tests for the password limiter in front of every user-facing password route."""

import asyncio
import inspect
import threading
import typing as t
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from starlette.testclient import TestClient

from operate import cli
from operate.account.password_limiter import (
    PasswordLimiter,
    PasswordState,
    TooManyAttempts,
)
from operate.account.user import UserAccount
from operate.cli import OperateApp
from operate.constants import OPERATE
from operate.operate_http import route_checks

from tests.constants import (
    CORRECT_PASSWORD,
    FakeClock,
    WRONG_PASSWORD,
    launch_client,
)
from tests.test_cli_unit import _make_mock_operate, _open_app

NEW = "new-password-123"  # nosec B105
STATUS_ROUTE = "/api/account/password_limiter"


class _Pearl:
    """A middleware app whose account password is ``CORRECT_PASSWORD``, with a fake clock."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.passwords = {"current": CORRECT_PASSWORD}
        self.account = MagicMock()
        self.account.is_valid.side_effect = (
            lambda password: password == self.passwords["current"]
        )
        self.operate = _make_mock_operate()
        self.operate.user_account = self.account
        self.operate.password = CORRECT_PASSWORD
        self.operate.password_limiter = PasswordLimiter(
            load_account=lambda: self.operate.user_account, clock=self.clock
        )


def _password_requests(password: str) -> t.Dict[str, t.Tuple[str, str, t.Dict]]:
    """Every route that checks the account password, with a body carrying ``password``."""
    return {
        "login": ("POST", "/api/account/login", {"password": password}),
        "private_key": ("POST", "/api/wallet/private_key", {"password": password}),
        "mnemonic": (
            "POST",
            "/api/wallet/mnemonic",
            {"password": password, "ledger_type": "ethereum"},
        ),
        "withdraw": (
            "POST",
            "/api/wallet/withdraw",
            {"password": password, "to": "0x" + "1" * 40, "withdraw_assets": {}},
        ),
        "backup_wallet": (
            "PUT",
            "/api/wallet/safe",
            {"password": password, "chain": "gnosis", "backup_owner": "0x" + "2" * 40},
        ),
        "update_password": (
            "PUT",
            "/api/account",
            {"old_password": password, "new_password": NEW},
        ),
    }


def _send(client: TestClient, route: str, password: str) -> t.Any:
    method, path, body = _password_requests(password)[route]
    return client.request(method, path, json=body)


def _limiter_lock_held(pearl: _Pearl) -> bool:
    return (
        pearl.operate.password_limiter._lock.locked()  # pylint: disable=protected-access
    )


def _on_the_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _fail_after_each_wait(
    pearl: _Pearl, client: TestClient, times: int, route: str = "login"
) -> t.Any:
    response = None
    for _ in range(times):
        pearl.clock.now += PasswordLimiter.WAIT_SECONDS
        response = _send(client, route, WRONG_PASSWORD)
    return response


@pytest.fixture(name="pearl")
def fixture_pearl() -> t.Iterator[t.Tuple[_Pearl, TestClient]]:
    """A running app and a client sending the launch token."""
    pearl = _Pearl()
    stack, app, _, _ = _open_app(pearl.operate)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            yield pearl, client


def test_count_is_shared_across_routes(pearl: t.Tuple[_Pearl, TestClient]) -> None:
    """Wrong passwords one short of SLOW_AFTER at login and one at withdraw start the wait."""
    app, client = pearl
    for _ in range(PasswordLimiter.SLOW_AFTER - 1):
        response = _send(client, "login", WRONG_PASSWORD)
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.json() == {"error": "Password is not valid."}

    response = _send(client, "withdraw", WRONG_PASSWORD)

    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    wait = PasswordLimiter.WAIT_SECONDS
    assert response.json() == {
        "outcome": "not_sent",
        "transfers": [],
        "error": "too_many_attempts",
        "state": "slowed",
        "retry_after": wait,
    }
    assert response.headers["Retry-After"] == str(wait)
    assert app.operate.password_limiter.status() == (PasswordState.SLOWED, wait)


def test_try_during_wait_is_refused_and_not_counted(
    pearl: t.Tuple[_Pearl, TestClient],
) -> None:
    """A try inside the wait answers 429 slowed, without checking the password."""
    app, client = pearl
    for _ in range(PasswordLimiter.SLOW_AFTER):
        _send(client, "login", WRONG_PASSWORD)
    checks = app.account.is_valid.call_count

    app.clock.now += 2
    response = _send(client, "mnemonic", CORRECT_PASSWORD)

    remaining = PasswordLimiter.WAIT_SECONDS - 2
    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.json() == {
        "error": "too_many_attempts",
        "state": "slowed",
        "retry_after": remaining,
    }
    assert response.headers["Retry-After"] == str(remaining)
    assert app.account.is_valid.call_count == checks


def test_correct_password_resets_count(pearl: t.Tuple[_Pearl, TestClient]) -> None:
    """The right password one failure short of the lock logs in and clears the count."""
    app, client = pearl
    _fail_after_each_wait(app, client, PasswordLimiter.LOCK_AFTER - 1)

    app.clock.now += PasswordLimiter.WAIT_SECONDS
    assert _send(client, "login", CORRECT_PASSWORD).status_code == HTTPStatus.OK

    for _ in range(PasswordLimiter.SLOW_AFTER - 1):
        assert (
            _send(client, "login", WRONG_PASSWORD).status_code
            == HTTPStatus.UNAUTHORIZED
        )


@pytest.mark.parametrize("route", list(_password_requests(CORRECT_PASSWORD)))
def test_lock_after_failure_locks_every_route(
    pearl: t.Tuple[_Pearl, TestClient], route: str
) -> None:
    """The LOCK_AFTER-th wrong password answers 429 locked; then every password route refuses, even the right password."""
    app, client = pearl
    _fail_after_each_wait(app, client, PasswordLimiter.LOCK_AFTER - 1)

    app.clock.now += PasswordLimiter.WAIT_SECONDS
    response = _send(client, "login", WRONG_PASSWORD)
    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.json() == {
        "error": "too_many_attempts",
        "state": "locked",
        "retry_after": None,
    }
    assert "Retry-After" not in response.headers

    app.clock.now += 3600
    response = _send(client, route, CORRECT_PASSWORD)
    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.json()["state"] == "locked"


@pytest.mark.parametrize("route", list(_password_requests(CORRECT_PASSWORD)))
def test_each_password_route_counts_wrong_passwords(
    pearl: t.Tuple[_Pearl, TestClient], route: str
) -> None:
    """Every password route adds its wrong passwords to the shared count."""
    app, client = pearl
    for _ in range(PasswordLimiter.SLOW_AFTER - 1):
        _send(client, "login", WRONG_PASSWORD)

    response = _send(client, route, WRONG_PASSWORD)

    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert app.operate.password_limiter.status()[0] is PasswordState.SLOWED


def test_mnemonic_reset_clears_lock(pearl: t.Tuple[_Pearl, TestClient]) -> None:
    """A seed phrase reset while locked runs off the event loop, opens checks, and the new password logs in."""
    app, client = pearl
    _fail_after_each_wait(app, client, PasswordLimiter.LOCK_AFTER)
    assert app.operate.password_limiter.status()[0] is PasswordState.LOCKED

    def _reset(mnemonic: str, new_password: str) -> None:
        under_the_limiter_lock.append(_limiter_lock_held(app))
        on_the_event_loop.append(_on_the_event_loop())
        app.passwords["current"] = new_password

    on_the_event_loop: t.List[bool] = []
    under_the_limiter_lock: t.List[bool] = []

    app.operate.update_password_with_mnemonic.side_effect = _reset
    response = client.put(
        "/api/account", json={"mnemonic": "word " * 12, "new_password": NEW}
    )

    assert response.status_code == HTTPStatus.OK
    assert on_the_event_loop == [False]
    assert under_the_limiter_lock == [True]
    assert client.get(STATUS_ROUTE).json() == {"state": "open", "retry_after": None}
    assert _send(client, "login", NEW).status_code == HTTPStatus.OK


def test_wrong_mnemonic_keeps_lock(pearl: t.Tuple[_Pearl, TestClient]) -> None:
    """A wrong seed phrase answers 400 as before and leaves the lock in place."""
    app, client = pearl
    _fail_after_each_wait(app, client, PasswordLimiter.LOCK_AFTER)
    app.operate.update_password_with_mnemonic.side_effect = ValueError("not valid")

    response = client.put(
        "/api/account", json={"mnemonic": "word " * 12, "new_password": NEW}
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert client.get(STATUS_ROUTE).json() == {"state": "locked", "retry_after": None}


def test_wallet_recovery_completes_under_the_lock_and_clears_it(
    pearl: t.Tuple[_Pearl, TestClient],
) -> None:
    """Completing wallet recovery replaces the password under the limiter's lock, then clears the count and the lock."""
    app, client = pearl
    _fail_after_each_wait(app, client, PasswordLimiter.LOCK_AFTER)
    app.operate.password = None
    under_the_limiter_lock: t.List[bool] = []
    app.operate.wallet_recovery_manager.complete_recovery.side_effect = (
        lambda **_: under_the_limiter_lock.append(_limiter_lock_held(app))
    )
    app.operate.wallet_manager.json = []

    response = client.post("/api/wallet/recovery/complete", json={})

    assert response.status_code == HTTPStatus.OK
    assert under_the_limiter_lock == [True]
    assert client.get(STATUS_ROUTE).json() == {"state": "open", "retry_after": None}


def test_update_password_with_wrong_old_password_answers_as_before(
    pearl: t.Tuple[_Pearl, TestClient],
) -> None:
    """A wrong old password is counted once and answers the same 400 as before, without changing anything."""
    app, client = pearl

    response = _send(client, "update_password", WRONG_PASSWORD)

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json() == {
        "error": "Failed to update password: Password is not valid."
    }
    app.operate._change_password.assert_not_called()
    # Counted once: the wait starts exactly at the SLOW_AFTER-th wrong password.
    for _ in range(PasswordLimiter.SLOW_AFTER - 2):
        assert _send(client, "login", WRONG_PASSWORD).status_code == (
            HTTPStatus.UNAUTHORIZED
        )
    assert _send(client, "login", WRONG_PASSWORD).status_code == (
        HTTPStatus.TOO_MANY_REQUESTS
    )


def test_update_password_with_right_old_password(
    pearl: t.Tuple[_Pearl, TestClient],
) -> None:
    """The right old password changes the password, checked once, under the limiter's lock."""
    app, client = pearl
    app.operate._change_password.side_effect = lambda *_: under_the_limiter_lock.append(
        _limiter_lock_held(app)
    )
    under_the_limiter_lock: t.List[bool] = []

    response = _send(client, "update_password", CORRECT_PASSWORD)

    assert response.status_code == HTTPStatus.OK
    assert under_the_limiter_lock == [True]
    app.operate._change_password.assert_called_once_with(CORRECT_PASSWORD, NEW)
    assert app.account.is_valid.call_count == 1


def test_login_upgrades_mnemonic_encryption(
    pearl: t.Tuple[_Pearl, TestClient],
) -> None:
    """A successful login re-encrypts the seed phrase file with the password, off the event loop; a wrong one does not."""
    app, client = pearl
    upgrade = app.operate.wallet_manager.upgrade_mnemonic_encryption
    on_the_event_loop: t.List[bool] = []
    upgrade.side_effect = lambda _: on_the_event_loop.append(_on_the_event_loop())

    _send(client, "login", WRONG_PASSWORD)
    upgrade.assert_not_called()

    assert _send(client, "login", CORRECT_PASSWORD).status_code == HTTPStatus.OK
    upgrade.assert_called_once_with(CORRECT_PASSWORD)
    assert on_the_event_loop == [False]


def test_limiter_status_needs_no_login(pearl: t.Tuple[_Pearl, TestClient]) -> None:
    """The status route answers before login, with the remaining wait."""
    app, client = pearl
    app.operate.password = None
    assert client.get(STATUS_ROUTE).json() == {"state": "open", "retry_after": None}

    for _ in range(PasswordLimiter.SLOW_AFTER):
        _send(client, "login", WRONG_PASSWORD)
    app.clock.now += 1

    response = client.get(STATUS_ROUTE)
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "state": "slowed",
        "retry_after": PasswordLimiter.WAIT_SECONDS - 1,
    }


def test_limiter_status_requires_launch_token() -> None:
    """Without the launch token the status route is refused by the launch middleware."""
    pearl = _Pearl()
    stack, app, _, _ = _open_app(pearl.operate)
    with stack:
        with TestClient(app) as client:
            response = client.get(STATUS_ROUTE)
    assert response.status_code == HTTPStatus.UNAUTHORIZED


def test_limiter_status_requires_an_account() -> None:
    """Before an account exists the status route answers 404, like the other account routes."""
    operate = _make_mock_operate()
    stack, app, _, _ = _open_app(operate)
    with stack:
        with launch_client(app) as client:
            response = client.get(STATUS_ROUTE)
    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("module_or_function", [cli.create_app, route_checks])
def test_routes_never_check_the_password_directly(
    module_or_function: t.Any,
) -> None:
    """Routes and route checks verify passwords only through the limiter."""
    assert ".is_valid(" not in inspect.getsource(module_or_function)


def test_internal_checks_do_not_count(tmp_path: Path) -> None:
    """The middleware's own checks of the account password do not add to the count."""
    operate = OperateApp(home=tmp_path / OPERATE)
    operate.create_user_account(password=CORRECT_PASSWORD)

    for _ in range(PasswordLimiter.SLOW_AFTER):
        assert not operate.user_account.is_valid(WRONG_PASSWORD)

    assert operate.password_limiter.status() == (PasswordState.OPEN, None)


def test_password_change_is_counted_outside_the_routes(tmp_path: Path) -> None:
    """A password change called directly checks the old password through the limiter too."""
    operate = OperateApp(home=tmp_path / OPERATE)
    operate.create_user_account(password=CORRECT_PASSWORD)

    for _ in range(PasswordLimiter.SLOW_AFTER - 1):
        with pytest.raises(ValueError, match="Password is not valid"):
            asyncio.run(operate.update_password(WRONG_PASSWORD, NEW))
    with pytest.raises(TooManyAttempts):
        asyncio.run(operate.update_password(WRONG_PASSWORD, NEW))

    assert operate.user_account.is_valid(CORRECT_PASSWORD)


def test_password_change_hashes_the_old_password_once(tmp_path: Path) -> None:
    """A password change through the route verifies the old password once, and the new one then logs in."""
    operate = OperateApp(home=tmp_path / OPERATE)
    operate.create_user_account(password=CORRECT_PASSWORD)
    is_valid = UserAccount.is_valid

    with patch.object(
        UserAccount, "is_valid", autospec=True, side_effect=is_valid
    ) as verified:
        stack, app, _, _ = _open_app(operate)
        with stack:
            with launch_client(app) as client:
                response = _send(client, "update_password", CORRECT_PASSWORD)

    assert response.status_code == HTTPStatus.OK
    assert verified.call_count == 1
    assert operate.user_account.is_valid(NEW)


class _ObservedLock(asyncio.Lock):
    """An asyncio lock that records when a caller has to wait for it."""

    def __init__(self) -> None:
        """Initialize the lock with no waiter seen."""
        super().__init__()
        self.waited = threading.Event()

    async def acquire(self) -> t.Literal[True]:
        """Acquire the lock, first recording whether it was held."""
        if self.locked():
            self.waited.set()
        return await super().acquire()


def test_login_queued_behind_a_password_change_sees_the_new_password(
    tmp_path: Path,
) -> None:
    """A login sent while a password change runs is checked against the account the change stored."""
    operate = OperateApp(home=tmp_path / OPERATE)
    operate.create_user_account(password=CORRECT_PASSWORD)
    lock = _ObservedLock()
    operate.password_limiter._lock = lock  # pylint: disable=protected-access
    changing = threading.Event()
    release = threading.Event()
    change = operate._change_password  # pylint: disable=protected-access

    def _held_change(old_password: str, new_password: str) -> None:
        changing.set()
        release.wait(timeout=10)
        change(old_password, new_password)

    with patch.object(operate, "_change_password", _held_change):
        stack, app, _, _ = _open_app(operate)
        with stack:
            with launch_client(app) as client, ThreadPoolExecutor(2) as pool:
                changed = pool.submit(
                    _send, client, "update_password", CORRECT_PASSWORD
                )
                assert changing.wait(timeout=10)
                old_login = pool.submit(_send, client, "login", CORRECT_PASSWORD)
                assert lock.waited.wait(timeout=10)
                assert not old_login.done()
                release.set()
                assert changed.result(timeout=10).status_code == HTTPStatus.OK
                assert old_login.result(timeout=10).status_code == (
                    HTTPStatus.UNAUTHORIZED
                )
                assert _send(client, "login", NEW).status_code == HTTPStatus.OK
