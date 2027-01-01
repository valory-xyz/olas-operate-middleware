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

"""What every route that moves funds answers, whether it succeeds or not."""

import json
import typing as t
from http import HTTPStatus

from starlette.responses import JSONResponse

from operate.utils.transactions import TransferLog, TransferOutcome

MSG_OUTCOME_UNKNOWN = (
    "Funds may have moved, but not all transfers could be confirmed. "
    "Please check the logs."
)


def transfer_result(
    log: TransferLog,
    error: t.Optional[str] = None,
    status: HTTPStatus = HTTPStatus.INTERNAL_SERVER_ERROR,
    fields: t.Optional[t.Dict[str, str]] = None,
) -> JSONResponse:
    """The reply of a finished action.

    :param log: what the action had to move and what it sent.
    :param error: why the action ended early, if it did.
    :param status: the status if nothing was sent.
    :param fields: more about ``error``; true only if nothing was sent.
    :return: the reply.
    """
    outcome = log.outcome(failed=error is not None)
    content: t.Dict[str, t.Any] = {
        "outcome": outcome.value,
        "error": None,
        "transfers": log.transfers(),
    }
    if outcome == TransferOutcome.SENT:
        return JSONResponse(content=content)
    if outcome == TransferOutcome.UNKNOWN:
        content["error"] = MSG_OUTCOME_UNKNOWN
        return JSONResponse(
            content=content, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
        )
    content["error"] = error or "Nothing could be moved. Please check the logs."
    return JSONResponse(content={**content, **(fields or {})}, status_code=status)


def as_not_sent(response: JSONResponse) -> JSONResponse:
    """Say that nothing was sent, in a reply that was made before the action started."""
    content = json.loads(bytes(response.body))
    if "outcome" in content:
        return response
    headers = {
        name: value
        for name, value in response.headers.items()
        if name not in ("content-length", "content-type")
    }
    return JSONResponse(
        content={
            "outcome": TransferOutcome.NOT_SENT.value,
            "transfers": [],
            **content,
        },
        status_code=response.status_code,
        headers=headers,
    )
