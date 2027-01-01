#!/usr/bin/env python3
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
"""Bridge manager."""

import logging
import time
import typing as t
import uuid
from dataclasses import dataclass

from web3 import Web3

from operate.bridge.providers.balancer_provider import (
    BALANCER_POOLS,
    BalancerProvider,
    has_native_pool,
)
from operate.bridge.providers.mayan_provider import MAYAN_CHAIN_NAMES, MayanProvider
from operate.bridge.providers.native_bridge_provider import (
    NativeBridgeProvider,
    OmnibridgeContractAdaptor,
    OptimismContractAdaptor,
)
from operate.bridge.providers.provider import (
    Provider,
    ProviderRequest,
    ProviderRequestStatus,
)
from operate.bridge.providers.relay_provider import RelayProvider
from operate.constants import ZERO_ADDRESS
from operate.operate_types import Chain
from operate.wallet.master import MasterWalletManager

DEFAULT_BUNDLE_VALIDITY_PERIOD = 3 * 60
BRIDGE_REQUEST_BUNDLE_PREFIX = "rb-"

RELAY_PROVIDER_ID = "relay-provider"
MAYAN_PROVIDER_ID = "mayan-provider"
BALANCER_PROVIDER_ID = "balancer-provider"

# Chains Mayan cannot route to or from
MAYAN_EXCLUDED_CHAINS: t.Set[str] = {
    chain.value for chain in Chain if chain.value not in MAYAN_CHAIN_NAMES
}

NATIVE_BRIDGE_PROVIDER_CONFIGS: t.Dict[str, t.Any] = {
    "native-ethereum-to-base": {
        "from_chain": Chain.ETHEREUM.value,
        "from_bridge": "0x3154Cf16ccdb4C6d922629664174b904d80F2C35",
        "to_chain": Chain.BASE.value,
        "to_bridge": "0x4200000000000000000000000000000000000010",
        "bridge_eta": 300,
        "bridge_contract_adaptor_class": OptimismContractAdaptor,
    },
    "native-ethereum-to-celo": {
        "from_chain": Chain.ETHEREUM.value,
        "from_bridge": "0x9C4955b92F34148dbcfDCD82e9c9eCe5CF2badfe",
        "to_chain": Chain.CELO.value,
        "to_bridge": "0x4200000000000000000000000000000000000010",
        "bridge_eta": 300,
        "bridge_contract_adaptor_class": OptimismContractAdaptor,
    },
    "native-ethereum-to-gnosis": {
        "from_chain": Chain.ETHEREUM.value,
        "from_bridge": "0x88ad09518695c6c3712AC10a214bE5109a655671",
        "to_chain": Chain.GNOSIS.value,
        "to_bridge": "0xf6A78083ca3e2a662D6dd1703c939c8aCE2e268d",
        "bridge_eta": 1800,
        "bridge_contract_adaptor_class": OmnibridgeContractAdaptor,
    },
    "native-ethereum-to-mode": {
        "from_chain": Chain.ETHEREUM.value,
        "from_bridge": "0x735aDBbE72226BD52e818E7181953f42E3b0FF21",
        "to_chain": Chain.MODE.value,
        "to_bridge": "0x4200000000000000000000000000000000000010",
        "bridge_eta": 300,
        "bridge_contract_adaptor_class": OptimismContractAdaptor,
    },
    "native-ethereum-to-optimism": {
        "from_chain": Chain.ETHEREUM.value,
        "from_bridge": "0x99C9fc46f92E8a1c0deC1b1747d010903E884bE1",
        "to_chain": Chain.OPTIMISM.value,
        "to_bridge": "0x4200000000000000000000000000000000000010",
        "bridge_eta": 300,
        "bridge_contract_adaptor_class": OptimismContractAdaptor,
    },
}

# Routes are defined as the tuples (from_chain, from_token, to_chain, to_token)
PREFERRED_ROUTES = {
    (Chain.ETHEREUM, ZERO_ADDRESS, Chain.GNOSIS, ZERO_ADDRESS): RELAY_PROVIDER_ID,
    **{
        (chain, ZERO_ADDRESS, chain, token_out): BALANCER_PROVIDER_ID
        for chain, token_out in BALANCER_POOLS
    },
}


def _is_one_of(address: t.Optional[str], *candidates: t.Optional[str]) -> bool:
    """Whether ``address`` is one of ``candidates``, ignoring letter case."""
    if address is None:
        return False
    return address.lower() in {c.lower() for c in candidates if c is not None}


@dataclass
class ProviderRequestBundle:
    """ProviderRequestBundle"""

    requests_params: t.List[t.Dict]
    provider_requests: t.List[ProviderRequest]
    timestamp: int
    id: str


class BridgeManager:
    """BridgeManager"""

    def __init__(
        self,
        wallet_manager: MasterWalletManager,
        logger: logging.Logger,
    ) -> None:
        """Initialize bridge manager."""
        self.wallet_manager = wallet_manager
        self.logger = logger
        self._native_bridge_providers = {
            provider_id: NativeBridgeProvider(
                config["bridge_contract_adaptor_class"](
                    from_chain=config["from_chain"],
                    to_chain=config["to_chain"],
                    from_bridge=config["from_bridge"],
                    to_bridge=config["to_bridge"],
                    bridge_eta=config["bridge_eta"],
                    logger=logger,
                ),
                provider_id,
                wallet_manager,
                logger,
            )
            for provider_id, config in NATIVE_BRIDGE_PROVIDER_CONFIGS.items()
        }

        self._providers: t.Dict[str, Provider] = {}
        self._providers.update(self._native_bridge_providers)
        self._providers[RELAY_PROVIDER_ID] = RelayProvider(
            provider_id=RELAY_PROVIDER_ID,
            wallet_manager=wallet_manager,
            logger=logger,
        )
        self._providers[MAYAN_PROVIDER_ID] = MayanProvider(
            provider_id=MAYAN_PROVIDER_ID,
            wallet_manager=wallet_manager,
            logger=logger,
        )
        self._providers[BALANCER_PROVIDER_ID] = BalancerProvider(
            provider_id=BALANCER_PROVIDER_ID,
            wallet_manager=wallet_manager,
            logger=logger,
        )

    @staticmethod
    def swap_source_token(chain: Chain, carrier: str, target: str) -> str:
        """Token to swap into `target` on `chain`: native where only a native pool can."""
        return ZERO_ADDRESS if has_native_pool(chain, target) else carrier

    def _build_provider_chain(self, params: t.Dict) -> t.List[str]:
        """Build an ordered list of provider IDs for a given route.

        The first provider is the primary; remaining are fallbacks tried
        in order if the primary fails at quote time.

        Rules:
        1. PREFERRED_ROUTES overrides — single provider, no auto-Mayan
        2. Native bridge primary → [native_bridge, relay]
        3. Default → [relay]
        4. If relay is in the chain, neither source nor destination is in
           MAYAN_EXCLUDED_CHAINS and the request is not exact-input (Mayan
           quotes exact-output only) → append mayan as last resort
        """
        route = (
            Chain(params["from"]["chain"]),
            params["from"]["token"],
            Chain(params["to"]["chain"]),
            params["to"]["token"],
        )
        preferred = PREFERRED_ROUTES.get(route)
        if preferred:
            return [preferred]

        chain: t.List[str] = []

        for provider in self._native_bridge_providers.values():
            if provider.can_handle_request(params):
                chain.append(provider.provider_id)
                break

        if RELAY_PROVIDER_ID not in chain:
            chain.append(RELAY_PROVIDER_ID)

        from_chain = params["from"]["chain"]
        to_chain = params["to"]["chain"]
        if (
            RELAY_PROVIDER_ID in chain
            and "amount" not in params["from"]
            and from_chain not in MAYAN_EXCLUDED_CHAINS
            and to_chain not in MAYAN_EXCLUDED_CHAINS
        ):
            chain.append(MAYAN_PROVIDER_ID)

        return chain

    def quote_requests(self, requests_params: t.List[t.Dict]) -> ProviderRequestBundle:
        """Create and quote a bundle; the caller keeps it."""
        self._sanitize(requests_params)
        self._raise_if_invalid(requests_params)
        return self._create_quoted_bundle(requests_params)

    def _create_quoted_bundle(
        self, requests_params: t.List[t.Dict]
    ) -> ProviderRequestBundle:
        """Create a bundle for already-sanitized params and quote it."""
        self.logger.info("[BRIDGE MANAGER] Creating new bridge request bundle.")

        provider_requests = []
        for params in requests_params:
            provider_chain = self._build_provider_chain(params)
            primary_id = provider_chain[0]
            fallback_ids = provider_chain[1:] if len(provider_chain) > 1 else None

            request = self._providers[primary_id].create_request(
                params=params,
                fallback_provider_ids=fallback_ids,
            )
            provider_requests.append(request)

        bundle = ProviderRequestBundle(
            id=f"{BRIDGE_REQUEST_BUNDLE_PREFIX}{uuid.uuid4()}",
            requests_params=requests_params,
            provider_requests=provider_requests,
            timestamp=int(time.time()),
        )
        self.quote_bundle(bundle)
        return bundle

    def provider_for(self, request: ProviderRequest) -> Provider:
        """Get the provider that owns a request."""
        return self._providers[request.provider_id]

    def execute_request(
        self,
        request: ProviderRequest,
        on_signed: t.Optional[t.Callable[[], None]] = None,
    ) -> None:
        """Execute a single quoted request; see ``Provider.execute``."""
        self.provider_for(request).execute(request, on_signed)

    def _sanitize(self, requests_params: t.List) -> None:
        """Sanitize quote requests."""
        w3 = Web3()
        for params in requests_params:
            params["from"]["address"] = w3.to_checksum_address(
                params["from"]["address"]
            )
            params["from"]["token"] = w3.to_checksum_address(params["from"]["token"])
            params["to"]["address"] = w3.to_checksum_address(params["to"]["address"])
            params["to"]["token"] = w3.to_checksum_address(params["to"]["token"])
            params["to"]["amount"] = int(params["to"]["amount"])
            if "amount" in params["from"]:
                params["from"]["amount"] = int(params["from"]["amount"])

    def _raise_if_invalid(self, requests_params: t.List) -> None:
        """Preprocess quote requests."""

        for params in requests_params:
            from_chain = params["from"]["chain"]
            from_address = params["from"]["address"]

            wallet = self.wallet_manager.load(Chain(from_chain).ledger_type)
            if not _is_one_of(
                from_address, wallet.address, wallet.safes.get(Chain(from_chain))
            ):
                raise ValueError(
                    f"Invalid input: 'from' address {from_address} does not match Master EOA nor Master Safe on chain {Chain(from_chain).name}."
                )

            to_chain = params["to"]["chain"]
            to_address = params["to"]["address"]
            to_wallet = self.wallet_manager.load(Chain(to_chain).ledger_type)
            if not _is_one_of(
                to_address, to_wallet.address, to_wallet.safes.get(Chain(to_chain))
            ):
                raise ValueError(
                    f"Invalid input: 'to' address {to_address} does not match Master EOA nor Master Safe on chain {Chain(to_chain).name}."
                )

    def quote_bundle(self, bundle: ProviderRequestBundle) -> None:
        """Update the bundle with the quotes.

        If a provider fails at quote time (QUOTE_FAILED) and the request
        has fallback_provider_ids, rotate to the next fallback provider.
        The failed primary request is discarded — only the successful
        fallback request is kept in the bundle.
        """
        for i, provider_request in enumerate(bundle.provider_requests):
            provider = self._providers[provider_request.provider_id]
            provider.quote(provider_request)

            # Fallback rotation: if quote failed and fallbacks are available
            if (
                provider_request.status == ProviderRequestStatus.QUOTE_FAILED
                and provider_request.fallback_provider_ids
            ):
                remaining_fallbacks = list(provider_request.fallback_provider_ids)
                while (
                    remaining_fallbacks
                    and provider_request.status == ProviderRequestStatus.QUOTE_FAILED
                ):
                    next_provider_id = remaining_fallbacks.pop(0)
                    self.logger.info(
                        f"[BRIDGE MANAGER] Primary provider "
                        f"{provider_request.provider_id} failed for request "
                        f"{provider_request.id}. Trying fallback: "
                        f"{next_provider_id}."
                    )
                    fallback_provider = self._providers[next_provider_id]
                    fallback_request = fallback_provider.create_request(
                        params=provider_request.params,
                        fallback_provider_ids=(
                            remaining_fallbacks if remaining_fallbacks else None
                        ),
                    )
                    fallback_provider.quote(fallback_request)

                    bundle.provider_requests[i] = fallback_request
                    provider_request = fallback_request

        # Only refresh timestamp if at least one request quoted successfully
        if any(
            pr.status != ProviderRequestStatus.QUOTE_FAILED
            for pr in bundle.provider_requests
        ):
            bundle.timestamp = int(time.time())
