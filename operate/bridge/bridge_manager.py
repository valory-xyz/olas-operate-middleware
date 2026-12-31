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

import json
import logging
import time
import typing as t
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from deepdiff import DeepDiff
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
from operate.exceptions import InsufficientFundsException
from operate.operate_types import Chain, ChainAmounts
from operate.resource import LocalResource
from operate.serialization import BigInt
from operate.utils.gnosis import get_assets_balances
from operate.wallet.master import MasterWalletManager

DEFAULT_BUNDLE_VALIDITY_PERIOD = 3 * 60
EXECUTED_BUNDLES_PATH = "executed"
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
class ProviderRequestBundle(LocalResource):
    """ProviderRequestBundle"""

    requests_params: t.List[t.Dict]
    provider_requests: t.List[ProviderRequest]
    timestamp: int
    id: str

    def get_from_chains(self) -> set[Chain]:
        """Get 'from' chains."""
        return {
            Chain(request.params["from"]["chain"]) for request in self.provider_requests
        }

    def get_from_addresses(self, chain: Chain) -> set[str]:
        """Get 'from' addresses."""
        chain_str = chain.value
        return {
            request.params["from"]["address"]
            for request in self.provider_requests
            if request.params["from"]["chain"] == chain_str
        }

    def get_from_tokens(self, chain: Chain) -> set[str]:
        """Get 'from' tokens."""
        chain_str = chain.value
        return {
            request.params["from"]["token"]
            for request in self.provider_requests
            if request.params["from"]["chain"] == chain_str
        }


@dataclass
class BridgeManagerData(LocalResource):
    """BridgeManagerData"""

    path: Path
    version: int = 1
    last_requested_bundle: t.Optional[ProviderRequestBundle] = None
    last_executed_bundle_id: t.Optional[str] = None

    _file = "bridge.json"

    # TODO Migrate to LocalResource?
    # It can be inconvenient that all local resources create an empty resource
    # if the file is corrupted. For example, if a service configuration is
    # corrupted, we might want to halt execution, because otherwise, the application
    # could continue as if the user is creating a service from scratch.
    # For the bridge manager data, it's harmless, because its memory
    # is limited to the process of getting and executing a quote.
    @classmethod  # Overrides from LocalResource
    def load(cls, path: Path) -> "LocalResource":
        """Load local resource."""

        file = path / cls._file
        if not file.exists():
            BridgeManagerData(path=path).store()

        try:
            super().load(path=file)
        except (json.JSONDecodeError, KeyError):
            new_file = path / f"invalid_{int(time.time())}_{cls._file}"
            file.rename(new_file)
            BridgeManagerData(path=path).store()

        return super().load(path)


class BridgeManager:
    """BridgeManager"""

    def __init__(
        self,
        path: Path,
        wallet_manager: MasterWalletManager,
        logger: logging.Logger,
        bundle_validity_period: int = DEFAULT_BUNDLE_VALIDITY_PERIOD,
    ) -> None:
        """Initialize bridge manager."""
        self.path = path
        self.wallet_manager = wallet_manager
        self.logger = logger
        self.bundle_validity_period = bundle_validity_period
        self.path.mkdir(exist_ok=True)
        (self.path / EXECUTED_BUNDLES_PATH).mkdir(exist_ok=True)
        self.data: BridgeManagerData = cast(
            BridgeManagerData, BridgeManagerData.load(path)
        )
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

        # Clear any cached bundle that references a provider removed in a prior version
        # to prevent KeyError on execute_bundle after upgrade.
        if self.data.last_requested_bundle:
            stale_providers = {
                req.provider_id
                for req in self.data.last_requested_bundle.provider_requests
                if req.provider_id not in self._providers
            }
            # Also check fallback_provider_ids for stale references
            for req in self.data.last_requested_bundle.provider_requests:
                if req.fallback_provider_ids:
                    stale_providers |= {
                        pid
                        for pid in req.fallback_provider_ids
                        if pid not in self._providers
                    }
            if stale_providers:
                self.logger.warning(
                    f"[BRIDGE MANAGER] Clearing cached bundle: unknown providers {stale_providers}."
                )
                self.data.last_requested_bundle = None
                self._store_data()

    def _store_data(self) -> None:
        self.logger.info("[BRIDGE MANAGER] Storing data to file.")
        self.data.store()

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

    def _get_updated_bundle(
        self,
        requests_params: t.List[t.Dict],
        force_update: bool,
        shown_to_user: bool = True,
    ) -> ProviderRequestBundle:
        """Ensures to return a valid (non expired) bundle for the given inputs."""

        now = int(time.time())
        bundle = self.data.last_requested_bundle
        create_new_bundle = False

        if not bundle:
            self.logger.info("[BRIDGE MANAGER] No last bundle.")
            create_new_bundle = True
        elif DeepDiff(requests_params, bundle.requests_params):
            self.logger.info("[BRIDGE MANAGER] Different requests params.")
            create_new_bundle = True
        elif force_update:
            self.logger.info("[BRIDGE MANAGER] Force bundle update.")
            self.quote_bundle(bundle, shown_to_user=shown_to_user)
            self._store_data()
        elif now > bundle.timestamp + self.bundle_validity_period:
            self.logger.info("[BRIDGE MANAGER] Bundle expired.")
            self.quote_bundle(bundle, shown_to_user=shown_to_user)
            self._store_data()

        if not bundle or create_new_bundle:
            bundle = self._create_quoted_bundle(requests_params)
            self.data.last_requested_bundle = bundle
            self._store_data()

        return bundle

    def quote_requests(
        self,
        requests_params: t.List[t.Dict],
        max_from_amounts: t.Optional[t.Sequence[t.Optional[BigInt]]] = None,
    ) -> ProviderRequestBundle:
        """Create and quote a bundle without caching it.

        ``max_from_amounts`` is the most of the ``from`` token each request may
        spend; without it, these quotes are the first ones shown.

        Unlike ``bridge_refill_requirements``, this never touches
        ``last_requested_bundle``, so callers with their own persistence (the
        funding run) do not overwrite a bundle the Transak/bridge flow is
        waiting to execute.
        """
        self._sanitize(requests_params)
        self._raise_if_invalid(requests_params)
        return self._create_quoted_bundle(requests_params, max_from_amounts)

    def _create_quoted_bundle(
        self,
        requests_params: t.List[t.Dict],
        max_from_amounts: t.Optional[t.Sequence[t.Optional[BigInt]]] = None,
    ) -> ProviderRequestBundle:
        """Create a bundle for already-sanitized params and quote it."""
        self.logger.info("[BRIDGE MANAGER] Creating new bridge request bundle.")

        provider_requests = []
        limits = (
            [None] * len(requests_params)
            if max_from_amounts is None
            else max_from_amounts
        )
        for params, max_from_amount in zip(requests_params, limits, strict=True):
            provider_chain = self._build_provider_chain(params)
            primary_id = provider_chain[0]
            fallback_ids = provider_chain[1:] if len(provider_chain) > 1 else None

            request = self._providers[primary_id].create_request(
                params=params,
                fallback_provider_ids=fallback_ids,
            )
            request.max_from_amount = max_from_amount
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

    def execute_request(self, request: ProviderRequest) -> None:
        """Execute a single quoted request outside any cached bundle."""
        self.provider_for(request).execute(request)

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

    def bridge_refill_requirements(
        self,
        requests_params: t.List[t.Dict],
        force_update: bool = False,
        shown_to_user: bool = True,
    ) -> t.Dict:
        """Get bridge refill requirements."""
        self._sanitize(requests_params)
        self._raise_if_invalid(requests_params)
        self.logger.info(
            f"[BRIDGE MANAGER] Quote requests count: {len(requests_params)}."
        )

        bundle = self._get_updated_bundle(requests_params, force_update, shown_to_user)

        balances = ChainAmounts()
        for chain in bundle.get_from_chains():
            ledger_api = self.wallet_manager.load(chain.ledger_type).ledger_api(chain)
            balances[chain.value] = get_assets_balances(
                ledger_api=ledger_api,
                asset_addresses={ZERO_ADDRESS} | bundle.get_from_tokens(chain),
                addresses=bundle.get_from_addresses(chain),
            )

        bridge_total_requirements = self.bridge_total_requirements(bundle)

        bridge_refill_requirements = ChainAmounts.shortfalls(
            bridge_total_requirements, balances
        )

        is_refill_required = any(
            amount > 0
            for from_addresses in bridge_refill_requirements.values()
            for from_tokens in from_addresses.values()
            for amount in from_tokens.values()
        )

        status_json = self.get_status_json(bundle.id)
        status_json.update(
            {
                "balances": balances.json,
                "bridge_refill_requirements": bridge_refill_requirements.json,
                "bridge_total_requirements": bridge_total_requirements.json,
                "expiration_timestamp": bundle.timestamp + self.bundle_validity_period,
                "is_refill_required": is_refill_required,
            }
        )
        return status_json

    def execute_bundle(self, bundle_id: str) -> t.Dict:
        """Execute the bundle"""

        self.logger.info(f"[BRIDGE MANAGER] Executing bundle {bundle_id}.")

        bundle = self.data.last_requested_bundle

        if not bundle:
            raise RuntimeError("[BRIDGE MANAGER] No bundle.")

        if bundle.id != bundle_id:
            raise RuntimeError(
                f"Quote bundle id {bundle_id} does not match last requested bundle id {bundle.id}."
            )

        requirements = self.bridge_refill_requirements(
            bundle.requests_params, shown_to_user=False
        )
        self.data.last_requested_bundle = None
        self.data.last_executed_bundle_id = bundle_id
        bundle_path = self.path / EXECUTED_BUNDLES_PATH / f"{bundle.id}.json"
        bundle.path = bundle_path
        self._store_data()
        bundle.store()

        if requirements["is_refill_required"]:
            self.logger.warning(
                f"[BRIDGE MANAGER] Refill requirements not satisfied for bundle id {bundle_id}."
            )

        self.logger.info("[BRIDGE MANAGER] Executing quotes.")

        for request in bundle.provider_requests:
            provider = self._providers[request.provider_id]
            try:
                provider.execute(request)
            except InsufficientFundsException:
                self._store_data()
                bundle.store()
                raise
            self._store_data()

        self._store_data()
        bundle.store()
        self.logger.info(f"[BRIDGE MANAGER] Bundle id {bundle_id} executed.")
        return self.get_status_json(bundle_id)

    def get_status_json(self, bundle_id: str) -> t.Dict:
        """Get execution status of bundle."""
        bundle = self.data.last_requested_bundle

        if bundle is not None and bundle.id == bundle_id:
            pass
        else:
            bundle_path = self.path / EXECUTED_BUNDLES_PATH / f"{bundle_id}.json"
            if bundle_path.exists():
                bundle = cast(
                    ProviderRequestBundle, ProviderRequestBundle.load(bundle_path)
                )
                bundle.path = bundle_path  # TODO backport to resource.py ?
            else:
                raise FileNotFoundError(f"Bundle with ID {bundle_id} does not exist.")

        initial_status = [request.status for request in bundle.provider_requests]

        provider_request_status = []
        for request in bundle.provider_requests:
            provider = self._providers[request.provider_id]
            provider_request_status.append(provider.status_json(request))

        updated_status = [request.status for request in bundle.provider_requests]

        if initial_status != updated_status and bundle.path is not None:
            bundle.store()

        return {
            "id": bundle.id,
            "bridge_request_status": provider_request_status,
        }

    def bridge_total_requirements(self, bundle: ProviderRequestBundle) -> ChainAmounts:
        """Sum bridge requirements."""
        requirements = []
        for provider_request in bundle.provider_requests:
            if provider_request.status == ProviderRequestStatus.QUOTE_FAILED:
                continue
            provider = self._providers[provider_request.provider_id]
            requirements.append(provider.requirements(provider_request))

        return ChainAmounts.add(*requirements)

    def quote_bundle(
        self, bundle: ProviderRequestBundle, shown_to_user: bool = False
    ) -> None:
        """Update the bundle with the quotes.

        ``shown_to_user``: see ``Provider.quote``.

        If a provider fails at quote time (QUOTE_FAILED) and the request
        has fallback_provider_ids, rotate to the next fallback provider.
        The failed primary request is discarded — only the successful
        fallback request is kept in the bundle.
        """
        for i, provider_request in enumerate(bundle.provider_requests):
            provider = self._providers[provider_request.provider_id]
            if not shown_to_user and provider.is_unseen(provider_request):
                self.logger.warning(
                    f"[BRIDGE MANAGER] Request {provider_request.id} "
                    f"({provider_request.provider_id}) isn't quoted again: the user "
                    "hasn't seen an amount for it."
                )
                provider_request.status = ProviderRequestStatus.QUOTE_FAILED
                continue
            provider.quote(provider_request, shown_to_user=shown_to_user)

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
                    fallback_request.max_from_amount = provider_request.max_from_amount
                    fallback_provider.quote(
                        fallback_request, shown_to_user=shown_to_user
                    )

                    bundle.provider_requests[i] = fallback_request
                    provider_request = fallback_request

        # Only refresh timestamp if at least one request quoted successfully
        if any(
            pr.status != ProviderRequestStatus.QUOTE_FAILED
            for pr in bundle.provider_requests
        ):
            bundle.timestamp = int(time.time())

    def last_executed_bundle_id(self) -> t.Optional[str]:
        """Get the last executed bundle id."""
        return self.data.last_executed_bundle_id
