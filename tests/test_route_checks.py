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

"""Tests for the checks each route declares."""

import typing as t
from http import HTTPStatus
from unittest.mock import MagicMock

import pytest
from fastapi.routing import APIRoute

from operate.operate_http.route_checks import RouteCheck, declared_checks, declares

from tests.constants import launch_client
from tests.test_cli_unit import _make_mock_operate, _open_app

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
STATE_CHANGING_GETS = {"_shutdown", "_kill_server"}

ACCOUNT = RouteCheck.ACCOUNT_REQUIRED
LOGIN = RouteCheck.LOGIN_REQUIRED
LOGOUT = RouteCheck.LOGOUT_REQUIRED
PASSWORD = RouteCheck.PASSWORD_IN_BODY
PUBLIC = RouteCheck.PUBLIC

SERVICE = "/api/v2/service/svc1"

# Each route that checks a precondition, with the checks it runs, in order.
CHECKED_ROUTES: t.List[t.Tuple[str, str, t.Tuple[RouteCheck, ...]]] = [
    ("PUT", "/api/account", (ACCOUNT,)),
    ("POST", "/api/account/login", (ACCOUNT,)),
    ("POST", "/api/wallet", (ACCOUNT, LOGIN)),
    ("POST", "/api/wallet/private_key", (ACCOUNT, LOGIN, PASSWORD)),
    ("POST", "/api/wallet/mnemonic", (ACCOUNT, LOGIN, PASSWORD)),
    ("POST", "/api/wallet/safe", (ACCOUNT, LOGIN)),
    ("PUT", "/api/wallet/safe", (ACCOUNT, LOGIN)),
    ("POST", "/api/wallet/safe/backup_owner/sync", (ACCOUNT, LOGIN)),
    ("POST", "/api/wallet/withdraw", (LOGIN, PASSWORD)),
    ("POST", f"{SERVICE}/achievement/a1/acknowledge", (LOGIN,)),
    ("POST", f"{SERVICE}/chat", (LOGIN,)),
    ("POST", "/api/v2/service", (LOGIN,)),
    ("POST", SERVICE, (LOGIN,)),
    ("PUT", SERVICE, (LOGIN,)),
    ("PATCH", SERVICE, (LOGIN,)),
    ("POST", f"{SERVICE}/terminate_and_withdraw", (LOGIN,)),
    ("POST", f"{SERVICE}/withdraw_safe", (LOGIN,)),
    ("POST", f"{SERVICE}/fund", (LOGIN,)),
    ("POST", "/api/funding_run", (LOGIN,)),
    ("POST", "/api/funding_run/r1/refresh_quote", (LOGIN,)),
    ("POST", "/api/funding_run/r1/retry", (LOGIN,)),
    ("DELETE", "/api/funding_run/r1", (LOGIN,)),
    ("POST", "/api/bridge/bridge_refill_requirements", (LOGIN,)),
    ("POST", "/api/bridge/execute", (LOGIN,)),
    ("POST", "/api/wallet/recovery/prepare", (ACCOUNT, LOGOUT)),
    ("POST", "/api/wallet/recovery/complete", (ACCOUNT, LOGOUT)),
]

PASSWORD_IN_USE = "the-password"  # nosec B105


def _account(password: str = PASSWORD_IN_USE) -> MagicMock:
    """An account whose current password is ``password``."""
    account = MagicMock()
    account.is_valid.side_effect = lambda password_=None, **kw: (
        kw.get("password", password_) == password
    )
    return account


# For each check: the state that passes it, the state that fails it, and the answer.
PASSING_STATE: t.Dict[RouteCheck, t.Dict[str, t.Any]] = {
    ACCOUNT: {"user_account": _account()},
    LOGIN: {"password": PASSWORD_IN_USE},
    LOGOUT: {"password": None},  # nosec B105
    PASSWORD: {"body_password": PASSWORD_IN_USE},
}
FAILING_STATE: t.Dict[RouteCheck, t.Dict[str, t.Any]] = {
    ACCOUNT: {"user_account": None},
    LOGIN: {"password": None},  # nosec B105
    LOGOUT: {"password": PASSWORD_IN_USE},
    PASSWORD: {"body_password": "another-password"},  # nosec B105
}
FAILURE_RESPONSE = {
    ACCOUNT: (HTTPStatus.NOT_FOUND, {"error": "User account not found."}),
    LOGIN: (HTTPStatus.UNAUTHORIZED, {"error": "User not logged in."}),
    LOGOUT: (
        HTTPStatus.FORBIDDEN,
        {"error": "User must be logged out to perform this operation."},
    ),
    PASSWORD: (HTTPStatus.UNAUTHORIZED, {"error": "Password is not valid."}),
}


def _routes() -> t.List[APIRoute]:
    m = _make_mock_operate()
    stack, app, _, _ = _open_app(m)
    with stack:
        return [route for route in app.routes if isinstance(route, APIRoute)]


def _must_declare(route: APIRoute) -> bool:
    return bool(route.methods & WRITE_METHODS) or route.name in STATE_CHANGING_GETS


def test_every_write_route_declares_checks() -> None:
    """Every write route, and each state-changing GET, declares its checks."""
    undeclared = [
        f"{sorted(route.methods)} {route.path}"
        for route in _routes()
        if _must_declare(route) and not declared_checks(route)
    ]
    assert undeclared == []


def test_routes_declare_the_expected_checks() -> None:
    """Each route that checks a precondition declares exactly these checks."""
    declared = {
        (method, route.path): declared_checks(route)
        for route in _routes()
        for method in route.methods
    }
    for method, path, checks in CHECKED_ROUTES:
        template = (
            path.replace("svc1", "{service_config_id}")
            .replace("a1", "{achievement_id}")
            .replace("r1", "{run_id}")
        )
        assert declared[(method, template)] == checks, (method, path)


@pytest.mark.parametrize(
    "checks",
    [
        (PUBLIC,),
        (PUBLIC, LOGIN),
    ],
)
def test_public_requires_reason(checks: t.Tuple[RouteCheck, ...]) -> None:
    """PUBLIC is declared alone and with a reason."""
    with pytest.raises(ValueError, match="PUBLIC is declared alone"):
        declares(*checks)
    with pytest.raises(ValueError, match="PUBLIC is declared alone"):
        declares(*checks, reason="")


def test_public_with_reason_is_declared() -> None:
    """A PUBLIC declaration with a reason is accepted."""
    assert len(declares(PUBLIC, reason="needs no login")) == 1


def test_declaring_nothing_is_rejected() -> None:
    """A declaration names at least one check."""
    with pytest.raises(ValueError, match="at least one check"):
        declares()


def test_only_public_takes_a_reason() -> None:
    """A reason on a non-PUBLIC declaration is rejected."""
    with pytest.raises(ValueError, match="Only a PUBLIC declaration"):
        declares(LOGIN, reason="not needed")


def _cases() -> t.Iterator[t.Any]:
    for method, path, checks in CHECKED_ROUTES:
        for failing in range(len(checks)):
            yield pytest.param(
                method,
                path,
                checks,
                failing,
                id=f"{method} {path} fails {checks[failing].value}",
            )


@pytest.mark.parametrize(("method", "path", "checks", "failing"), list(_cases()))
def test_declared_checks_preserve_responses(
    method: str, path: str, checks: t.Tuple[RouteCheck, ...], failing: int
) -> None:
    """A failing check answers with its error, after the checks before it passed."""
    state: t.Dict[str, t.Any] = {"user_account": _account()}
    for check in checks[:failing]:
        state.update(PASSING_STATE[check])
    state.update(FAILING_STATE[checks[failing]])
    body_password = state.pop("body_password", PASSWORD_IN_USE)

    m = _make_mock_operate()
    for name, value in state.items():
        setattr(m, name, value)
    stack, app, _, _ = _open_app(m)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            resp = client.request(method, path, json={"password": body_password})

    status, body = FAILURE_RESPONSE[checks[failing]]
    assert resp.status_code == status
    assert resp.json() == body


def _post_logged_in(
    path: str, account_password: str, json_body: t.Any = None, content: t.Any = None
) -> t.Any:
    m = _make_mock_operate()
    m.user_account = _account(account_password)
    m.password = PASSWORD_IN_USE
    stack, app, _, _ = _open_app(m)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            return client.post(path, json=json_body, content=content)


@pytest.mark.parametrize(
    "path", ["/api/wallet/withdraw", "/api/wallet/private_key", "/api/wallet/mnemonic"]
)
def test_password_in_body_is_the_current_password(path: str) -> None:
    """After a password change in this session, the new password is the one accepted."""
    new_password = "the-new-password"  # nosec B105
    accepted = _post_logged_in(path, new_password, {"password": new_password})
    refused = _post_logged_in(path, new_password, {"password": PASSWORD_IN_USE})
    assert accepted.json() != FAILURE_RESPONSE[PASSWORD][1]
    assert refused.status_code == HTTPStatus.UNAUTHORIZED
    assert refused.json() == FAILURE_RESPONSE[PASSWORD][1]


NON_STRING_PASSWORDS = [{}, {"password": None}, {"password": 7}]  # nosec B105


@pytest.mark.parametrize("body", NON_STRING_PASSWORDS)
def test_password_in_body_must_be_a_string(body: t.Dict[str, t.Any]) -> None:
    """A body without a string password gets the invalid-password answer."""
    resp = _post_logged_in("/api/wallet/withdraw", PASSWORD_IN_USE, body)
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == FAILURE_RESPONSE[PASSWORD][1]


def test_login_check_runs_before_the_body_is_read() -> None:
    """Logged out, a malformed body gets the login answer."""
    m = _make_mock_operate()
    m.user_account = _account()
    stack, app, _, _ = _open_app(m)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            resp = client.post("/api/wallet/mnemonic", content=b"not json")
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == FAILURE_RESPONSE[LOGIN][1]
