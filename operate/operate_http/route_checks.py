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

"""Preconditions a route declares and the framework enforces."""

import typing as t
from enum import Enum
from http import HTTPStatus

from fastapi import Depends, FastAPI, Request
from fastapi.params import Depends as DependsParam
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse

from operate.constants import MSG_INVALID_PASSWORD


class Account(t.Protocol):  # pylint: disable=too-few-public-methods
    """What the checks read from ``UserAccount``."""

    def is_valid(self, password: str) -> bool:
        """Whether ``password`` is the account's password."""


class Operate(t.Protocol):
    """What the checks read from ``OperateApp``."""

    @property
    def password(self) -> t.Optional[str]:
        """The password given at login, if logged in."""

    @property
    def user_account(self) -> t.Optional[Account]:
        """The account, if one exists."""


USER_NOT_LOGGED_IN_ERROR = JSONResponse(
    content={"error": "User not logged in."}, status_code=HTTPStatus.UNAUTHORIZED
)
USER_LOGGED_IN_ERROR = JSONResponse(
    content={"error": "User must be logged out to perform this operation."},
    status_code=HTTPStatus.FORBIDDEN,
)
ACCOUNT_NOT_FOUND_ERROR = JSONResponse(
    content={"error": "User account not found."},
    status_code=HTTPStatus.NOT_FOUND,
)
INVALID_PASSWORD_ERROR = JSONResponse(
    content={"error": MSG_INVALID_PASSWORD},
    status_code=HTTPStatus.UNAUTHORIZED,
)


class RouteCheck(str, Enum):
    """The checks ``declares`` accepts."""

    ACCOUNT_REQUIRED = "account_required"
    LOGIN_REQUIRED = "login_required"
    LOGOUT_REQUIRED = "logout_required"
    PASSWORD_IN_BODY = "password_in_body"  # nosec B105
    PUBLIC = "public"


class RouteCheckFailed(Exception):
    """A declared check failed; ``response`` is what the route answers."""

    def __init__(self, response: JSONResponse) -> None:
        """Initialize the exception."""
        super().__init__(response.status_code)
        self.response = response


def _operate(request: Request) -> Operate:
    """The ``OperateApp`` that ``create_app`` attached to the app."""
    return request.app.state.operate


async def _account_required(request: Request) -> None:
    if _operate(request).user_account is None:
        raise RouteCheckFailed(ACCOUNT_NOT_FOUND_ERROR)


async def _login_required(request: Request) -> None:
    if _operate(request).password is None:
        raise RouteCheckFailed(USER_NOT_LOGGED_IN_ERROR)


async def _logout_required(request: Request) -> None:
    if _operate(request).password is not None:
        raise RouteCheckFailed(USER_LOGGED_IN_ERROR)


async def _password_in_body(request: Request) -> None:
    """The body's ``password`` must be the account's current password."""
    try:
        data = await request.json()
    except ValueError:
        data = None
    password = data.get("password") if isinstance(data, dict) else None
    account = _operate(request).user_account
    if (
        not isinstance(password, str)
        or account is None
        or not account.is_valid(password=password)
    ):
        raise RouteCheckFailed(INVALID_PASSWORD_ERROR)


async def _public() -> None:
    return


_CHECKS: t.Dict[RouteCheck, t.Callable[..., t.Awaitable[None]]] = {
    RouteCheck.ACCOUNT_REQUIRED: _account_required,
    RouteCheck.LOGIN_REQUIRED: _login_required,
    RouteCheck.LOGOUT_REQUIRED: _logout_required,
    RouteCheck.PASSWORD_IN_BODY: _password_in_body,
    RouteCheck.PUBLIC: _public,
}
_CHECK_OF = {check_fn: check for check, check_fn in _CHECKS.items()}


def declares(*checks: RouteCheck, reason: t.Optional[str] = None) -> t.List[t.Any]:
    """Dependencies that run the given checks, in the given order, and tag the route.

    :param checks: the checks, in the order they run.
    :param reason: why a ``PUBLIC`` route needs no check.
    :return: the route's ``dependencies``.
    """
    if not checks:
        raise ValueError("Declare at least one check.")
    if RouteCheck.PUBLIC in checks and (len(checks) > 1 or not reason):
        raise ValueError("PUBLIC is declared alone, with a reason.")
    if reason and RouteCheck.PUBLIC not in checks:
        raise ValueError("Only a PUBLIC declaration takes a reason.")
    if len(set(checks)) != len(checks):
        raise ValueError("A check is declared once.")
    if {RouteCheck.LOGIN_REQUIRED, RouteCheck.LOGOUT_REQUIRED} <= set(checks):
        raise ValueError("A route cannot need both login and logout.")
    if RouteCheck.PASSWORD_IN_BODY in checks and (
        RouteCheck.LOGIN_REQUIRED
        not in checks[: checks.index(RouteCheck.PASSWORD_IN_BODY)]
    ):
        raise ValueError("PASSWORD_IN_BODY follows LOGIN_REQUIRED.")
    return [Depends(_CHECKS[check]) for check in checks]


def declared_checks(route: APIRoute) -> t.Tuple[RouteCheck, ...]:
    """The checks ``route`` declares, in order."""
    return tuple(
        _CHECK_OF[dependency.dependency]
        for dependency in route.dependencies
        if isinstance(dependency, DependsParam) and dependency.dependency in _CHECK_OF
    )


def add_route_check_handler(app: FastAPI) -> None:
    """Answer a failed check with its response."""

    async def _handler(_request: Request, exc: Exception) -> JSONResponse:
        return t.cast(RouteCheckFailed, exc).response

    app.add_exception_handler(RouteCheckFailed, _handler)
