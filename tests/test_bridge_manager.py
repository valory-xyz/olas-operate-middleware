#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025 Valory AG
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

"""Unit tests for operate/bridge/bridge_manager.py – no network calls required."""

import time
import typing as t
from unittest.mock import MagicMock, patch

import pytest

from operate.bridge.bridge_manager import (
    BridgeManager,
    ProviderRequestBundle,
)
from operate.bridge.providers.provider import (
    ProviderRequest,
    ProviderRequestStatus,
)
from operate.operate_types import Chain

# ---------------------------------------------------------------------------
# Helpers for BridgeManager unit tests
# ---------------------------------------------------------------------------


def _make_bridge_manager() -> BridgeManager:
    """Create a BridgeManager bypassing __init__ with manually set attributes."""
    manager = object.__new__(BridgeManager)
    manager.wallet_manager = MagicMock()
    manager.logger = MagicMock()
    manager._providers = {}  # pylint: disable=protected-access
    manager._native_bridge_providers = {}  # pylint: disable=protected-access
    return manager


def _make_real_bundle(
    requests_params: t.Optional[t.List] = None,
) -> ProviderRequestBundle:
    """Create a real ProviderRequestBundle for testing."""
    return ProviderRequestBundle(
        id="rb-test-123",
        requests_params=requests_params
        or [{"from": {"chain": "gnosis"}, "to": {"chain": "base"}}],
        provider_requests=[],
        timestamp=int(time.time()),
    )


def _make_provider_request_real(
    provider_id: str = "relay-provider",
    status: ProviderRequestStatus = ProviderRequestStatus.CREATED,
) -> ProviderRequest:
    """Create a real ProviderRequest."""
    return ProviderRequest(
        id="r-test-xyz",
        params={
            "from": {
                "chain": "gnosis",
                "address": "0x" + "a" * 40,
                "token": "0x" + "0" * 40,
            },
            "to": {
                "chain": "base",
                "address": "0x" + "b" * 40,
                "token": "0x" + "0" * 40,
                "amount": 100,
            },
        },
        provider_id=provider_id,
        status=status,
        quote_data=None,
        execution_data=None,
    )


# ---------------------------------------------------------------------------
# TestBridgeManagerRaiseIfInvalid
# ---------------------------------------------------------------------------


class TestBridgeManagerRaiseIfInvalid:
    """Tests for BridgeManager._raise_if_invalid (lines 321-332)."""

    def test_raises_for_invalid_from_address(self) -> None:
        """_raise_if_invalid() raises ValueError when address not in wallet or safe (line 332)."""
        manager = _make_bridge_manager()

        mock_wallet = MagicMock()
        mock_wallet.address = "0x" + "1" * 40
        mock_wallet.safes = {}
        manager.wallet_manager.load.return_value = mock_wallet

        requests_params = [
            {
                "from": {
                    "chain": "gnosis",
                    "address": "0x" + "f" * 40,  # neither EOA nor safe
                    "token": "0x" + "0" * 40,
                },
                "to": {
                    "chain": "base",
                    "address": "0x" + "b" * 40,
                    "token": "0x" + "0" * 40,
                    "amount": 100,
                },
            }
        ]

        with pytest.raises(ValueError, match="does not match Master EOA"):
            manager._raise_if_invalid(
                requests_params
            )  # pylint: disable=protected-access

    def test_bridge_owner_check_case_insensitive(self) -> None:
        """'from' and 'to' in another letter case than the stored Signer or Safe are accepted."""
        manager = _make_bridge_manager()
        signer = "0xAbCdEf" + "1" * 34
        safe = "0x12aB34" + "c" * 34
        mock_wallet = MagicMock()
        mock_wallet.address = signer
        mock_wallet.safes = {Chain.GNOSIS: safe, Chain.BASE: safe}
        manager.wallet_manager.load.return_value = mock_wallet

        requests_params = [
            {
                "from": {
                    "chain": "gnosis",
                    "address": safe.lower(),
                    "token": "0x" + "0" * 40,
                },
                "to": {
                    "chain": "base",
                    "address": signer.upper().replace("0X", "0x"),
                    "token": "0x" + "0" * 40,
                    "amount": 100,
                },
            }
        ]

        manager._raise_if_invalid(requests_params)  # pylint: disable=protected-access

    @staticmethod
    def _bridge_params(to_address: t.Optional[str]) -> t.List[t.Dict]:
        return [
            {
                "from": {
                    "chain": "gnosis",
                    "address": "0x" + "1" * 40,
                    "token": "0x" + "0" * 40,
                },
                "to": {
                    "chain": "base",
                    "address": to_address,
                    "token": "0x" + "0" * 40,
                    "amount": 100,
                },
            }
        ]

    @pytest.mark.parametrize(
        "to_address",
        [
            pytest.param("0x" + "f" * 40, id="other-address"),
            pytest.param("0x" + "2" * 40, id="safe-on-another-chain"),
            pytest.param(None, id="missing"),
        ],
    )
    def test_raises_for_destination_outside_own_wallets(
        self, to_address: t.Optional[str]
    ) -> None:
        """The destination must be the Master EOA or Master Safe on the destination chain."""
        manager = _make_bridge_manager()
        mock_wallet = MagicMock()
        mock_wallet.address = "0x" + "1" * 40
        mock_wallet.safes = {Chain.GNOSIS: "0x" + "2" * 40}
        manager.wallet_manager.load.return_value = mock_wallet

        with pytest.raises(ValueError, match="'to' address"):
            manager._raise_if_invalid(  # pylint: disable=protected-access
                self._bridge_params(to_address)
            )

    @pytest.mark.parametrize(
        "to_address",
        [
            pytest.param("0x" + "1" * 40, id="master-eoa"),
            pytest.param("0x" + "3" * 40, id="master-safe-on-destination"),
        ],
    )
    def test_accepts_destination_in_own_wallets(self, to_address: str) -> None:
        """Bridging into the Master EOA or the destination chain's Master Safe is allowed."""
        manager = _make_bridge_manager()
        mock_wallet = MagicMock()
        mock_wallet.address = "0x" + "1" * 40
        mock_wallet.safes = {Chain.GNOSIS: "0x" + "2" * 40, Chain.BASE: "0x" + "3" * 40}
        manager.wallet_manager.load.return_value = mock_wallet

        manager._raise_if_invalid(  # pylint: disable=protected-access
            self._bridge_params(to_address)
        )


# ---------------------------------------------------------------------------
# TestBridgeManagerInit
# ---------------------------------------------------------------------------


class TestBridgeManagerInit:
    """Tests for BridgeManager.__init__ (lines 200-237)."""

    def test_init_initializes_providers(self) -> None:
        """BridgeManager.__init__ sets up providers."""
        with (
            patch(
                "operate.bridge.bridge_manager.RelayProvider",
            ) as mock_relay,
            patch(
                "operate.bridge.bridge_manager.NativeBridgeProvider",
            ),
            patch(
                "operate.bridge.bridge_manager.OptimismContractAdaptor",
            ),
            patch(
                "operate.bridge.bridge_manager.OmnibridgeContractAdaptor",
            ),
        ):
            from operate.bridge.bridge_manager import (  # pylint: disable=import-outside-toplevel
                BridgeManager,
                RELAY_PROVIDER_ID,
            )

            manager = BridgeManager(
                wallet_manager=MagicMock(),
                logger=MagicMock(),
            )

        assert (
            RELAY_PROVIDER_ID in manager._providers
        )  # pylint: disable=protected-access
        mock_relay.assert_called_once()


# ---------------------------------------------------------------------------
# TestBridgeManagerSanitize
# ---------------------------------------------------------------------------


class TestBridgeManagerSanitize:
    """Tests for BridgeManager._sanitize (lines 308-316)."""

    def test_sanitize_checksums_and_converts_amount(self) -> None:
        """_sanitize() checksum-addresses all fields and converts amount to int (lines 308-316)."""
        manager = _make_bridge_manager()
        addr_a = "0x" + "a" * 40
        addr_b = "0x" + "b" * 40
        addr_c = "0x" + "c" * 40
        addr_d = "0x" + "d" * 40
        params: t.List[t.Dict] = [
            {
                "from": {"chain": "gnosis", "address": addr_a, "token": addr_b},
                "to": {
                    "chain": "base",
                    "address": addr_c,
                    "token": addr_d,
                    "amount": "1000",
                },
            }
        ]
        manager._sanitize(params)  # pylint: disable=protected-access
        assert params[0]["to"]["amount"] == 1000


# ---------------------------------------------------------------------------
# TestBridgeManagerQuoteBundle
# ---------------------------------------------------------------------------


class TestBridgeManagerQuoteBundle:
    """Tests for BridgeManager.quote_bundle (lines 466-469)."""

    def test_calls_provider_quote_and_updates_timestamp(self) -> None:
        """quote_bundle() calls each provider's quote() and updates bundle timestamp (lines 466-469)."""
        manager = _make_bridge_manager()

        mock_provider = MagicMock()
        manager._providers["relay-provider"] = (
            mock_provider  # pylint: disable=protected-access
        )

        req = _make_provider_request_real(provider_id="relay-provider")
        bundle = _make_real_bundle()
        bundle.provider_requests = [req]
        old_ts = bundle.timestamp

        with patch(
            "operate.bridge.bridge_manager.time.time", return_value=old_ts + 100.0
        ):
            manager.quote_bundle(bundle)

        mock_provider.quote.assert_called_once_with(req)
        assert bundle.timestamp == old_ts + 100


# ---------------------------------------------------------------------------
# TestBridgeManagerQuoteRequests
# ---------------------------------------------------------------------------


class TestBridgeManagerQuoteRequests:
    """Tests for BridgeManager.quote_requests and execute_request."""

    @staticmethod
    def _params() -> t.List[t.Dict]:
        return [
            {
                "from": {
                    "chain": "gnosis",
                    "address": "0x" + "a" * 40,
                    "token": "0x" + "0" * 40,
                },
                "to": {
                    "chain": "base",
                    "address": "0x" + "b" * 40,
                    "token": "0x" + "0" * 40,
                    "amount": 100,
                },
            }
        ]

    def test_quote_requests_quotes_a_new_bundle(self) -> None:
        """quote_requests creates one request per entry and quotes them."""
        manager = _make_bridge_manager()
        mock_provider = MagicMock()
        request = _make_provider_request_real()
        mock_provider.create_request.return_value = request
        manager._providers["relay-provider"] = (  # pylint: disable=protected-access
            mock_provider
        )

        with patch.object(manager, "_raise_if_invalid"):
            bundle = manager.quote_requests(self._params())

        assert bundle.provider_requests == [request]
        mock_provider.quote.assert_called_once_with(request)

    def test_quote_requests_validates_from_address(self) -> None:
        """quote_requests rejects a sender that is neither Master EOA nor Safe."""
        manager = _make_bridge_manager()
        wallet = MagicMock()
        wallet.address = "0x" + "c" * 40
        wallet.safes = {}
        manager.wallet_manager.load.return_value = wallet

        with pytest.raises(ValueError, match="does not match Master EOA"):
            manager.quote_requests(self._params())

    def test_execute_request_delegates_to_owning_provider(self) -> None:
        """execute_request runs the request through its own provider."""
        manager = _make_bridge_manager()
        mock_provider = MagicMock()
        manager._providers["relay-provider"] = (  # pylint: disable=protected-access
            mock_provider
        )
        request = _make_provider_request_real()

        manager.execute_request(request)

        mock_provider.execute.assert_called_once_with(request, None)
