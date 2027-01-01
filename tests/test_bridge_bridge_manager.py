# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024 Valory AG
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

"""Tests for bridge.bridge_manager module."""

import json
import time
import typing as t
from contextlib import contextmanager
from pathlib import Path
from platform import system
from unittest.mock import MagicMock, patch

import pytest
import requests
from deepdiff import DeepDiff

from operate.bridge.bridge_manager import (
    BridgeManager,
    MAYAN_EXCLUDED_CHAINS,
    MAYAN_PROVIDER_ID,
    ProviderRequestBundle,
    RELAY_PROVIDER_ID,
)
from operate.bridge.providers.mayan_provider import MAYAN_CHAIN_NAMES, MayanProvider
from operate.bridge.providers.native_bridge_provider import (
    BridgeContractAdaptor,
    NativeBridgeProvider,
    OmnibridgeContractAdaptor,
    OptimismContractAdaptor,
)
from operate.bridge.providers.provider import (
    MESSAGE_QUOTE_ZERO,
    Provider,
    ProviderRequest,
    ProviderRequestStatus,
    QuoteData,
)
from operate.bridge.providers.relay_provider import RelayProvider
from operate.cli import OperateApp
from operate.constants import ZERO_ADDRESS
from operate.ledger.profiles import OLAS, USDC
from operate.operate_types import Chain, ChainAmounts, LedgerType

from tests.conftest import CASSETTE_WALLET_MNEMONIC, skip_if_relay_rate_limited
from tests.constants import (
    OPERATE_TEST,
    RELAY_RATE_LIMITED_ERROR_CODE,
    RUNNING_IN_CI,
)

COINGECKO_PLATFORM_IDS = {
    "ethereum": "ethereum",
    "polygon": "polygon-pos",
    "arbitrum_one": "arbitrum-one",
    "optimism": "optimistic-ethereum",
    "binance": "binance-smart-chain",
    "avalanche": "avalanche",
    "fantom": "fantom",
    "base": "base",
    "mode": "mode",
    "gnosis": "xdai",
    "celo": "celo",
}

COINGECKO_NATIVE_IDS = {
    "ethereum": "ethereum",
    "polygon": "polygon-ecosystem-token",
    "arbitrum_one": "ethereum",
    "optimism": "ethereum",
    "binance": "binancecoin",
    "avalanche": "avalanche-2",
    "fantom": "fantom",
    "base": "ethereum",
    "mode": "ethereum",
    "gnosis": "xdai",
    "celo": "celo",
}


@contextmanager
def _skip_if_relay_rate_limited_during(
    bridge_manager: BridgeManager,
) -> t.Iterator[None]:
    """Skip the test if Relay rate-limits any quote in the block, even one a fallback replaced."""
    relay = bridge_manager._providers[RELAY_PROVIDER_ID]
    with patch.object(relay, "quote", wraps=relay.quote) as relay_quote:
        yield
    skip_if_relay_rate_limited(*(call.args[0] for call in relay_quote.call_args_list))


@pytest.mark.integration
class TestBridgeManager:
    """Tests for bridge.bridge_manager.BridgeManager class."""

    @staticmethod
    def _fetch_with_retry(
        url: str, params: dict, max_retries: int = 5, base_delay: float = 1.0
    ) -> t.Optional[requests.Response]:
        """Fetch URL with exponential backoff on rate limiting."""
        for attempt in range(max_retries):
            print(f"Fetching {url} (attempt {attempt + 1}/{max_retries})")
            r = requests.get(url, params=params, timeout=30)

            if r.status_code == 429:  # Rate limited
                if attempt < max_retries - 1:
                    delay = base_delay * (2**attempt)
                    print(f"Rate limited, retrying in {delay:.1f}s...")
                    time.sleep(delay)
                    continue
                return None

            if r.status_code != 200:
                return None

            return r

        return None

    @staticmethod
    def _get_token_price_usd(
        chain: str, token_address: str, amount: t.Optional[int] = None
    ) -> t.Optional[float]:
        print(f"Calling _get_token_price_usd {chain=} {token_address=}")
        chain = chain.lower()

        if token_address in USDC.values():
            decimals = 6
            if amount is None:
                amount = 1000000
        else:
            decimals = 18
            if amount is None:
                amount = 1000000000000000000

        if token_address == ZERO_ADDRESS:
            coingecko_id = COINGECKO_NATIVE_IDS.get(chain)
            if not coingecko_id:
                return None
            url = "https://api.coingecko.com/api/v3/simple/price"
            params = {"ids": coingecko_id, "vs_currencies": "usd"}

            r = TestBridgeManager._fetch_with_retry(url, params)
            if r is None:
                return None

            data = r.json()
            print(data)
            price_usd = data.get(coingecko_id, {}).get("usd")
            if price_usd is None:
                return None
            return price_usd * amount / (10**decimals)

        platform_id = COINGECKO_PLATFORM_IDS.get(chain)
        if not platform_id:
            return None
        token_address = token_address.lower()
        url = f"https://api.coingecko.com/api/v3/simple/token_price/{platform_id}"
        params = {"contract_addresses": token_address, "vs_currencies": "usd"}

        r = TestBridgeManager._fetch_with_retry(url, params)
        if r is None:
            return None

        data = r.json()
        print(data)
        price_usd = data.get(token_address, {}).get("usd")
        if price_usd is None:
            return None
        return price_usd * amount / (10**decimals)

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Live RPC balance checks are unreliable from macOS/Windows CI runners.",
    )
    def test_bundle_zero(
        self,
        tmp_path: Path,
        password: str,
    ) -> None:
        """test_bundle"""

        operate = OperateApp(
            home=tmp_path / OPERATE_TEST,
        )
        operate.setup()
        operate.create_user_account(password=password)
        operate.password = password
        operate.wallet_manager.create(ledger_type=LedgerType.ETHEREUM)
        bridge_manager = operate.bridge_manager

        wallet_address = operate.wallet_manager.load(LedgerType.ETHEREUM).address
        params = [
            {
                "from": {
                    "chain": "gnosis",
                    "address": wallet_address,
                    "token": ZERO_ADDRESS,
                },
                "to": {
                    "chain": "base",
                    "address": wallet_address,
                    "token": ZERO_ADDRESS,
                    "amount": 0,
                },
            },
            {
                "from": {
                    "chain": "gnosis",
                    "address": wallet_address,
                    "token": OLAS[Chain.GNOSIS],
                },
                "to": {
                    "chain": "base",
                    "address": wallet_address,
                    "token": OLAS[Chain.BASE],
                    "amount": 0,
                },
            },
        ]

        timestamp1 = time.time()
        brr = bridge_manager.bridge_refill_requirements(
            requests_params=params, force_update=False
        )
        timestamp2 = time.time()
        expected_brr = {
            "id": brr["id"],
            "balances": {
                "gnosis": {wallet_address: {ZERO_ADDRESS: "0", OLAS[Chain.GNOSIS]: "0"}}
            },
            "bridge_refill_requirements": brr["bridge_refill_requirements"],
            "bridge_request_status": [
                {
                    "eta": 0,
                    "message": MESSAGE_QUOTE_ZERO,
                    "status": ProviderRequestStatus.QUOTE_DONE.value,
                },
                {
                    "eta": 0,
                    "message": MESSAGE_QUOTE_ZERO,
                    "status": ProviderRequestStatus.QUOTE_DONE.value,
                },
            ],
            "bridge_total_requirements": brr["bridge_total_requirements"],
            "expiration_timestamp": brr["expiration_timestamp"],
            "is_refill_required": False,
        }

        assert (
            brr["balances"]["gnosis"][wallet_address][ZERO_ADDRESS] == "0"
        ), "Wrong refill requirements."
        assert (
            brr["balances"]["gnosis"][wallet_address][OLAS[Chain.GNOSIS]] == "0"
        ), "Wrong refill requirements."
        assert (
            brr["bridge_refill_requirements"]["gnosis"][wallet_address][ZERO_ADDRESS]
            == "0"
        ), "Wrong refill requirements."
        assert (
            brr["bridge_refill_requirements"]["gnosis"][wallet_address][
                OLAS[Chain.GNOSIS]
            ]
            == "0"
        ), "Wrong refill requirements."
        assert not DeepDiff(
            brr["bridge_refill_requirements"], brr["bridge_total_requirements"]
        ), "Wrong refill requirements."
        assert brr["expiration_timestamp"] >= timestamp1, "Wrong refill requirements."
        assert (
            brr["expiration_timestamp"]
            <= timestamp2 + bridge_manager.bundle_validity_period
        ), "Wrong refill requirements."

        diff = DeepDiff(brr, expected_brr)
        if diff:
            print(diff)

        assert not diff, "Wrong refill requirements."

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Bridge API quote calls make live HTTP requests that are unreliable from macOS/Windows CI runners.",
    )
    def test_bundle_error(
        self,
        tmp_path: Path,
        password: str,
    ) -> None:
        """test_bundle"""

        operate = OperateApp(
            home=tmp_path / OPERATE_TEST,
        )
        operate.setup()
        operate.create_user_account(password=password)
        operate.password = password
        operate.wallet_manager.create(ledger_type=LedgerType.ETHEREUM)
        bridge_manager = operate.bridge_manager

        wallet_address = operate.wallet_manager.load(LedgerType.ETHEREUM).address
        params = [
            {
                "from": {
                    "chain": Chain.ETHEREUM.value,
                    "address": wallet_address,
                    "token": USDC[Chain.ETHEREUM],
                },
                "to": {
                    "chain": Chain.OPTIMISM.value,
                    "address": wallet_address,
                    "token": USDC[Chain.OPTIMISM],
                    "amount": int(10000 * 1e18),  # Large amount to trigger error
                },
            },
            {
                "from": {
                    "chain": Chain.GNOSIS.value,
                    "address": wallet_address,
                    "token": OLAS[Chain.GNOSIS],
                },
                "to": {
                    "chain": Chain.BASE.value,
                    "address": wallet_address,
                    "token": OLAS[Chain.BASE],
                    "amount": 0,
                },
            },
        ]

        timestamp1 = time.time()
        with _skip_if_relay_rate_limited_during(bridge_manager):
            brr = bridge_manager.bridge_refill_requirements(
                requests_params=params, force_update=False
            )
        timestamp2 = time.time()
        expected_brr = {
            "id": brr["id"],
            "balances": {
                "ethereum": {
                    wallet_address: {ZERO_ADDRESS: "0", USDC[Chain.ETHEREUM]: "0"}
                },
                "gnosis": {
                    wallet_address: {ZERO_ADDRESS: "0", OLAS[Chain.GNOSIS]: "0"}
                },
            },
            "bridge_refill_requirements": {
                "gnosis": {
                    wallet_address: {ZERO_ADDRESS: "0", OLAS[Chain.GNOSIS]: "0"}
                },
            },
            "bridge_request_status": [
                {
                    "eta": None,
                    "message": brr["bridge_request_status"][0]["message"],
                    "status": ProviderRequestStatus.QUOTE_FAILED.value,
                },
                {
                    "eta": 0,
                    "message": MESSAGE_QUOTE_ZERO,
                    "status": ProviderRequestStatus.QUOTE_DONE.value,
                },
            ],
            "bridge_total_requirements": brr["bridge_total_requirements"],
            "expiration_timestamp": brr["expiration_timestamp"],
            "is_refill_required": False,
        }

        assert (
            brr["balances"]["gnosis"][wallet_address][ZERO_ADDRESS] == "0"
        ), "Wrong refill requirements."
        assert (
            brr["balances"]["gnosis"][wallet_address][OLAS[Chain.GNOSIS]] == "0"
        ), "Wrong refill requirements."
        assert (
            brr["bridge_refill_requirements"]["gnosis"][wallet_address][ZERO_ADDRESS]
            == "0"
        ), "Wrong refill requirements."
        assert (
            brr["bridge_refill_requirements"]["gnosis"][wallet_address][
                OLAS[Chain.GNOSIS]
            ]
            == "0"
        ), "Wrong refill requirements."
        assert not DeepDiff(
            brr["bridge_refill_requirements"], brr["bridge_total_requirements"]
        ), "Wrong refill requirements."
        assert brr["expiration_timestamp"] >= timestamp1, "Wrong refill requirements."
        assert (
            brr["expiration_timestamp"]
            <= timestamp2 + bridge_manager.bundle_validity_period
        ), "Wrong refill requirements."

        diff = DeepDiff(brr, expected_brr)
        if diff:
            print(diff)

        assert not diff, "Wrong refill requirements."

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Bridge API quote calls make live HTTP requests that are unreliable from macOS/Windows CI runners.",
    )
    def test_bundle_quote(
        self,
        tmp_path: Path,
        password: str,
    ) -> None:
        """test_bundle"""

        operate = OperateApp(
            home=tmp_path / OPERATE_TEST,
        )
        operate.setup()
        operate.create_user_account(password=password)
        operate.password = password
        operate.wallet_manager.create(ledger_type=LedgerType.ETHEREUM)
        bridge_manager = operate.bridge_manager

        wallet_address = operate.wallet_manager.load(LedgerType.ETHEREUM).address
        params = [
            {
                "from": {
                    "chain": "ethereum",
                    "address": wallet_address,
                    "token": ZERO_ADDRESS,
                },
                "to": {
                    "chain": "base",
                    "address": wallet_address,
                    "token": ZERO_ADDRESS,
                    "amount": 1_000_000_000_000_000,
                },
            },
            {
                "from": {
                    "chain": "ethereum",
                    "address": wallet_address,
                    "token": OLAS[Chain.ETHEREUM],
                },
                "to": {
                    "chain": "base",
                    "address": wallet_address,
                    "token": OLAS[Chain.BASE],
                    "amount": 1_000_000_000_000_000_000,
                },
            },
        ]

        bundle = bridge_manager.data.last_requested_bundle
        assert bundle is None, "Unexpected bundle."
        timestamp1 = time.time()
        with _skip_if_relay_rate_limited_during(bridge_manager):
            brr = bridge_manager.bridge_refill_requirements(
                requests_params=params, force_update=False
            )
        timestamp2 = time.time()

        bundle = bridge_manager.data.last_requested_bundle
        assert bundle is not None, "Unexpected bundle."

        request = bundle.provider_requests[0]
        bridge = bridge_manager._providers[request.provider_id]
        assert len(bridge._get_txs(request)) == 1, "Wrong number of transactions."

        request = bundle.provider_requests[1]
        bridge = bridge_manager._providers[request.provider_id]
        assert len(bridge._get_txs(request)) == 2, "Wrong number of transactions."

        expected_brr = {
            "id": brr["id"],
            "balances": {
                "ethereum": {
                    wallet_address: {ZERO_ADDRESS: "0", OLAS[Chain.ETHEREUM]: "0"}
                }
            },
            "bridge_refill_requirements": brr["bridge_refill_requirements"],
            "bridge_request_status": [
                {
                    "eta": brr["bridge_request_status"][0]["eta"],
                    "message": None,
                    "status": ProviderRequestStatus.QUOTE_DONE.value,
                },
                {
                    "eta": brr["bridge_request_status"][1]["eta"],
                    "message": None,
                    "status": ProviderRequestStatus.QUOTE_DONE.value,
                },
            ],
            "bridge_total_requirements": brr["bridge_total_requirements"],
            "expiration_timestamp": brr["expiration_timestamp"],
            "is_refill_required": True,
        }

        assert (
            brr["balances"]["ethereum"][wallet_address][ZERO_ADDRESS] == "0"
        ), "Wrong refill requirements."
        assert (
            brr["balances"]["ethereum"][wallet_address][OLAS[Chain.ETHEREUM]] == "0"
        ), "Wrong refill requirements."
        assert (
            int(
                brr["bridge_refill_requirements"]["ethereum"][wallet_address][
                    ZERO_ADDRESS
                ]
            )
            > 0
        ), "Wrong refill requirements."
        assert (
            int(
                brr["bridge_refill_requirements"]["ethereum"][wallet_address][
                    OLAS[Chain.ETHEREUM]
                ]
            )
            > 0
        ), "Wrong refill requirements."
        assert not DeepDiff(
            brr["bridge_refill_requirements"], brr["bridge_total_requirements"]
        ), "Wrong refill requirements."
        assert brr["expiration_timestamp"] >= timestamp1, "Wrong refill requirements."
        assert (
            brr["expiration_timestamp"]
            <= timestamp2 + bridge_manager.bundle_validity_period
        ), "Wrong refill requirements."

        diff = DeepDiff(brr, expected_brr)
        if diff:
            print(diff)

        assert not diff, "Wrong refill requirements."

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Live on-chain RPC calls via Web3.HTTPProvider bypass VCR cassette interception on macOS/Windows CI runners.",
    )
    # The quote check and the requirements build the same transactions.
    @pytest.mark.vcr(allow_playback_repeats=True)
    @pytest.mark.parametrize(
        ("to_chain_enum", "expected_provider_cls", "expected_contract_adaptor_cls"),
        [
            (Chain.ARBITRUM_ONE, RelayProvider, None),
            (Chain.BASE, NativeBridgeProvider, OptimismContractAdaptor),
            (Chain.CELO, RelayProvider, None),
            (Chain.GNOSIS, RelayProvider, None),
            (Chain.MODE, NativeBridgeProvider, OptimismContractAdaptor),
            (Chain.OPTIMISM, NativeBridgeProvider, OptimismContractAdaptor),
            (Chain.POLYGON, RelayProvider, None),
        ],
    )
    def test_correct_providers_native(
        self,
        tmp_path: Path,
        password: str,
        to_chain_enum: Chain,
        expected_provider_cls: t.Type[Provider],
        expected_contract_adaptor_cls: type[BridgeContractAdaptor],
    ) -> None:
        """test_correct_providers_bridge_native"""
        self._main_test_correct_providers(
            tmp_path=tmp_path,
            password=password,
            from_chain=Chain.ETHEREUM.value,
            from_token=ZERO_ADDRESS,
            to_chain=to_chain_enum.value,
            to_token=ZERO_ADDRESS,
            expected_provider_cls=expected_provider_cls,
            expected_contract_adaptor_cls=expected_contract_adaptor_cls,
            margin=0.2,
        )

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Bridge API quote calls make live HTTP requests that are unreliable from macOS/Windows CI runners.",
    )
    @pytest.mark.parametrize(
        "to_chain_enum",
        [
            Chain.ARBITRUM_ONE,
            Chain.BASE,
            Chain.CELO,
            Chain.GNOSIS,
            pytest.param(
                Chain.MODE, marks=pytest.mark.xfail(reason="MODE chain unstable")
            ),
            Chain.OPTIMISM,
            pytest.param(
                Chain.POLYGON,
                marks=pytest.mark.xfail(reason="POLYGON slippage is too high"),
            ),
        ],
    )
    @pytest.mark.parametrize("token_dict", [OLAS, USDC])
    def test_correct_providers_token_bridge(
        self,
        tmp_path: Path,
        password: str,
        to_chain_enum: Chain,
        token_dict: t.Dict,
    ) -> None:
        """test_correct_providers_bridge_token"""
        expected_provider_cls: type[Provider] = NativeBridgeProvider
        expected_contract_adaptor_cls: t.Optional[t.Type[BridgeContractAdaptor]] = (
            OptimismContractAdaptor
        )

        if to_chain_enum in [
            Chain.ARBITRUM_ONE,
            Chain.CELO,
            Chain.POLYGON,
        ]:  # Superbridge reports Relay instead of native bridge for CELO
            expected_provider_cls = RelayProvider
            expected_contract_adaptor_cls = None
        elif to_chain_enum == Chain.BASE and token_dict == USDC:
            expected_provider_cls = RelayProvider
            expected_contract_adaptor_cls = None
        elif to_chain_enum == Chain.GNOSIS:
            expected_provider_cls = NativeBridgeProvider
            expected_contract_adaptor_cls = OmnibridgeContractAdaptor
        elif to_chain_enum == Chain.OPTIMISM and token_dict == USDC:
            expected_provider_cls = RelayProvider
            expected_contract_adaptor_cls = None

        self._main_test_correct_providers(
            tmp_path=tmp_path,
            password=password,
            from_chain=Chain.ETHEREUM.value,
            from_token=token_dict[Chain.ETHEREUM],
            to_chain=to_chain_enum.value,
            to_token=token_dict[to_chain_enum],
            expected_provider_cls=expected_provider_cls,
            expected_contract_adaptor_cls=expected_contract_adaptor_cls,
            margin=0.3,
        )

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Bridge API quote calls make live HTTP requests that are unreliable from macOS/Windows CI runners.",
    )
    @pytest.mark.parametrize(
        "to_chain_enum",
        [
            Chain.ARBITRUM_ONE,
            Chain.BASE,
            Chain.CELO,
            Chain.GNOSIS,
            pytest.param(
                Chain.MODE, marks=pytest.mark.xfail(reason="MODE chain unstable")
            ),
            Chain.OPTIMISM,
            pytest.param(
                Chain.POLYGON,
                marks=pytest.mark.xfail(reason="POLYGON slippage is too high"),
            ),
        ],
    )
    @pytest.mark.parametrize("token_dict", [USDC, OLAS])
    def test_correct_providers_token_swap(
        self,
        tmp_path: Path,
        password: str,
        to_chain_enum: Chain,
        token_dict: t.Dict,
    ) -> None:
        """test_correct_providers_swap_token"""
        self._main_test_correct_providers(
            tmp_path=tmp_path,
            password=password,
            from_chain=Chain.ETHEREUM.value,
            from_token=ZERO_ADDRESS,
            to_chain=to_chain_enum.value,
            to_token=token_dict[to_chain_enum],
            expected_provider_cls=RelayProvider,
            expected_contract_adaptor_cls=None,
            margin=0.2,
        )

    @pytest.mark.flaky(reruns=3, reruns_delay=30)
    @pytest.mark.skipif(
        RUNNING_IN_CI and system() != "Linux",
        reason="Bridge API quote calls make live HTTP requests that are unreliable from macOS/Windows CI runners.",
    )
    @pytest.mark.parametrize(
        "from_chain_enum",
        [
            Chain.ARBITRUM_ONE,
            Chain.BASE,
            Chain.OPTIMISM,
        ],
    )
    @pytest.mark.parametrize("token_dict", [USDC, OLAS])
    def test_correct_providers_token_swap_celo(
        self,
        tmp_path: Path,
        password: str,
        from_chain_enum: Chain,
        token_dict: t.Dict,
    ) -> None:
        """test_correct_providers_swap_token"""
        self._main_test_correct_providers(
            tmp_path=tmp_path,
            password=password,
            from_chain=from_chain_enum.value,
            from_token=ZERO_ADDRESS,
            to_chain=Chain.CELO.value,
            to_token=token_dict[Chain.CELO],
            expected_provider_cls=RelayProvider,
            expected_contract_adaptor_cls=None,
        )

    def _main_test_correct_providers(
        self,
        tmp_path: Path,
        password: str,
        from_chain: str,
        from_token: str,
        to_chain: str,
        to_token: str,
        expected_provider_cls: t.Type[Provider],
        expected_contract_adaptor_cls: t.Optional[t.Type[BridgeContractAdaptor]],
        check_price: bool = True,
        margin: float = 0.17,
    ) -> None:
        """_main_test_correct_providers"""
        operate = OperateApp(
            home=tmp_path / OPERATE_TEST,
        )
        operate.setup()
        operate.create_user_account(password=password)
        operate.password = password
        operate.wallet_manager.import_from_mnemonic(
            LedgerType.ETHEREUM, CASSETTE_WALLET_MNEMONIC
        )
        bridge_manager = operate.bridge_manager

        wallet_address = operate.wallet_manager.load(LedgerType.ETHEREUM).address

        amount_unit = 50
        if to_token in USDC.values():
            to_decimals = 6
        else:
            to_decimals = 18

        if from_token in USDC.values():
            from_decimals = 6
        else:
            from_decimals = 18

        params = [
            {
                "from": {
                    "chain": from_chain,
                    "address": wallet_address,
                    "token": from_token,
                },
                "to": {
                    "chain": to_chain,
                    "address": wallet_address,
                    "token": to_token,
                    "amount": amount_unit * (10**to_decimals),
                },
            },
        ]

        bundle = bridge_manager.data.last_requested_bundle
        assert bundle is None, "Wrong bundle."
        with _skip_if_relay_rate_limited_during(bridge_manager):
            refill_requirements = bridge_manager.bridge_refill_requirements(
                requests_params=params, force_update=False
            )

        for request_status in refill_requirements["bridge_request_status"]:
            if request_status["message"] == "no routes found":
                pytest.skip("Provider has no route for this pair.")
            message = (request_status.get("message") or "").lower()
            if "liquidity" in message:
                pytest.skip(
                    f"External provider liquidity insufficient: {request_status['message']}"
                )
            if "swap impact is too high" in message:
                # Relay rejects the quote when current market depth on the
                # target chain produces an unworkable price impact (the
                # SWAP_IMPACT_TOO_HIGH error). It's a real liquidity
                # condition, not a code regression — skip until depth
                # recovers, the same way we skip "liquidity" above.
                pytest.skip(
                    f"External provider swap impact too high: {request_status['message']}"
                )

            assert (
                request_status["status"] == ProviderRequestStatus.QUOTE_DONE
            ), f"Wrong bundle for params\n{params}"

        bundle = bridge_manager.data.last_requested_bundle
        assert bundle is not None, "Wrong bundle."
        assert len(bundle.provider_requests) == 1, "Wrong bundle."
        request = bundle.provider_requests[0]
        bridge = bridge_manager._providers[request.provider_id]

        if expected_provider_cls is RelayProvider and isinstance(bridge, MayanProvider):
            pytest.skip("Relay had no route, so the Mayan fallback answered.")

        assert isinstance(
            bridge, expected_provider_cls
        ), f"Expected provider {expected_provider_cls}, got {type(bridge)}"

        if isinstance(bridge, NativeBridgeProvider):
            assert expected_contract_adaptor_cls is not None, "Wrong contract adaptor."
            assert isinstance(
                bridge.bridge_contract_adaptor, expected_contract_adaptor_cls
            ), f"Expected adaptor {expected_contract_adaptor_cls}, got {type(bridge.bridge_contract_adaptor)}"

        if check_price:
            to_price_usd = self._get_token_price_usd(to_chain, to_token)
            from_price_usd = self._get_token_price_usd(from_chain, from_token)
            print(f"{to_price_usd=}")
            print(f"{from_price_usd=}")

            if to_price_usd is None or from_price_usd is None:
                pytest.skip("Token price could not be retrieved; skipping price check.")
                return

            refill_amount = refill_requirements["bridge_total_requirements"][
                from_chain
            ][wallet_address][from_token]

            print(f"{refill_amount=}")

            quoted_from_cost_usd = (
                int(refill_amount) * from_price_usd / (10**from_decimals)
            )
            expected_to_cost_usd = amount_unit * to_price_usd
            print(f"Expected cost on {to_chain}: {expected_to_cost_usd}")
            print(f"Quoted cost on {from_chain}: {quoted_from_cost_usd}")

            overpaid_usd = max(quoted_from_cost_usd - expected_to_cost_usd, 0)
            overpaid_percent = (overpaid_usd / expected_to_cost_usd) * 100
            print(
                f"Overpaid {overpaid_usd:.2f} USD ({overpaid_percent:.2f}% < {margin * 100:.2f}%)"
            )

            assert quoted_from_cost_usd <= expected_to_cost_usd * (
                1.0 + margin
            ), f"Quoted cost exceeds {margin * 100:.2f}% margin"


# ---------------------------------------------------------------------------
# Unit tests — no network, no RPC, no OperateApp
# ---------------------------------------------------------------------------

_ADDR = "0x" + "a" * 40
_ERC20 = "0x" + "c" * 40


def _make_bare_manager(
    native_providers: t.Optional[t.Dict[str, t.Any]] = None,
) -> t.Any:
    """Return a BridgeManager with mocked internals (no filesystem / wallet)."""
    mgr = object.__new__(BridgeManager)
    mgr.logger = MagicMock()
    mgr._native_bridge_providers = native_providers or {}
    mgr._providers = dict(mgr._native_bridge_providers)
    mgr._providers[RELAY_PROVIDER_ID] = MagicMock(
        provider_id=RELAY_PROVIDER_ID,
        spec=RelayProvider,
    )
    mgr._providers[MAYAN_PROVIDER_ID] = MagicMock(
        provider_id=MAYAN_PROVIDER_ID,
    )
    for provider in mgr._providers.values():
        t.cast(MagicMock, provider).fail_unseen.return_value = False
    return mgr


def _route_params(
    from_chain: str = "ethereum",
    to_chain: str = "base",
    from_token: str = ZERO_ADDRESS,
    to_token: str = ZERO_ADDRESS,
    amount: int = 1_000_000,
) -> t.Dict:
    return {
        "from": {"chain": from_chain, "address": _ADDR, "token": from_token},
        "to": {
            "chain": to_chain,
            "address": _ADDR,
            "token": to_token,
            "amount": amount,
        },
    }


def _make_provider_request(
    provider_id: str = RELAY_PROVIDER_ID,
    status: ProviderRequestStatus = ProviderRequestStatus.CREATED,
    fallback_provider_ids: t.Optional[t.List[str]] = None,
) -> ProviderRequest:
    return ProviderRequest(
        id="r-unit-test",
        params=_route_params(),
        provider_id=provider_id,
        status=status,
        quote_data=None,
        execution_data=None,
        fallback_provider_ids=fallback_provider_ids,
    )


class TestBuildProviderChain:
    """Unit tests for BridgeManager._build_provider_chain()."""

    def test_relay_primary_non_gnosis_appends_mayan(self) -> None:
        """Non-Gnosis, no native bridge → [relay, mayan]."""
        mgr = _make_bare_manager()
        chain = mgr._build_provider_chain(_route_params(to_chain="base"))
        assert chain == [RELAY_PROVIDER_ID, MAYAN_PROVIDER_ID]

    def test_native_bridge_non_gnosis_appends_relay_and_mayan(self) -> None:
        """Native bridge available, non-Gnosis → [native, relay, mayan]."""
        native = MagicMock()
        native.provider_id = "native-ethereum-to-base"
        native.can_handle_request.return_value = True
        mgr = _make_bare_manager({"native-ethereum-to-base": native})
        chain = mgr._build_provider_chain(_route_params(to_chain="base"))
        assert chain == [
            "native-ethereum-to-base",
            RELAY_PROVIDER_ID,
            MAYAN_PROVIDER_ID,
        ]

    def test_gnosis_destination_excludes_mayan(self) -> None:
        """To-Gnosis (token route, not in PREFERRED_ROUTES) → no Mayan."""
        mgr = _make_bare_manager()
        params = _route_params(to_chain="gnosis", from_token=_ERC20, to_token=_ERC20)
        chain = mgr._build_provider_chain(params)
        assert RELAY_PROVIDER_ID in chain
        assert MAYAN_PROVIDER_ID not in chain

    def test_preferred_route_returns_single_provider(self) -> None:
        """PREFERRED_ROUTES match → single provider, no Mayan appended."""
        mgr = _make_bare_manager()
        # (Ethereum, ZERO, Gnosis, ZERO) is in PREFERRED_ROUTES
        params = _route_params(to_chain="gnosis")
        chain = mgr._build_provider_chain(params)
        assert chain == [RELAY_PROVIDER_ID]

    def test_mayan_excluded_chains(self) -> None:
        """MAYAN_EXCLUDED_CHAINS is every chain missing from Mayan's chain map."""
        assert MAYAN_EXCLUDED_CHAINS == {
            chain.value for chain in Chain if chain.value not in MAYAN_CHAIN_NAMES
        }
        for name in ("gnosis", "celo", "mode", "robinhood"):
            assert name in MAYAN_EXCLUDED_CHAINS
        assert MAYAN_EXCLUDED_CHAINS.isdisjoint(MAYAN_CHAIN_NAMES)

    def test_exact_input_has_no_mayan_fallback(self) -> None:
        """Exact-input requests get no Mayan fallback."""
        mgr = _make_bare_manager()
        params = _route_params(to_chain="base")
        params["from"]["amount"] = 5

        chain = mgr._build_provider_chain(params)

        assert chain == [RELAY_PROVIDER_ID]

    def test_sanitize_normalises_from_amount(self) -> None:
        """An optional from.amount becomes an int like to.amount."""
        mgr = _make_bare_manager()
        params = _route_params()
        params["from"]["amount"] = "5"
        plain = _route_params()

        mgr._sanitize([params, plain])

        assert params["from"]["amount"] == 5
        assert "amount" not in plain["from"]

    def test_robinhood_destination_has_no_mayan_fallback(self) -> None:
        """A Robinhood destination routes through Relay only."""
        mgr = _make_bare_manager()
        chain = mgr._build_provider_chain(_route_params(to_chain="robinhood"))
        assert chain == [RELAY_PROVIDER_ID]

    def test_robinhood_origin_has_no_mayan_fallback(self) -> None:
        """A Robinhood source routes through Relay only."""
        mgr = _make_bare_manager()
        params = _route_params(from_chain="robinhood", to_chain="base")
        assert mgr._build_provider_chain(params) == [RELAY_PROVIDER_ID]


class TestQuoteBundleFallback:
    """Unit tests for fallback rotation in BridgeManager.quote_bundle()."""

    def test_primary_fails_fallback_succeeds(self) -> None:
        """Primary QUOTE_FAILED → Mayan fallback succeeds, replaces request."""
        mgr = _make_bare_manager()

        # Primary relay provider fails
        def relay_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_FAILED

        relay_mock = mgr._providers[RELAY_PROVIDER_ID]
        relay_mock.quote.side_effect = relay_quote

        # Mayan fallback succeeds
        fallback_request = _make_provider_request(
            provider_id=MAYAN_PROVIDER_ID,
            status=ProviderRequestStatus.CREATED,
        )

        def mayan_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_DONE
            req.quote_data = QuoteData(
                eta=60,
                elapsed_time=0.1,
                message=None,
                timestamp=int(time.time()),
                provider_data={},
            )

        mayan_mock = mgr._providers[MAYAN_PROVIDER_ID]
        mayan_mock.create_request.return_value = fallback_request
        mayan_mock.quote.side_effect = mayan_quote

        primary = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            fallback_provider_ids=[MAYAN_PROVIDER_ID],
        )
        bundle = ProviderRequestBundle(
            id="rb-test",
            requests_params=[_route_params()],
            provider_requests=[primary],
            timestamp=int(time.time()),
        )

        mgr.quote_bundle(bundle)

        assert bundle.provider_requests[0].provider_id == MAYAN_PROVIDER_ID
        assert bundle.provider_requests[0].status == ProviderRequestStatus.QUOTE_DONE

    def test_relay_rate_limit_replaced_by_fallback_still_skips(self) -> None:
        """A Relay ``RATE_LIMITED`` quote skips the live test even after Mayan answers."""
        mgr = _make_bare_manager()

        def relay_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_FAILED
            req.quote_data = QuoteData(
                eta=None,
                elapsed_time=0.1,
                message="You reached the rate limit for quotes without an API key.",
                timestamp=int(time.time()),
                provider_data={
                    "response": {"errorCode": RELAY_RATE_LIMITED_ERROR_CODE}
                },
            )

        mgr._providers[RELAY_PROVIDER_ID].quote.side_effect = relay_quote

        def mayan_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_DONE

        mayan_mock = mgr._providers[MAYAN_PROVIDER_ID]
        mayan_mock.create_request.return_value = _make_provider_request(
            provider_id=MAYAN_PROVIDER_ID,
            status=ProviderRequestStatus.CREATED,
        )
        mayan_mock.quote.side_effect = mayan_quote
        bundle = ProviderRequestBundle(
            id="rb-test",
            requests_params=[_route_params()],
            provider_requests=[
                _make_provider_request(
                    provider_id=RELAY_PROVIDER_ID,
                    fallback_provider_ids=[MAYAN_PROVIDER_ID],
                )
            ],
            timestamp=int(time.time()),
        )

        def quote_while_watching_relay() -> None:
            with _skip_if_relay_rate_limited_during(mgr):
                mgr.quote_bundle(bundle)

        with pytest.raises(pytest.skip.Exception):
            quote_while_watching_relay()
        assert bundle.provider_requests[0].provider_id == MAYAN_PROVIDER_ID

    def test_all_fallbacks_fail(self) -> None:
        """Primary and all fallbacks fail → final status is QUOTE_FAILED."""
        mgr = _make_bare_manager()

        def always_fail(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_FAILED

        relay_mock = mgr._providers[RELAY_PROVIDER_ID]
        relay_mock.quote.side_effect = always_fail

        mayan_mock = mgr._providers[MAYAN_PROVIDER_ID]
        mayan_mock.create_request.return_value = _make_provider_request(
            provider_id=MAYAN_PROVIDER_ID,
        )
        mayan_mock.quote.side_effect = always_fail

        primary = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            fallback_provider_ids=[MAYAN_PROVIDER_ID],
        )
        bundle = ProviderRequestBundle(
            id="rb-test",
            requests_params=[_route_params()],
            provider_requests=[primary],
            timestamp=int(time.time()),
        )

        mgr.quote_bundle(bundle)

        assert bundle.provider_requests[0].status == ProviderRequestStatus.QUOTE_FAILED

    def test_no_fallbacks_primary_fails(self) -> None:
        """Primary fails, no fallback_provider_ids → stays QUOTE_FAILED."""
        mgr = _make_bare_manager()

        def fail_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_FAILED

        relay_mock = mgr._providers[RELAY_PROVIDER_ID]
        relay_mock.quote.side_effect = fail_quote

        primary = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID, fallback_provider_ids=None
        )
        bundle = ProviderRequestBundle(
            id="rb-test",
            requests_params=[_route_params()],
            provider_requests=[primary],
            timestamp=int(time.time()),
        )

        mgr.quote_bundle(bundle)

        assert bundle.provider_requests[0].status == ProviderRequestStatus.QUOTE_FAILED
        assert bundle.provider_requests[0].provider_id == RELAY_PROVIDER_ID

    def test_primary_succeeds_no_fallback_tried(self) -> None:
        """Primary succeeds → fallback providers never called."""
        mgr = _make_bare_manager()

        def succeed_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_DONE
            req.quote_data = QuoteData(
                eta=60,
                elapsed_time=0.1,
                message=None,
                timestamp=int(time.time()),
                provider_data={},
            )

        relay_mock = mgr._providers[RELAY_PROVIDER_ID]
        relay_mock.quote.side_effect = succeed_quote

        primary = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            fallback_provider_ids=[MAYAN_PROVIDER_ID],
        )
        bundle = ProviderRequestBundle(
            id="rb-test",
            requests_params=[_route_params()],
            provider_requests=[primary],
            timestamp=int(time.time()),
        )

        mgr.quote_bundle(bundle)

        assert bundle.provider_requests[0].status == ProviderRequestStatus.QUOTE_DONE
        assert bundle.provider_requests[0].provider_id == RELAY_PROVIDER_ID
        mgr._providers[MAYAN_PROVIDER_ID].create_request.assert_not_called()


class TestBuildProviderChainSameChain:
    """Unit tests for same-chain handling in _build_provider_chain."""

    def test_same_chain_includes_mayan(self) -> None:
        """Same from_chain and to_chain (non-Gnosis) → Mayan appended as fallback."""
        mgr = _make_bare_manager()
        params = _route_params(from_chain="polygon", to_chain="polygon")
        chain = mgr._build_provider_chain(params)
        assert RELAY_PROVIDER_ID in chain
        assert MAYAN_PROVIDER_ID in chain

    def test_cross_chain_includes_mayan(self) -> None:
        """Different from_chain and to_chain (non-Gnosis) → Mayan appended."""
        mgr = _make_bare_manager()
        params = _route_params(from_chain="ethereum", to_chain="polygon")
        chain = mgr._build_provider_chain(params)
        assert MAYAN_PROVIDER_ID in chain

    def test_same_chain_gnosis_excludes_mayan(self) -> None:
        """Same-chain Gnosis → Mayan still excluded."""
        mgr = _make_bare_manager()
        params = _route_params(
            from_chain="gnosis",
            to_chain="gnosis",
            from_token=_ERC20,
            to_token=_ERC20,
        )
        chain = mgr._build_provider_chain(params)
        assert MAYAN_PROVIDER_ID not in chain


class TestQuoteBundleFallbackMultiRequest:
    """Tests for multi-request bundle with mixed fallback outcomes."""

    def test_mixed_outcomes_multi_request_bundle(self) -> None:
        """Bundle with req[0] primary-success and req[1] needing fallback."""
        mgr = _make_bare_manager()

        call_count = {"relay": 0}

        def relay_quote_alternating(req: ProviderRequest, **_: t.Any) -> None:
            call_count["relay"] += 1
            if call_count["relay"] == 1:
                # req[0] succeeds
                req.status = ProviderRequestStatus.QUOTE_DONE
                req.quote_data = QuoteData(
                    eta=60,
                    elapsed_time=0.1,
                    message=None,
                    timestamp=int(time.time()),
                    provider_data={},
                )
            else:
                # req[1] fails
                req.status = ProviderRequestStatus.QUOTE_FAILED

        relay_mock = mgr._providers[RELAY_PROVIDER_ID]
        relay_mock.quote.side_effect = relay_quote_alternating

        # Mayan fallback succeeds for req[1]
        fallback_request = _make_provider_request(
            provider_id=MAYAN_PROVIDER_ID,
            status=ProviderRequestStatus.CREATED,
        )

        def mayan_quote(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_DONE
            req.quote_data = QuoteData(
                eta=90,
                elapsed_time=0.2,
                message=None,
                timestamp=int(time.time()),
                provider_data={},
            )

        mayan_mock = mgr._providers[MAYAN_PROVIDER_ID]
        mayan_mock.create_request.return_value = fallback_request
        mayan_mock.quote.side_effect = mayan_quote

        req0 = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            fallback_provider_ids=[MAYAN_PROVIDER_ID],
        )
        req1 = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            fallback_provider_ids=[MAYAN_PROVIDER_ID],
        )
        bundle = ProviderRequestBundle(
            id="rb-multi-test",
            requests_params=[_route_params(), _route_params()],
            provider_requests=[req0, req1],
            timestamp=int(time.time()),
        )

        mgr.quote_bundle(bundle)

        # req[0] should remain with primary provider (relay succeeded)
        assert bundle.provider_requests[0].provider_id == RELAY_PROVIDER_ID
        assert bundle.provider_requests[0].status == ProviderRequestStatus.QUOTE_DONE
        # req[1] should rotate to fallback (mayan)
        assert bundle.provider_requests[1].provider_id == MAYAN_PROVIDER_ID
        assert bundle.provider_requests[1].status == ProviderRequestStatus.QUOTE_DONE

    def test_three_deep_fallback_chain(self) -> None:
        """Primary fails, first fallback fails, second fallback succeeds."""
        mgr = _make_bare_manager()

        # Add a third mock provider for the 3-deep chain
        native_mock = MagicMock()
        native_mock.provider_id = "native-ethereum-to-base"
        native_mock.fail_unseen.return_value = False
        mgr._providers["native-ethereum-to-base"] = native_mock

        def always_fail(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_FAILED

        def mayan_succeed(req: ProviderRequest, **_: t.Any) -> None:
            req.status = ProviderRequestStatus.QUOTE_DONE
            req.quote_data = QuoteData(
                eta=120,
                elapsed_time=0.3,
                message=None,
                timestamp=int(time.time()),
                provider_data={},
            )

        # Native fails
        native_mock.quote.side_effect = always_fail
        # Relay fails
        relay_mock = mgr._providers[RELAY_PROVIDER_ID]
        relay_mock.quote.side_effect = always_fail
        relay_fail_req = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID, status=ProviderRequestStatus.CREATED
        )
        relay_mock.create_request.return_value = relay_fail_req
        # Mayan succeeds
        mayan_mock = mgr._providers[MAYAN_PROVIDER_ID]
        mayan_succeed_req = _make_provider_request(
            provider_id=MAYAN_PROVIDER_ID, status=ProviderRequestStatus.CREATED
        )
        mayan_mock.create_request.return_value = mayan_succeed_req
        mayan_mock.quote.side_effect = mayan_succeed

        primary = _make_provider_request(
            provider_id="native-ethereum-to-base",
            fallback_provider_ids=[RELAY_PROVIDER_ID, MAYAN_PROVIDER_ID],
        )
        bundle = ProviderRequestBundle(
            id="rb-3deep-test",
            requests_params=[_route_params()],
            provider_requests=[primary],
            timestamp=int(time.time()),
        )

        mgr.quote_bundle(bundle)

        assert bundle.provider_requests[0].provider_id == MAYAN_PROVIDER_ID
        assert bundle.provider_requests[0].status == ProviderRequestStatus.QUOTE_DONE


class TestBridgeTotalRequirementsQuoteFailedSkip:
    """Unit test for bridge_total_requirements skipping QUOTE_FAILED requests."""

    def test_quote_failed_not_included_in_requirements(self) -> None:
        """QUOTE_FAILED request's token does NOT appear in total requirements."""
        mgr = _make_bare_manager()

        # Mock requirements: relay provider returns some requirements
        relay_mock = mgr._providers[RELAY_PROVIDER_ID]

        relay_mock.requirements.return_value = ChainAmounts(
            {"ethereum": {_ADDR: {ZERO_ADDRESS: 1000}}}
        )

        # One failed request, one successful request
        failed_req = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            status=ProviderRequestStatus.QUOTE_FAILED,
        )
        success_req = _make_provider_request(
            provider_id=RELAY_PROVIDER_ID,
            status=ProviderRequestStatus.QUOTE_DONE,
        )

        bundle = ProviderRequestBundle(
            id="rb-totals-test",
            requests_params=[_route_params(), _route_params()],
            provider_requests=[failed_req, success_req],
            timestamp=int(time.time()),
        )

        result = mgr.bridge_total_requirements(bundle)

        # Only one call to requirements (the success_req) — failed is skipped
        relay_mock.requirements.assert_called_once_with(success_req)
        # The result should contain the successful request's amounts
        assert result == {"ethereum": {_ADDR: {ZERO_ADDRESS: 1000}}}


class TestProviderRequestBackCompat:
    """Ensure old bundles without fallback_provider_ids deserialise safely."""

    def test_provider_request_without_fallback_field(self) -> None:
        """Old JSON without fallback_provider_ids deserialises correctly."""
        data = {
            "id": "r-old-1234",
            "params": _route_params(),
            "provider_id": RELAY_PROVIDER_ID,
            "status": "CREATED",
            "quote_data": None,
            "execution_data": None,
        }
        raw = json.dumps(data)
        loaded = json.loads(raw)
        req = ProviderRequest(**loaded)
        assert req.fallback_provider_ids is None
        assert req.status == ProviderRequestStatus.CREATED
