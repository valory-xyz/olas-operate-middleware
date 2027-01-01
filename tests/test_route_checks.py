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
PASSWORD_CHECK = RouteCheck.PASSWORD_IN_BODY
PUBLIC = RouteCheck.PUBLIC

SERVICE = "/api/v2/service/svc1"

# Each route that checks a precondition, with the checks it runs, in order.
CHECKED_ROUTES: t.List[t.Tuple[str, str, t.Tuple[RouteCheck, ...]]] = [
    ("PUT", "/api/account", (ACCOUNT,)),
    ("POST", "/api/account/login", (ACCOUNT,)),
    ("POST", "/api/wallet", (ACCOUNT, LOGIN)),
    ("POST", "/api/wallet/private_key", (ACCOUNT, LOGIN, PASSWORD_CHECK)),
    ("POST", "/api/wallet/mnemonic", (ACCOUNT, LOGIN, PASSWORD_CHECK)),
    ("POST", "/api/wallet/safe", (ACCOUNT, LOGIN)),
    ("PUT", "/api/wallet/safe", (ACCOUNT, LOGIN)),
    ("POST", "/api/wallet/safe/backup_owner/sync", (ACCOUNT, LOGIN)),
    ("POST", "/api/wallet/withdraw", (LOGIN, PASSWORD_CHECK)),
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


PASSING_STATE: t.Dict[RouteCheck, t.Dict[str, t.Any]] = {
    ACCOUNT: {"user_account": _account()},
    LOGIN: {"password": PASSWORD_IN_USE},
    LOGOUT: {"password": None},  # nosec B105
    PASSWORD_CHECK: {"body_password": PASSWORD_IN_USE},
}
FAILING_STATE: t.Dict[RouteCheck, t.Dict[str, t.Any]] = {
    ACCOUNT: {"user_account": None},
    LOGIN: {"password": None},  # nosec B105
    LOGOUT: {"password": PASSWORD_IN_USE},
    PASSWORD_CHECK: {"body_password": "another-password"},  # nosec B105
}
FAILURE_RESPONSE = {
    ACCOUNT: (HTTPStatus.NOT_FOUND, {"error": "User account not found."}),
    LOGIN: (HTTPStatus.UNAUTHORIZED, {"error": "User not logged in."}),
    LOGOUT: (
        HTTPStatus.FORBIDDEN,
        {"error": "User must be logged out to perform this operation."},
    ),
    PASSWORD_CHECK: (HTTPStatus.UNAUTHORIZED, {"error": "Password is not valid."}),
}


def _failure_body(path: str, check: RouteCheck) -> t.Dict[str, t.Any]:
    """What a route answers when ``check`` fails; one that moves funds also says so."""
    body = FAILURE_RESPONSE[check][1]
    if path.endswith(
        ("/withdraw", "/terminate_and_withdraw", "/withdraw_safe", "/fund")
    ):
        return {"outcome": "not_sent", "transfers": [], **body}
    return body


def _routes() -> t.List[APIRoute]:
    m = _make_mock_operate()
    stack, app, _, _ = _open_app(m)
    with stack:
        return [route for route in app.routes if isinstance(route, APIRoute)]


def _must_declare(route: APIRoute) -> bool:
    return bool(route.methods & WRITE_METHODS) or route.name in STATE_CHANGING_GETS


def test_state_changing_gets_name_existing_routes() -> None:
    """Each name in ``STATE_CHANGING_GETS`` is a route's, so none drops out unseen."""
    names = {route.name for route in _routes()}
    assert STATE_CHANGING_GETS <= names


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
    routes = _routes()
    for method, path, checks in CHECKED_ROUTES:
        route = _route_for(method, path, routes)
        assert declared_checks(route) == checks, (method, path)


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


@pytest.mark.parametrize(
    ("checks", "message"),
    [
        ((LOGIN, LOGIN), "declared once"),
        ((LOGIN, LOGOUT), "both login and logout"),
        ((PASSWORD_CHECK,), "follows LOGIN_REQUIRED"),
        ((PASSWORD_CHECK, LOGIN), "follows LOGIN_REQUIRED"),
    ],
)
def test_contradictory_declarations_are_rejected(
    checks: t.Tuple[RouteCheck, ...], message: str
) -> None:
    """Repeated, contradictory or out-of-order checks are rejected."""
    with pytest.raises(ValueError, match=message):
        declares(*checks)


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
    """The first failing check answers, though every check after it fails too."""
    state: t.Dict[str, t.Any] = {"user_account": _account()}
    for check in checks[:failing]:
        state.update(PASSING_STATE[check])
    for check in reversed(checks[failing:]):
        state.update(FAILING_STATE[check])
    body_password = state.pop("body_password", PASSWORD_IN_USE)

    m = _make_mock_operate()
    for name, value in state.items():
        setattr(m, name, value)
    stack, app, _, _ = _open_app(m)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            resp = client.request(method, path, json={"password": body_password})

    assert resp.status_code == FAILURE_RESPONSE[checks[failing]][0]
    assert resp.json() == _failure_body(path, checks[failing])


FAILURE_ERRORS = [body["error"] for _, body in FAILURE_RESPONSE.values()]
PUBLIC_WRITES = [
    ("POST", "/api/store"),
    ("DELETE", "/api/store/k"),
    ("POST", "/api/account"),
    ("POST", f"{SERVICE}/deployment/stop"),
    ("POST", "/api/fund_recovery/scan"),
    ("POST", "/api/fund_recovery/execute"),
]


def _route_for(method: str, path: str, routes: t.List[APIRoute]) -> APIRoute:
    matches = [r for r in routes if method in r.methods and r.path_regex.match(path)]
    assert len(matches) == 1, f"{method} {path} matches {len(matches)} routes"
    return matches[0]


def test_every_write_route_is_listed_with_its_checks() -> None:
    """Each write route is listed once, so the routes served with no checks are exactly ``PUBLIC_WRITES``."""
    routes = _routes()
    listed = {}
    for method, path, checks in CHECKED_ROUTES:
        listed[(method, _route_for(method, path, routes).path)] = checks
    for method, path in PUBLIC_WRITES:
        listed[(method, _route_for(method, path, routes).path)] = (PUBLIC,)
    assert len(listed) == len(CHECKED_ROUTES) + len(PUBLIC_WRITES)

    declared = {
        (method, route.path): declared_checks(route)
        for route in routes
        for method in route.methods & WRITE_METHODS
    }
    assert declared == listed


def test_state_changing_gets_are_public() -> None:
    """``/shutdown`` and the kill route declare PUBLIC."""
    gets = {
        r.name: declared_checks(r) for r in _routes() if r.name in STATE_CHANGING_GETS
    }
    assert gets == {name: (PUBLIC,) for name in STATE_CHANGING_GETS}


@pytest.mark.parametrize(("method", "path", "checks"), CHECKED_ROUTES)
def test_route_is_served_when_its_checks_pass(
    method: str, path: str, checks: t.Tuple[RouteCheck, ...]
) -> None:
    """With every declared check passing, the request reaches the route."""
    m = _make_mock_operate()
    m.user_account = _account()
    m.password = None if LOGOUT in checks else PASSWORD_IN_USE
    stack, app, _, _ = _open_app(m)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            resp = client.request(method, path, json={"password": PASSWORD_IN_USE})
    assert resp.json().get("error") not in FAILURE_ERRORS


@pytest.mark.parametrize(("method", "path"), PUBLIC_WRITES)
def test_public_route_is_served_without_an_account(method: str, path: str) -> None:
    """A PUBLIC route reaches its handler with no account and no login."""
    stack, app, _, _ = _open_app(_make_mock_operate())
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            resp = client.request(method, path, json={})
    assert resp.json().get("error") not in FAILURE_ERRORS


def _post_logged_in(
    path: str,
    account: t.Optional[MagicMock],
    password: t.Optional[str] = PASSWORD_IN_USE,
    **request: t.Any,
) -> t.Any:
    m = _make_mock_operate()
    m.user_account = account
    m.password = password
    stack, app, _, _ = _open_app(m)
    with stack:
        with launch_client(app, raise_server_exceptions=False) as client:
            resp = client.post(path, **request)
    return resp, m


@pytest.mark.parametrize(
    "path", ["/api/wallet/withdraw", "/api/wallet/private_key", "/api/wallet/mnemonic"]
)
def test_password_in_body_is_the_current_password(path: str) -> None:
    """After a password change in this session, the new password is the one accepted."""
    new_password = "the-new-password"  # nosec B105
    request = {
        "ledger_type": "ethereum",
        "to": "0x" + "1" * 40,
        "withdraw_assets": {"gnosis": {}},
    }
    accepted, accepted_operate = _post_logged_in(
        path, _account(new_password), json={**request, "password": new_password}
    )
    refused, _ = _post_logged_in(
        path, _account(new_password), json={"password": PASSWORD_IN_USE}
    )
    assert accepted.json() != _failure_body(path, PASSWORD_CHECK)
    accepted_operate.wallet_manager.load.assert_called()
    assert refused.status_code == HTTPStatus.UNAUTHORIZED
    assert refused.json() == _failure_body(path, PASSWORD_CHECK)


NON_STRING_PASSWORDS = [  # nosec B105
    {},
    {"password": None},  # nosec B105
    {"password": 7},  # nosec B105
    [],
    "x",
    7,
]


@pytest.mark.parametrize("body", NON_STRING_PASSWORDS)
@pytest.mark.parametrize(
    "path", ["/api/wallet/withdraw", "/api/wallet/private_key", "/api/wallet/mnemonic"]
)
def test_password_in_body_must_be_a_string(path: str, body: t.Any) -> None:
    """A body without a string password gets the invalid-password answer."""
    resp, _ = _post_logged_in(path, _account(), json=body)
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == _failure_body(path, PASSWORD_CHECK)


def test_malformed_body_gets_the_invalid_password_answer() -> None:
    """Logged in, a body that is not JSON gets 401, not an error."""
    resp, _ = _post_logged_in("/api/wallet/withdraw", _account(), content=b"not json")
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == _failure_body("/api/wallet/withdraw", PASSWORD_CHECK)


def test_password_in_body_without_an_account_is_refused() -> None:
    """Logged in with no account, the password check refuses the request."""
    resp, _ = _post_logged_in(
        "/api/wallet/withdraw", None, json={"password": PASSWORD_IN_USE}
    )
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == _failure_body("/api/wallet/withdraw", PASSWORD_CHECK)


def test_login_check_runs_before_the_body_is_read() -> None:
    """Logged out, a malformed body gets the login answer."""
    resp, _ = _post_logged_in(
        "/api/wallet/mnemonic", _account(), password=None, content=b"not json"
    )
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.json() == FAILURE_RESPONSE[LOGIN][1]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/api/wallet/recovery/prepare", FAILURE_RESPONSE[LOGOUT][1]),
        ("/api/wallet", None),
    ],
)
def test_empty_password_counts_as_logged_in(path: str, expected: t.Any) -> None:
    """A set but empty password is logged in: logout routes refuse, login routes serve."""
    resp, _ = _post_logged_in(
        path, _account(), password="", json={"ledger_type": "ethereum"}  # nosec B106
    )
    if expected is None:
        assert resp.json().get("error") not in FAILURE_ERRORS
    else:
        assert resp.json() == expected


def test_operate_app_provides_what_the_checks_read() -> None:
    """``OperateApp`` has the members ``Operate`` declares."""
    # pylint: disable=import-outside-toplevel
    from operate.cli import OperateApp
    from operate.operate_http.route_checks import Operate

    declared = {n for n, m in vars(Operate).items() if isinstance(m, property)}
    assert declared == {"password", "user_account", "password_limiter"}
    for name in declared:
        assert isinstance(getattr(OperateApp, name), property), name
