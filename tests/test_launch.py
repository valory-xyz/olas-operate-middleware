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

"""Tests for the launch config and the request rules it sets."""

import io
import json
import logging
import os
import subprocess  # nosec B404
import sys
import typing as t
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from fastapi import Request
from starlette import status
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from operate.constants import KILL_FILE
from operate.operate_http.launch import (
    JsonWritesMiddleware,
    LaunchConfig,
    LaunchTokenMiddleware,
    detach_stdin,
    read_launch_config,
)
from operate.utils.single_instance import AppSingleInstance

from tests.constants import LAUNCH_HEADERS, TEST_LAUNCH_CONFIG
from tests.test_cli_unit import _make_mock_operate, _open_app

TOKEN = TEST_LAUNCH_CONFIG["token"]
ORIGIN = TEST_LAUNCH_CONFIG["allowed_origin"]
KILL_SECRET = "testkillsecret"  # nosec B105
JSON_POST_SCOPE = {
    "type": "http",
    "method": "POST",
    "headers": [(b"content-type", b"application/json")],
}
UNAUTHORIZED = {"error": "Unauthorized."}


def _line(**fields: t.Any) -> io.StringIO:
    return io.StringIO(json.dumps(fields) + "\n")


def _client(app: t.Any) -> TestClient:
    """A client that sends no token unless a request adds one."""
    return TestClient(app, raise_server_exceptions=False)


def _app(mock_operate: t.Optional[MagicMock] = None) -> t.Tuple[t.Any, t.Any]:
    """The app, with its kill route at ``/KILL_SECRET``."""
    with patch("operate.cli.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = KILL_SECRET
        stack, app, _, _ = _open_app(mock_operate or _make_mock_operate())
    app._server = MagicMock()  # pylint: disable=protected-access
    return stack, app


# ── Reading the launch config ─────────────────────────────────────────────────


def test_launch_config_is_read() -> None:
    """A valid line is returned as the launch config."""
    assert read_launch_config(_line(token=TOKEN, allowed_origin=ORIGIN)) == (
        LaunchConfig(token=TOKEN, allowed_origin=ORIGIN)
    )


def test_daemon_exits_without_launch_config() -> None:
    """With no line within the timeout, reading stops the daemon."""
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd)
    try:
        with pytest.raises(SystemExit, match="No launch config"):
            read_launch_config(stream, timeout=0.1)
    finally:
        # Closing the write end first lets the waiting read return.
        os.close(write_fd)
        stream.close()


@pytest.mark.parametrize(
    "line",
    [
        "not json\n",
        "[]\n",
        json.dumps({"allowed_origin": ORIGIN}),
        json.dumps({"token": "", "allowed_origin": ORIGIN}),  # nosec B105
        json.dumps({"token": 7, "allowed_origin": ORIGIN}),  # nosec B105
        json.dumps({"token": TOKEN}),
        json.dumps({"token": TOKEN, "allowed_origin": ""}),
        json.dumps({"token": TOKEN, "allowed_origin": "https://localhost:3000"}),
        json.dumps({"token": TOKEN, "allowed_origin": "http://127.0.0.1:3000"}),
        json.dumps({"token": TOKEN, "allowed_origin": "http://localhost"}),
        json.dumps({"token": TOKEN, "allowed_origin": "http://localhost:3000/"}),
        json.dumps({"token": TOKEN, "allowed_origin": "http://localhost:3000\n"}),
        json.dumps({"token": TOKEN, "allowed_origin": "http://localhost:"}),
        json.dumps({"token": TOKEN, "allowed_origin": "http://other.example:3000"}),
    ],
)
def test_daemon_rejects_bad_launch_config(line: str) -> None:
    """A bad line stops the daemon, and the message does not repeat it."""
    with pytest.raises(SystemExit) as raised:
        read_launch_config(io.StringIO(line))
    assert TOKEN not in str(raised.value)


@pytest.mark.parametrize("line", ["", "\n", "  \n"])
def test_closed_or_blank_stdin_is_reported(line: str) -> None:
    """Stdin that closes or sends a blank line names the missing config, not bad JSON."""
    with pytest.raises(SystemExit, match="closed with no launch config"):
        read_launch_config(io.StringIO(line))


def test_unreadable_stdin_is_reported() -> None:
    """A read error stops the daemon with the error's type, not the line."""
    stream = MagicMock()
    stream.readline.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, TOKEN)
    with pytest.raises(SystemExit, match="UnicodeDecodeError") as raised:
        read_launch_config(stream)
    assert TOKEN not in str(raised.value)


def test_detach_stdin_points_fd_0_at_the_null_device() -> None:
    """Standard input is closed and fd 0 is replaced by the null device."""
    with (
        patch("operate.operate_http.launch.sys") as mock_sys,
        patch("operate.operate_http.launch.os.open", return_value=42) as os_open,
        patch("operate.operate_http.launch.os.dup2") as dup2,
        patch("operate.operate_http.launch.os.close") as close,
        patch("operate.operate_http.launch.platform.system", return_value="Linux"),
    ):
        detach_stdin()
    mock_sys.stdin.close.assert_called_once()
    os_open.assert_called_once_with(os.devnull, os.O_RDONLY)
    dup2.assert_called_once_with(42, 0)
    close.assert_called_once_with(42)


def _detach_calls(set_std_handle_result: int = 1) -> MagicMock:
    """One mock recording ``dup2`` and the Win32 calls in order, with fd 0's handle 77."""
    calls = MagicMock()
    calls.ctypes.WinDLL.return_value.SetStdHandle.return_value = set_std_handle_result
    calls.msvcrt.get_osfhandle.return_value = 77
    return calls


def _detach_stdin_on(system: str, calls: MagicMock) -> None:
    """Run ``detach_stdin`` as on ``system``, with ``calls`` standing in for ``dup2``, ``ctypes`` and ``msvcrt``."""
    with (
        patch("operate.operate_http.launch.sys"),
        patch("operate.operate_http.launch.os.open", return_value=42),
        patch("operate.operate_http.launch.os.dup2", calls.dup2),
        patch("operate.operate_http.launch.os.close"),
        patch("operate.operate_http.launch.platform.system", return_value=system),
        patch("operate.operate_http.launch.ctypes", calls.ctypes),
        patch.dict(sys.modules, {"msvcrt": calls.msvcrt}),
    ):
        detach_stdin()


def test_detach_stdin_makes_fd_0_the_windows_standard_input_handle() -> None:
    """On Windows, once fd 0 is the null device, its handle becomes the standard input handle."""
    calls = _detach_calls()
    _detach_stdin_on("Windows", calls)
    calls.msvcrt.get_osfhandle.assert_called_once_with(0)
    calls.ctypes.c_void_p.assert_called_once_with(77)
    calls.ctypes.WinDLL.return_value.SetStdHandle.assert_called_once_with(
        -10, calls.ctypes.c_void_p.return_value
    )
    order = [
        name
        for name, _, _ in calls.mock_calls
        if name.endswith(("dup2", "SetStdHandle"))
    ]
    assert order == ["dup2", "ctypes.WinDLL().SetStdHandle"]


def test_detach_stdin_logs_and_continues_when_set_std_handle_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed ``SetStdHandle`` is logged, without the token, and ``detach_stdin`` returns normally."""
    line = json.dumps({"token": TOKEN, "allowed_origin": ORIGIN})
    read_launch_config(io.StringIO(f"{line}\n"))
    calls = _detach_calls(set_std_handle_result=0)
    with caplog.at_level(logging.ERROR, logger="operate.operate_http.launch"):
        _detach_stdin_on("Windows", calls)
    calls.ctypes.WinDLL.assert_called_once_with("kernel32", use_last_error=True)
    assert "Could not set the standard input handle" in caplog.text
    assert TOKEN not in caplog.text
    assert ORIGIN not in caplog.text


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_detach_stdin_leaves_the_standard_input_handle_off_windows(system: str) -> None:
    """On macOS and Linux only fd 0 is replaced."""
    calls = _detach_calls()
    _detach_stdin_on(system, calls)
    calls.dup2.assert_called_once_with(42, 0)
    calls.ctypes.WinDLL.return_value.SetStdHandle.assert_not_called()


def test_detach_stdin_stops_when_fd_0_cannot_be_replaced() -> None:
    """If fd 0 cannot point at the null device, the error stops the daemon before any handle is set."""
    calls = _detach_calls()
    calls.dup2.side_effect = OSError("dup2 failed")
    with pytest.raises(OSError, match="dup2 failed"):
        _detach_stdin_on("Windows", calls)
    calls.ctypes.WinDLL.return_value.SetStdHandle.assert_not_called()


def _run_daemon(home: t.Optional[Path]) -> MagicMock:
    """Run ``operate daemon`` with its steps stubbed on one parent mock, in call order."""
    from operate.cli import _daemon  # pylint: disable=import-outside-toplevel

    steps = MagicMock()
    steps.read_launch_config.return_value = TEST_LAUNCH_CONFIG
    with (
        patch("operate.cli.read_launch_config", steps.read_launch_config),
        patch("operate.cli.detach_stdin", steps.detach_stdin),
        patch("operate.cli.AppSingleInstance", steps.AppSingleInstance),
        patch("operate.cli.create_app", steps.create_app),
        patch("operate.cli.Server"),
        patch("operate.cli._SelectorLoopServer"),
        patch("operate.cli.Config"),
    ):
        _daemon(host="localhost", port=8000, ssl_keyfile="", ssl_certfile="", home=home)
    return steps


def test_daemon_reads_launch_config_before_starting() -> None:
    """With a bad launch config, ``operate daemon`` stops before touching stdin, the port or the app."""
    from operate.cli import _daemon  # pylint: disable=import-outside-toplevel

    with (
        patch("operate.cli.read_launch_config", side_effect=SystemExit("no")),
        patch("operate.cli.detach_stdin") as detach,
        patch("operate.cli.AppSingleInstance") as single_instance,
        patch("operate.cli.create_app") as create_app,
    ):
        with pytest.raises(SystemExit):
            _daemon(home=None)
    detach.assert_not_called()
    single_instance.assert_not_called()
    create_app.assert_not_called()


def test_daemon_passes_launch_config_and_kill_file(tmp_path: Path) -> None:
    """The app gets the launch config, and the previous instance its kill file."""
    steps = _run_daemon(tmp_path)
    steps.AppSingleInstance.assert_called_once_with(
        8000, kill_file=tmp_path.resolve() / "operate.kill"
    )
    steps.create_app.assert_called_once_with(home=tmp_path, launch=TEST_LAUNCH_CONFIG)


def test_daemon_steps_run_in_order(tmp_path: Path) -> None:
    """Standard input is read, then detached, then the previous instance is stopped, then the app is built."""
    steps = _run_daemon(tmp_path)
    assert [name for name, _, _ in steps.mock_calls] == [
        "read_launch_config",
        "detach_stdin",
        "AppSingleInstance",
        "AppSingleInstance().shutdown_previous_instance",
        "create_app",
    ]


def test_child_processes_do_not_inherit_stdin() -> None:
    """After the line is read, a child process reads nothing from stdin, and the token is in no env."""
    script = (
        "import subprocess, sys\n"
        "from operate.operate_http.launch import detach_stdin, read_launch_config\n"
        "launch = read_launch_config(sys.stdin)\n"
        "detach_stdin()\n"
        "child = subprocess.run([sys.executable, '-c', "
        "'import sys; print(repr(sys.stdin.read()))'], capture_output=True, text=True)\n"
        "print(child.stdout.strip())\n"
        "import os\n"
        "print(any(v == launch['token'] for v in os.environ.values()))\n"
    )
    line = json.dumps({"token": TOKEN, "allowed_origin": ORIGIN})
    result = subprocess.run(  # nosec B603
        [sys.executable, "-c", script],
        input=f"{line}\nmore input\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.split() == ["''", "False"]


# ── The token ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer wrong-token",
        "Bearer old-launch-token",
        f"Basic {TOKEN}",
        TOKEN,
        f"Bearer {TOKEN}x",
    ],
)
def test_request_without_valid_token_is_rejected(
    authorization: t.Optional[str],
) -> None:
    """A request without this launch's token gets 401, whatever its route."""
    headers = {} if authorization is None else {"Authorization": authorization}
    stack, app = _app()
    with stack, _client(app) as client:
        responses = [
            client.get("/api", headers=headers),
            client.post("/api/account", json={}, headers=headers),
        ]
    for resp in responses:
        assert resp.status_code == HTTPStatus.UNAUTHORIZED
        assert resp.json() == UNAUTHORIZED


def test_token_is_checked_before_the_content_type() -> None:
    """A write with neither the token nor a JSON type gets 401."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.post(
            "/api/account", content=b"x", headers={"Content-Type": "text/plain"}
        )
    assert resp.status_code == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
def test_request_with_token_is_served(scheme: str) -> None:
    """A request with the token reaches its route."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.get("/api", headers={"Authorization": f"{scheme} {TOKEN}"})
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()["name"] == "Operate HTTP server"


def test_shutdown_requires_token() -> None:
    """``/shutdown`` without the token gets 401 and pauses nothing."""
    m = _make_mock_operate()
    stack, app = _app(m)
    with stack, _client(app) as client:
        calls_before = m.service_manager.call_count
        resp = client.get("/shutdown")
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert m.service_manager.call_count == calls_before


def test_kill_route_is_token_free() -> None:
    """A GET of the kill route stops the server without the token."""
    stack, app = _app()
    with stack, patch("operate.cli.os.kill") as kill, _client(app) as client:
        resp = client.get(f"/{KILL_SECRET}")
    assert resp.status_code == HTTPStatus.OK
    kill.assert_called_once()


def test_only_a_get_of_the_kill_route_is_token_free() -> None:
    """Another method on the kill route still needs the token."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.post(f"/{KILL_SECRET}", json={})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED


def _websocket_app() -> LaunchTokenMiddleware:
    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("served")
        await websocket.close()

    return LaunchTokenMiddleware(
        Starlette(routes=[WebSocketRoute("/ws", echo)]),
        token=TOKEN,
        token_free_path=f"/{KILL_SECRET}",
    )


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_websocket_without_token_is_closed(headers: t.Dict[str, str]) -> None:
    """A websocket without this launch's token is closed with 1008 before the route runs."""
    with TestClient(_websocket_app()) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/ws", headers=headers):
                pass  # pragma: no cover
    assert closed.value.code == status.WS_1008_POLICY_VIOLATION


def test_websocket_with_token_is_served() -> None:
    """A websocket with the token reaches its route."""
    with TestClient(_websocket_app()) as client:
        with client.websocket_connect("/ws", headers=LAUNCH_HEADERS) as websocket:
            assert websocket.receive_text() == "served"


def test_token_never_logged_or_inherited(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """Neither the right nor a wrong token reaches the logs or the environment."""
    with caplog.at_level(logging.DEBUG):
        _run_daemon(tmp_path)
        stack, app = _app()
        with stack, _client(app) as client:
            client.get("/api", headers={"Authorization": f"Bearer {TOKEN}"})
            client.get("/api", headers={"Authorization": "Bearer wrong-token"})
    assert TOKEN not in caplog.text
    assert "wrong-token" not in caplog.text
    assert all(TOKEN not in value for value in os.environ.values())


# ── CORS ──────────────────────────────────────────────────────────────────────


def test_preflight_refuses_unlisted_header() -> None:
    """A preflight asking for a header other than Authorization or Content-Type is refused."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.options(
            "/api/account",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "x-custom",
            },
        )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


EMPTY_TOKEN_LAUNCH = LaunchConfig(token="", allowed_origin=ORIGIN)  # nosec B106


def test_create_app_refuses_an_empty_token() -> None:
    """``create_app`` refuses an empty launch token before building anything."""
    from operate.cli import create_app  # pylint: disable=import-outside-toplevel

    with patch("operate.cli.OperateApp") as operate_app:
        with pytest.raises(ValueError, match="empty"):
            create_app(launch=EMPTY_TOKEN_LAUNCH)
    operate_app.assert_not_called()


def test_empty_token_is_refused() -> None:
    """The token middleware refuses an empty launch token."""
    with pytest.raises(ValueError, match="empty"):
        LaunchTokenMiddleware(AsyncMock(), token="", token_free_path="/x")  # nosec B106


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_preflight_passes_without_token(method: str) -> None:
    """A preflight from Pearl's origin for any method Pearl uses is answered without the token."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.options(
            "/api/account",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )
    assert resp.status_code == HTTPStatus.OK
    assert resp.headers["access-control-allow-origin"] == ORIGIN
    allowed = resp.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed
    assert "content-type" in allowed


@pytest.mark.parametrize("method", ["HEAD", "TRACE"])
def test_preflight_refuses_unlisted_method(method: str) -> None:
    """A preflight asking for a method Pearl does not use is refused (HEAD would pass ``allow_methods=["*"]``)."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.options(
            "/api/account",
            headers={"Origin": ORIGIN, "Access-Control-Request-Method": method},
        )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.text == "Disallowed CORS method"


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:4000",
        "http://127.0.0.1:3000",
        "https://localhost:3000",
        "http://other.example",
    ],
)
def test_cors_refuses_other_origins(origin: str) -> None:
    """Only Pearl's own origin gets CORS headers; the token rule still applies."""
    stack, app = _app()
    with stack, _client(app) as client:
        with_token = client.get("/api", headers={**LAUNCH_HEADERS, "Origin": origin})
        without_token = client.get("/api", headers={"Origin": origin})
        preflight = client.options(
            "/api/account",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
        )
    assert with_token.status_code == HTTPStatus.OK
    assert "access-control-allow-origin" not in with_token.headers
    assert without_token.status_code == HTTPStatus.UNAUTHORIZED
    assert "access-control-allow-origin" not in preflight.headers
    assert preflight.status_code == HTTPStatus.BAD_REQUEST


def test_rejection_carries_cors_headers_for_pearl() -> None:
    """Pearl's page can read a 401, since CORS answers before the token rule."""
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.get("/api", headers={"Origin": ORIGIN})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED
    assert resp.headers["access-control-allow-origin"] == ORIGIN


# ── The JSON rule ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
        "application/jsonx",
    ],
)
def test_write_requires_json_content_type(
    method: str, content_type: t.Optional[str]
) -> None:
    """A write without a JSON Content-Type gets 415."""
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    stack, app = _app()
    with stack, _client(app) as client:
        resp = client.request(method, "/api/account", content=b"{}", headers=headers)
    assert resp.status_code == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert resp.json() == {"error": "Content-Type must be application/json."}


@pytest.mark.parametrize(
    "content_type", ["application/json", "Application/JSON; charset=utf-8"]
)
def test_json_write_is_served(content_type: str) -> None:
    """A write with a JSON Content-Type, with any charset, reaches its route."""
    m = _make_mock_operate()
    m.user_account = MagicMock()
    stack, app = _app(m)
    with stack, _client(app) as client:
        resp = client.post(
            "/api/account",
            content=b"{}",
            headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": content_type},
        )
    assert resp.status_code == HTTPStatus.CONFLICT


def _echo_app(app: t.Any) -> None:
    @app.post("/test-echo")
    async def _echo(request: Request) -> t.Any:  # pylint: disable=unused-variable
        return await request.json()


def test_empty_json_write_reads_empty_object() -> None:
    """A JSON write with an empty body reads as ``{}``."""
    stack, app = _app()
    with stack:
        _echo_app(app)
        with _client(app) as client:
            resp = client.post("/test-echo", headers=LAUNCH_HEADERS)
    assert resp.status_code == HTTPStatus.OK
    assert resp.json() == {}


def test_json_write_body_is_passed_on() -> None:
    """A JSON write's body reaches the route unchanged."""
    stack, app = _app()
    with stack:
        _echo_app(app)
        with _client(app) as client:
            resp = client.post("/test-echo", json={"a": 1}, headers=LAUNCH_HEADERS)
    assert resp.json() == {"a": 1}


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([(b"", True), (b"[1]", False)], [b"", b"[1]"]),
        ([(b'{"a":1}', True), (b"", False)], [b'{"a":1}', b""]),
        ([(b"", True), (b"", False)], [b"", b"{}"]),
        ([(b"{", True), (b"}", False)], [b"{", b"}"]),
    ],
)
async def test_chunked_body_reads_empty_as_an_object(
    chunks: t.List[t.Tuple[bytes, bool]], expected: t.List[bytes]
) -> None:
    """A chunked body is passed on as it arrives; one with no bytes at all ends as ``{}``."""
    messages = [
        {"type": "http.request", "body": body, "more_body": more}
        for body, more in chunks
    ]
    received: t.List[t.Any] = []

    async def inner(_scope: t.Any, receive: t.Any, _send: t.Any) -> None:
        received.append(await receive())
        received.append(await receive())

    await JsonWritesMiddleware(inner)(
        JSON_POST_SCOPE, AsyncMock(side_effect=messages), AsyncMock()
    )
    assert [message["body"] for message in received] == expected


async def test_disconnect_is_passed_on_unchanged() -> None:
    """A message that is not part of the body reaches the route as sent."""
    disconnect = {"type": "http.disconnect"}
    received: t.List[t.Any] = []

    async def inner(_scope: t.Any, receive: t.Any, _send: t.Any) -> None:
        received.append(await receive())

    await JsonWritesMiddleware(inner)(
        JSON_POST_SCOPE, AsyncMock(return_value=disconnect), AsyncMock()
    )
    assert received == [disconnect]


# ── Stopping a previous instance ──────────────────────────────────────────────


def _single_instance(kill_file: t.Optional[Path]) -> AppSingleInstance:
    instance = AppSingleInstance(8000, kill_file=kill_file)
    instance.after_kill_sleep_time = 0
    return instance


def test_shutdown_previous_instance_uses_kill_route(tmp_path: Path) -> None:
    """A previous instance that refuses ``/shutdown`` is stopped by its kill route."""
    kill_file = tmp_path / "operate.kill"
    kill_file.write_text(KILL_SECRET)
    instance = _single_instance(kill_file)
    kill_file.write_text("replaced-by-the-new-instance")
    with (
        patch.object(
            AppSingleInstance, "is_port_in_use", side_effect=[True, True, False]
        ),
        patch.object(AppSingleInstance, "try_shutdown_with_endpoint") as shutdown,
        patch.object(AppSingleInstance, "try_kill_proc_using_port") as kill_proc,
    ):
        instance.shutdown_previous_instance()
    assert [c.args for c in shutdown.call_args_list] == [(), (f"/{KILL_SECRET}",)]
    kill_proc.assert_not_called()


def test_kill_route_is_not_tried_once_shutdown_frees_the_port(tmp_path: Path) -> None:
    """A previous instance that ``/shutdown`` stops is not sent its kill route."""
    kill_file = tmp_path / "operate.kill"
    kill_file.write_text(KILL_SECRET)
    instance = _single_instance(kill_file)
    with (
        patch.object(AppSingleInstance, "is_port_in_use", side_effect=[True, False]),
        patch.object(AppSingleInstance, "try_shutdown_with_endpoint") as shutdown,
    ):
        instance.shutdown_previous_instance()
    shutdown.assert_called_once_with()


@pytest.mark.parametrize("contents", [None, "", "  \n"])
def test_previous_instance_without_kill_route_is_killed(
    tmp_path: Path, contents: t.Optional[str]
) -> None:
    """With no kill route to try, the process on the port is stopped."""
    kill_file = tmp_path / "operate.kill"
    if contents is not None:
        kill_file.write_text(contents)
    instance = _single_instance(kill_file)
    assert instance.kill_endpoint is None
    with (
        patch.object(
            AppSingleInstance, "is_port_in_use", side_effect=[True, True, False]
        ),
        patch.object(AppSingleInstance, "try_shutdown_with_endpoint") as shutdown,
        patch.object(AppSingleInstance, "try_kill_proc_using_port") as kill_proc,
    ):
        instance.shutdown_previous_instance()
    shutdown.assert_called_once_with()
    kill_proc.assert_called_once()


def test_kill_route_failure_falls_back_to_process(tmp_path: Path) -> None:
    """If the kill route does not free the port, the process is stopped."""
    kill_file = tmp_path / "operate.kill"
    kill_file.write_text(KILL_SECRET)
    instance = _single_instance(kill_file)
    with (
        patch.object(
            AppSingleInstance, "is_port_in_use", side_effect=[True, True, True, False]
        ),
        patch.object(AppSingleInstance, "try_shutdown_with_endpoint"),
        patch.object(AppSingleInstance, "try_kill_proc_using_port") as kill_proc,
    ):
        instance.shutdown_previous_instance()
    kill_proc.assert_called_once()


@pytest.mark.parametrize(
    ("status", "waits"), [(HTTPStatus.OK, True), (HTTPStatus.UNAUTHORIZED, False)]
)
def test_stop_request_waits_only_when_accepted(
    status: HTTPStatus, waits: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """An accepted stop request is given time to land; a refused one is logged."""
    instance = _single_instance(None)
    response = requests.Response()
    response.status_code = status
    with (
        patch("operate.utils.single_instance.requests.get", return_value=response),
        patch("operate.utils.single_instance.time.sleep") as sleep,
        caplog.at_level(logging.WARNING, logger="app_single_instance"),
    ):
        instance.try_shutdown_with_endpoint()
    assert sleep.called is waits
    refused = f"refused the stop request with HTTP {status.value}"
    assert (refused in caplog.text) is not waits


def test_kill_route_request_uses_the_given_path() -> None:
    """The kill route is requested at its own path."""
    instance = _single_instance(None)
    with patch("operate.utils.single_instance.requests.get") as get:
        instance.try_shutdown_with_endpoint(f"/{KILL_SECRET}")
    assert get.call_args.args[0] == f"https://127.0.0.1:8000/{KILL_SECRET}"


def test_unreadable_kill_file_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A kill file that cannot be read is logged, and the kill route is skipped."""
    kill_file = tmp_path / "operate.kill"
    kill_file.mkdir()
    with caplog.at_level(logging.WARNING, logger="app_single_instance"):
        instance = _single_instance(kill_file)
    assert instance.kill_endpoint is None
    assert "Cannot read the kill file" in caplog.text


def test_bare_shutdown_request_uses_shutdown() -> None:
    """With no path given, /shutdown is requested."""
    instance = _single_instance(None)
    with patch("operate.utils.single_instance.requests.get") as get:
        instance.try_shutdown_with_endpoint()
    assert get.call_args.args[0] == "https://127.0.0.1:8000/shutdown"


def test_kill_route_http_fallback_uses_the_given_path() -> None:
    """When HTTPS fails, the HTTP retry requests the same path."""
    instance = _single_instance(None)
    with patch(
        "operate.utils.single_instance.requests.get",
        side_effect=[requests.exceptions.SSLError(), MagicMock()],
    ) as get:
        instance.try_shutdown_with_endpoint(f"/{KILL_SECRET}")
    assert get.call_args_list[1].args[0] == f"http://127.0.0.1:8000/{KILL_SECRET}"


def test_non_utf8_kill_file_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A kill file that is not UTF-8 is logged, and the kill route is skipped."""
    kill_file = tmp_path / "operate.kill"
    kill_file.write_bytes(b"\xff\xfe")
    with caplog.at_level(logging.WARNING, logger="app_single_instance"):
        instance = _single_instance(kill_file)
    assert instance.kill_endpoint is None
    assert "Cannot read the kill file" in caplog.text


def test_written_kill_secret_is_the_served_kill_route(tmp_path: Path) -> None:
    """The secret the app writes to its kill file opens its token-free kill route."""
    m = _make_mock_operate()
    stack, app, _, _ = _open_app(m)
    written = m.kill_file.write_text.call_args.args[0]
    kill_file = tmp_path / KILL_FILE
    kill_file.write_text(written)
    endpoint = _single_instance(kill_file).kill_endpoint
    assert endpoint is not None
    app._server = MagicMock()  # pylint: disable=protected-access
    with stack, patch("operate.cli.os.kill") as kill, _client(app) as client:
        resp = client.get(endpoint)
    assert resp.status_code == HTTPStatus.OK
    kill.assert_called_once()
