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

"""Tests for the helpers in ``tests/conftest.py``."""

import time
import typing as t

import pytest

from operate.bridge.providers.provider import (
    ProviderRequest,
    ProviderRequestStatus,
    QuoteData,
)

from tests.conftest import skip_if_relay_rate_limited
from tests.constants import RELAY_RATE_LIMITED_ERROR_CODE

# Relay's reply to a rate-limited POST /quote.
RELAY_RATE_LIMITED_RESPONSE = {
    "message": (
        "You reached the rate limit for quotes without an API key. Relay throttles "
        "POST /quote and POST /quote/v2 requests without an API key from December "
        "11, 2026. Migrate to POST /quote/v3 with an API key or access token."
    ),
    "errorCode": RELAY_RATE_LIMITED_ERROR_CODE,
    "successor": "https://api.relay.link/quote/v3",
    "migrationGuide": "https://docs.relay.link/references/api/api_guides/migrating-to-quote-v3",
}


def _request(provider_data: t.Optional[t.Dict] = None) -> ProviderRequest:
    """A quoted request whose quote carries ``provider_data``."""
    return ProviderRequest(
        id="r-test",
        params={},
        provider_id="relay-provider",
        status=ProviderRequestStatus.QUOTE_FAILED,
        quote_data=QuoteData(
            eta=None,
            elapsed_time=0.1,
            message="quote message",
            timestamp=int(time.time()),
            provider_data=provider_data,
        ),
        execution_data=None,
    )


def _unquoted_request() -> ProviderRequest:
    """A request with no quote yet."""
    request = _request()
    request.quote_data = None
    return request


class TestSkipIfRelayRateLimited:
    """``skip_if_relay_rate_limited`` skips only on Relay's ``RATE_LIMITED`` answer."""

    def test_rate_limited_quote_skips(self) -> None:
        """A quote Relay refused with ``RATE_LIMITED`` skips the test."""
        limited = _request({"response": RELAY_RATE_LIMITED_RESPONSE})
        with pytest.raises(pytest.skip.Exception):
            skip_if_relay_rate_limited(_unquoted_request(), limited)

    @pytest.mark.parametrize(
        "provider_data",
        [
            None,
            {"response": None},
            {
                "response": {
                    **RELAY_RATE_LIMITED_RESPONSE,
                    "errorCode": "NO_SWAP_ROUTES_FOUND",
                }
            },
            {"response": {"details": {}}},
        ],
    )
    def test_other_quotes_do_not_skip(self, provider_data: t.Optional[t.Dict]) -> None:
        """Any other quote, or none, leaves the test running."""
        try:
            skip_if_relay_rate_limited(_request(provider_data), _unquoted_request())
        except pytest.skip.Exception:
            pytest.fail("Skipped a quote Relay did not rate-limit.")
