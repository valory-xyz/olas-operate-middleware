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

"""Tests for the request summary line."""

import asyncio
import logging
import typing as t
from contextlib import asynccontextmanager
from http import HTTPStatus
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from operate.operate_http.request_log import RequestSummaryMiddleware, UNMATCHED_ROUTE
from operate.operate_types import LedgerType


class TestRequestSummary:
    """The request summary line."""

    KILL_PATH = "/fake-kill-route"

    @pytest.fixture
    def client(self) -> TestClient:
        """An app with the summary middleware and a few routes."""
        app = FastAPI()

        @app.post("/items/{item_id}")
        async def _post(item_id: str) -> dict:
            return {"id": item_id}

        @app.get("/items/{item_id}")
        async def _get(item_id: str) -> dict:
            if item_id == "missing":
                raise HTTPException(status_code=HTTPStatus.NOT_FOUND)
            if item_id == "broken":
                raise RuntimeError("broken")
            return {"id": item_id}

        @app.get("/bad-request")
        async def _bad_request() -> dict:
            raise HTTPException(status_code=HTTPStatus.BAD_REQUEST)

        @app.api_route("/items", methods=["HEAD", "OPTIONS"])
        async def _head() -> dict:
            return {}

        @app.get(self.KILL_PATH)
        async def _kill() -> dict:
            raise HTTPException(status_code=HTTPStatus.FORBIDDEN)

        app.add_middleware(
            RequestSummaryMiddleware,
            logger=logging.getLogger("test.request_log"),
            hidden_paths=frozenset({self.KILL_PATH}),
        )
        return TestClient(app, raise_server_exceptions=False)

    @staticmethod
    def _lines(caplog: pytest.LogCaptureFixture) -> t.List[str]:
        return [r.getMessage() for r in caplog.records if r.name == "test.request_log"]

    def test_request_line_post(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A successful POST logs one line with its route template."""
        with caplog.at_level(logging.INFO):
            client.post("/items/sc-1234", json={"body": "fake-body-0001"})
        (line,) = self._lines(caplog)
        assert line.startswith("POST /items/{item_id} 200 ")
        assert line.endswith("ms")
        assert "sc-1234" not in line
        assert "fake-body-0001" not in caplog.text

    def test_request_line_duration_in_milliseconds(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The line gives the time from the request's start to its response, in milliseconds."""
        with (
            patch("operate.operate_http.request_log.time") as clock,
            caplog.at_level(logging.INFO),
        ):
            clock.monotonic.side_effect = [10.0, 10.25]
            client.post("/items/sc-1234", json={})
        (line,) = self._lines(caplog)
        assert line == "POST /items/{item_id} 200 250ms"

    def test_no_line_for_successful_get(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A successful read logs nothing."""
        with caplog.at_level(logging.INFO):
            client.get("/items/sc-1234")
        assert not self._lines(caplog)

    @pytest.mark.parametrize(("item_id", "status"), [("missing", 404), ("broken", 500)])
    def test_request_line_failed_read(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
        item_id: str,
        status: int,
    ) -> None:
        """A read that fails or raises logs one line."""
        with caplog.at_level(logging.INFO):
            client.get(f"/items/{item_id}")
        (line,) = self._lines(caplog)
        assert line.startswith(f"GET /items/{{item_id}} {status} ")

    def test_request_line_bad_request_read(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A read answered 400 is a failure and logs one line."""
        with caplog.at_level(logging.INFO):
            client.get("/bad-request")
        (line,) = self._lines(caplog)
        assert line.startswith("GET /bad-request 400 ")

    @pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
    def test_no_line_for_successful_head_or_options(
        self, client: TestClient, caplog: pytest.LogCaptureFixture, method: str
    ) -> None:
        """Successful HEAD and OPTIONS requests log nothing."""
        with caplog.at_level(logging.INFO):
            client.request(method, "/items")
        assert not self._lines(caplog)

    def test_request_raising_after_response_started_logged_as_500(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A request that raises after sending its status is logged as failed."""

        async def app(scope: t.Any, receive: t.Any, send: t.Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            raise RuntimeError("broken mid-response")

        middleware = RequestSummaryMiddleware(
            app, logger=logging.getLogger("test.request_log")
        )
        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
            asyncio.run(
                middleware({"type": "http", "method": "GET"}, AsyncMock(), AsyncMock())
            )
        (line,) = self._lines(caplog)
        assert line.startswith(f"GET {UNMATCHED_ROUTE} 500 ")

    def test_daemon_app_hides_its_kill_route(
        self, client_no_account: TestClient
    ) -> None:
        """The daemon's summary middleware never logs its kill route."""
        app = client_no_account.app
        (summary,) = [
            m for m in app.user_middleware if m.cls is RequestSummaryMiddleware  # type: ignore[attr-defined]
        ]
        kill_routes = [
            r.path for r in app.routes if getattr(r, "name", "") == "_kill_server"  # type: ignore[attr-defined]
        ]
        assert kill_routes
        assert set(kill_routes) <= set(summary.kwargs["hidden_paths"])

    @pytest.mark.parametrize(
        ("headers", "status"),
        [
            ({"Authorization": "Bearer wrong-token"}, HTTPStatus.UNAUTHORIZED),
            ({"Content-Type": "text/plain"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ],
    )
    def test_request_rejected_before_routing_logged(
        self,
        client_no_account: TestClient,
        caplog: pytest.LogCaptureFixture,
        headers: t.Dict[str, str],
        status: int,
    ) -> None:
        """A write the daemon rejects for its token or Content-Type still logs one line."""
        with caplog.at_level(logging.INFO):
            response = client_no_account.post(
                "/api/account", content=b"{}", headers=headers
            )
        assert response.status_code == status
        (line,) = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("POST ")
        ]
        assert line.startswith(f"POST {UNMATCHED_ROUTE} {status} ")

    def test_kill_path_not_logged(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The kill route is never written, even when it fails."""
        with caplog.at_level(logging.INFO):
            client.get(self.KILL_PATH)
        assert not self._lines(caplog)

    def test_request_line_unmatched(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A request no route matches is logged as unmatched, not by its path."""
        with caplog.at_level(logging.INFO):
            client.get("/no/such/fake-path")
        (line,) = self._lines(caplog)
        assert line.startswith(f"GET {UNMATCHED_ROUTE} 404 ")
        assert "fake-path" not in line

    def test_lifespan_passed_through(self, caplog: pytest.LogCaptureFixture) -> None:
        """Non-HTTP scopes reach the app untouched and log nothing."""
        started: t.List[bool] = []

        @asynccontextmanager
        async def lifespan(_: FastAPI) -> t.AsyncIterator[None]:
            started.append(True)
            yield

        app = FastAPI(lifespan=lifespan)
        app.add_middleware(
            RequestSummaryMiddleware, logger=logging.getLogger("test.request_log")
        )
        with caplog.at_level(logging.INFO), TestClient(app):
            pass
        assert started
        assert not self._lines(caplog)

    def test_wallet_safe_body_not_logged(
        self,
        client_no_account: TestClient,
        password: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """POST /api/wallet/safe logs its summary line and none of its body."""
        client = client_no_account
        client.post("/api/account", json={"password": password})
        client.post("/api/wallet", json={"ledger_type": LedgerType.ETHEREUM})
        backup_owner = "0x" + "9" * 40
        with (
            caplog.at_level(logging.INFO),
            patch(
                "operate.wallet.master.EthereumMasterWallet.create_safe_and_transfer_excess",
                side_effect=RuntimeError("stop"),
            ),
        ):
            client.post(
                "/api/wallet/safe",
                json={"chain": "gnosis", "backup_owner": backup_owner},
            )

        assert backup_owner not in caplog.text
        assert "POST /api/wallet/safe 500 " in caplog.text
