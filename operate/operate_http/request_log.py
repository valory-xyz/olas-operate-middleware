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

"""One log line per changing or failed request, naming its route but not its values."""

import logging
import time
import typing as t
from http import HTTPStatus

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from operate.operate_http.launch import WRITE_METHODS

UNMATCHED_ROUTE = "<unmatched>"


class RequestSummaryMiddleware:
    """Logs ``<METHOD> <route template> <status> <ms>ms`` for writes and failures.

    Successful reads are not logged, and neither is any request or response body.
    """

    def __init__(
        self,
        app: ASGIApp,
        logger: logging.Logger,
        hidden_paths: t.Collection[str] = (),
    ) -> None:
        """Wrap ``app``; requests whose route is in ``hidden_paths`` are never logged."""
        self.app = app
        self.logger = logger
        self.hidden_paths = frozenset(hidden_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the request and log its summary when it changes something or fails."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.monotonic()
        status_code = HTTPStatus.INTERNAL_SERVER_ERROR.value

        async def send_and_record_status(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_record_status)
        except Exception:
            status_code = HTTPStatus.INTERNAL_SERVER_ERROR.value
            raise
        finally:
            self._log(scope, status_code, time.monotonic() - start)

    def _log(self, scope: Scope, status_code: int, seconds: float) -> None:
        method = scope["method"]
        if method not in WRITE_METHODS and status_code < HTTPStatus.BAD_REQUEST:
            return
        route = scope.get("route")
        route_path = getattr(route, "path", None) or UNMATCHED_ROUTE
        if route_path in self.hidden_paths:
            return
        self.logger.info(
            "%s %s %d %dms", method, route_path, status_code, round(seconds * 1000)
        )
