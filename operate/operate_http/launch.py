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

"""The launch config Pearl sends on stdin, and the request rules it sets."""

import ctypes
import hmac
import json
import logging
import os
import platform
import re
import sys
import threading
import typing as t
from http import HTTPStatus

from starlette import status
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from operate.redaction import TOKEN_KIND, register_held_value

logger = logging.getLogger(__name__)

LAUNCH_CONFIG_TIMEOUT_SECONDS = 10.0
STD_INPUT_HANDLE = -10
ALLOWED_ORIGIN_RE = re.compile(r"http://localhost:\d+")
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
JSON_MEDIA_TYPE = "application/json"

UNAUTHORIZED_ERROR = JSONResponse(
    content={"error": "Unauthorized."}, status_code=HTTPStatus.UNAUTHORIZED
)
UNSUPPORTED_MEDIA_TYPE_ERROR = JSONResponse(
    content={"error": "Content-Type must be application/json."},
    status_code=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
)


class LaunchConfig(t.TypedDict):
    """One UTF-8 JSON line on the daemon's stdin, then stdin is closed."""

    token: str
    allowed_origin: str


def read_launch_config(
    stream: t.TextIO, timeout: float = LAUNCH_CONFIG_TIMEOUT_SECONDS
) -> LaunchConfig:
    """Read and validate the one stdin line; raise SystemExit on any failure.

    No message repeats the line, since it holds the token.

    :param stream: where the line arrives.
    :param timeout: seconds to wait for it.
    :return: the launch config.
    """
    lines: t.List[str] = []
    errors: t.List[BaseException] = []

    def _read() -> None:
        try:
            lines.append(stream.readline())
        except Exception as e:  # pylint: disable=broad-except
            errors.append(e)

    # A thread, because select() cannot wait on a pipe on Windows.
    reader = threading.Thread(target=_read)
    reader.daemon = True
    reader.start()
    reader.join(timeout)
    if errors:
        raise SystemExit(
            f"Could not read the launch config from stdin ({type(errors[0]).__name__})."
        )
    if not lines:
        raise SystemExit(f"No launch config on stdin within {timeout:g} s.")
    if not lines[0].strip():
        raise SystemExit("Standard input closed with no launch config.")
    try:
        data = json.loads(lines[0])
    except ValueError:
        raise SystemExit("The launch config is not valid JSON.") from None
    if not isinstance(data, dict):
        raise SystemExit("The launch config is not a JSON object.")
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise SystemExit("The launch config has no token.")
    register_held_value(token, TOKEN_KIND)
    allowed_origin = data.get("allowed_origin")
    if not isinstance(allowed_origin, str) or not ALLOWED_ORIGIN_RE.fullmatch(
        allowed_origin
    ):
        raise SystemExit(
            "The launch config's allowed_origin is not http://localhost:<port>."
        )
    return LaunchConfig(token=token, allowed_origin=allowed_origin)


def require_token(token: str) -> None:
    """Raise ``ValueError`` if the launch token is empty."""
    if not token:
        raise ValueError("The launch token is empty.")


def _set_std_input_handle_to_fd_0() -> None:
    """Make fd 0's handle the Windows standard input handle, which a packaged build can leave naming the closed one."""
    import msvcrt  # type: ignore[import] # pylint: disable=import-outside-toplevel,import-error

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    handle = msvcrt.get_osfhandle(0)  # type: ignore[attr-defined]
    if not kernel32.SetStdHandle(STD_INPUT_HANDLE, ctypes.c_void_p(handle)):
        error = ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        logger.error(
            f"Could not set the standard input handle to the null device: {error}"
        )


def detach_stdin() -> None:
    """Point stdin at the null device, so child processes cannot read it; on Windows also make it the process's standard input handle."""
    sys.stdin.close()
    null_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null_fd, 0)
    finally:
        os.close(null_fd)
    if platform.system() == "Windows":
        _set_std_input_handle_to_fd_0()


class LaunchTokenMiddleware:  # pylint: disable=too-few-public-methods
    """Refuse a request (401) or websocket (close 1008) without ``Authorization: Bearer <token>``, except a GET of ``token_free_path``."""

    def __init__(self, app: ASGIApp, token: str, token_free_path: str) -> None:
        """Initialize the middleware.

        :param app: the wrapped app.
        :param token: the launch token.
        :param token_free_path: the one path served to a GET without the token.
        :raises ValueError: if ``token`` is empty.
        """
        require_token(token)
        self.app = app
        self._token = token.encode()
        self._token_free_path = token_free_path

    def _has_token(self, scope: Scope) -> bool:
        scheme, _, value = Headers(scope=scope).get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            value.encode(), self._token
        )

    def _is_token_free(self, scope: Scope) -> bool:
        return (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and scope["path"] == self._token_free_path
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass on lifespan events, and a request or websocket that carries the token or is exempt."""
        if (
            scope["type"] == "lifespan"
            or self._is_token_free(scope)
            or self._has_token(scope)
        ):
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await WebSocketClose(code=status.WS_1008_POLICY_VIOLATION)(
                scope, receive, send
            )
        else:
            await UNAUTHORIZED_ERROR(scope, receive, send)


def _empty_body_as_object(receive: Receive) -> Receive:
    """``receive`` with an empty body, however many messages carry it, replaced by ``{}``."""
    has_body = False

    async def _receive() -> Message:
        nonlocal has_body
        message = await receive()
        if message["type"] != "http.request":
            return message
        has_body = has_body or bool(message.get("body"))
        if not has_body and not message.get("more_body", False):
            message = {**message, "body": b"{}"}
        return message

    return _receive


class JsonWritesMiddleware:  # pylint: disable=too-few-public-methods
    """Answer 415 to a write without a JSON Content-Type; read an empty body as ``{}``."""

    def __init__(self, app: ASGIApp) -> None:
        """Initialize the middleware."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass on JSON writes, with an empty body read as ``{}``."""
        if scope["type"] != "http" or scope["method"] not in WRITE_METHODS:
            await self.app(scope, receive, send)
            return
        content_type = Headers(scope=scope).get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != JSON_MEDIA_TYPE:
            await UNSUPPORTED_MEDIA_TYPE_ERROR(scope, receive, send)
            return
        await self.app(scope, _empty_body_as_object(receive), send)
