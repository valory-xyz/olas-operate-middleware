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

"""
Fixtures for pytest

The conftest.py file serves as a means of providing fixtures for an entire
directory. Fixtures defined in a conftest.py can be used by any test in that
package without needing to import them (pytest will automatically discover them).

See https://docs.pytest.org/en/stable/reference/fixtures.html
"""

import itertools
import random
import string
import tempfile
import typing as t
import uuid
from dataclasses import dataclass
from pathlib import Path
from platform import system
from types import SimpleNamespace
from typing import Generator
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from web3 import Web3

from operate import redaction
from operate.bridge.bridge_manager import BridgeManager
from operate.bridge.providers.provider import ProviderRequest
from operate.cli import OperateApp, create_app
from operate.constants import (
    AGENT_PERSISTENT_STORAGE_DIR,
    NO_STAKING_PROGRAM_ID,
    OPERATE,
    ZERO_ADDRESS,
)
from operate.data import DATA_DIR
from operate.data.contracts.staking_token.contract import StakingTokenContract
from operate.keys import KeysManager
from operate.ledger import get_default_ledger_api, get_default_rpc  # noqa: E402
from operate.ledger.profiles import OLAS, USDC, get_staking_contract
from operate.operate_types import (
    Chain,
    ConfigurationTemplate,
    FundRequirementsTemplate,
    LedgerType,
    OnChainState,
    ServiceEnvProvisionType,
    ServiceTemplate,
)
from operate.services.agent_assets import clear_release_metadata_cache
from operate.services.manage import ServiceManager
from operate.services.protocol import StakingState
from operate.services.service import Service
from operate.utils.gnosis import get_asset_balance
from operate.wallet.master import MasterWalletManager

from tests.constants import (
    CHAINS_TO_TEST,
    OPERATE_TEST,
    RELAY_RATE_LIMITED_ERROR_CODE,
    RUNNING_IN_CI,
    TEST_LAUNCH_CONFIG,
    launch_client,
)
from tests.forks import AnvilForks, json_rpc
from tests.vcr_matchers import MATCH_ON, rpc_body, rpc_uri


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add custom CLI options."""

    group = parser.getgroup("profiling")
    group.addoption(
        "--profiler",
        action="store",
        default=None,
        help=(
            "Enable profiling. Supported values: cProfile, yappi, viztracer. "
            "Outputs to prof/profile.prof (cProfile/yappi) or prof/viztracer.json (viztracer)."
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    """Start profiling if requested."""
    profiler_opt = config.getoption("--profiler")
    if not profiler_opt:
        return

    profiler_opt_norm = str(profiler_opt).strip().lower()
    if profiler_opt_norm == "cprofile":
        import cProfile

        profiler = cProfile.Profile()
        config._operate_profiler_backend = "cprofile"
        config._operate_cprofile = profiler
        profiler.enable()
        return

    if profiler_opt_norm == "yappi":
        try:
            import yappi  # type: ignore
        except ImportError as e:
            raise pytest.UsageError(
                "--profiler=yappi requires yappi to be installed"
            ) from e

        yappi.set_clock_type("wall")
        yappi.start()
        config._operate_profiler_backend = "yappi"
        return

    if profiler_opt_norm == "viztracer":
        try:
            from viztracer import VizTracer  # type: ignore
        except ImportError as e:
            raise pytest.UsageError(
                "--profiler=viztracer requires viztracer to be installed"
            ) from e

        config._operate_profiler_backend = "viztracer"
        tracer = VizTracer()
        config._operate_viztracer = tracer
        tracer.start()
        return

    raise pytest.UsageError(
        "Unsupported value for --profiler. Supported: --profiler=cProfile, --profiler=yappi, --profiler=viztracer"
    )


def pytest_unconfigure(config: pytest.Config) -> None:
    """Stop profiling and write stats if enabled."""

    backend = getattr(config, "_operate_profiler_backend", None)
    if backend is None:
        return

    prof_dir = Path("prof")
    prof_dir.mkdir(parents=True, exist_ok=True)

    if backend == "yappi":
        import yappi  # type: ignore

        yappi.stop()
        output_path = prof_dir / "profile.prof"
        yappi.get_func_stats().save(str(output_path), type="pstat")
        yappi.clear_stats()
        return

    if backend == "cprofile":
        profiler = getattr(config, "_operate_cprofile", None)
        if profiler is None:
            return
        profiler.disable()
        output_path = prof_dir / "profile.prof"
        profiler.dump_stats(str(output_path))
        return

    if backend == "viztracer":
        tracer = getattr(config, "_operate_viztracer", None)
        if tracer is None:
            return
        tracer.stop()
        output_path = prof_dir / "viztracer.json"
        tracer.save(output_file=str(output_path))
        return

    raise pytest.UsageError(f"Unknown profiler backend: {backend}")


def random_string(length: int = 16) -> str:
    """Random string"""
    chars = string.ascii_letters + string.digits
    return "".join(random.choices(chars, k=length))  # nosec B311


def random_mnemonic(num_words: int = 12) -> str:
    """Generate a random BIP-39 mnemonic"""
    w3 = Web3()
    w3.eth.account.enable_unaudited_hdwallet_features()
    _, mnemonic = w3.eth.account.create_with_mnemonic(num_words=num_words)
    return mnemonic


def skip_if_relay_rate_limited(*provider_requests: ProviderRequest) -> None:
    """Skip the test when Relay answered a live quote with ``RATE_LIMITED``.

    Relay rate-limits quotes sent without an API key. Remove this once the live
    tests quote with a key, so they cover Relay again on every run.
    """
    for provider_request in provider_requests:
        quote_data = provider_request.quote_data
        if quote_data is None:
            continue
        response = (quote_data.provider_data or {}).get("response") or {}
        if response.get("errorCode") == RELAY_RATE_LIMITED_ERROR_CODE:
            pytest.skip(
                f"Relay rate-limited the quote (no API key): {quote_data.message}"
            )


def reencrypt_key(
    manager: KeysManager, address: str, current_password: str, new_password: str
) -> None:
    """Rewrite ``address``'s on-disk key as if it were encrypted with ``new_password``."""
    key = manager.get(address)
    crypto = manager.private_key_to_crypto(key.private_key, current_password)
    key.private_key = crypto.encrypt(password=new_password)
    key.path = manager.path / address
    key.store()


def fork_add_balance(
    chain: Chain,
    recipient: str,
    amount: int = 1000 * (10**18),
    token: str = ZERO_ADDRESS,
) -> None:
    """Add native or ERC-20 balance to an address on the chain's fork."""
    rpc = get_default_rpc(chain)
    if token == ZERO_ADDRESS:
        balance = int(json_rpc(rpc, "eth_getBalance", recipient, "latest"), 16)
        json_rpc(rpc, "anvil_setBalance", recipient, hex(balance + amount))
        return
    balance = get_asset_balance(
        ledger_api=get_default_ledger_api(chain),
        address=recipient,
        asset_address=token,
        raise_on_invalid_address=False,
    )
    json_rpc(rpc, "anvil_dealERC20", recipient, token, hex(balance + amount))


def fork_set_native_balance(chain: Chain, recipient: str, amount: int) -> None:
    """Set the native balance of an address on the chain's fork."""
    json_rpc(get_default_rpc(chain), "anvil_setBalance", recipient, hex(amount))


def fork_increase_time(chain: Chain, time: int = 3 * 24 * 3600 + 1) -> None:
    """Move the clock of the chain's fork forward."""
    if time <= 0:
        return
    rpc = get_default_rpc(chain)
    json_rpc(rpc, "evm_increaseTime", hex(time))
    json_rpc(rpc, "evm_mine")


#: The staking-token contract wrapper, loaded once for the fork helpers and tests.
STAKING_TOKEN_CTR = t.cast(
    StakingTokenContract,
    StakingTokenContract.from_dir(
        directory=str(DATA_DIR / "contracts" / "staking_token")
    ),
)


def master_eoa_nonce(service_manager: t.Any, chain: Chain) -> int:
    """The master EOA's transaction count on the chain's fork.

    Every write in the staking flows is broadcast by the master EOA, so an
    unchanged count means nothing was sent.
    """
    ledger_api = get_default_ledger_api(chain)
    master_eoa = service_manager.wallet_manager.load(LedgerType.ETHEREUM).address
    return ledger_api.api.eth.get_transaction_count(master_eoa)


def fork_empty_reward_pool(chain: Chain, staking_contract: str) -> None:
    """Set the staking contract's ``availableRewards`` to 0 on the chain's fork.

    The storage slot is found by its value and confirmed through the getter, so
    another slot holding the same value (such as ``balance``) is left alone.
    """
    rpc = get_default_rpc(chain)
    ledger_api = get_default_ledger_api(chain)

    def available_rewards() -> int:
        return t.cast(
            int,
            STAKING_TOKEN_CTR.available_rewards(
                ledger_api=ledger_api, contract_address=staking_contract
            )["data"],
        )

    target = available_rewards()
    if target == 0:
        return
    zero = "0x" + "00" * 32
    for slot in range(256):
        slot_key = "0x" + format(slot, "064x")
        value = json_rpc(rpc, "eth_getStorageAt", staking_contract, slot_key, "latest")
        if int(value, 16) != target:
            continue
        json_rpc(rpc, "anvil_setStorageAt", staking_contract, slot_key, zero)
        if available_rewards() == 0:
            return
        json_rpc(rpc, "anvil_setStorageAt", staking_contract, slot_key, value)
    raise AssertionError(f"availableRewards slot not found on {staking_contract}")


#: The Trader template below stakes here on first deploy. The health-checker
#: re-stake fork test relies on its eviction falling inside the unstaking lock,
#: and asserts the parameters that make it so. The retired-program fork tests
#: rely on its minimum staking duration fitting `fork_increase_time`'s default
#: warp.
TRADER_SERVICE_CHAIN = Chain.GNOSIS
TRADER_STAKING_PROGRAM = "pearl_beta_2"


def deploy_and_stake_trader(
    test_env: "OperateTestEnv",
) -> t.Tuple[t.Any, str, int, str]:
    """Deploy the Trader service on-chain and return its staking handles.

    Returns the service manager, the service config id, the token id and the
    staking contract address.
    """
    operate = test_env.operate
    operate.password = test_env.password
    service_manager = operate.service_manager()

    services, _ = service_manager.get_all_services()
    service_config_id = next(
        svc.service_config_id for svc in services if "trader" in svc.name.lower()
    )
    service_manager.deploy_service_onchain_from_safe(
        service_config_id=service_config_id
    )

    service = service_manager.load(service_config_id=service_config_id)
    chain_str = TRADER_SERVICE_CHAIN.value
    token_id = service.chain_configs[chain_str].chain_data.token
    staking_contract = t.cast(
        str, get_staking_contract(chain_str, TRADER_STAKING_PROGRAM)
    )

    assert (
        service_manager._get_on_chain_state(  # noqa: SLF001
            service=service, chain=chain_str
        )
        == OnChainState.DEPLOYED
    )
    assert (
        trader_staking_status(
            service_manager, service_config_id, token_id, staking_contract
        )
        == StakingState.STAKED
    ), "service should be staked after the first deploy"

    return service_manager, service_config_id, token_id, staking_contract


def trader_sftxb(service_manager: t.Any, service_config_id: str) -> t.Any:
    """Return the Safe tx builder for the Trader service's chain."""
    service = service_manager.load(service_config_id=service_config_id)
    return service_manager.get_eth_safe_tx_builder(
        ledger_config=service.chain_configs[TRADER_SERVICE_CHAIN.value].ledger_config
    )


def trader_staking_status(
    service_manager: t.Any,
    service_config_id: str,
    token_id: int,
    staking_contract: str,
) -> StakingState:
    """Read the Trader service's on-chain staking state on ``staking_contract``."""
    return trader_sftxb(service_manager, service_config_id).staking_status(
        service_id=token_id, staking_contract=staking_contract
    )


@pytest.fixture(autouse=True)
def _clear_release_metadata_cache() -> Generator[None, None, None]:
    """Keep the in-process release metadata cache from leaking across tests."""
    clear_release_metadata_cache()
    yield
    clear_release_metadata_cache()


@pytest.fixture
def password() -> str:
    """Password fixture"""
    return random_string(16)


def pytest_recording_configure(config, vcr) -> None:  # type: ignore[no-untyped-def]
    """Register the cassette matchers."""
    vcr.matchers["rpc_uri"] = rpc_uri
    vcr.matchers["rpc_body"] = rpc_body


@pytest.fixture(scope="module")
def vcr_config() -> t.Dict[str, t.Any]:
    """VCR configuration for deterministic JSON-RPC request matching."""
    return {"match_on": MATCH_ON}


# Unfunded throwaway wallet, so the requests of cassette-backed tests are reproducible.
CASSETTE_WALLET_MNEMONIC = (
    "agent service test key never own real token only play bridge quote"
)


@pytest.fixture(autouse=True)
def _reproducible_cassette_requests(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remove what makes the requests of cassette-backed tests vary between runs."""
    if request.node.get_closest_marker("vcr") is None:
        return
    # Chainlist fallback RPCs vary per run, and cached ledger APIs may carry them.
    monkeypatch.setattr(
        "aea_ledger_ethereum.rpc_rotation.enrich_rpc_urls",
        lambda rpc_urls, **_: rpc_urls,
    )
    monkeypatch.setattr("operate.ledger.DEFAULT_LEDGER_APIS", {})
    # Native bridge calldata embeds the hash of the otherwise random request id.
    request_ids = itertools.count()
    monkeypatch.setattr(
        "operate.bridge.providers.provider.uuid",
        SimpleNamespace(uuid4=lambda: uuid.UUID(int=next(request_ids))),
    )


@pytest.fixture
def temp_keys_dir() -> Generator[Path, None, None]:
    """Create a temporary directory for keys."""
    with tempfile.TemporaryDirectory() as temp_dir:
        yield Path(temp_dir)


@pytest.fixture(scope="session")
def anvil_forks() -> Generator[AnvilForks, None, None]:
    """Anvil forks of this pytest process, started on demand."""
    forks = AnvilForks()
    yield forks
    forks.stop()


class OnFork:
    """Tests that send transactions, run against local Anvil forks."""

    pytestmark = [
        pytest.mark.skipif(
            RUNNING_IN_CI and system() != "Linux",
            reason="Fork tests run on Linux only in CI.",
        ),
        pytest.mark.flaky(reruns=3, reruns_delay=15),
    ]

    @pytest.fixture(autouse=True)
    def _patch_rpcs(
        self, monkeypatch: pytest.MonkeyPatch, anvil_forks: AnvilForks
    ) -> None:
        anvil_forks.isolate()
        # Fork tests stake on programs Pearl has since retired; a test that
        # exercises retirement sets its own list.
        monkeypatch.setattr("operate.ledger.profiles.RETIRED_STAKING_PROGRAMS", {})
        monkeypatch.setattr("operate.ledger.DEFAULT_RPCS", anvil_forks)
        monkeypatch.setattr("operate.ledger.DEFAULT_LEDGER_APIS", {})
        # The agent env lists every chain's RPC; that must not fork them all.
        monkeypatch.setattr("operate.services.manage.get_default_rpc", anvil_forks.peek)
        # Chainlist fallback RPCs are live chains a failing fork call would rotate to.
        monkeypatch.setattr(
            "aea_ledger_ethereum.rpc_rotation.enrich_rpc_urls",
            lambda rpc_urls, **_: rpc_urls,
        )
        # The tip estimated from upstream fee history jumps by orders of magnitude
        # between a quote and the transactions it budgets for.
        monkeypatch.setattr(
            "aea_ledger_ethereum.ethereum.estimate_priority_fee",
            lambda *_, min_allowed_tip, **__: min_allowed_tip,
        )


@dataclass
class OperateTestEnv:
    """Operate test environment."""

    tmp_path: Path
    password: str
    operate: OperateApp
    operate_app: FastAPI
    operate_client: TestClient
    wallet_manager: MasterWalletManager
    mnemonics: t.Dict[LedgerType, t.List[str]]
    service_manager: ServiceManager
    bridge_manager: BridgeManager
    keys_manager: KeysManager
    backup_owner: str
    backup_owner2: str


@dataclass
class TestOperateSevice:
    """Operate test service."""

    tmp_path: Path
    password: str
    operate: OperateApp
    service_manager: ServiceManager
    service: Service
    service_config_id: str
    service_config_dir: Path
    service_persistent_dir: Path


def _get_service_template_trader() -> ServiceTemplate:
    """Get the service template"""
    return ServiceTemplate(
        {
            "name": "Trader Agent",
            "hash": "bafybeifhxeoar5hdwilmnzhy6jf664zqp5lgrzi6lpbkc4qmoqrr24ow4q",
            "image": "https://operate.olas.network/_next/image?url=%2Fimages%2Fprediction-agent.png&w=3840&q=75",
            "description": "Trader agent for omen prediction markets",
            "service_version": "v0.26.1",
            "agent_release": {
                "is_aea": True,
                "repository": {
                    "owner": "valory-xyz",
                    "name": "trader",
                    "version": "v0.27.5-rc.2",
                },
            },
            "home_chain": "gnosis",
            "configurations": {
                "gnosis": ConfigurationTemplate(
                    {
                        "staking_program_id": "pearl_beta_2",
                        "nft": "bafybeig64atqaladigoc3ds4arltdu63wkdrk3gesjfvnfdmz35amv7faq",
                        "rpc": get_default_rpc(Chain.GNOSIS),
                        "agent_id": 14,
                        "cost_of_bond": 50000000000000000000,
                        "fund_requirements": {
                            ZERO_ADDRESS: FundRequirementsTemplate(
                                {
                                    "agent": 2000000000000000000,
                                    "safe": 5000000000000000000,
                                }
                            )
                        },
                        "fallback_chain_params": None,
                    }
                ),
            },
            "env_variables": {
                "GNOSIS_LEDGER_RPC": {
                    "name": "Gnosis ledger RPC",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "STAKING_CONTRACT_ADDRESS": {
                    "name": "Staking contract address",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "MECH_MARKETPLACE_CONFIG": {
                    "name": "Mech marketplace configuration",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "MECH_ACTIVITY_CHECKER_CONTRACT": {
                    "name": "Mech activity checker contract",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "MECH_CONTRACT_ADDRESS": {
                    "name": "Mech contract address",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "USE_MECH_MARKETPLACE": {
                    "name": "Use Mech marketplace",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "TOOLS_ACCURACY_HASH": {
                    "name": "Tools accuracy hash",
                    "description": "",
                    "value": "QmWgsqncF22hPLNTyWtDzVoKPJ9gmgR1jcuLL5t31xyzzr",
                    "provision_type": ServiceEnvProvisionType.FIXED,
                },
                "ACC_INFO_FIELDS_REQUESTS": {
                    "name": "Acc info fields requests",
                    "description": "",
                    "value": "nr_responses",
                    "provision_type": ServiceEnvProvisionType.FIXED,
                },
                "MECH_INTERACT_ROUND_TIMEOUT_SECONDS": {
                    "name": "Mech interact round timeout",
                    "description": "",
                    "value": "900",
                    "provision_type": ServiceEnvProvisionType.FIXED,
                },
                "STORE_PATH": {
                    "name": "Store path",
                    "description": "",
                    "value": "persistent_data/",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "LOG_DIR": {
                    "name": "Log directory",
                    "description": "",
                    "value": "benchmarks/",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "IRRELEVANT_TOOLS": {
                    "name": "Irrelevant tools",
                    "description": "",
                    "value": '["native-transfer","prediction-online-lite","claude-prediction-online-lite","prediction-online-sme-lite","prediction-request-reasoning-lite","prediction-request-reasoning-claude-lite","prediction-offline-sme","deepmind-optimization","deepmind-optimization-strong","openai-gpt-3.5-turbo","openai-gpt-3.5-turbo-instruct","openai-gpt-4","openai-text-davinci-002","openai-text-davinci-003","prediction-online-sum-url-content","prediction-online-summarized-info","stabilityai-stable-diffusion-512-v2-1","stabilityai-stable-diffusion-768-v2-1","stabilityai-stable-diffusion-v1-5","stabilityai-stable-diffusion-xl-beta-v2-2-2","prediction-url-cot-claude","prediction-url-cot"]',
                    "provision_type": ServiceEnvProvisionType.FIXED,
                },
            },
        }
    )


def _get_service_template_multichain_service() -> ServiceTemplate:
    """Get the service template"""
    return ServiceTemplate(
        {
            "name": "Test Multichain Service",
            "hash": "bafybeifhxeoar5hdwilmnzhy6jf664zqp5lgrzi6lpbkc4qmoqrr24ow4q",
            "image": "https://operate.olas.network/_next/image?url=%2Fimages%2Fprediction-agent.png&w=3840&q=75",
            "description": "Test Multichain Service",
            "service_version": "v0.0.1",
            "agent_release": {
                "is_aea": True,
                "repository": {
                    "owner": "valory-xyz",
                    "name": "trader",
                    "version": "v0.27.5-rc.2",
                },
            },
            "home_chain": "gnosis",
            "configurations": {
                "gnosis": ConfigurationTemplate(
                    {
                        "staking_program_id": "pearl_beta_2",
                        "nft": "bafybeig64atqaladigoc3ds4arltdu63wkdrk3gesjfvnfdmz35amv7faq",
                        "rpc": get_default_rpc(Chain.GNOSIS),
                        "agent_id": 14,
                        "cost_of_bond": 1000000000000000,
                        "fund_requirements": {
                            ZERO_ADDRESS: FundRequirementsTemplate(
                                {
                                    "agent": 2000000000000000000,
                                    "safe": 5000000000000000000,
                                }
                            )
                        },
                        "fallback_chain_params": None,
                    }
                ),
                "base": ConfigurationTemplate(
                    {
                        "staking_program_id": None,
                        "nft": "bafybeig64atqaladigoc3ds4arltdu63wkdrk3gesjfvnfdmz35amv7faq",
                        "rpc": get_default_rpc(Chain.BASE),
                        "agent_id": 43,
                        "cost_of_bond": 100000000000000,
                        "fund_requirements": {
                            ZERO_ADDRESS: FundRequirementsTemplate(
                                {
                                    "agent": 5000000000000000,
                                    "safe": 10000000000000000,
                                },
                            ),
                            USDC[Chain.BASE]: FundRequirementsTemplate(
                                {
                                    "agent": 20000000,
                                    "safe": 50000000,
                                }
                            ),
                        },
                        "fallback_chain_params": None,
                    }
                ),
            },
            "env_variables": {
                "BASE_LEDGER_RPC": {
                    "name": "Base ledger RPC",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "GNOSIS_LEDGER_RPC": {
                    "name": "Gnosis ledger RPC",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "STAKING_CONTRACT_ADDRESS": {
                    "name": "Staking contract address",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "MECH_ACTIVITY_CHECKER_CONTRACT": {
                    "name": "Mech activity checker contract",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "MECH_CONTRACT_ADDRESS": {
                    "name": "Mech contract address",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "USE_MECH_MARKETPLACE": {
                    "name": "Use Mech marketplace",
                    "description": "",
                    "value": "",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "LOG_DIR": {
                    "name": "Log directory",
                    "description": "",
                    "value": "benchmarks/",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
                "STORE_PATH": {
                    "name": "Store path",
                    "description": "",
                    "value": "persistent_data/",
                    "provision_type": ServiceEnvProvisionType.COMPUTED,
                },
            },
        }
    )


def create_wallets(
    wallet_manager: MasterWalletManager,
) -> t.Dict[LedgerType, t.List[str]]:
    """Create wallets"""
    mnemonics: t.Dict[LedgerType, t.List[str]] = {}
    for ledger_type in [LedgerType.ETHEREUM]:  # TODO Add Solana when supported
        _, mnemonic = wallet_manager.create(ledger_type=ledger_type)
        wallet = wallet_manager.load(ledger_type=ledger_type)
        assert wallet.key_path.exists()
        assert wallet.mnemonic_path.exists()
        mnemonics[ledger_type] = mnemonic
    return mnemonics


# Connect's package hash, NFT and agent id as Pearl's template pins them.
CONNECT_HASH = "bafybeid2cbheg4esc4bz4w57l3ruxtdmxdfacormrt3sdx5rgjshyeyms4"
CONNECT_NFT = "bafybeidldvcrd7exlqwutoa5fj7nh6mjrkh7w6tuuwofwdifavvezj6g2e"
CONNECT_AGENT_ID = 116


def _connect_like_template(chain: Chain) -> ServiceTemplate:
    """A no-staking, Connect-like service on one chain, needing native + USDC."""
    return ServiceTemplate(
        {
            "name": f"Connect {chain.value}",
            "hash": CONNECT_HASH,
            "image": "",
            "description": "Connect-like no-staking service",
            "service_version": "v0.1.22",
            "agent_release": {
                "is_aea": False,
                "repository": {
                    "owner": "valory-xyz",
                    "name": "connect",
                    "version": "v0.1.22",
                },
            },
            "home_chain": chain.value,
            "configurations": {
                chain.value: ConfigurationTemplate(
                    {
                        "staking_program_id": NO_STAKING_PROGRAM_ID,
                        "nft": CONNECT_NFT,
                        "rpc": get_default_rpc(chain),
                        "agent_id": CONNECT_AGENT_ID,
                        "cost_of_bond": 1,
                        "fund_requirements": {
                            ZERO_ADDRESS: FundRequirementsTemplate(
                                {"agent": int(1e15), "safe": int(1e15)}
                            ),
                            USDC[chain]: FundRequirementsTemplate(
                                {"agent": 0, "safe": int(5e6)}
                            ),
                        },
                        "fallback_chain_params": None,
                    }
                ),
            },
            "env_variables": {},
        }
    )


def deploy_connect_like_service(operate: OperateApp, chain: Chain) -> Service:
    """Create the wallet and its Safe on the chain's fork, then deploy a Connect-like service."""
    wallet_manager = operate.wallet_manager
    create_wallets(wallet_manager=wallet_manager)
    wallet = wallet_manager.load(ledger_type=LedgerType.ETHEREUM)
    backup_owner = operate.keys_manager.create()

    # The first fork lookup skips the test when the chain's *_RPC is unset.
    fork_add_balance(chain, wallet.address)
    wallet.create_safe(chain=chain, backup_owner=backup_owner)
    master_safe = wallet.safes[chain]
    fork_add_balance(chain, master_safe)
    fork_add_balance(chain, master_safe, token=USDC[chain], amount=int(1000e6))

    service_manager = operate.service_manager()
    service = service_manager.create(service_template=_connect_like_template(chain))
    service_manager.deploy_service_onchain_from_safe(
        service_config_id=service.service_config_id
    )
    return service_manager.load(service_config_id=service.service_config_id)


@pytest.fixture
def test_operate(tmp_path: Path, password: str) -> OperateApp:
    """Sets up a test operate app."""
    operate = OperateApp(
        home=tmp_path / OPERATE_TEST,
    )
    operate.setup()
    operate.create_user_account(password=password)
    operate.password = password
    operate.wallet_manager.setup()
    return operate


@pytest.fixture
def client_no_account(tmp_path: Path) -> TestClient:
    """Create a test client for the FastAPI app without an account."""
    app = create_app(home=tmp_path / OPERATE, launch=TEST_LAUNCH_CONFIG)
    return launch_client(app)


@pytest.fixture
def test_operate_service(
    tmp_path: Path, password: str, test_operate: OperateApp
) -> TestOperateSevice:
    """Sets up a test operate app."""

    test_operate.service_manager().create(
        service_template=_get_service_template_trader()
    )

    service_config_id = test_operate.service_manager().json[0]["service_config_id"]
    service = test_operate.service_manager().load(service_config_id)
    service_config_dir = service.path
    service_persistent_dir = service.path / AGENT_PERSISTENT_STORAGE_DIR
    service_persistent_dir.mkdir(parents=True, exist_ok=True)

    return TestOperateSevice(
        tmp_path=tmp_path,
        password=password,
        operate=test_operate,
        service_manager=test_operate.service_manager(),
        service=service,
        service_config_id=service_config_id,
        service_config_dir=service_config_dir,
        service_persistent_dir=service_persistent_dir,
    )


@pytest.fixture
def test_env(tmp_path: Path, password: str, test_operate: OperateApp) -> OperateTestEnv:
    """Sets up a test environment."""

    def _create_safes(wallet_manager: MasterWalletManager, backup_owner: str) -> None:
        ledger_types = {wallet.ledger_type for wallet in wallet_manager}
        for chain in CHAINS_TO_TEST:
            ledger_type = chain.ledger_type
            if ledger_type in ledger_types:
                wallet = wallet_manager.load(ledger_type=ledger_type)
                fork_add_balance(chain, wallet.address)
                fork_add_balance(chain, backup_owner)
                wallet.create_safe(
                    chain=chain,
                    backup_owner=backup_owner,
                )
                fork_add_balance(chain, wallet.safes[chain])
                fork_add_balance(
                    chain=chain, recipient=wallet.safes[chain], token=OLAS[chain]
                )
                fork_add_balance(
                    chain=chain,
                    recipient=wallet.safes[chain],
                    token=USDC[chain],
                    amount=int(1000e6),
                )

    keys_manager = test_operate.keys_manager
    backup_owner = keys_manager.create()
    backup_owner2 = keys_manager.create()

    assert backup_owner != backup_owner2

    mnemonics = create_wallets(wallet_manager=test_operate.wallet_manager)
    _create_safes(
        wallet_manager=test_operate.wallet_manager,
        backup_owner=backup_owner,
    )
    test_operate.service_manager().create(
        service_template=_get_service_template_trader()
    )

    # Logout
    test_operate.password = None

    operate_app = create_app(home=test_operate._path, launch=TEST_LAUNCH_CONFIG)

    return OperateTestEnv(
        tmp_path=tmp_path,
        password=password,
        operate=test_operate,
        operate_app=operate_app,
        operate_client=launch_client(operate_app),
        wallet_manager=test_operate.wallet_manager,
        mnemonics=mnemonics,
        service_manager=test_operate.service_manager(),
        bridge_manager=test_operate.bridge_manager,
        keys_manager=keys_manager,
        backup_owner=backup_owner,
        backup_owner2=backup_owner2,
    )


@pytest.fixture
def mock_ipfs_download(
    monkeypatch: pytest.MonkeyPatch,
) -> t.Callable[[str, t.Union[str, Path]], str]:
    """Mock IPFS download to avoid network calls."""

    # The fake package hashes to whatever CID was asked for.
    requested: t.Dict[str, str] = {}

    def fake_download(hash_id: str, target_dir: t.Union[str, Path]) -> str:
        """Create fake service package structure."""
        requested["hash"] = hash_id
        package_dir = Path(target_dir) / "service_package"
        package_dir.mkdir(parents=True, exist_ok=True)

        aea_config = package_dir / "aea-config.yaml"
        aea_config.write_text(
            "agent_name: test_agent\n"
            "author: valory\n"
            "version: 0.1.0\n"
            "description: Test service\n"
            "license: Apache-2.0\n"
        )

        service_config = package_dir / "service.yaml"
        service_config.write_text(
            "name: test_service\n"
            "author: valory\n"
            "version: 0.1.0\n"
            "number_of_agents: 4\n"
        )

        return str(package_dir)

    mock_ipfs_tool = MagicMock()
    mock_ipfs_tool.return_value.download = fake_download
    monkeypatch.setattr("operate.services.service.IPFSTool", mock_ipfs_tool)
    monkeypatch.setattr(
        "operate.services.service.IPFSHashOnly.get", lambda _path: requested["hash"]
    )

    return fake_download


@pytest.fixture
def fresh_redaction_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> redaction.HeldValueRegistry:
    """An empty held-value registry, with no redaction failure reported yet, for one test."""
    fresh = redaction.HeldValueRegistry()
    monkeypatch.setattr(redaction, "_REGISTRY", fresh)
    monkeypatch.setattr(redaction, "_reported_failures", set())
    return fresh
