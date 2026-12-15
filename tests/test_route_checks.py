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

import json
import typing as t
from unittest.mock import MagicMock

import pytest
from fastapi.routing import APIRoute

from operate.operate_http.route_checks import (
    ACCOUNT_NOT_FOUND_ERROR,
    INVALID_PASSWORD_ERROR,
    RouteCheck,
    USER_LOGGED_IN_ERROR,
    USER_NOT_LOGGED_IN_ERROR,
    declared_checks,
    declares,
)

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

# For each check: the state that passes it, the state that fails it, and the answer.
PASSING_STATE: t.Dict[RouteCheck, t.Dict[str, t.Any]] = {
    ACCOUNT: {"user_account": MagicMock()},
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
    ACCOUNT: ACCOUNT_NOT_FOUND_ERROR,
    LOGIN: USER_NOT_LOGGED_IN_ERROR,
    LOGOUT: USER_LOGGED_IN_ERROR,
    PASSWORD: INVALID_PASSWORD_ERROR,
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
    """A failing check answers as the route did before, after the checks that passed."""
    state: t.Dict[str, t.Any] = {}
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

    expected = FAILURE_RESPONSE[checks[failing]]
    assert resp.status_code == expected.status_code
    assert resp.json() == json.loads(expected.body)
