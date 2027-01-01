# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2021-2024 Valory AG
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
"""Unit tests for operate/services/manage.py."""

import json
import logging
import typing as t
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest
from autonomy.chain.config import ChainType
from autonomy.chain.exceptions import ChainInteractionError
from hexbytes import HexBytes
from web3 import Web3
from web3.exceptions import (
    BadFunctionCallOutput,
    ContractLogicError,
    Web3RPCError,
)

from operate.constants import (
    NO_STAKING_PROGRAM_ID,
    TRANSFER_EVENT_TOPIC,
    ZERO_ADDRESS,
)
from operate.exceptions import (
    AgentCouldNotEnableRecoveryModuleError,
    InsufficientFundsException,
    RecoveryModuleNotEnabledError,
    ReplyRefusedError,
    RetiredStakingProgramError,
)
from operate.ledger import CHAINS
from operate.ledger.profiles import CONTRACTS, DEFAULT_PRIORITY_MECH, OLAS, STAKING
from operate.ledger.staking_terms import DIRECT_MECH, get_staking_terms
from operate.operate_types import (
    Chain,
    DeploymentStatus,
    LedgerConfig,
    MechMarketplaceConfig,
    OnChainState,
    OnChainUserParams,
    ServiceEnvProvisionType,
    StakeFlowOutcome,
    StakingEvictionState,
    StakingReconcileOutcome,
)
from operate.serialization import BigInt
from operate.services.agent_wallet import NewAgentWallet
from operate.services.manage import (
    ServiceManager,
    _SwapPlan,
    _ledger_rpc_env_vars,
    _refuse_retired_staking_programs,
    _stop_refused_reuse_before_txs,
)
from operate.services.protocol import StakingManager, StakingState, _ChainUtil
from operate.services.service import (
    NON_EXISTENT_MULTISIG,
    NON_EXISTENT_TOKEN,
    SERVICE_CONFIG_PREFIX,
    SERVICE_CONFIG_VERSION,
    Service,
)

from tests.service_files import make_service

_CHAIN = "gnosis"
_RPC = "http://localhost:8545"


def _make_manager(tmp_path: Path, path: t.Optional[Path] = None) -> ServiceManager:
    """Create a ServiceManager over `path` (default `tmp_path / "services"`) with mocked dependencies."""
    return ServiceManager(
        path=path if path is not None else tmp_path / "services",
        keys_manager=MagicMock(),
        wallet_manager=MagicMock(),
        funding_manager=MagicMock(),
        logger=logging.getLogger("test"),
    )


def _make_ledger_config() -> LedgerConfig:
    """Create a LedgerConfig for Gnosis chain."""
    return LedgerConfig(chain=Chain.GNOSIS, rpc=_RPC)


def _make_mock_service(
    home_chain: str = _CHAIN, version: int = SERVICE_CONFIG_VERSION
) -> MagicMock:
    """Create a mock service."""
    service = MagicMock()
    service.home_chain = home_chain
    service.version = version
    service.service_config_id = "sc-test-id"
    service.json = {"name": "test"}
    service.chain_configs = {}
    service.agent_addresses = ["0xaaaa"]
    service.agent_release = {"is_aea": True}
    return service


class TestSetup:
    """Tests for setup()."""

    def test_setup_creates_directory(self, tmp_path: Path) -> None:
        """Setup creates the services directory."""
        manager = _make_manager(tmp_path)
        services_dir = tmp_path / "services"
        assert not services_dir.exists()
        manager.setup()
        assert services_dir.exists()

    def test_setup_is_idempotent(self, tmp_path: Path) -> None:
        """Setup can be called multiple times without error."""
        manager = _make_manager(tmp_path)
        manager.setup()
        manager.setup()  # Should not raise


class TestGetAllServiceIds:
    """Tests for get_all_service_ids()."""

    def test_returns_matching_dirs(self, tmp_path: Path) -> None:
        """Returns only directories starting with SERVICE_CONFIG_PREFIX."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}abc").mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}xyz").mkdir()
        (services_dir / "other_dir").mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        ids = manager.get_all_service_ids()
        assert sorted(ids) == sorted(
            [f"{SERVICE_CONFIG_PREFIX}abc", f"{SERVICE_CONFIG_PREFIX}xyz"]
        )

    def test_empty_directory(self, tmp_path: Path) -> None:
        """Returns empty list when no matching dirs."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        assert manager.get_all_service_ids() == []

    def test_skips_non_prefix_entries(self, tmp_path: Path) -> None:
        """Does not include non-prefix dirs or files."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / "not_a_service").mkdir()
        (services_dir / "also_not").touch()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        assert manager.get_all_service_ids() == []


class TestGetAllServices:
    """Tests for get_all_services()."""

    def test_happy_path_single_service(self, tmp_path: Path) -> None:
        """Loads a valid service and returns it."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}a").mkdir()

        mock_service = _make_mock_service()
        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        with patch("operate.services.service.Service.load", return_value=mock_service):
            services, success = manager.get_all_services()

        assert success is True
        assert services == [mock_service]

    def test_version_mismatch_sets_success_false(self, tmp_path: Path) -> None:
        """Version mismatch causes success=False."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}b").mkdir()

        mock_service = _make_mock_service(version=SERVICE_CONFIG_VERSION + 1)
        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        with patch("operate.services.service.Service.load", return_value=mock_service):
            services, success = manager.get_all_services()

        assert success is False
        assert services == []

    def test_exception_loading_sets_success_false(self, tmp_path: Path) -> None:
        """Exception during load causes success=False."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}c").mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        with patch(
            "operate.services.service.Service.load",
            side_effect=Exception("load error"),
        ):
            services, success = manager.get_all_services()

        assert success is False
        assert services == []

    def test_skips_non_prefix_dir(self, tmp_path: Path) -> None:
        """Non-prefix dirs are skipped entirely."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / "not_a_service").mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        services, success = manager.get_all_services()
        assert success is True
        assert services == []

    def test_multiple_services(self, tmp_path: Path) -> None:
        """Multiple services are all loaded."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}1").mkdir()
        (services_dir / f"{SERVICE_CONFIG_PREFIX}2").mkdir()

        mock_service = _make_mock_service()
        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        with patch("operate.services.service.Service.load", return_value=mock_service):
            services, success = manager.get_all_services()

        assert success is True
        assert len(services) == 2


class TestValidateServicesAndJsonProperty:
    """Tests for validate_services() and json property."""

    def test_validate_services_delegates(self, tmp_path: Path) -> None:
        """validate_services() returns the success flag from get_all_services."""
        manager = _make_manager(tmp_path)
        with patch.object(manager, "get_all_services", return_value=([], True)):
            assert manager.validate_services() is True

        with patch.object(manager, "get_all_services", return_value=([], False)):
            assert manager.validate_services() is False

    def test_json_returns_service_json_list(self, tmp_path: Path) -> None:
        """Json property returns list of service.json."""
        manager = _make_manager(tmp_path)
        mock_service = MagicMock()
        mock_service.json = {"name": "test"}
        with patch.object(
            manager, "get_all_services", return_value=([mock_service], True)
        ):
            result = manager.json

        assert result == [{"name": "test"}]


class TestExists:
    """Tests for exists()."""

    def test_exists_true_when_path_exists(self, tmp_path: Path) -> None:
        """Returns True when directory exists."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        svc_dir = services_dir / "my-service"
        svc_dir.mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        assert manager.exists("my-service") is True

    def test_exists_false_when_path_missing(self, tmp_path: Path) -> None:
        """Returns False when directory does not exist."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        assert manager.exists("nonexistent") is False

    @pytest.mark.parametrize(
        "service_config_id",
        [
            "..",
            "../sibling",
            "../services-evil",
            "",
            ".",
            "{tmp_path}/sibling",
            "nested/service",
        ],
    )
    def test_exists_false_outside_services_dir(
        self, tmp_path: Path, service_config_id: str
    ) -> None:
        """`exists` is False, and `load` raises, for an id that is not a direct child of the services directory."""
        services_dir = tmp_path / "services"
        (services_dir / "nested" / "service").mkdir(parents=True)
        (tmp_path / "sibling").mkdir()
        # Starts with the services dir's name; only a separator-aware check rejects it.
        (tmp_path / "services-evil").mkdir()
        service_config_id = service_config_id.format(tmp_path=tmp_path)

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        assert manager.exists(service_config_id) is False
        with pytest.raises(
            ValueError, match="not a direct child of the services directory"
        ):
            manager.load(service_config_id)


class TestGetOnChainManagerAndBuilder:
    """Tests for get_on_chain_manager() and get_eth_safe_tx_builder()."""

    def test_get_eth_safe_tx_builder(self, tmp_path: Path) -> None:
        """get_eth_safe_tx_builder constructs EthSafeTxBuilder correctly."""
        manager = _make_manager(tmp_path)
        ledger_config = _make_ledger_config()
        mock_wallet = MagicMock()
        manager.wallet_manager.load.return_value = mock_wallet  # type: ignore

        with (
            patch("operate.services.manage.EthSafeTxBuilder") as mock_sftxb_cls,
            patch(
                "operate.services.manage.CONTRACTS",
                {Chain.GNOSIS: {"service_manager": "0xabc"}},
            ),
            patch("operate.services.manage.ChainType") as mock_chain_type,
        ):
            mock_chain_type.return_value = MagicMock()
            result = manager.get_eth_safe_tx_builder(ledger_config)

        mock_sftxb_cls.assert_called_once()
        assert result == mock_sftxb_cls.return_value


class TestLoadOrCreate:
    """Tests for load_or_create()."""

    def test_path_exists_no_template(self, tmp_path: Path) -> None:
        """When path exists and no template, load and return service."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        svc_hash = "QmTestHash"
        (services_dir / svc_hash).mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        mock_service = _make_mock_service()

        with patch("operate.services.manage.Service.load", return_value=mock_service):
            result = manager.load_or_create(hash=svc_hash)

        assert result == mock_service

    def test_path_exists_with_template(self, tmp_path: Path) -> None:
        """When path exists and template provided, load and update."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        svc_hash = "QmTestHash"
        (services_dir / svc_hash).mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        mock_service = _make_mock_service()
        mock_template: t.Dict[str, t.Any] = {"name": "test", "hash": svc_hash}

        with patch("operate.services.manage.Service.load", return_value=mock_service):
            result = manager.load_or_create(
                hash=svc_hash, service_template=mock_template  # type: ignore
            )

        mock_service.update_user_params_from_template.assert_called_once_with(
            service_template=mock_template
        )
        assert result == mock_service

    def test_path_not_exists_no_template_raises(self, tmp_path: Path) -> None:
        """When path does not exist and no template, raise ValueError."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        with pytest.raises(ValueError, match="service_template.*cannot be None"):
            manager.load_or_create(hash="QmNew")

    def test_path_not_exists_with_template_calls_create(self, tmp_path: Path) -> None:
        """When path does not exist and template provided, call create()."""
        services_dir = tmp_path / "services"
        services_dir.mkdir()

        manager = ServiceManager(
            path=services_dir,
            keys_manager=MagicMock(),
            wallet_manager=MagicMock(),
            funding_manager=MagicMock(),
            logger=logging.getLogger("test"),
        )
        mock_service = _make_mock_service()
        mock_template: t.Dict[str, t.Any] = {"name": "test", "hash": "QmNew"}

        with patch.object(manager, "create", return_value=mock_service) as mock_create:
            result = manager.load_or_create(
                hash="QmNew",
                service_template=mock_template,  # type: ignore
                agent_addresses=["0x1"],
            )

        mock_create.assert_called_once_with(
            service_template=mock_template, agent_addresses=["0x1"], check_env=False
        )
        assert result == mock_service


class TestGetOnChainState:
    """Tests for _get_on_chain_state()."""

    def test_returns_non_existent_when_token_is_minus_one(self, tmp_path: Path) -> None:
        """Returns NON_EXISTENT when token == NON_EXISTENT_TOKEN."""
        from operate.operate_types import OnChainState

        manager = _make_manager(tmp_path)
        mock_service = MagicMock()
        mock_chain_data = MagicMock()
        mock_chain_data.token = NON_EXISTENT_TOKEN
        mock_chain_config = MagicMock()
        mock_chain_config.chain_data = mock_chain_data
        mock_service.chain_configs = {_CHAIN: mock_chain_config}

        result = manager._get_on_chain_state(service=mock_service, chain=_CHAIN)
        assert result == OnChainState.NON_EXISTENT

    def test_returns_state_from_sftxb_info(self, tmp_path: Path) -> None:
        """Calls sftxb.info and returns the on-chain state."""
        from operate.operate_types import OnChainState

        manager = _make_manager(tmp_path)
        mock_service = MagicMock()
        mock_chain_data = MagicMock()
        mock_chain_data.token = 42
        mock_chain_config = MagicMock()
        mock_chain_config.chain_data = mock_chain_data
        mock_chain_config.ledger_config = _make_ledger_config()
        mock_service.chain_configs = {_CHAIN: mock_chain_config}

        mock_sftxb = MagicMock()
        mock_sftxb.info.return_value = {"service_state": 4}  # DEPLOYED

        with patch.object(manager, "get_eth_safe_tx_builder", return_value=mock_sftxb):
            result = manager._get_on_chain_state(service=mock_service, chain=_CHAIN)

        assert result == OnChainState.DEPLOYED
        mock_sftxb.info.assert_called_once_with(token_id=42)


class TestGetOnChainMetadata:
    """Tests for _get_on_chain_metadata()."""

    def test_returns_empty_dict_for_non_existent_token(self, tmp_path: Path) -> None:
        """Returns {} when token == NON_EXISTENT_TOKEN."""
        manager = _make_manager(tmp_path)
        mock_chain_config = MagicMock()
        mock_chain_config.chain_data.token = NON_EXISTENT_TOKEN

        result = manager._get_on_chain_metadata(chain_config=mock_chain_config)
        assert result == {}

    def test_returns_json_on_successful_http(self, tmp_path: Path) -> None:
        """Fetches IPFS metadata and returns JSON."""
        manager = _make_manager(tmp_path)
        mock_chain_config = MagicMock()
        mock_chain_config.chain_data.token = 5
        mock_chain_config.ledger_config = _make_ledger_config()

        mock_sftxb = MagicMock()
        mock_sftxb.info.return_value = {"config_hash": "QmABC123"}

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"name": "my service"}

        with (
            patch.object(manager, "get_eth_safe_tx_builder", return_value=mock_sftxb),
            patch("operate.services.manage.requests.get", return_value=mock_resp),
        ):
            result = manager._get_on_chain_metadata(chain_config=mock_chain_config)

        assert result == {"name": "my service"}

    def test_raises_on_non_200_response(self, tmp_path: Path) -> None:
        """Raises ValueError when HTTP response is not 200."""
        manager = _make_manager(tmp_path)
        mock_chain_config = MagicMock()
        mock_chain_config.chain_data.token = 5
        mock_chain_config.ledger_config = _make_ledger_config()

        mock_sftxb = MagicMock()
        mock_sftxb.info.return_value = {"config_hash": "QmABC123"}

        mock_resp = MagicMock()
        mock_resp.status_code = 404

        with (
            patch.object(manager, "get_eth_safe_tx_builder", return_value=mock_sftxb),
            patch("operate.services.manage.requests.get", return_value=mock_resp),
        ):
            with pytest.raises(ValueError, match="on-chain metadata"):
                manager._get_on_chain_metadata(chain_config=mock_chain_config)


class TestGetMechConfigs:
    """Tests for get_mech_configs()."""

    def _make_ledger_api(self) -> MagicMock:
        """Create a mock ledger_api."""
        ledger_api = MagicMock()
        ledger_api.api.provider.endpoint_uri = _RPC
        return ledger_api

    def test_returns_default_when_no_staking_contract(self, tmp_path: Path) -> None:
        """Returns default MechMarketplaceConfig when staking contract is None."""
        manager = _make_manager(tmp_path)

        mock_sftxb = MagicMock()

        with (
            patch.object(manager, "get_eth_safe_tx_builder", return_value=mock_sftxb),
            patch("operate.services.manage.get_staking_contract", return_value=None),
        ):
            result = manager.get_mech_configs(
                chain=_CHAIN,
                ledger_api=self._make_ledger_api(),
                staking_program_id="no_staking",
            )

        assert isinstance(result, MechMarketplaceConfig)
        assert result.use_mech_marketplace is False
        assert result.mech_marketplace_address == ZERO_ADDRESS
        assert result.priority_mech_address == ZERO_ADDRESS
        assert result.priority_mech_service_id == 0

    def test_mech_comes_from_table(self, tmp_path: Path) -> None:
        """A program of the table gets its mech without any RPC call."""
        manager = _make_manager(tmp_path)
        ledger_api = MagicMock()

        with patch.object(manager, "get_eth_safe_tx_builder") as builder:
            configs = {
                program: manager.get_mech_configs(
                    chain=_CHAIN, ledger_api=ledger_api, staking_program_id=program
                )
                for program in ("omenstrat_viii", "pearl_beta_2")
            }

        builder.assert_not_called()
        assert ledger_api.mock_calls == []
        marketplace = "0x735FAAb1c4Ec41128c367AFb5c3baC73509f70bB"
        mech, service_id = DEFAULT_PRIORITY_MECH[marketplace]
        assert configs == {
            "omenstrat_viii": MechMarketplaceConfig(
                use_mech_marketplace=True,
                mech_marketplace_address=marketplace,
                priority_mech_address=mech,
                priority_mech_service_id=service_id,
            ),
            "pearl_beta_2": MechMarketplaceConfig(
                use_mech_marketplace=False,
                mech_marketplace_address=ZERO_ADDRESS,
                priority_mech_address=DIRECT_MECH.mech,
                priority_mech_service_id=0,
            ),
        }

    def _custom_contract_mech(
        self, tmp_path: Path, agent_mech: t.Any, marketplace: t.Any
    ) -> MechMarketplaceConfig:
        """Mech of a contract outside the table; an exception means no such call."""
        manager = _make_manager(tmp_path)
        activity, requester = MagicMock(), MagicMock()
        activity.get_instance.return_value.functions.agentMech.return_value.call.side_effect = [
            agent_mech
        ]
        requester.get_instance.return_value.functions.mechMarketplace.return_value.call.side_effect = [
            marketplace
        ]
        sftxb = MagicMock()
        sftxb.get_staking_params.return_value = {"activity_checker": "0xchecker"}
        with (
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch(
                "operate.services.manage.MechActivityContract.from_dir",
                return_value=activity,
            ),
            patch(
                "operate.services.manage.RequesterActivityCheckerContract.from_dir",
                return_value=requester,
            ),
        ):
            result = manager.get_mech_configs(
                chain=_CHAIN,
                ledger_api=self._make_ledger_api(),
                staking_program_id="0x5a4e000000000000000000000000000000000004",
            )
        for call in sftxb.get_staking_params.call_args_list:
            assert call.kwargs["staking_contract"].endswith("4")
        asked = [
            *activity.get_instance.call_args_list,
            *requester.get_instance.call_args_list,
        ]
        assert {call.kwargs["contract_address"] for call in asked} == {"0xchecker"}
        return result

    def test_custom_contract_known_mech_is_used(self, tmp_path: Path) -> None:
        """A contract outside the table gets the mech or marketplace it names, if known."""
        marketplace, (mech, service_id) = next(iter(DEFAULT_PRIORITY_MECH.items()))
        no_call = ContractLogicError("execution reverted")

        direct = self._custom_contract_mech(tmp_path, mech, no_call)
        assert not direct.use_mech_marketplace
        assert direct.priority_mech_address == mech

        through_marketplace = self._custom_contract_mech(tmp_path, no_call, marketplace)
        assert through_marketplace.use_mech_marketplace
        assert through_marketplace.mech_marketplace_address == marketplace
        assert through_marketplace.priority_mech_address == mech
        assert through_marketplace.priority_mech_service_id == service_id

    @pytest.mark.parametrize(
        ("agent_mech", "marketplace", "reason"),
        [
            (
                "0x5a4e000000000000000000000000000000000005",
                BadFunctionCallOutput(),
                "unknown mech 0x5a4e000000000000000000000000000000000005",
            ),
            (
                ContractLogicError("execution reverted"),
                "0x5a4e000000000000000000000000000000000006",
                "KeyError for marketplace='0x5a4e000000000000000000000000000000000006'",
            ),
            (
                BadFunctionCallOutput(),
                ContractLogicError("execution reverted"),
                "ContractLogicError for marketplace=None",
            ),
        ],
        ids=["unknown-mech", "unknown-marketplace", "none-named"],
    )
    def test_custom_contract_unknown_mech_uses_default(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        agent_mech: t.Any,
        marketplace: t.Any,
        reason: str,
    ) -> None:
        """A mech or marketplace Pearl doesn't know is replaced by the default mech."""
        result = self._custom_contract_mech(tmp_path, agent_mech, marketplace)
        (warning,) = [
            record.getMessage()
            for record in caplog.records
            if "No known mech" in record.getMessage()
        ]
        assert "contract 0x5a4e000000000000000000000000000000000004 on gnosis" in (
            warning
        )
        assert "activity_checker='0xchecker'" in warning
        assert warning.endswith(f"using the default one: {reason}")

        assert not result.use_mech_marketplace
        assert result.mech_marketplace_address == ZERO_ADDRESS
        assert result.priority_mech_address == DIRECT_MECH.mech

    @pytest.mark.parametrize(
        ("agent_mech", "marketplace"),
        [
            (ConnectionError("rpc down"), next(iter(DEFAULT_PRIORITY_MECH))),
            (ContractLogicError("execution reverted"), ConnectionError("rpc down")),
            (
                ContractLogicError("rate limit exceeded"),
                next(iter(DEFAULT_PRIORITY_MECH)),
            ),
            (BadFunctionCallOutput(), ContractLogicError("rate limit exceeded")),
        ],
        ids=["mech", "marketplace", "mech-with-data", "marketplace-with-data"],
    )
    def test_custom_contract_mech_needs_an_answer(
        self, tmp_path: Path, agent_mech: t.Any, marketplace: t.Any
    ) -> None:
        """A failed read stops the deployment instead of choosing the default mech."""
        with pytest.raises(
            (ConnectionError, ContractLogicError), match="rpc down|rate limit"
        ):
            self._custom_contract_mech(tmp_path, agent_mech, marketplace)


_SERVICE_SAFE = "0x5afe000000000000000000000000000000000001"
_OLAS_TOKEN = "0x01a5000000000000000000000000000000000001"  # nosec
_MASTER_SAFE = "0xd5afe00000000000000000000000000000000002"
_AGENT = "0xaaaa"
_NEW_SAFE = "0x5afe000000000000000000000000000000000002"
_INITIAL_FUNDING = {_AGENT: {ZERO_ADDRESS: 5}}
_STAKING_CONTRACT = STAKING[Chain.GNOSIS]["omenstrat_viii"]
_CURRENT_STAKING_CONTRACT = STAKING[Chain.GNOSIS]["pearl_beta_2"]
_STAKE = 50 * 10**18
_STAKING_PARAMS: t.Dict[str, t.Any] = {
    "staking_contract": _STAKING_CONTRACT,
    "agent_ids": [25],
    "service_registry": CONTRACTS[Chain.GNOSIS]["service_registry"],
    "service_registry_token_utility": CONTRACTS[Chain.GNOSIS][
        "service_registry_token_utility"
    ],
    "staking_token": OLAS[Chain.GNOSIS],
    "min_staking_deposit": _STAKE,
    "activity_checker": ZERO_ADDRESS,
    "additional_staking_tokens": {},
}
_RECOVERY_MODULE = "0x7ec0000000000000000000000000000000000003"


@contextmanager
def _patch_wallet_and_staking(
    staking_contract: t.Optional[str], wallet: str, owners: t.Sequence[str]
) -> t.Iterator[None]:
    """Set the target staking contract, the next new Agent Wallet and the owners of `wallet`."""

    def _new_wallet(
        chain: Chain, agent: str, service_id: int, **_: t.Any
    ) -> NewAgentWallet:
        assert (chain, agent) == (Chain.GNOSIS, _AGENT)
        return NewAgentWallet(salt=service_id, address=_NEW_SAFE)

    def _staking_contract(
        chain: t.Union[Chain, str], staking_program_id: str
    ) -> t.Optional[str]:
        return {
            (Chain.GNOSIS, "current_program"): _CURRENT_STAKING_CONTRACT,
            (Chain.GNOSIS, "target_program"): staking_contract,
        }[Chain(chain), staking_program_id]

    with (
        patch(
            "operate.services.manage.get_staking_contract",
            side_effect=_staking_contract,
        ),
        patch("operate.services.manage.get_asset_balance", return_value=10**30),
        patch("operate.services.manage.new_agent_wallet", side_effect=_new_wallet),
        patch(
            "operate.services.agent_wallet.get_owners",
            side_effect=lambda ledger_api, safe: (
                list(owners) if safe == wallet else ["0xother"]
            ),
        ),
    ):
        yield


def _patch_recovery_module_address() -> t.Any:
    """Point the recovery module of the test chain at ``_RECOVERY_MODULE``."""
    return patch(
        "operate.services.manage.CONTRACTS",
        {Chain.GNOSIS: {"recovery_module": _RECOVERY_MODULE}},
    )


_AS_REPORTED = "as reported"
_NFT_HASH = "bafybeig64atqaladigoc3ds4arltdu63wkdrk3gesjfvnfdmz35amv7faq"
# One case per failure _try_enable_recovery_module keeps (manage._ENABLE_ERRORS).
_each_kept_enable_error = pytest.mark.parametrize(
    "error",
    [
        RecoveryModuleNotEnabledError("agent tx failed"),
        InsufficientFundsException("no gas", chain=_CHAIN),
    ],
    ids=["module-not-enabled", "master-eoa-out-of-gas"],
)


def _make_manager_with_service(
    tmp_path: Path,
    token: int = 7,
    multisig: t.Optional[str] = _SERVICE_SAFE,
    **service_kwargs: t.Any,
) -> t.Tuple[ServiceManager, MagicMock, MagicMock]:
    """A manager with one Gnosis service minted as ``token``, and the Master Safe."""
    manager = _make_manager(tmp_path)
    service = _make_mock_service(**service_kwargs)
    chain_config = MagicMock()
    chain_config.chain_data.token = token
    chain_config.chain_data.multisig = multisig
    chain_config.chain_data.initial_funding_due = None
    service.get_initial_funding_amounts.return_value = {_CHAIN: _INITIAL_FUNDING}
    service.set_wallet_to_fund.side_effect = partial(
        Service.set_wallet_to_fund, service
    )
    chain_config.ledger_config = _make_ledger_config()
    service.chain_configs = {_CHAIN: chain_config}
    manager.wallet_manager.load.return_value.safes = {  # type: ignore
        Chain.GNOSIS: _MASTER_SAFE
    }
    return manager, service, chain_config


class TestIsRecoveryModuleEnabled:
    """Tests for _is_recovery_module_enabled()."""

    @pytest.mark.parametrize("enabled", [True, False])
    def test_asks_the_safe_about_the_chain_recovery_module(self, enabled: bool) -> None:
        """The given Safe is asked whether this chain's recovery module is enabled."""
        sftxb = MagicMock()
        with (
            _patch_recovery_module_address(),
            patch("operate.services.manage.registry_contracts") as mock_rc,
        ):
            mock_rc.gnosis_safe.is_module_enabled.return_value = {"enabled": enabled}
            result = ServiceManager._is_recovery_module_enabled(
                sftxb, _CHAIN, _SERVICE_SAFE
            )

        assert result is enabled
        mock_rc.gnosis_safe.is_module_enabled.assert_called_once_with(
            ledger_api=sftxb.ledger_api,
            contract_address=_SERVICE_SAFE,
            module_address=_RECOVERY_MODULE,
        )


class TestEnableRecoveryModule:
    """Tests for _enable_recovery_module()."""

    def _run(
        self,
        tmp_path: Path,
        owners: t.List[str],
        module_enabled: bool = False,
        token: int = 7,
        multisig: str = _SERVICE_SAFE,
        saved_multisig: t.Optional[str] = None,
        agent_settle_error: t.Optional[Exception] = None,
        master_settle_error: t.Optional[Exception] = None,
        exec_messages_error: t.Optional[Exception] = None,
        key_load_error: t.Optional[Exception] = None,
    ) -> t.Dict[str, t.Any]:
        """Run _enable_recovery_module against mocked chain state."""
        manager, service, _ = _make_manager_with_service(
            tmp_path, token=token, multisig=saved_multisig or multisig
        )
        service.agent_addresses = [_AGENT]
        manager.keys_manager.get_crypto_instance.side_effect = key_load_error

        sftxb = MagicMock()
        sftxb.info.return_value = {"multisig": multisig}
        sftxb.get_service_safe_owners.return_value = owners
        sftxb.get_enable_module_data.return_value = {"enable": "module"}
        sftxb.get_safe_b_exec_messages.return_value = (
            {"approve": "hash"},
            {"exec": "tx"},
        )
        agent_tx = MagicMock()
        agent_tx.add.return_value = agent_tx
        agent_tx.settle.side_effect = agent_settle_error
        sftxb.new_tx.return_value.settle.side_effect = master_settle_error
        sftxb.get_safe_b_exec_messages.side_effect = exec_messages_error

        error: t.Optional[Exception] = None
        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            _patch_recovery_module_address(),
            patch("operate.services.manage.registry_contracts") as mock_rc,
            patch(
                "operate.services.manage.EthSafeTxBuilder._new_tx",
                return_value=agent_tx,
            ) as new_agent_tx,
        ):
            mock_rc.gnosis_safe.is_module_enabled.return_value = {
                "enabled": module_enabled
            }
            try:
                manager._enable_recovery_module(
                    service_config_id="sc-test-id", chain=_CHAIN
                )
            except Exception as e:  # pylint: disable=broad-except
                error = e

        return {
            "error": error,
            "sftxb": sftxb,
            "agent_tx": agent_tx,
            "new_agent_tx": new_agent_tx,
            "keys_manager": manager.keys_manager,
        }

    @pytest.mark.parametrize(
        ("token", "multisig", "module_enabled"),
        [
            (NON_EXISTENT_TOKEN, _SERVICE_SAFE, False),
            (7, ZERO_ADDRESS, False),
            (7, _SERVICE_SAFE, True),
        ],
        ids=["not-minted", "no-safe", "already-enabled"],
    )
    def test_nothing_to_enable_sends_no_tx(
        self, tmp_path: Path, token: int, multisig: str, module_enabled: bool
    ) -> None:
        """No Safe yet, or the module already on: nothing is sent, nothing raised."""
        result = self._run(
            tmp_path,
            owners=[_AGENT],
            module_enabled=module_enabled,
            token=token,
            multisig=multisig,
        )

        assert result["error"] is None
        result["new_agent_tx"].assert_not_called()
        result["sftxb"].new_tx.assert_not_called()

    def test_another_wallet_than_the_saved_one_is_refused(self, tmp_path: Path) -> None:
        """The module is not enabled on an Agent Wallet other than the saved one."""
        result = self._run(tmp_path, owners=[_AGENT], saved_multisig=_NEW_SAFE)

        assert isinstance(result["error"], ReplyRefusedError)
        result["new_agent_tx"].assert_not_called()
        result["sftxb"].new_tx.assert_not_called()

    def test_agent_owned_safe_enables_module_with_agent_key(
        self, tmp_path: Path
    ) -> None:
        """The Agent Signer signs enableModule on its own Safe."""
        result = self._run(tmp_path, owners=[_AGENT])

        assert result["error"] is None
        result["keys_manager"].get_crypto_instance.assert_called_once_with(
            address=_AGENT
        )
        assert result["new_agent_tx"].call_args.kwargs["safe"] == _SERVICE_SAFE
        result["agent_tx"].add.assert_called_once_with({"enable": "module"})
        result["agent_tx"].settle.assert_called_once()
        result["sftxb"].new_tx.assert_not_called()

    def test_agent_owned_safe_out_of_gas_asks_for_gas(self, tmp_path: Path) -> None:
        """The Agent EOA cannot pay for its enableModule: the error says to fund it."""
        cause = InsufficientFundsException("no gas", chain=_CHAIN)
        result = self._run(tmp_path, owners=[_AGENT], agent_settle_error=cause)

        error = result["error"]
        assert isinstance(error, AgentCouldNotEnableRecoveryModuleError)
        assert error.__cause__ is cause
        assert f"Make sure the Agent EOA {_AGENT} holds enough gas" in str(error)

    def test_agent_key_that_cannot_be_loaded_is_not_left_to_the_owner_swap(
        self, tmp_path: Path
    ) -> None:
        """A missing Agent EOA key is a kept enable error, but not one the owner swap can fix."""
        cause = FileNotFoundError("keys/0xaaaa")
        result = self._run(tmp_path, owners=[_AGENT], key_load_error=cause)

        error = result["error"]
        assert isinstance(error, RecoveryModuleNotEnabledError)
        # The swap loads the same key, so a stepwise teardown must stop before it starts.
        assert not isinstance(error, AgentCouldNotEnableRecoveryModuleError)
        assert error.__cause__ is cause
        assert "Contact Pearl support" in str(error)
        result["new_agent_tx"].assert_not_called()

    def test_agent_owned_safe_raises_when_agent_tx_fails(self, tmp_path: Path) -> None:
        """A reverted or failed agent enableModule is not blamed on gas."""
        cause = RuntimeError("403 for url https://rpc.example/secret-key")
        result = self._run(tmp_path, owners=[_AGENT], agent_settle_error=cause)

        error = result["error"]
        assert error.__cause__ is cause
        assert _SERVICE_SAFE in str(error)
        assert "gas" not in str(error)
        assert "contact Pearl support" in str(error)
        assert "secret-key" not in str(error)
        # A stepwise teardown swaps this Safe to the Master Safe, which can enable it.
        assert isinstance(error, AgentCouldNotEnableRecoveryModuleError)

    def test_master_safe_owned_safe_enables_module_through_nested_safe_tx(
        self, tmp_path: Path
    ) -> None:
        """The Master Safe executes enableModule on the service Safe it owns."""
        result = self._run(tmp_path, owners=[_MASTER_SAFE])

        sftxb = result["sftxb"]
        assert result["error"] is None
        sftxb.get_enable_module_data.assert_called_once_with(
            module_address=_RECOVERY_MODULE, safe_address=_SERVICE_SAFE
        )
        sftxb.get_safe_b_exec_messages.assert_called_once_with(
            safe_b_address=_SERVICE_SAFE, txs=[{"enable": "module"}]
        )
        master_tx = sftxb.new_tx.return_value
        assert [c.args[0] for c in master_tx.add.call_args_list] == [
            {"approve": "hash"},
            {"exec": "tx"},
        ]
        master_tx.settle.assert_called_once()
        result["new_agent_tx"].assert_not_called()

    def test_master_safe_tx_failure_raises_actionable_error(
        self, tmp_path: Path
    ) -> None:
        """A reverted nested Safe tx surfaces as RecoveryModuleNotEnabledError."""
        cause = ChainInteractionError("reverted via https://rpc.example/secret-key")
        result = self._run(tmp_path, owners=[_MASTER_SAFE], master_settle_error=cause)

        error = result["error"]
        assert isinstance(error, RecoveryModuleNotEnabledError)
        assert error.__cause__ is cause
        assert "contact Pearl support" in str(error)
        assert "secret-key" not in str(error)
        assert not isinstance(error, AgentCouldNotEnableRecoveryModuleError)

    def test_master_safe_message_build_failure_raises_actionable_error(
        self, tmp_path: Path
    ) -> None:
        """An RPC failure while building the nested tx (nonce read) is not left raw."""
        cause = ConnectionError("read timed out")
        result = self._run(tmp_path, owners=[_MASTER_SAFE], exec_messages_error=cause)

        error = result["error"]
        assert isinstance(error, RecoveryModuleNotEnabledError)
        assert error.__cause__ is cause
        result["sftxb"].new_tx.return_value.settle.assert_not_called()

    def test_master_safe_out_of_gas_keeps_insufficient_funds_error(
        self, tmp_path: Path
    ) -> None:
        """The Master EOA gas shortfall keeps its own structured error."""
        cause = InsufficientFundsException("no gas", chain=_CHAIN)
        result = self._run(tmp_path, owners=[_MASTER_SAFE], master_settle_error=cause)

        assert result["error"] is cause

    @pytest.mark.parametrize(
        "owners",
        [["0xbbbb"], [_AGENT, _MASTER_SAFE], []],
        ids=["stranger", "agent-and-master", "none"],
    )
    def test_inconsistent_owners_raise_without_sending(
        self, tmp_path: Path, owners: t.List[str]
    ) -> None:
        """Any owner set other than the Agent EOA alone or the Master Safe alone raises; no tx is sent."""
        result = self._run(tmp_path, owners=owners)

        error = result["error"]
        assert isinstance(error, RecoveryModuleNotEnabledError)
        assert "Contact Pearl support" in str(error)
        assert not isinstance(error, AgentCouldNotEnableRecoveryModuleError)
        result["new_agent_tx"].assert_not_called()
        result["sftxb"].new_tx.assert_not_called()


class TestDeployRecoveryModuleGate:
    """Tests for the reuse gate of _deploy_service_onchain_from_safe()."""

    @_each_kept_enable_error
    def test_deploy_continues_when_module_cannot_be_enabled(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """A running service still restarts when the enable fails: it reuses no Safe."""
        run = self._run_deployed_update(tmp_path, None, error, is_update=False)

        run["enable"].assert_called_once()
        assert run["raised"] is None

    @pytest.mark.parametrize(
        "service_state",
        [
            OnChainState.PRE_REGISTRATION,
            OnChainState.ACTIVE_REGISTRATION,
            OnChainState.FINISHED_REGISTRATION,
            OnChainState.TERMINATED_BONDED,
        ],
    )
    @_each_kept_enable_error
    def test_reuse_deploy_stops_before_any_bond_tx(
        self, tmp_path: Path, service_state: OnChainState, error: Exception
    ) -> None:
        """A deploy that will reuse the Safe stops before activate or register is sent."""
        run = self._run_deployed_update(
            tmp_path, None, error, is_update=False, service_state=service_state
        )

        assert run["raised"] is error
        run["sftxb"].new_tx.assert_not_called()

    def _run_deployed_update(  # pylint: disable=too-many-locals
        self,
        tmp_path: Path,
        teardown_prefix: t.Optional[t.List[t.Any]],
        enable_effect: t.Any,
        terminate_effect: t.Any = None,
        cannot_unstake: bool = False,
        terminate_tears_down: bool = True,
        service_state: OnChainState = OnChainState.DEPLOYED,
        module_turns_on: bool = True,
        is_update: bool = True,
        multisig: str = _SERVICE_SAFE,
        deploy_goes_through: bool = False,
        home_chain: str = "ethereum",
        token: int = 7,
        minted_token: int = 42,
        staking_params: t.Optional[t.Callable[..., t.Dict]] = None,
        user_agent_id: int = 25,
        period_over: bool = False,
        saved_multisig: t.Optional[str] = _AS_REPORTED,
        multisig_after: t.Optional[str] = None,
        owners: t.Sequence[str] = (_AGENT,),
        staking_contract: t.Optional[str] = None,
        allow_custom_staking: bool = False,
        funding_due: t.Optional[t.Dict[str, t.Dict[str, int]]] = None,
        funding_error: t.Optional[Exception] = None,
        service_manager_error: t.Optional[Exception] = None,
    ) -> t.Dict[str, t.Any]:
        """Run an update of a service (DEPLOYED by default), ``enable_effect`` driving each enable.

        A successful enable turns the module on unless ``module_turns_on`` is false.

        ``terminate_effect`` defaults to stopping at the stepwise terminate. A terminate
        that returns tears down unless ``terminate_tears_down`` is false: the registry
        then reads PRE_REGISTRATION. Unless ``deploy_goes_through``, the deploy is
        stopped where ``get_deploy_data_from_safe`` would build it.
        """

        class _ReachedTeardown(Exception):
            """Raised by the stepwise terminate."""

        class _ReachedDeploy(Exception):
            """Raised where the deploy data would be built."""

        manager, service, chain_config = _make_manager_with_service(
            tmp_path,
            token=token,
            multisig=multisig if saved_multisig == _AS_REPORTED else saved_multisig,
            home_chain=home_chain,
        )
        chain_data = chain_config.chain_data
        chain_data.initial_funding_due = funding_due
        stored: t.List[t.Tuple[t.Any, t.Any]] = []
        service.store.side_effect = lambda: stored.append(
            (chain_data.multisig, chain_data.initial_funding_due)
        )
        funding = t.cast(MagicMock, manager.funding_manager)
        funding.fund_service_initial.side_effect = funding_error
        manager.allow_custom_staking = allow_custom_staking
        service.path = tmp_path
        service.description = "new description"
        service.service_public_id.return_value = "valory/trader:0.1.0"
        chain_config.chain_data.user_params.use_staking = staking_contract is not None
        chain_config.chain_data.user_params.nft = _NFT_HASH
        chain_config.chain_data.user_params.staking_program_id = "target_program"
        # The on-chain agent: only the description decides whether this is an update.
        chain_config.chain_data.user_params.agent_id = user_agent_id
        sftxb = MagicMock()
        sftxb.check_service_manager.side_effect = service_manager_error
        staking_manager = MagicMock()
        staking_manager.has_served_minimum_staking_duration.return_value = period_over
        if multisig_after is None:
            multisig_after = _NEW_SAFE if multisig == ZERO_ADDRESS else multisig

        def _info(**_: t.Any) -> t.Dict[str, t.Any]:
            deployed = sftxb.get_deploy_data_from_safe.called
            return {
                "service_state": service_state.value,
                "instances": [_AGENT],
                "multisig": multisig_after if deployed else multisig,
                "canonical_agents": [25],
            }

        sftxb.info.side_effect = _info
        sftxb.get_agent_bond.return_value = _STAKE
        if deploy_goes_through:
            sftxb.get_deploy_data_from_safe.return_value = []
        else:
            sftxb.get_deploy_data_from_safe.side_effect = _ReachedDeploy
        if not is_update:
            # The current and target staking params agree, so nothing triggers an update.
            sftxb.get_staking_params.return_value = {
                "agent_ids": [25],
                "staking_token": ZERO_ADDRESS,
                "min_staking_deposit": 1,
                "activity_checker": ZERO_ADDRESS,
                "service_registry": ZERO_ADDRESS,
            }
        if staking_params is not None:
            sftxb.get_staking_params.side_effect = staking_params
        terminate = MagicMock(
            side_effect=(
                _ReachedTeardown if terminate_effect is None else terminate_effect
            )
        )

        def _state(**_: t.Any) -> OnChainState:
            torn_down = (
                terminate_tears_down
                and terminate.called
                and terminate.side_effect is not _ReachedTeardown
            )
            return OnChainState.PRE_REGISTRATION if torn_down else service_state

        enabled: t.List[bool] = []

        def _enable(**kwargs: t.Any) -> None:
            if isinstance(enable_effect, BaseException):
                raise enable_effect
            if callable(enable_effect):
                enable_effect(**kwargs)
            enabled.append(True)

        enable = MagicMock(side_effect=_enable)

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_enable_recovery_module", enable),
            patch.object(
                manager,
                "_get_current_staking_program",
                return_value="current_program",
            ),
            patch.object(
                manager,
                "_get_on_chain_metadata",
                return_value={
                    "code_uri": "ipfs://hash",
                    "description": "old" if is_update else service.description,
                },
            ),
            patch.object(manager, "_get_on_chain_state", side_effect=_state),
            patch.object(
                manager, "_build_update_teardown_prefix", return_value=teardown_prefix
            ) as build_prefix,
            patch.object(
                manager, "_is_staking_locked", return_value=cannot_unstake
            ) as cannot_unstake_yet,
            patch.object(manager, "terminate_service_on_chain_from_safe", terminate),
            patch.object(
                manager, "_execute_recovery_module_flow_from_safe"
            ) as recovery_flow,
            patch.object(
                manager, "_unstake_service_on_chain_from_safe_unlocked"
            ) as unstake,
            patch(
                "operate.services.manage.StakingManager", return_value=staking_manager
            ),
            patch(
                "operate.services.manage.registry_contracts.gnosis_safe.is_module_enabled",
                side_effect=lambda **_: {"enabled": bool(enabled) and module_turns_on},
            ),
            patch(
                "operate.services.manage.registry_contracts.service_registry.process_receipt",
                return_value={"events": [{"args": {"serviceId": minted_token}}]},
            ),
            _patch_wallet_and_staking(staking_contract, multisig_after, owners),
            patch.dict("os.environ", {}),
        ):
            try:
                manager._deploy_service_onchain_from_safe(
                    service_config_id="sc-test-id", chain=_CHAIN
                )
                raised: t.Optional[BaseException] = None
            except Exception as e:  # pylint: disable=broad-except
                raised = e
        return {
            "raised": raised,
            "terminate": terminate,
            "sftxb": sftxb,
            "enable": enable,
            "cannot_unstake_yet": cannot_unstake_yet,
            "recovery_flow": recovery_flow,
            "unstake": unstake,
            "manager": manager,
            "service": service,
            "chain_data": chain_config.chain_data,
            "stored": stored,
            "build_prefix": build_prefix,
            "reached_teardown": isinstance(raised, _ReachedTeardown),
            "reached_deploy": isinstance(raised, _ReachedDeploy),
        }

    @pytest.mark.parametrize(
        ("multisig", "funded"),
        [(ZERO_ADDRESS, True), (_SERVICE_SAFE, False)],
        ids=["new-safe", "reused-safe"],
    )
    def test_a_resumed_deploy_funds_the_agent_only_for_a_new_safe(
        self, tmp_path: Path, multisig: str, funded: bool
    ) -> None:
        """A new Safe gets its initial funding; a reused one already holds the agent's funds."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            terminate_effect=lambda **_: None,
            terminate_tears_down=False,
            service_state=OnChainState.FINISHED_REGISTRATION,
            multisig=multisig,
            deploy_goes_through=True,
        )

        kwargs = run["sftxb"].get_deploy_data_from_safe.call_args.kwargs
        assert (kwargs["new_wallet_salt"] is not None) is funded
        assert run["manager"].funding_manager.fund_service_initial.called is funded

    @staticmethod
    def _service_id_updates(run: t.Dict[str, t.Any]) -> t.List[t.Dict[str, t.Any]]:
        """The env-var updates of a run that carry SERVICE_ID."""
        return [
            call.args[0]
            for call in run["service"].update_env_variables_values.call_args_list
            if "SERVICE_ID" in call.args[0]
        ]

    @pytest.mark.parametrize(
        ("home_chain", "expected"),
        [(_CHAIN, [7]), ("ethereum", [])],
        ids=["home-chain", "other-chain"],
    )
    def test_a_deploy_passes_the_service_id_on_its_home_chain(
        self, tmp_path: Path, home_chain: str, expected: t.List[int]
    ) -> None:
        """SERVICE_ID is the service's token, and is set only for the home chain."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            terminate_effect=lambda **_: None,
            terminate_tears_down=False,
            service_state=OnChainState.FINISHED_REGISTRATION,
            deploy_goes_through=True,
            home_chain=home_chain,
        )

        assert run["raised"] is None
        updates = self._service_id_updates(run)
        assert [update["SERVICE_ID"] for update in updates] == expected

    def test_a_first_deploy_passes_the_newly_minted_service_id(
        self, tmp_path: Path
    ) -> None:
        """A service minted during the deploy gets its new token, never NON_EXISTENT_TOKEN."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            service_state=OnChainState.NON_EXISTENT,
            is_update=False,
            deploy_goes_through=True,
            home_chain=_CHAIN,
            token=NON_EXISTENT_TOKEN,
            minted_token=42,
        )

        assert run["raised"] is None
        updates = self._service_id_updates(run)
        assert [update["SERVICE_ID"] for update in updates] == [42]
        assert "SAFE_CONTRACT_ADDRESSES" in updates[0]

    @staticmethod
    def _no_staking_params(
        current_staking_token: str = ZERO_ADDRESS,
    ) -> t.Callable[..., t.Dict]:
        """Return the fallback params, as with no staking contract; the first call is the current program."""
        calls: t.List[None] = []

        def _params(fallback_params: t.Optional[t.Dict] = None, **_: t.Any) -> t.Dict:
            calls.append(None)
            if len(calls) == 1:
                return {
                    **t.cast(t.Dict, fallback_params),
                    "staking_token": current_staking_token,
                }
            return t.cast(t.Dict, fallback_params)

        return _params

    @pytest.mark.parametrize(
        "current_staking_token",
        [ZERO_ADDRESS, _OLAS_TOKEN],
        ids=["unstaked", "staked"],
    )
    def test_a_no_staking_deploy_does_not_re_register(
        self, tmp_path: Path, current_staking_token: str
    ) -> None:
        """Neither the template's agent id nor leaving the staking token re-registers the service."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=False,
            deploy_goes_through=True,
            staking_params=self._no_staking_params(current_staking_token),
            user_agent_id=14,
        )

        assert run["raised"] is None
        run["build_prefix"].assert_not_called()
        run["terminate"].assert_not_called()
        run["sftxb"].get_mint_tx_data.assert_not_called()

    @pytest.mark.parametrize("period_over", [True, False])
    def test_a_no_staking_deploy_unstakes_once_the_period_is_over(
        self, tmp_path: Path, period_over: bool
    ) -> None:
        """A staked service with a no_staking target is unstaked only after its minimum period."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=False,
            deploy_goes_through=True,
            staking_params=self._no_staking_params(_OLAS_TOKEN),
            period_over=period_over,
        )

        assert run["raised"] is None
        run["sftxb"].can_unstake.assert_not_called()
        if period_over:
            run["unstake"].assert_called_once_with(
                service_config_id="sc-test-id",
                chain=_CHAIN,
                staking_program_id="current_program",
            )
        else:
            run["unstake"].assert_not_called()

    @pytest.mark.parametrize("module_turns_on", [True, False])
    def test_a_resumed_deploy_decides_reuse_at_the_legacy_deploy_step(
        self, tmp_path: Path, module_turns_on: bool
    ) -> None:
        """Resumed from FINISHED_REGISTRATION, the stepwise deploy also refuses a Safe without the module."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            terminate_effect=lambda **_: None,
            terminate_tears_down=False,
            service_state=OnChainState.FINISHED_REGISTRATION,
            module_turns_on=module_turns_on,
        )

        if module_turns_on:
            assert run["reached_deploy"]
            kwargs = run["sftxb"].get_deploy_data_from_safe.call_args.kwargs
            assert kwargs["new_wallet_salt"] is None
        else:
            assert isinstance(run["raised"], RecoveryModuleNotEnabledError)
            run["sftxb"].get_deploy_data_from_safe.assert_not_called()

    def test_a_resumed_stepwise_update_still_reaches_the_owner_swap(
        self, tmp_path: Path
    ) -> None:
        """Torn down by an earlier update, the service still gets the swap that fixes the agent's enable."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            AgentCouldNotEnableRecoveryModuleError("agent tx failed"),
            service_state=OnChainState.PRE_REGISTRATION,
        )

        assert run["reached_teardown"]
        run["sftxb"].new_tx.assert_not_called()

    def test_a_redeploy_with_no_swap_to_come_stops_on_the_agent_failure(
        self, tmp_path: Path
    ) -> None:
        """Not an update, so nothing will swap the Safe: stop before any activate/register tx."""
        error = AgentCouldNotEnableRecoveryModuleError("agent tx failed")
        run = self._run_deployed_update(
            tmp_path,
            None,
            error,
            service_state=OnChainState.PRE_REGISTRATION,
            is_update=False,
        )

        assert run["raised"] is error
        run["terminate"].assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    @_each_kept_enable_error
    def test_deployed_update_stops_before_a_stepwise_teardown(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """A stepwise teardown that cannot fix the module stops before unstake/terminate."""
        run = self._run_deployed_update(tmp_path, None, error)

        assert run["raised"] is error
        run["terminate"].assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    @_each_kept_enable_error
    def test_deployed_update_in_the_staking_lock_window_goes_ahead(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """Locked in staking, the gate lets the update reach terminate and passes its lock answer on."""
        run = self._run_deployed_update(tmp_path, None, error, cannot_unstake=True)

        assert run["reached_teardown"]
        run["cannot_unstake_yet"].assert_called_once_with(
            chain=_CHAIN,
            sftxb=run["sftxb"],
            service_id=7,
            current_staking_program="current_program",
        )
        assert run["build_prefix"].call_args.kwargs["staking_locked"] is True
        assert run["terminate"].call_args.kwargs["staking_locked"] is True

    @_each_kept_enable_error
    def test_deployed_update_in_the_staking_lock_window_tears_nothing_down(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """Locked in staking, terminate sends nothing: the run ends with no teardown or reuse."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            error,
            cannot_unstake=True,
            terminate_effect=lambda **_: None,
            terminate_tears_down=False,
        )

        assert run["raised"] is None
        run["terminate"].assert_called_once()
        run["recovery_flow"].assert_not_called()
        run["sftxb"].get_deploy_data_from_safe.assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    def test_deployed_update_reuses_the_safe_once_the_owner_swap_lets_the_master_safe_enable(
        self, tmp_path: Path
    ) -> None:
        """The agent's enable fails; terminate swaps the Safe; the Master Safe then enables it."""
        enable_calls: t.List[bool] = []

        def _enable(**_: t.Any) -> None:
            swapped = run_terminate.called
            enable_calls.append(swapped)
            if not swapped:
                raise AgentCouldNotEnableRecoveryModuleError("agent tx failed")

        run_terminate = MagicMock(return_value=None)
        run = self._run_deployed_update(
            tmp_path, None, _enable, terminate_effect=run_terminate
        )

        assert run["reached_deploy"]
        run["terminate"].assert_called_once()
        # Deploy start (agent-owned, fails), then _resolve_safe_reuse after the swap.
        assert enable_calls == [False, True]
        assert (
            run["sftxb"].get_deploy_data_from_safe.call_args.kwargs["new_wallet_salt"]
            is None
        )

    def test_deployed_update_reports_a_failed_agent_funding_after_the_teardown(
        self, tmp_path: Path
    ) -> None:
        """Terminate cannot fund the Agent EOA for the swap: its funding error is raised, not hidden."""
        funding_error = InsufficientFundsException("no gas", chain=_CHAIN)

        run = self._run_deployed_update(
            tmp_path,
            None,
            AgentCouldNotEnableRecoveryModuleError("agent tx failed"),
            terminate_effect=funding_error,
        )

        assert run["raised"] is funding_error
        run["sftxb"].get_deploy_data_from_safe.assert_not_called()

    def test_batched_update_refuses_the_reuse_before_sending_the_batch(
        self, tmp_path: Path
    ) -> None:
        """An update folded into one batch refuses the reuse before the batch settles."""
        error = RecoveryModuleNotEnabledError("agent tx failed")

        run = self._run_deployed_update(tmp_path, [({"to": "0x1"}, "unstake")], error)

        assert run["raised"] is error
        run["terminate"].assert_not_called()
        run["sftxb"].new_tx.assert_called_once()
        run["sftxb"].get_register_instances_data.assert_called_once()
        run["sftxb"].new_tx.return_value.settle.assert_not_called()
        run["sftxb"].get_deploy_data_from_safe.assert_not_called()

    def test_batched_update_reuses_the_safe_once_the_module_is_on(
        self, tmp_path: Path
    ) -> None:
        """An update folded into one batch deploys with the reused Safe and no initial funding."""
        run = self._run_deployed_update(
            tmp_path,
            [({"to": "0x1"}, "unstake")],
            None,
            deploy_goes_through=True,
        )

        kwargs = run["sftxb"].get_deploy_data_from_safe.call_args.kwargs
        assert kwargs["new_wallet_salt"] is None
        run["terminate"].assert_not_called()
        run["manager"].funding_manager.fund_service_initial.assert_not_called()

    # The registry state decides the path: one batch, or step by step.
    _both_paths = pytest.mark.parametrize(
        "service_state",
        [OnChainState.PRE_REGISTRATION, OnChainState.FINISHED_REGISTRATION],
        ids=["batch", "stepwise"],
    )

    @_both_paths
    @pytest.mark.parametrize(
        ("multisig_after", "owners", "accepted"),
        [
            (_NEW_SAFE, [_AGENT], True),
            (_SERVICE_SAFE, [_AGENT], False),
            (ZERO_ADDRESS, [_AGENT], False),
            (_NEW_SAFE, [_MASTER_SAFE], False),
            (_NEW_SAFE, [_AGENT, _MASTER_SAFE], False),
            (_NEW_SAFE, [], False),
        ],
        ids=["expected", "other", "none", "other-owner", "extra-owner", "no-owner"],
    )
    def test_new_agent_wallet_is_verified(
        self,
        tmp_path: Path,
        service_state: OnChainState,
        multisig_after: str,
        owners: t.List[str],
        accepted: bool,
    ) -> None:
        """A new Agent Wallet is saved and funded only at its address and with its owner."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=False,
            service_state=service_state,
            multisig=ZERO_ADDRESS,
            multisig_after=multisig_after,
            owners=owners,
            deploy_goes_through=True,
        )

        kwargs = run["sftxb"].get_deploy_data_from_safe.call_args.kwargs
        assert kwargs["new_wallet_salt"] == 7  # worked out for service 7
        fund = run["manager"].funding_manager.fund_service_initial
        if accepted:
            assert run["raised"] is None
            assert run["chain_data"].multisig == _NEW_SAFE
            fund.assert_called_once_with(run["service"], Chain.GNOSIS, retry=False)
            assert run["stored"][-1] == (_NEW_SAFE, _INITIAL_FUNDING)
        else:
            assert isinstance(run["raised"], ReplyRefusedError)
            assert run["chain_data"].multisig == ZERO_ADDRESS
            fund.assert_not_called()

    @pytest.mark.parametrize(
        ("owners", "accepted"), [([_AGENT], True), ([_MASTER_SAFE], False)]
    )
    def test_reused_agent_wallet_checks_current_owner(
        self, tmp_path: Path, owners: t.List[str], accepted: bool
    ) -> None:
        """A reused Agent Wallet is accepted once the agent's current key owns it."""
        run = self._run_deployed_update(
            tmp_path,
            [({"to": "0x1"}, "unstake")],
            None,
            owners=owners,
            deploy_goes_through=True,
        )

        assert run["sftxb"].new_tx.return_value.settle.called
        assert (run["raised"] is None) is accepted
        if not accepted:
            assert isinstance(run["raised"], ReplyRefusedError)

    @pytest.mark.parametrize("reported", [_NEW_SAFE, ZERO_ADDRESS])
    def test_saved_agent_wallet_mismatch_is_refused(
        self, tmp_path: Path, reported: str
    ) -> None:
        """Another Agent Wallet than the saved one stops the setup before any transaction."""
        run = self._run_deployed_update(
            tmp_path, None, None, multisig=reported, saved_multisig=_SERVICE_SAFE
        )

        assert isinstance(run["raised"], ReplyRefusedError)
        assert run["chain_data"].multisig == _SERVICE_SAFE
        run["enable"].assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    @pytest.mark.parametrize("saved", [ZERO_ADDRESS, NON_EXISTENT_MULTISIG])
    def test_unsaved_agent_wallet_is_checked_before_it_is_saved(
        self, tmp_path: Path, saved: t.Optional[str]
    ) -> None:
        """With none saved, the reported Agent Wallet is checked before any transaction."""
        with patch(
            "operate.services.manage.check_unsaved_wallet",
            side_effect=ReplyRefusedError("no creation"),
        ) as check:
            run = self._run_deployed_update(tmp_path, None, None, saved_multisig=saved)

        assert isinstance(run["raised"], ReplyRefusedError)
        assert check.call_args.kwargs["reported"] == _SERVICE_SAFE
        assert check.call_args.kwargs["service_id"] == 7
        assert check.call_args.kwargs["chain"] == Chain.GNOSIS
        assert check.call_args.kwargs["agent"] == _AGENT
        assert check.call_args.kwargs["master_safe"] == _MASTER_SAFE
        assert run["chain_data"].multisig == saved
        run["sftxb"].new_tx.assert_not_called()

    def test_unsaved_agent_wallet_is_funded_after_an_interrupted_run(
        self, tmp_path: Path
    ) -> None:
        """A wallet that an earlier run created but did not save is saved and topped up."""
        with patch("operate.services.manage.check_unsaved_wallet"):
            run = self._run_deployed_update(
                tmp_path,
                None,
                None,
                is_update=False,
                deploy_goes_through=True,
                saved_multisig=ZERO_ADDRESS,
            )

        assert run["raised"] is None
        assert run["chain_data"].multisig == _SERVICE_SAFE
        run["manager"].funding_manager.fund_service_initial.assert_called_once_with(
            run["service"], Chain.GNOSIS, retry=True
        )

    def test_unsaved_agent_wallet_is_saved_before_an_update_tears_down(
        self, tmp_path: Path
    ) -> None:
        """An update needs the address for the teardown, and the funding still follows."""
        with patch("operate.services.manage.check_unsaved_wallet"):
            run = self._run_deployed_update(
                tmp_path, None, None, saved_multisig=NON_EXISTENT_MULTISIG
            )

        assert run["reached_teardown"]
        chain_data = run["build_prefix"].call_args.kwargs["chain_data"]
        assert chain_data.multisig == _SERVICE_SAFE
        assert chain_data.initial_funding_due == _INITIAL_FUNDING
        assert run["stored"][0] == (_SERVICE_SAFE, _INITIAL_FUNDING)

    def test_another_agent_wallet_after_the_deployment_is_refused(
        self, tmp_path: Path
    ) -> None:
        """The wallet accepted at the start is still the one compared at the end."""
        with patch("operate.services.manage.check_unsaved_wallet"):
            run = self._run_deployed_update(
                tmp_path,
                [({"to": "0x1"}, "unstake")],
                None,
                saved_multisig=NON_EXISTENT_MULTISIG,
                multisig_after=_NEW_SAFE,
                deploy_goes_through=True,
            )

        assert isinstance(run["raised"], ReplyRefusedError)
        assert run["chain_data"].multisig == _SERVICE_SAFE

    def test_failed_initial_funding_is_repeated(self, tmp_path: Path) -> None:
        """The initial funding stays due if it fails, and the next deployment sends it."""
        error = RuntimeError("rpc down")
        first = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=False,
            service_state=OnChainState.FINISHED_REGISTRATION,
            multisig=ZERO_ADDRESS,
            deploy_goes_through=True,
            funding_error=error,
        )

        assert first["raised"] is error
        assert first["stored"][-1] == (_NEW_SAFE, _INITIAL_FUNDING)

        retry = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=False,
            multisig=_NEW_SAFE,
            funding_due=_INITIAL_FUNDING,
        )

        assert retry["raised"] is None
        retry["manager"].funding_manager.fund_service_initial.assert_called_once_with(
            retry["service"], Chain.GNOSIS, retry=True
        )

    @pytest.mark.parametrize(
        ("is_update", "accepted"),
        [(False, False), (True, True)],
        ids=["retry", "locked"],
    )
    def test_owners_of_a_deployed_service_are_checked_again(
        self, tmp_path: Path, is_update: bool, accepted: bool
    ) -> None:
        """A Retry repeats the check; an update that waits for its staking period doesn't."""
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=is_update,
            cannot_unstake=True,
            terminate_effect=lambda **_: None,
            terminate_tears_down=False,
            owners=[_MASTER_SAFE],
        )

        assert (run["raised"] is None) is accepted
        if not accepted:
            assert isinstance(run["raised"], ReplyRefusedError)

    @pytest.mark.parametrize(
        ("service_state", "is_update", "refused"),
        [
            (OnChainState.PRE_REGISTRATION, False, True),
            (OnChainState.FINISHED_REGISTRATION, False, True),
            (OnChainState.DEPLOYED, True, True),
            (OnChainState.DEPLOYED, False, False),
        ],
        ids=["batch", "stepwise", "update", "restart"],
    )
    def test_other_service_manager_is_refused_before_any_transaction(
        self,
        tmp_path: Path,
        service_state: OnChainState,
        is_update: bool,
        refused: bool,
    ) -> None:
        """Another service manager stops every deployment, but not a restart."""
        error = ReplyRefusedError("other service manager")
        run = self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=is_update,
            service_state=service_state,
            service_manager_error=error,
        )

        assert run["raised"] is (error if refused else None)
        assert run["enable"].called is not refused
        run["terminate"].assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    @pytest.mark.parametrize("recovers", [True, False])
    def test_owner_check_is_skipped_only_after_a_recovery_in_the_batch(
        self, tmp_path: Path, recovers: bool
    ) -> None:
        """The deploy skips the owner check when the batch first recovers the Safe."""
        run = self._run_deployed_update(
            tmp_path,
            [({"to": "0x1"}, "recover_access" if recovers else "unstake")],
            None,
            deploy_goes_through=True,
        )

        kwargs = run["sftxb"].get_deploy_data_from_safe.call_args.kwargs
        assert kwargs["skip_owner_check"] is recovers

    def _run_staked_deploy(
        self,
        tmp_path: Path,
        service_state: OnChainState,
        params: t.Dict[str, t.Any],
        **kwargs: t.Any,
    ) -> t.Dict[str, t.Any]:
        """Deploy into a staking contract that answers with ``params``."""
        return self._run_deployed_update(
            tmp_path,
            None,
            None,
            is_update=False,
            service_state=service_state,
            deploy_goes_through=True,
            staking_params=lambda **_: dict(params),
            **{"staking_contract": _STAKING_CONTRACT, **kwargs},
        )

    @pytest.mark.parametrize(
        ("service_state", "approvals"),
        [
            (OnChainState.PRE_REGISTRATION, 2),
            (OnChainState.ACTIVE_REGISTRATION, 1),
        ],
        ids=["batch", "stepwise"],
    )
    def test_stake_uses_table_values(
        self, tmp_path: Path, service_state: OnChainState, approvals: int
    ) -> None:
        """The bond approvals carry the stake, token and spender of the tables."""
        run = self._run_staked_deploy(tmp_path, service_state, _STAKING_PARAMS)

        assert run["raised"] is None
        assert [
            call.kwargs for call in run["sftxb"].get_erc20_approval_data.mock_calls
        ] == [
            {
                "spender": CONTRACTS[Chain.GNOSIS]["service_registry_token_utility"],
                "amount": _STAKE,
                "erc20_contract": OLAS[Chain.GNOSIS],
            }
        ] * approvals

    @pytest.mark.parametrize(
        ("service_state", "in_batch"),
        [(OnChainState.PRE_REGISTRATION, True), (OnChainState.NON_EXISTENT, False)],
        ids=["batch", "mint"],
    )
    def test_a_switch_of_programs_stakes_in_the_new_one(
        self, tmp_path: Path, service_state: OnChainState, in_batch: bool
    ) -> None:
        """The checks, the slots, the rewards and the stake all use the target program."""
        run = self._run_staked_deploy(tmp_path, service_state, _STAKING_PARAMS)

        assert run["raised"] is None
        sftxb = run["sftxb"]
        contracts = [
            call.kwargs["staking_contract"]
            for call in sftxb.get_staking_params.mock_calls
        ]
        assert contracts[0] == _STAKING_CONTRACT  # checked before anything else
        assert _CURRENT_STAKING_CONTRACT in contracts
        slots = sftxb.staking_slots_available
        assert slots.called
        for call in slots.call_args_list:
            assert call.kwargs == {"staking_contract": _STAKING_CONTRACT}
        if in_batch:
            sftxb.staking_rewards_available.assert_called_once_with(_STAKING_CONTRACT)
            for build in (sftxb.get_staking_approval_data, sftxb.get_staking_data):
                assert build.call_args.kwargs["staking_contract"] == _STAKING_CONTRACT

    @_both_paths
    @pytest.mark.parametrize(
        "changed",
        [
            {"staking_token": _OLAS_TOKEN},
            {"min_staking_deposit": _STAKE + 1},
            {"service_registry_token_utility": _RECOVERY_MODULE},
            {"service_registry": _RECOVERY_MODULE},
            {"additional_staking_tokens": {_OLAS_TOKEN: 1}},
            {"agent_ids": [999]},
        ],
        ids=lambda changed: next(iter(changed)),
    )
    def test_stake_refuses_mismatch(
        self, tmp_path: Path, service_state: OnChainState, changed: t.Dict[str, t.Any]
    ) -> None:
        """Staking values other than the tables' are refused before anything is signed."""
        run = self._run_staked_deploy(
            tmp_path, service_state, {**_STAKING_PARAMS, **changed}
        )

        assert isinstance(run["raised"], ReplyRefusedError)
        assert next(iter(changed)) in str(run["raised"])
        run["enable"].assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    @_both_paths
    def test_pearl_refuses_unknown_staking_contract(
        self, tmp_path: Path, service_state: OnChainState
    ) -> None:
        """A staking contract outside the table is refused before anything is signed."""
        run = self._run_staked_deploy(
            tmp_path, service_state, _STAKING_PARAMS, staking_contract=_NEW_SAFE
        )

        assert isinstance(run["raised"], ReplyRefusedError)
        run["enable"].assert_not_called()
        run["sftxb"].new_tx.assert_not_called()

    def test_quickstart_accepts_custom_staking_contract(self, tmp_path: Path) -> None:
        """With custom contracts allowed, the stake and tokens come from the contract."""
        run = self._run_staked_deploy(
            tmp_path,
            OnChainState.PRE_REGISTRATION,
            {
                **_STAKING_PARAMS,
                "staking_token": _OLAS_TOKEN,
                "additional_staking_tokens": {_RECOVERY_MODULE: 3},
            },
            staking_contract=_NEW_SAFE,
            allow_custom_staking=True,
        )

        assert run["raised"] is None
        approvals = run["sftxb"].get_erc20_approval_data.mock_calls
        assert [call.kwargs["erc20_contract"] for call in approvals] == [
            _OLAS_TOKEN,
            _OLAS_TOKEN,
            _RECOVERY_MODULE,
        ]
        assert approvals[-1].kwargs["spender"] == _NEW_SAFE

    @pytest.mark.parametrize("chosen_by_user", [True, False])
    def test_user_mech_is_kept(self, tmp_path: Path, chosen_by_user: bool) -> None:
        """A mech the user chose replaces the one of the table."""
        env_variables = {
            name: {"provision_type": ServiceEnvProvisionType.USER, "value": value}
            for name, value in (
                ("PRIORITY_MECH_ADDRESS", _NEW_SAFE),
                ("PRIORITY_MECH_SERVICE_ID", 99),
            )
        }
        service = _make_mock_service()
        service.env_variables = env_variables if chosen_by_user else {}
        with patch(f"{__name__}._make_mock_service", return_value=service):
            run = self._run_staked_deploy(
                tmp_path, OnChainState.PRE_REGISTRATION, _STAKING_PARAMS
            )

        config = next(
            json.loads(call.args[0]["MECH_MARKETPLACE_CONFIG"])
            for call in run["service"].update_env_variables_values.call_args_list
            if "MECH_MARKETPLACE_CONFIG" in call.args[0]
        )
        terms = get_staking_terms(Chain.GNOSIS, _STAKING_CONTRACT)
        assert terms is not None
        assert config["mech_marketplace_address"] == terms.mech.marketplace
        assert (
            config["priority_mech_address"],
            config["priority_mech_service_id"],
        ) == (
            (_NEW_SAFE, 99)
            if chosen_by_user
            else (terms.mech.mech, terms.mech.service_id)
        )


class TestExecuteRecoveryModuleFlowFromSafe:
    """Tests for _execute_recovery_module_flow_from_safe(), run after a stepwise teardown."""

    def _run(
        self,
        tmp_path: Path,
        token: int = 7,
        multisig: str = _SERVICE_SAFE,
        owners: t.Sequence[str] = (_MASTER_SAFE,),
        module_enabled: bool = False,
        state: OnChainState = OnChainState.PRE_REGISTRATION,
        enable_error: t.Optional[Exception] = None,
    ) -> t.Dict[str, t.Any]:
        """Run the flow against mocked chain state."""
        manager, service, _ = _make_manager_with_service(tmp_path, token=token)
        sftxb = MagicMock()
        sftxb.info.return_value = {"multisig": multisig, "service_state": state.value}
        sftxb.get_service_safe_owners.return_value = list(owners)
        error: t.Optional[Exception] = None
        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "_is_recovery_module_enabled", return_value=module_enabled
            ),
            patch.object(
                manager, "_enable_recovery_module", side_effect=enable_error
            ) as enable,
        ):
            try:
                manager._execute_recovery_module_flow_from_safe(
                    service_config_id="sc-test-id", chain=_CHAIN
                )
            except Exception as e:  # pylint: disable=broad-except
                error = e
        return {"error": error, "sftxb": sftxb, "enable": enable}

    @pytest.mark.parametrize(
        ("token", "multisig"),
        [(NON_EXISTENT_TOKEN, _SERVICE_SAFE), (7, ZERO_ADDRESS)],
        ids=["not-minted", "no-safe"],
    )
    def test_nothing_to_recover(
        self, tmp_path: Path, token: int, multisig: str
    ) -> None:
        """Without a minted service and its Safe there is nothing to do."""
        result = self._run(tmp_path, token=token, multisig=multisig)

        assert result["error"] is None
        result["enable"].assert_not_called()
        result["sftxb"].new_tx.assert_not_called()

    def test_skips_a_safe_it_cannot_recover(self, tmp_path: Path) -> None:
        """Without the module or Master Safe ownership no tx can recover the Safe."""
        result = self._run(tmp_path, owners=(_AGENT,))

        assert result["error"] is None
        result["enable"].assert_not_called()
        result["sftxb"].new_tx.assert_not_called()

    def test_enables_the_module_on_a_master_owned_safe(self, tmp_path: Path) -> None:
        """After the owner swap the Master Safe enables the module; no recovery is needed."""
        result = self._run(tmp_path)

        assert result["error"] is None
        result["enable"].assert_called_once_with(
            service_config_id="sc-test-id", chain=_CHAIN
        )
        result["sftxb"].new_tx.assert_not_called()

    @_each_kept_enable_error
    def test_an_enable_failure_after_the_teardown_stops_the_update(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """The update stops in PRE_REGISTRATION with the Master Safe owning the Safe, so a retry resumes."""
        result = self._run(tmp_path, enable_error=error)

        assert result["error"] is error
        result["sftxb"].new_tx.assert_not_called()

    @pytest.mark.parametrize(
        ("state", "recovers"),
        [
            (OnChainState.PRE_REGISTRATION, True),
            (OnChainState.TERMINATED_BONDED, False),
        ],
    )
    def test_recovers_access_through_the_module(
        self, tmp_path: Path, state: OnChainState, recovers: bool
    ) -> None:
        """With the module enabled, access is recovered once the service is unbonded."""
        result = self._run(tmp_path, owners=(_AGENT,), module_enabled=True, state=state)

        sftxb = result["sftxb"]
        assert result["error"] is None
        result["enable"].assert_not_called()
        if recovers:
            sftxb.get_recover_access_data.assert_called_once_with(service_id=7)
            sftxb.new_tx.return_value.add.return_value.settle.assert_called_once()
        else:
            sftxb.new_tx.assert_not_called()


class TestTryEnableRecoveryModule:
    """Tests for _try_enable_recovery_module()."""

    @_each_kept_enable_error
    def test_try_enable_returns_the_error_instead_of_raising(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """The caller keeps the error, so a restart is not blocked by it."""
        manager = _make_manager(tmp_path)
        with patch.object(manager, "_enable_recovery_module", side_effect=error):
            assert (
                manager._try_enable_recovery_module(
                    service_config_id="sc-test-id", chain=_CHAIN
                )
                is error
            )
        with patch.object(manager, "_enable_recovery_module"):
            assert (
                manager._try_enable_recovery_module(
                    service_config_id="sc-test-id", chain=_CHAIN
                )
                is None
            )

    def test_try_enable_lets_an_unexpected_error_through(self, tmp_path: Path) -> None:
        """Only the enable's own failures are kept; anything else still raises."""
        manager = _make_manager(tmp_path)
        with patch.object(
            manager, "_enable_recovery_module", side_effect=RuntimeError("bug")
        ):
            with pytest.raises(RuntimeError, match="bug"):
                manager._try_enable_recovery_module(
                    service_config_id="sc-test-id", chain=_CHAIN
                )


class TestBuildUpdateTeardownPrefix:
    """Tests for _build_update_teardown_prefix()."""

    def _build(self, tmp_path: Path, staking_locked: bool) -> t.Tuple[t.Any, MagicMock]:
        manager = _make_manager(tmp_path)
        service = _make_mock_service()
        chain_data = MagicMock(token=7, multisig=_SERVICE_SAFE)
        sftxb = MagicMock()
        sftxb.get_service_safe_owners.return_value = [_MASTER_SAFE]
        sftxb.staking_status.return_value = StakingState.STAKED
        with (
            patch.object(
                manager, "_get_on_chain_state", return_value=OnChainState.DEPLOYED
            ),
            patch.object(
                manager, "_get_current_staking_program", return_value="program"
            ),
            patch("operate.services.manage.get_staking_contract", return_value="0x5ta"),
        ):
            prefix = manager._build_update_teardown_prefix(
                service=service,
                chain=_CHAIN,
                sftxb=sftxb,
                chain_data=chain_data,
                master_safe=_MASTER_SAFE,
                staking_locked=staking_locked,
            )
        return prefix, sftxb

    def test_a_locked_staked_service_gets_no_prefix(self, tmp_path: Path) -> None:
        """Inside the lock window the update cannot be folded in: no teardown is built."""
        prefix, sftxb = self._build(tmp_path, staking_locked=True)

        assert prefix is None
        sftxb.get_unstaking_data.assert_not_called()
        sftxb.can_unstake.assert_not_called()

    def test_an_unlocked_master_safe_owned_service_gets_the_full_teardown(
        self, tmp_path: Path
    ) -> None:
        """Unlocked, with the Master Safe owning the Safe, the prefix needs no recover_access."""
        prefix, sftxb = self._build(tmp_path, staking_locked=False)

        assert prefix is not None
        assert [label for _, label in prefix] == ["unstake", "terminate", "unbond"]
        sftxb.can_unstake.assert_not_called()


class TestIsStakingLocked:
    """Tests for _is_staking_locked()."""

    @pytest.mark.parametrize(
        ("program", "can_unstake", "expected"),
        [(None, False, False), ("program", True, False), ("program", False, True)],
        ids=["not-staked", "staked-unlocked", "staked-locked"],
    )
    def test_only_a_staked_service_that_cannot_unstake_is_locked(
        self,
        tmp_path: Path,
        program: t.Optional[str],
        can_unstake: bool,
        expected: bool,
    ) -> None:
        """Locked means staked and not yet unstakeable, e.g. inside the lock window."""
        manager = _make_manager(tmp_path)
        sftxb = MagicMock()
        sftxb.can_unstake.return_value = can_unstake

        with patch(
            "operate.services.manage.get_staking_contract",
            return_value="0x5ta",
        ) as get_contract:
            locked = manager._is_staking_locked(
                chain=_CHAIN,
                sftxb=sftxb,
                service_id=7,
                current_staking_program=program,
            )

        assert locked is expected
        if program is not None:
            get_contract.assert_called_once_with(
                chain=Chain.GNOSIS, staking_program_id=program
            )
            sftxb.can_unstake.assert_called_once_with(
                service_id=7, staking_contract="0x5ta"
            )


_AGENT_ERR = AgentCouldNotEnableRecoveryModuleError
_BASE_ERR = RecoveryModuleNotEnabledError
_NO_GAS = InsufficientFundsException
_DEPLOYED = OnChainState.DEPLOYED
_PRE_REG = OnChainState.PRE_REGISTRATION


class TestStopRefusedReuseBeforeTxs:
    """Tests for _stop_refused_reuse_before_txs()."""

    @pytest.mark.parametrize(
        ("error_type", "state", "swap_plan", "raises"),
        [
            (None, OnChainState.FINISHED_REGISTRATION, _SwapPlan.UNDECIDED, False),
            (_BASE_ERR, _DEPLOYED, _SwapPlan.UNDECIDED, False),
            (_BASE_ERR, _DEPLOYED, _SwapPlan.NO_SWAP, False),
            (_NO_GAS, _DEPLOYED, _SwapPlan.STEPWISE, True),
            (_AGENT_ERR, _DEPLOYED, _SwapPlan.STEPWISE, False),
            (_BASE_ERR, _PRE_REG, _SwapPlan.UNDECIDED, True),
            (_BASE_ERR, _PRE_REG, _SwapPlan.STEPWISE, True),
            (_AGENT_ERR, _PRE_REG, _SwapPlan.NO_SWAP, True),
            (_AGENT_ERR, _PRE_REG, _SwapPlan.UNDECIDED, False),
            (_AGENT_ERR, _PRE_REG, _SwapPlan.STEPWISE, False),
        ],
        ids=[
            "no-error",
            "deployed-restart",
            "deployed-no-swap",
            "deployed-stepwise",
            "deployed-stepwise-swap-fixes-agent",
            "base-early",
            "base-stepwise",
            "agent-no-swap-follows",
            "agent-waits-undecided",
            "agent-waits-resumed-stepwise",
        ],
    )
    def test_stops_only_a_reuse_the_module_failure_blocks(
        self,
        error_type: t.Optional[t.Callable[..., Exception]],
        state: OnChainState,
        swap_plan: t.Any,
        raises: bool,
    ) -> None:
        """The enable error stops a deploy only when it will reuse the Safe without the module."""
        error: t.Optional[Exception] = None
        if error_type is _NO_GAS:
            error = _NO_GAS("no gas", chain=_CHAIN)
        elif error_type is not None:
            error = error_type("agent tx failed")
        if not raises:
            _stop_refused_reuse_before_txs(
                recovery_module_error=error, on_chain_state=state, swap_plan=swap_plan
            )
            return
        with pytest.raises((_BASE_ERR, _NO_GAS)) as exc_info:
            _stop_refused_reuse_before_txs(
                recovery_module_error=error, on_chain_state=state, swap_plan=swap_plan
            )
        assert exc_info.value is error


class TestLedgerRpcEnvVars:
    """Tests for _ledger_rpc_env_vars(), the agent's *_LEDGER_RPC env values."""

    def test_service_rpc_on_its_chain_and_defaults_elsewhere(self) -> None:
        """The service's chain gets its saved rpc; every other chain its default."""
        with patch(
            "operate.services.manage.get_default_rpc",
            side_effect=lambda chain: f"https://default.example/{chain.value}",
        ):
            env = _ledger_rpc_env_vars(
                LedgerConfig(rpc="https://saved.example", chain=Chain.GNOSIS)
            )

        assert env == {
            f"{chain.value.upper()}_LEDGER_RPC": (
                "https://saved.example"
                if chain == Chain.GNOSIS
                else f"https://default.example/{chain.value}"
            )
            for chain in CHAINS
        }


class TestRefuseRetiredStakingPrograms:
    """Tests for _refuse_retired_staking_programs()."""

    @pytest.mark.parametrize(
        ("current", "target", "refused"),
        [
            (None, "omenstrat_viii", None),
            (None, "omenstrat_i", "omenstrat_i"),
            ("omenstrat_iii", "omenstrat_viii", "omenstrat_iii"),
            # Withdrawal-only: the app PATCHes the target to `no_staking`.
            ("omenstrat_iii", NO_STAKING_PROGRAM_ID, None),
            ("omenstrat_iii", None, None),
            # Pre-0.4.0 Quickstart programs.
            (None, "quickstart_beta_expert_2", "quickstart_beta_expert_2"),
            (
                "quickstart_beta_mech_marketplace_expert_2",
                "omenstrat_viii",
                "quickstart_beta_mech_marketplace_expert_2",
            ),
        ],
        ids=[
            "live",
            "retired-target",
            "retired-current",
            "no-staking",
            "no-target",
            "retired-quickstart-target",
            "retired-quickstart-current",
        ],
    )
    def test_refuses_a_staked_deploy_on_a_retired_program(
        self,
        current: t.Optional[str],
        target: t.Optional[str],
        refused: t.Optional[str],
    ) -> None:
        """A staked deploy is refused on a retired current or target program."""
        if refused is None:
            _refuse_retired_staking_programs(
                chain=_CHAIN,
                current_staking_program=current,
                target_staking_program=target,
            )
            return
        with pytest.raises(RetiredStakingProgramError) as exc_info:
            _refuse_retired_staking_programs(
                chain=_CHAIN,
                current_staking_program=current,
                target_staking_program=target,
            )
        assert exc_info.value.staking_program_id == refused
        assert str(exc_info.value) == f"Staking program {refused} is retired."

    @pytest.mark.parametrize(
        ("current", "target", "refused"),
        [
            (None, "omenstrat_i", "omenstrat_i"),
            ("omenstrat_iii", "omenstrat_viii", "omenstrat_iii"),
            # The app's withdrawal-only payload, on a still-staked service.
            ("omenstrat_iii", NO_STAKING_PROGRAM_ID, None),
        ],
        ids=["retired-target", "retired-current-live-target", "withdrawal-only"],
    )
    def test_deploy_checks_before_any_transaction(
        self,
        tmp_path: Path,
        current: t.Optional[str],
        target: str,
        refused: t.Optional[str],
    ) -> None:
        """The deploy refuses a retired program before its first transaction."""

        class _PastTheGuard(Exception):
            """Raised by the read that follows the guard."""

        manager, service, _ = _make_manager_with_service(tmp_path)
        sftxb = MagicMock()
        sftxb.info.return_value = {
            "service_state": OnChainState.DEPLOYED.value,
            "instances": [_AGENT],
            "multisig": _SERVICE_SAFE,
            "canonical_agents": [25],
        }
        # Real user params, so `use_staking` is derived as in production.
        service.chain_configs[_CHAIN].chain_data.user_params = OnChainUserParams(
            staking_program_id=target,
            nft="bafybei-nft",
            agent_id=25,
            cost_of_bond=1,
            fund_requirements={},
        )
        sftxb.get_staking_params.side_effect = _PastTheGuard

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_get_current_staking_program", return_value=current),
            pytest.raises(
                RetiredStakingProgramError if refused else _PastTheGuard
            ) as exc_info,
        ):
            manager._deploy_service_onchain_from_safe(
                service_config_id="sc-test-id", chain=_CHAIN
            )

        if refused:
            assert exc_info.value.staking_program_id == refused  # type: ignore[attr-defined]

    def test_deploy_stops_before_any_transaction_when_the_current_program_read_fails(
        self, tmp_path: Path
    ) -> None:
        """An RPC failure on the current-program read propagates before the first transaction."""
        manager, service, _ = _make_manager_with_service(tmp_path)
        service.chain_configs[_CHAIN].chain_data.user_params = OnChainUserParams(
            staking_program_id="omenstrat_viii",
            nft="bafybei-nft",
            agent_id=25,
            cost_of_bond=1,
            fund_requirements={},
        )
        manager._try_enable_recovery_module = MagicMock()  # type: ignore[method-assign]

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder"),
            patch.object(
                manager,
                "_get_current_staking_program",
                side_effect=Web3RPCError("rate limited"),
            ),
            pytest.raises(Web3RPCError),
        ):
            manager._deploy_service_onchain_from_safe(
                service_config_id="sc-test-id", chain=_CHAIN
            )

        manager._try_enable_recovery_module.assert_not_called()  # type: ignore[attr-defined]

    def test_public_check_reads_every_chain(self, tmp_path: Path) -> None:
        """The route's pre-pause check refuses a retired current program on a non-home chain."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service(chains=[_CHAIN, "base"])
        service.home_chain = _CHAIN
        service.chain_configs[_CHAIN].chain_data.user_params.staking_program_id = (
            "omenstrat_viii"
        )
        service.chain_configs["base"].chain_data.user_params.staking_program_id = (
            "basius_iv"
        )
        manager.load = MagicMock(return_value=service)  # type: ignore[method-assign]
        current = {_CHAIN: None, "base": "basius_ii"}

        with (
            patch.object(
                manager,
                "_get_current_staking_program",
                side_effect=lambda _service, chain: current[chain],
            ),
            pytest.raises(RetiredStakingProgramError) as exc_info,
        ):
            manager.refuse_retired_staking_programs(service_config_id="sc-test-id")

        assert exc_info.value.staking_program_id == "basius_ii"

    def test_public_check_lets_a_new_program_through(self, tmp_path: Path) -> None:
        """Nothing retired: no error."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service()
        service.chain_configs[_CHAIN].chain_data.user_params.staking_program_id = (
            "omenstrat_viii"
        )
        manager.load = MagicMock(return_value=service)  # type: ignore[method-assign]

        with patch.object(manager, "_get_current_staking_program", return_value=None):
            manager.refuse_retired_staking_programs(service_config_id="sc-test-id")


class TestUnstakeServicesOnRetiredPrograms:
    """Tests for unstake_services_on_retired_programs()."""

    @staticmethod
    def _run(
        tmp_path: Path,
        current_program: t.Optional[str],
        served: bool = True,
        chains: t.Optional[t.List[str]] = None,
    ) -> t.Tuple[ServiceManager, MagicMock]:
        """Sweep one service whose current program and served duration are given."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service(chains=chains)
        manager.get_all_services = MagicMock(  # type: ignore[method-assign]
            return_value=([service], True)
        )
        manager.unstake_service_on_chain_from_safe = MagicMock(  # type: ignore[method-assign]
            return_value=True
        )
        staking_manager = MagicMock()
        staking_manager.has_served_minimum_staking_duration.return_value = served
        with (
            patch(
                "operate.services.manage.StakingManager", return_value=staking_manager
            ),
            patch.object(
                manager,
                "_get_current_staking_program",
                return_value=current_program,
            ),
        ):
            manager.unstake_services_on_retired_programs()
        return manager, staking_manager

    def test_unstakes_a_retired_program_once_the_period_is_over(
        self, tmp_path: Path
    ) -> None:
        """Unstakes without waiting for the chain lock, from the current program."""
        manager, staking_manager = self._run(tmp_path, "omenstrat_iii")

        staking_manager.has_served_minimum_staking_duration.assert_called_once_with(
            service_id=32, staking_contract="0xABD4f159a088E7f18FEE8241cF9367f1d746780f"
        )
        manager.unstake_service_on_chain_from_safe.assert_called_once_with(  # type: ignore[attr-defined]
            service_config_id="sc-test-id",
            chain=_CHAIN,
            staking_program_id="omenstrat_iii",
            blocking=False,
        )

    def test_retired_contract_unstake_runs_after_a_failed_claim(
        self, tmp_path: Path
    ) -> None:
        """Past the minimum period, a claim that raises does not stop the unstake tx."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service()
        manager.get_all_services = MagicMock(  # type: ignore[method-assign]
            return_value=([service], True)
        )
        staking_manager = MagicMock()
        staking_manager.has_served_minimum_staking_duration.return_value = True
        sftxb = MagicMock()
        sftxb.staking_status.return_value = StakingState.STAKED

        with (
            patch(
                "operate.services.manage.StakingManager", return_value=staking_manager
            ),
            patch.object(
                manager, "_get_current_staking_program", return_value="omenstrat_iii"
            ),
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager,
                "claim_on_chain_from_safe",
                side_effect=RuntimeError("ZeroValue()"),
            ) as claim,
        ):
            manager.unstake_services_on_retired_programs()

        claim.assert_called_once_with(service_config_id="sc-test-id", chain=_CHAIN)
        sftxb.get_unstaking_data.assert_called_once_with(
            service_id=32,
            staking_contract="0xABD4f159a088E7f18FEE8241cF9367f1d746780f",
            force=False,
        )
        sftxb.new_tx.return_value.add.return_value.settle.assert_called_once()

    def test_waits_out_the_minimum_staking_period(self, tmp_path: Path) -> None:
        """Inside the period, nothing is sent."""
        manager, _ = self._run(tmp_path, "omenstrat_iii", served=False)

        manager.unstake_service_on_chain_from_safe.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.parametrize("current_program", [None, "omenstrat_viii"])
    def test_leaves_unstaked_and_new_programs_alone(
        self, tmp_path: Path, current_program: t.Optional[str]
    ) -> None:
        """Only a retired current program is unstaked."""
        manager, staking_manager = self._run(tmp_path, current_program)

        staking_manager.has_served_minimum_staking_duration.assert_not_called()
        manager.unstake_service_on_chain_from_safe.assert_not_called()  # type: ignore[attr-defined]

    def test_skips_chains_without_retired_programs(self, tmp_path: Path) -> None:
        """A chain with nothing retired is not read at all."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service(chains=["celo"])
        manager.get_all_services = MagicMock(  # type: ignore[method-assign]
            return_value=([service], True)
        )
        manager._get_current_staking_program = MagicMock()  # type: ignore[method-assign]

        manager.unstake_services_on_retired_programs()

        manager._get_current_staking_program.assert_not_called()  # type: ignore[attr-defined]

    def test_a_failure_is_logged_and_the_sweep_goes_on(self, tmp_path: Path) -> None:
        """A failed unstake on one service does not stop the next one."""
        manager = _make_manager(tmp_path)
        first, second = _make_staking_service(), _make_staking_service()
        second.service_config_id = "sc-second"
        manager.get_all_services = MagicMock(  # type: ignore[method-assign]
            return_value=([first, second], True)
        )
        manager.unstake_service_on_chain_from_safe = MagicMock(  # type: ignore[method-assign]
            side_effect=[InsufficientFundsException("no gas", chain=_CHAIN), True]
        )
        staking_manager = MagicMock()
        staking_manager.has_served_minimum_staking_duration.return_value = True
        with (
            patch(
                "operate.services.manage.StakingManager", return_value=staking_manager
            ),
            patch.object(
                manager, "_get_current_staking_program", return_value="omenstrat_iii"
            ),
            patch.object(manager.logger, "error") as log_error,
        ):
            manager.unstake_services_on_retired_programs()

        assert manager.unstake_service_on_chain_from_safe.call_count == 2  # type: ignore[attr-defined]
        log_error.assert_called_once()
        assert "sc-test-id" in log_error.call_args.args[0]

    def test_a_failing_chain_does_not_skip_the_service_s_other_chains(
        self, tmp_path: Path
    ) -> None:
        """Each chain of a service is attempted, and a failure is logged per chain."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service(chains=[_CHAIN, "base"])
        manager.get_all_services = MagicMock(  # type: ignore[method-assign]
            return_value=([service], True)
        )
        manager.unstake_service_on_chain_from_safe = MagicMock(  # type: ignore[method-assign]
            side_effect=[InsufficientFundsException("no gas", chain=_CHAIN), True]
        )
        current = {_CHAIN: "omenstrat_iii", "base": "basius_ii"}
        staking_manager = MagicMock()
        staking_manager.has_served_minimum_staking_duration.return_value = True
        with (
            patch(
                "operate.services.manage.StakingManager", return_value=staking_manager
            ),
            patch.object(
                manager,
                "_get_current_staking_program",
                side_effect=lambda _service, chain: current[chain],
            ),
            patch.object(manager.logger, "error") as log_error,
        ):
            manager.unstake_services_on_retired_programs()

        attempted = [
            call.kwargs["chain"]
            for call in manager.unstake_service_on_chain_from_safe.call_args_list  # type: ignore[attr-defined]
        ]
        assert attempted == [_CHAIN, "base"]
        log_error.assert_called_once()
        assert _CHAIN in log_error.call_args.args[0]

    def test_an_rpc_failure_is_logged_not_read_as_unstaked(
        self, tmp_path: Path
    ) -> None:
        """A failed current-program read reaches the sweep's log, not a silent skip."""
        manager = _make_manager(tmp_path)
        service = _make_staking_service()
        manager.get_all_services = MagicMock(  # type: ignore[method-assign]
            return_value=([service], True)
        )
        manager.unstake_service_on_chain_from_safe = MagicMock()  # type: ignore[method-assign]
        with (
            patch.object(
                manager,
                "_get_current_staking_program",
                side_effect=Web3RPCError("rate limited"),
            ),
            patch.object(manager.logger, "error") as log_error,
        ):
            manager.unstake_services_on_retired_programs()

        manager.unstake_service_on_chain_from_safe.assert_not_called()  # type: ignore[attr-defined]
        log_error.assert_called_once()
        assert "rate limited" in log_error.call_args.args[0]


class TestResolveSafeReuse:
    """Tests for ServiceManager._resolve_safe_reuse(), called by both deploy paths."""

    def _run(
        self,
        tmp_path: Path,
        multisig: str,
        enabled_reads: t.List[bool],
        enable_error: t.Optional[Exception] = None,
    ) -> t.Dict[str, t.Any]:
        """Run _resolve_safe_reuse with mocked module reads and enable step."""
        manager = _make_manager(tmp_path)
        result: t.Dict[str, t.Any] = {"error": None, "reuse": None}
        with (
            _patch_recovery_module_address(),
            patch("operate.services.manage.registry_contracts") as mock_rc,
            patch.object(
                manager, "_enable_recovery_module", side_effect=enable_error
            ) as enable,
        ):
            mock_rc.gnosis_safe.is_module_enabled.side_effect = [
                {"enabled": value} for value in enabled_reads
            ]
            try:
                sftxb = MagicMock()
                sftxb.info.return_value = {"multisig": multisig}
                result["reuse"] = manager._resolve_safe_reuse(
                    sftxb=sftxb,
                    service_config_id="sc-test-id",
                    chain=_CHAIN,
                    token_id=42,
                    saved=None,
                )
                sftxb.info.assert_called_once_with(token_id=42)
            except Exception as e:  # pylint: disable=broad-except
                result["error"] = e
        result["enable"] = enable
        return result

    def test_no_safe_is_not_reused(self, tmp_path: Path) -> None:
        """Without an Agent Safe the deploy creates one; no module check is needed."""
        result = self._run(tmp_path, multisig=ZERO_ADDRESS, enabled_reads=[])

        assert result["reuse"] is False
        result["enable"].assert_not_called()

    @pytest.mark.parametrize("reported", [ZERO_ADDRESS, _NEW_SAFE])
    def test_another_wallet_than_the_saved_one_stops_the_deploy(
        self, tmp_path: Path, reported: str
    ) -> None:
        """A saved Agent Wallet stays when the registry reports none or another one."""
        manager, service, _ = _make_manager_with_service(tmp_path)
        sftxb = MagicMock()
        sftxb.info.return_value = {"multisig": reported}

        with (
            patch("operate.services.manage.new_agent_wallet") as new_wallet,
            patch.object(manager, "_is_recovery_module_enabled", return_value=True),
            pytest.raises(ReplyRefusedError, match=f"not at {_SERVICE_SAFE}"),
        ):
            manager._get_deploy_messages(sftxb, service, _CHAIN, _MASTER_SAFE)

        new_wallet.assert_not_called()
        sftxb.get_deploy_data_from_safe.assert_not_called()

    def test_safe_with_module_is_reused(self, tmp_path: Path) -> None:
        """A Safe that already has the module is reused as is."""
        result = self._run(tmp_path, multisig=_SERVICE_SAFE, enabled_reads=[True])

        assert result["reuse"] is True
        result["enable"].assert_not_called()

    def test_safe_without_module_is_enabled_then_reused(self, tmp_path: Path) -> None:
        """The module is enabled for the Safe's current owners, then the Safe is reused."""
        result = self._run(
            tmp_path, multisig=_SERVICE_SAFE, enabled_reads=[False, True]
        )

        assert result["reuse"] is True
        result["enable"].assert_called_once_with(
            service_config_id="sc-test-id", chain=_CHAIN
        )

    def test_enable_failure_for_current_owners_is_raised(self, tmp_path: Path) -> None:
        """The error comes from a fresh attempt, so it matches the Safe's owners now."""
        error = RecoveryModuleNotEnabledError("owned by the Master Safe now")
        result = self._run(
            tmp_path,
            multisig=_SERVICE_SAFE,
            enabled_reads=[False],
            enable_error=error,
        )

        assert result["error"] is error

    def test_module_still_missing_raises(self, tmp_path: Path) -> None:
        """A reuse deploy is never built while the module is missing."""
        result = self._run(
            tmp_path, multisig=_SERVICE_SAFE, enabled_reads=[False, False]
        )

        error = result["error"]
        assert isinstance(error, RecoveryModuleNotEnabledError)
        assert _SERVICE_SAFE in str(error)


class TestGetCurrentStakingProgram:
    """Tests for _get_current_staking_program()."""

    def test_delegates_to_staking_manager(self, tmp_path: Path) -> None:
        """Calls StakingManager.get_current_staking_program with correct args."""
        manager = _make_manager(tmp_path)
        mock_service = MagicMock()
        mock_service.chain_configs = {
            _CHAIN: MagicMock(
                **{
                    "ledger_config.rpc": _RPC,
                    "chain_data.token": 77,
                }
            )
        }

        mock_staking_mgr = MagicMock()
        mock_staking_mgr.get_current_staking_program.return_value = "staking_v1"

        with patch(
            "operate.services.manage.StakingManager", return_value=mock_staking_mgr
        ):
            result = manager._get_current_staking_program(
                service=mock_service, chain=_CHAIN
            )

        assert result == "staking_v1"
        mock_staking_mgr.get_current_staking_program.assert_called_once_with(
            service_id=77
        )

    def test_returns_none_when_no_program(self, tmp_path: Path) -> None:
        """Returns None when service is not staked."""
        manager = _make_manager(tmp_path)
        mock_service = MagicMock()
        mock_service.chain_configs = {
            _CHAIN: MagicMock(
                **{
                    "ledger_config.rpc": _RPC,
                    "chain_data.token": 5,
                }
            )
        }

        mock_staking_mgr = MagicMock()
        mock_staking_mgr.get_current_staking_program.return_value = None

        with patch(
            "operate.services.manage.StakingManager", return_value=mock_staking_mgr
        ):
            result = manager._get_current_staking_program(
                service=mock_service, chain=_CHAIN
            )

        assert result is None


class TestClaimAllOnChainFromSafe:
    """Tests for claim_all_on_chain_from_safe()."""

    def test_claims_from_all_services(self, tmp_path: Path) -> None:
        """Calls claim_on_chain_from_safe for each service on home_chain."""
        manager = _make_manager(tmp_path)

        svc1 = MagicMock()
        svc1.service_config_id = "sc-1"
        svc1.home_chain = "gnosis"

        svc2 = MagicMock()
        svc2.service_config_id = "sc-2"
        svc2.home_chain = "base"

        with (
            patch.object(
                manager, "get_all_services", return_value=([svc1, svc2], True)
            ),
            patch.object(manager, "claim_on_chain_from_safe") as mock_claim,
        ):
            manager.claim_all_on_chain_from_safe()

        assert mock_claim.call_count == 2
        mock_claim.assert_any_call(service_config_id="sc-1", chain="gnosis")
        mock_claim.assert_any_call(service_config_id="sc-2", chain="base")

    def test_one_failing_claim_does_not_stop_the_next_service(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A service whose claim raises is logged, and the next service is still claimed."""
        manager = _make_manager(tmp_path)
        svc1 = MagicMock(service_config_id="sc-1", home_chain="gnosis")
        svc2 = MagicMock(service_config_id="sc-2", home_chain="base")

        with (
            patch.object(
                manager, "get_all_services", return_value=([svc1, svc2], True)
            ),
            patch.object(
                manager,
                "claim_on_chain_from_safe",
                side_effect=[RuntimeError("ZeroValue()"), 5],
            ) as mock_claim,
            caplog.at_level(logging.ERROR, logger="test"),
        ):
            manager.claim_all_on_chain_from_safe()

        assert mock_claim.call_count == 2
        mock_claim.assert_called_with(service_config_id="sc-2", chain="base")
        assert "sc-1" in caplog.text
        assert "gnosis" in caplog.text
        assert "ZeroValue()" in caplog.text

    def test_no_services_no_claims(self, tmp_path: Path) -> None:
        """No services means no claims."""
        manager = _make_manager(tmp_path)

        with (
            patch.object(manager, "get_all_services", return_value=([], True)),
            patch.object(manager, "claim_on_chain_from_safe") as mock_claim,
        ):
            manager.claim_all_on_chain_from_safe()

        mock_claim.assert_not_called()


_STAKING = "0x5a4e000000000000000000000000000000000004"
_REWARD_ERC20 = "0xce11e14225575945b8E6Dc0D4F2dD4C570f79d9f"
_OTHER_ERC20 = "0x0e40000000000000000000000000000000000005"
_RECEIVER_A = "0xa000000000000000000000000000000000000006"
_RECEIVER_B = "0xb000000000000000000000000000000000000007"


def _topic(address: str) -> HexBytes:
    """Left-pad an address to a 32-byte log topic."""
    return HexBytes(bytes(12) + bytes.fromhex(address[2:]))


def _transfer_log(
    token: str, sender: str, receiver: str, amount: int
) -> t.Dict[str, t.Any]:
    """An ERC-20 Transfer log shaped like a web3 receipt entry."""
    return {
        "address": token,
        "topics": [TRANSFER_EVENT_TOPIC, _topic(sender), _topic(receiver)],
        "data": HexBytes(amount.to_bytes(32, "big")),
    }


class TestClaimOnChainFromSafe:
    """Tests for claim_on_chain_from_safe()."""

    def _run(
        self,
        tmp_path: Path,
        logs: t.List[t.Dict[str, t.Any]],
        agent_safe_balance: int = 0,
        token: int = 7,
        staking_contract: t.Optional[str] = _STAKING,
        claimable: bool = True,
        sftxb: t.Optional[MagicMock] = None,
    ) -> t.Tuple[int, MagicMock]:
        """Run claim_on_chain_from_safe with a mocked claim receipt."""
        manager, service, chain_config = _make_manager_with_service(
            tmp_path, token=token
        )
        chain_config.chain_data.multisig = _SERVICE_SAFE

        receipt = MagicMock()
        receipt.__getitem__.side_effect = {"logs": logs}.__getitem__
        if sftxb is None:
            sftxb = MagicMock()
            sftxb.get_staking_params.return_value = {"staking_token": _REWARD_ERC20}
        sftxb.staking_rewards_claimable.return_value = claimable
        sftxb.new_tx.return_value.add.return_value.settle.return_value = receipt

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_get_current_staking_program"),
            patch(
                "operate.services.manage.get_staking_contract",
                return_value=staking_contract,
            ),
            patch(
                "operate.services.manage.get_asset_balance",
                return_value=agent_safe_balance,
            ),
            patch("operate.services.manage.transfer_erc20_from_safe") as sweep,
        ):
            self._last_sweep = sweep
            amount = manager.claim_on_chain_from_safe(
                service_config_id="sc-test-id", chain=_CHAIN
            )
        return amount, sweep

    def test_reward_token_read_failure_stops_before_the_claim_tx(
        self, tmp_path: Path
    ) -> None:
        """The reward token is read before claiming, so a failed read sends no claim."""
        sftxb = MagicMock()
        sftxb.get_staking_params.side_effect = RuntimeError("rpc down")

        with pytest.raises(RuntimeError, match="rpc down"):
            self._run(tmp_path, logs=[], sftxb=sftxb)

        sftxb.new_tx.return_value.add.return_value.settle.assert_not_called()

    def test_reads_the_reward_token_from_the_service_staking_contract(
        self, tmp_path: Path
    ) -> None:
        """The reward token is the staking contract's own ``stakingToken``."""
        sftxb = MagicMock()
        sftxb.get_staking_params.return_value = {"staking_token": _REWARD_ERC20}

        self._run(tmp_path, logs=[], sftxb=sftxb)

        sftxb.get_staking_params.assert_called_once_with(staking_contract=_STAKING)

    def test_single_transfer_receipt_returns_its_amount(self, tmp_path: Path) -> None:
        """A claim paying one receiver returns that transfer's amount."""
        logs = [
            {
                "address": _MASTER_SAFE,
                "topics": [HexBytes(b"\x01" * 32)],
                "data": HexBytes(b""),
            },
            _transfer_log(_REWARD_ERC20, _STAKING, _SERVICE_SAFE, 10**18),
        ]

        amount, _ = self._run(tmp_path, logs)

        assert amount == 10**18

    def test_multi_transfer_receipt_sums_reward_transfers_from_staking(
        self, tmp_path: Path
    ) -> None:
        """Every reward-token transfer from the staking contract counts; nothing else does."""
        logs = [
            _transfer_log(_REWARD_ERC20, _STAKING, _RECEIVER_A, 600),
            _transfer_log(_REWARD_ERC20, _MASTER_SAFE, _RECEIVER_A, 10_000),
            _transfer_log(_OTHER_ERC20, _STAKING, _RECEIVER_A, 20_000),
            {
                "address": _REWARD_ERC20,
                "topics": [
                    TRANSFER_EVENT_TOPIC,
                    _topic(_STAKING),
                    _topic(_RECEIVER_A),
                    HexBytes((5).to_bytes(32, "big")),
                ],
                "data": HexBytes((30_000).to_bytes(32, "big")),
            },
            {
                "address": _REWARD_ERC20,
                "topics": [
                    Web3.keccak(text="Approval(address,address,uint256)"),
                    _topic(_STAKING),
                    _topic(_RECEIVER_A),
                ],
                "data": HexBytes((40_000).to_bytes(32, "big")),
            },
            _transfer_log(_REWARD_ERC20.lower(), _STAKING, _RECEIVER_B, 400),
        ]

        amount, _ = self._run(tmp_path, logs)

        assert amount == 1_000

    def test_receipt_without_reward_transfer_returns_zero(self, tmp_path: Path) -> None:
        """No transfer from the staking contract means nothing was claimed."""
        amount, _ = self._run(tmp_path, logs=[])

        assert amount == 0

    def test_agent_safe_balance_is_swept_to_master_safe(self, tmp_path: Path) -> None:
        """Rewards paid into the Agent Safe are still moved to the Master Safe."""
        logs = [_transfer_log(_REWARD_ERC20, _STAKING, _SERVICE_SAFE, 700)]

        amount, sweep = self._run(tmp_path, logs, agent_safe_balance=900)

        assert amount == 700
        sweep_kwargs = sweep.call_args.kwargs
        assert sweep_kwargs["safe"] == _SERVICE_SAFE
        assert sweep_kwargs["token"] == _REWARD_ERC20
        assert sweep_kwargs["to"] == _MASTER_SAFE
        assert sweep_kwargs["amount"] == 900

    def test_empty_agent_safe_is_not_swept(self, tmp_path: Path) -> None:
        """At zero Agent Safe balance the sweep does nothing."""
        logs = [_transfer_log(_REWARD_ERC20, _STAKING, _RECEIVER_A, 700)]

        amount, sweep = self._run(tmp_path, logs, agent_safe_balance=0)

        assert amount == 700
        sweep.assert_not_called()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"token": NON_EXISTENT_TOKEN},
            {"staking_contract": None},
            {"claimable": False},
        ],
        ids=["not-minted", "no-staking-contract", "nothing-claimable"],
    )
    def test_returns_zero_without_a_successful_claim(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        overrides: t.Dict[str, t.Any],
    ) -> None:
        """Nothing to claim returns 0, sweeps nothing, and logs the service and chain."""
        logs = [_transfer_log(_REWARD_ERC20, _STAKING, _RECEIVER_A, 700)]

        with caplog.at_level(logging.INFO, logger="test"):
            amount, sweep = self._run(
                tmp_path, logs, agent_safe_balance=900, **overrides
            )

        assert amount == 0
        sweep.assert_not_called()
        assert "for sc-test-id on gnosis" in caplog.text

    def test_reverted_claim_raises_and_sweeps_nothing(self, tmp_path: Path) -> None:
        """settle() raises on a reverted claim, so nothing is swept."""
        sftxb = MagicMock()
        sftxb.get_staking_params.return_value = {"staking_token": _REWARD_ERC20}
        sftxb.new_tx.return_value.add.return_value.settle.side_effect = (
            ChainInteractionError("Safe transaction 0xabc reverted on-chain.")
        )

        with pytest.raises(ChainInteractionError):
            self._run(tmp_path, logs=[], agent_safe_balance=900, sftxb=sftxb)

        self._last_sweep.assert_not_called()


class TestFundService:
    """Tests for fund_service()."""

    def test_delegates_to_funding_manager(self, tmp_path: Path) -> None:
        """Calls funding_manager.fund_service with loaded service and amounts."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_amounts = MagicMock()

        with patch.object(manager, "load", return_value=mock_service):
            manager.fund_service(service_config_id="sc-1", amounts=mock_amounts)

        manager.funding_manager.fund_service.assert_called_once_with(  # type: ignore
            service=mock_service, amounts=mock_amounts
        )


class TestDrain:
    """Tests for drain()."""

    def test_drains_safe_and_eoas(self, tmp_path: Path) -> None:
        """Calls both drain_service_safe and drain_agents_eoas."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_service.chain_configs = {_CHAIN: MagicMock()}

        with patch.object(manager, "load", return_value=mock_service):
            manager.drain(
                service_config_id="sc-1",
                chain_str="gnosis",
                withdrawal_address="0xWithdrawal",
            )

        manager.funding_manager.drain_service_safe.assert_called_once_with(  # type: ignore
            service=mock_service,
            withdrawal_address="0xWithdrawal",
            chain=Chain.GNOSIS,
        )
        manager.funding_manager.drain_agents_eoas.assert_called_once_with(  # type: ignore
            service=mock_service,
            withdrawal_address="0xWithdrawal",
            chain=Chain.GNOSIS,
        )

    @pytest.mark.parametrize(
        "failing", [None, "drain_service_safe", "drain_agents_eoas"]
    )
    def test_withdrawal_clears_what_is_due_on_its_chain(
        self, tmp_path: Path, failing: t.Optional[str]
    ) -> None:
        """Only after everything was withdrawn, and only on the chain it was withdrawn from."""
        manager = _make_manager(tmp_path)
        service = _make_mock_service()
        service.chain_configs = {_CHAIN: MagicMock(), "base": MagicMock()}
        for config in service.chain_configs.values():
            config.chain_data.initial_funding_due = _INITIAL_FUNDING
        chain_data = service.chain_configs[_CHAIN].chain_data
        stored: t.List[t.Any] = []
        service.store_confirmed.side_effect = lambda: stored.append(
            chain_data.initial_funding_due
        )
        if failing is not None:
            getattr(manager.funding_manager, failing).side_effect = RuntimeError("no")

        with (
            patch.object(manager, "load", return_value=service),
            pytest.raises(RuntimeError) if failing else nullcontext(),
        ):
            manager.drain("sc-1", _CHAIN, "0xWithdrawal")

        assert stored == ([] if failing else [None])
        on_base = service.chain_configs["base"].chain_data
        assert on_base.initial_funding_due == _INITIAL_FUNDING

    @staticmethod
    def _service_with_funding_due(tmp_path: Path) -> Service:
        """A saved service whose Agent Wallet is still due some of its initial funding."""
        service = make_service(tmp_path)
        chain_data = service.chain_configs[_CHAIN].chain_data
        chain_data.initial_funding_due = {_NEW_SAFE: {ZERO_ADDRESS: BigInt(5)}}
        service.store_confirmed()
        return service

    def test_a_withdrawal_keeps_what_was_saved_during_it(self, tmp_path: Path) -> None:
        """Only what is due on the chain changes in the service file."""
        manager = _make_manager(tmp_path)
        service = self._service_with_funding_due(tmp_path)

        def _other_writer(**_: t.Any) -> None:
            other = Service.load(service.path)
            other.name = "New name"
            other.chain_configs[_CHAIN].chain_data.token = 42
            other.store_confirmed()

        drain_eoas = t.cast(MagicMock, manager.funding_manager).drain_agents_eoas
        drain_eoas.side_effect = _other_writer
        with patch.object(
            manager, "load", side_effect=lambda **_: Service.load(service.path)
        ):
            manager.drain(service.service_config_id, _CHAIN, "0xWithdrawal")

        saved = Service.load(service.path)
        assert saved.name == "New name"
        assert saved.chain_configs[_CHAIN].chain_data.token == 42
        assert saved.chain_configs[_CHAIN].chain_data.initial_funding_due is None

    def test_a_withdrawal_that_was_not_written_is_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Everything was withdrawn, so it isn't reported as failed."""
        manager = _make_manager(tmp_path)
        service = self._service_with_funding_due(tmp_path)

        with (
            patch.object(manager, "load", return_value=service),
            patch("operate.resource.os.replace", side_effect=PermissionError("in use")),
        ):
            manager.drain(service.service_config_id, _CHAIN, "0xWithdrawal")

        saved = Service.load(service.path).chain_configs[_CHAIN].chain_data
        assert saved.initial_funding_due == {_NEW_SAFE: {ZERO_ADDRESS: 5}}
        (message,) = [
            record.getMessage()
            for record in caplog.records
            if "couldn't save" in record.getMessage()
        ]
        assert f"{service.service_config_id} on {_CHAIN}" in message
        assert _NEW_SAFE in message

    def test_a_withdrawal_whose_service_cannot_be_read_again_is_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Everything was withdrawn, so any error afterwards is only logged."""
        manager = _make_manager(tmp_path)
        service = self._service_with_funding_due(tmp_path)

        with patch.object(manager, "load", side_effect=[service, ValueError("json")]):
            manager.drain(service.service_config_id, _CHAIN, "0xWithdrawal")

        assert "couldn't save" in caplog.text

    def test_drain_acquires_withdrawal_lock(self, tmp_path: Path) -> None:
        """drain() holds the per-(service, chain) withdrawal lock while draining.

        Regression: a user withdrawal must serialize with a concurrent
        maintenance drain, else both transfer the same balances and the
        second reverts on an already-emptied safe.
        """
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_service.chain_configs = {_CHAIN: MagicMock()}
        lock = MagicMock()
        manager.funding_manager.get_withdrawal_lock.return_value = lock  # type: ignore

        with patch.object(manager, "load", return_value=mock_service):
            manager.drain(
                service_config_id="sc-1",
                chain_str="gnosis",
                withdrawal_address="0xWithdrawal",
            )

        manager.funding_manager.get_withdrawal_lock.assert_called_once_with(  # type: ignore
            service_config_id="sc-1", chain=Chain.GNOSIS
        )
        lock.__enter__.assert_called_once()
        lock.__exit__.assert_called_once()
        manager.funding_manager.drain_service_safe.assert_called_once()  # type: ignore
        manager.funding_manager.drain_agents_eoas.assert_called_once()  # type: ignore

    def test_drain_unlocked_does_not_acquire_lock(self, tmp_path: Path) -> None:
        """_drain_unlocked() drains without touching the lock (caller holds it)."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_service.chain_configs = {_CHAIN: MagicMock()}

        with patch.object(manager, "load", return_value=mock_service):
            manager._drain_unlocked(  # pylint: disable=protected-access
                service_config_id="sc-1",
                chain_str="gnosis",
                withdrawal_address="0xWithdrawal",
            )

        manager.funding_manager.get_withdrawal_lock.assert_not_called()  # type: ignore
        manager.funding_manager.drain_service_safe.assert_called_once()  # type: ignore
        manager.funding_manager.drain_agents_eoas.assert_called_once()  # type: ignore


class TestDeployServiceLocally:
    """Tests for deploy_service_locally()."""

    def test_full_deploy_calls_build_and_start(self, tmp_path: Path) -> None:
        """Build and start are called when build_only=False."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_deployment = MagicMock()
        mock_service.deployment = mock_deployment
        manager.wallet_manager.password = "pw"  # nosec B105

        with patch.object(manager, "load", return_value=mock_service):
            result = manager.deploy_service_locally(
                service_config_id="sc-1",
                chain="gnosis",
                use_docker=True,
                build_only=False,
            )

        key_secret = mock_deployment.start.call_args.kwargs["key_secret"]
        mock_deployment.build.assert_called_once_with(
            use_docker=True,
            use_kubernetes=False,
            force=True,
            chain="gnosis",
            keys_manager=manager.keys_manager,
            key_secret=key_secret,
        )
        mock_deployment.start.assert_called_once_with(
            key_secret=key_secret,
            use_docker=True,
            is_aea=True,
        )
        assert result == mock_deployment

    def test_build_only_skips_start(self, tmp_path: Path) -> None:
        """When build_only=True, start is not called."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_deployment = MagicMock()
        mock_service.deployment = mock_deployment
        manager.wallet_manager.password = "pw"  # nosec B105

        with patch.object(manager, "load", return_value=mock_service):
            result = manager.deploy_service_locally(
                service_config_id="sc-1",
                build_only=True,
            )

        mock_deployment.build.assert_called_once()
        mock_deployment.start.assert_not_called()
        assert result == mock_deployment

    def test_uses_home_chain_when_chain_not_provided(self, tmp_path: Path) -> None:
        """Uses service.home_chain when chain argument is None."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service(home_chain="base")
        mock_deployment = MagicMock()
        mock_service.deployment = mock_deployment
        manager.wallet_manager.password = "pw"  # nosec B105

        with patch.object(manager, "load", return_value=mock_service):
            manager.deploy_service_locally(
                service_config_id="sc-1",
                chain=None,
                build_only=False,
            )

        mock_deployment.build.assert_called_once_with(
            use_docker=False,
            use_kubernetes=False,
            force=True,
            chain="base",
            keys_manager=manager.keys_manager,
            key_secret=ANY,
        )


class TestStopServiceLocally:
    """Tests for stop_service_locally()."""

    def test_stop_without_delete(self, tmp_path: Path) -> None:
        """Stop is called, delete is not called when delete=False."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_deployment = MagicMock()
        mock_service.deployment = mock_deployment

        with patch.object(manager, "load", return_value=mock_service):
            result = manager.stop_service_locally(
                service_config_id="sc-1", delete=False, use_docker=True
            )

        mock_service.remove_latest_healthcheck.assert_called_once()
        mock_deployment.stop.assert_called_once_with(
            use_docker=True, force=False, is_aea=True
        )
        mock_deployment.delete.assert_not_called()
        assert result == mock_deployment

    def test_stop_with_delete(self, tmp_path: Path) -> None:
        """Delete is called when delete=True."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_deployment = MagicMock()
        mock_service.deployment = mock_deployment

        with patch.object(manager, "load", return_value=mock_service):
            manager.stop_service_locally(service_config_id="sc-1", delete=True)

        mock_deployment.delete.assert_called_once()


class TestUpdate:
    """Tests for update()."""

    @pytest.mark.parametrize("check_env", [None, False, True])
    def test_update_delegates_to_service(
        self, tmp_path: Path, check_env: t.Optional[bool]
    ) -> None:
        """Loads service and calls service.update(), forwarding check_env (on unless turned off)."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        mock_template: t.Dict[str, t.Any] = {"name": "updated"}
        extra = {} if check_env is None else {"check_env": check_env}

        with patch.object(manager, "load", return_value=mock_service):
            result = manager.update(
                service_config_id="sc-1",
                service_template=mock_template,  # type: ignore
                allow_different_service_public_id=True,
                partial_update=False,
                **extra,
            )

        mock_service.update.assert_called_once_with(
            service_template=mock_template,
            allow_different_service_public_id=True,
            partial_update=False,
            check_env=check_env is not False,
        )
        assert result == mock_service


class TestFundingRequirements:
    """Tests for funding_requirements()."""

    def test_delegates_to_funding_manager(self, tmp_path: Path) -> None:
        """Calls funding_manager.funding_requirements with loaded service."""
        manager = _make_manager(tmp_path)
        mock_service = _make_mock_service()
        expected_result = {"gnosis": {"0x0": 100}}

        manager.funding_manager.funding_requirements.return_value = expected_result  # type: ignore

        with patch.object(manager, "load", return_value=mock_service):
            result = manager.funding_requirements(service_config_id="sc-1")

        manager.funding_manager.funding_requirements.assert_called_once_with(  # type: ignore
            mock_service
        )
        assert result == expected_result


def _make_maintenance_service(
    token: int = 1,
    multisig: t.Optional[str] = "0xAgentSafe",
    chains: t.Optional[t.List[str]] = None,
    status: DeploymentStatus = DeploymentStatus.STOPPED,
) -> MagicMock:
    """Create a mock service suitable for service_maintenance tests."""
    service = _make_mock_service()
    service.deployment.status = status
    service.chain_configs = {}
    for chain_str in chains or [_CHAIN]:
        chain_config = MagicMock()
        chain_config.chain_data.token = token
        chain_config.chain_data.multisig = multisig
        chain_config.ledger_config.rpc = _RPC
        service.chain_configs[chain_str] = chain_config
    return service


class TestServiceMaintenance:
    """Tests for ServiceManager.service_maintenance()."""

    def _run(
        self,
        tmp_path: Path,
        services: t.List[MagicMock],
        state: OnChainState = OnChainState.PRE_REGISTRATION,
        master_safes: t.Optional[t.Dict[Chain, str]] = None,
    ) -> t.Tuple[ServiceManager, t.Dict[str, t.List[str]], MagicMock]:
        """Run service_maintenance with mocked collaborators; returns (manager, result, drain)."""
        manager = _make_manager(tmp_path)
        wallet = MagicMock()
        wallet.safes = (
            master_safes if master_safes is not None else {Chain.GNOSIS: "0xMasterSafe"}
        )
        manager.wallet_manager.load.return_value = wallet
        with (
            patch.object(manager, "get_all_services", return_value=(services, True)),
            patch.object(
                manager, "_get_on_chain_state", return_value=state
            ) as state_mock,
            patch.object(manager, "_drain_unlocked") as drain_mock,
        ):
            result = manager.service_maintenance()
        self._last_state_mock = state_mock
        return manager, result, drain_mock

    def test_processes_pre_registration_service(self, tmp_path: Path) -> None:
        """A PreRegistration service is drained to the master safe."""
        service = _make_maintenance_service()
        _, result, drain = self._run(tmp_path, [service])
        drain.assert_called_once_with(
            service_config_id=service.service_config_id,
            chain_str=_CHAIN,
            withdrawal_address="0xMasterSafe",
        )
        assert result["processed"] == [f"{service.service_config_id}:{_CHAIN}"]
        assert result["failed"] == []

    def test_processes_active_registration_service(self, tmp_path: Path) -> None:
        """An ActiveRegistration service is drained."""
        service = _make_maintenance_service()
        _, result, drain = self._run(
            tmp_path, [service], state=OnChainState.ACTIVE_REGISTRATION
        )
        drain.assert_called_once()
        assert result["processed"] == [f"{service.service_config_id}:{_CHAIN}"]

    @pytest.mark.parametrize(
        "state",
        [
            OnChainState.NON_EXISTENT,
            OnChainState.FINISHED_REGISTRATION,
            OnChainState.DEPLOYED,
            OnChainState.TERMINATED_BONDED,
            OnChainState.UNBONDED,
        ],
    )
    def test_state_gate_blocks_other_states(
        self, tmp_path: Path, state: OnChainState
    ) -> None:
        """Services in other on-chain states are not drained."""
        _, result, drain = self._run(
            tmp_path, [_make_maintenance_service()], state=state
        )
        drain.assert_not_called()
        assert result == {"processed": [], "skipped": [], "failed": []}

    @pytest.mark.parametrize("multisig", [NON_EXISTENT_MULTISIG, ZERO_ADDRESS, ""])
    def test_multisig_gate(self, tmp_path: Path, multisig: t.Optional[str]) -> None:
        """Services without an agent safe are skipped before any on-chain query."""
        service = _make_maintenance_service(multisig=multisig)
        _, result, drain = self._run(tmp_path, [service])
        drain.assert_not_called()
        self._last_state_mock.assert_not_called()
        assert result == {"processed": [], "skipped": [], "failed": []}

    def test_token_gate(self, tmp_path: Path) -> None:
        """Services never minted on a chain are skipped without on-chain queries."""
        service = _make_maintenance_service(token=NON_EXISTENT_TOKEN)
        _, result, drain = self._run(tmp_path, [service])
        drain.assert_not_called()
        self._last_state_mock.assert_not_called()

    def test_missing_master_safe_is_skipped(self, tmp_path: Path) -> None:
        """Chains without a master safe are reported as skipped."""
        service = _make_maintenance_service()
        _, result, drain = self._run(tmp_path, [service], master_safes={})
        drain.assert_not_called()
        assert result["skipped"] == [f"{service.service_config_id}:{_CHAIN}"]

    def test_per_chain_error_is_isolated(self, tmp_path: Path) -> None:
        """A failure on one service does not prevent draining the next one."""
        failing = _make_maintenance_service()
        failing.service_config_id = "sc-failing"
        healthy = _make_maintenance_service()
        healthy.service_config_id = "sc-healthy"
        manager = _make_manager(tmp_path)
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet
        with (
            patch.object(
                manager, "get_all_services", return_value=([failing, healthy], True)
            ),
            patch.object(
                manager,
                "_get_on_chain_state",
                side_effect=[RuntimeError("RPC down"), OnChainState.PRE_REGISTRATION],
            ),
            patch.object(manager, "_drain_unlocked") as drain_mock,
        ):
            result = manager.service_maintenance()
        drain_mock.assert_called_once()
        assert result["failed"] == [f"sc-failing:{_CHAIN}"]
        assert result["processed"] == [f"sc-healthy:{_CHAIN}"]

    def test_drain_insufficient_funds_is_isolated(self, tmp_path: Path) -> None:
        """An InsufficientFundsException from drain is logged, not raised."""
        service = _make_maintenance_service()
        manager = _make_manager(tmp_path)
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet
        with (
            patch.object(manager, "get_all_services", return_value=([service], True)),
            patch.object(
                manager,
                "_get_on_chain_state",
                return_value=OnChainState.PRE_REGISTRATION,
            ),
            patch.object(
                manager,
                "drain",
                side_effect=InsufficientFundsException("no gas", chain=_CHAIN),
            ),
        ):
            result = manager.service_maintenance()
        assert result["failed"] == [f"{service.service_config_id}:{_CHAIN}"]
        assert result["processed"] == []

    def test_lock_held_returns_immediately(self, tmp_path: Path) -> None:
        """An in-progress maintenance run makes a concurrent call a no-op."""
        manager = _make_manager(tmp_path)
        with patch.object(manager, "get_all_services") as get_all_mock:
            manager._maintenance_lock.acquire()  # pylint: disable=consider-using-with
            try:
                result = manager.service_maintenance()
            finally:
                manager._maintenance_lock.release()
        get_all_mock.assert_not_called()
        assert result == {"processed": [], "skipped": [], "failed": []}

    def test_enumeration_error_is_swallowed(self, tmp_path: Path) -> None:
        """An error while enumerating services aborts quietly without raising."""
        manager = _make_manager(tmp_path)
        with patch.object(
            manager, "get_all_services", side_effect=RuntimeError("disk error")
        ):
            result = manager.service_maintenance()
        assert result == {"processed": [], "skipped": [], "failed": []}
        assert not manager._maintenance_lock.locked()

    def test_multi_chain_only_passing_chain_drained(self, tmp_path: Path) -> None:
        """Only the chain meeting all gates is drained on a multi-chain service."""
        service = _make_maintenance_service(chains=["gnosis", "base"])
        service.chain_configs["base"].chain_data.token = NON_EXISTENT_TOKEN
        _, result, drain = self._run(tmp_path, [service])
        drain.assert_called_once_with(
            service_config_id=service.service_config_id,
            chain_str="gnosis",
            withdrawal_address="0xMasterSafe",
        )
        assert result["processed"] == [f"{service.service_config_id}:gnosis"]

    @pytest.mark.parametrize(
        "status",
        [
            DeploymentStatus.DEPLOYING,
            DeploymentStatus.DEPLOYED,
            DeploymentStatus.STOPPING,
        ],
    )
    def test_locally_active_deployment_skipped(
        self, tmp_path: Path, status: DeploymentStatus
    ) -> None:
        """Locally running/transitioning deployments are never drained."""
        service = _make_maintenance_service(status=status)
        _, result, drain = self._run(tmp_path, [service])
        drain.assert_not_called()
        self._last_state_mock.assert_not_called()
        assert result == {"processed": [], "skipped": [], "failed": []}

    def test_busy_withdrawal_lock_is_skipped(self, tmp_path: Path) -> None:
        """A held per-(service, chain) withdrawal lock skips the service chain."""
        service = _make_maintenance_service()
        manager = _make_manager(tmp_path)
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet
        busy_lock = MagicMock()
        busy_lock.acquire.return_value = False
        manager.funding_manager.get_withdrawal_lock.return_value = busy_lock
        with (
            patch.object(manager, "get_all_services", return_value=([service], True)),
            patch.object(manager, "_get_on_chain_state") as state_mock,
            patch.object(manager, "_drain_unlocked") as drain_mock,
        ):
            result = manager.service_maintenance()
        drain_mock.assert_not_called()
        state_mock.assert_not_called()
        busy_lock.release.assert_not_called()
        assert result["skipped"] == [f"{service.service_config_id}:{_CHAIN}"]

    def test_withdrawal_lock_released_after_drain(self, tmp_path: Path) -> None:
        """The withdrawal lock is acquired before the state check and released after."""
        service = _make_maintenance_service()
        manager = _make_manager(tmp_path)
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet
        lock = MagicMock()
        lock.acquire.return_value = True
        manager.funding_manager.get_withdrawal_lock.return_value = lock
        with (
            patch.object(manager, "get_all_services", return_value=([service], True)),
            patch.object(
                manager,
                "_get_on_chain_state",
                return_value=OnChainState.PRE_REGISTRATION,
            ),
            patch.object(manager, "_drain_unlocked") as drain_mock,
        ):
            result = manager.service_maintenance()
        # Maintenance already holds the withdrawal lock, so it must use the
        # unlocked drain (the public drain() would re-acquire and deadlock).
        drain_mock.assert_called_once()
        manager.funding_manager.get_withdrawal_lock.assert_called_once_with(
            service_config_id=service.service_config_id, chain=Chain.GNOSIS
        )
        lock.acquire.assert_called_once_with(blocking=False)
        lock.release.assert_called_once_with()
        assert result["processed"] == [f"{service.service_config_id}:{_CHAIN}"]

    def test_withdrawal_lock_released_when_state_gate_fails(
        self, tmp_path: Path
    ) -> None:
        """The withdrawal lock is released even when the state gate skips."""
        service = _make_maintenance_service()
        manager = _make_manager(tmp_path)
        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet
        lock = MagicMock()
        lock.acquire.return_value = True
        manager.funding_manager.get_withdrawal_lock.return_value = lock
        with (
            patch.object(manager, "get_all_services", return_value=([service], True)),
            patch.object(
                manager, "_get_on_chain_state", return_value=OnChainState.DEPLOYED
            ),
            patch.object(manager, "_drain_unlocked") as drain_mock,
        ):
            manager.service_maintenance()
        drain_mock.assert_not_called()
        lock.release.assert_called_once_with()


# ── Section E: Lifecycle batching ────────────────────────────


class TestTerminateAndUnbond:
    """Tests for _terminate_and_unbond helper."""

    def _make_sftxb(self) -> MagicMock:
        sftxb = MagicMock()
        tx_mock = MagicMock()
        tx_mock.add.return_value = tx_mock
        sftxb.new_tx.return_value = tx_mock
        sftxb.get_terminate_data.return_value = {"to": "0xReg", "data": "0xTerm"}
        sftxb.get_unbond_data.return_value = {"to": "0xReg", "data": "0xUnbond"}
        return sftxb

    def test_terminate_and_unbond_batches_when_deployed(self, tmp_path: Path) -> None:
        """When state is DEPLOYED, both terminate and unbond are batched."""
        manager = _make_manager(tmp_path)
        sftxb = self._make_sftxb()
        service = MagicMock()
        chain_data = MagicMock()
        chain_data.token = 42

        with patch.object(
            manager,
            "_get_on_chain_state",
            return_value=OnChainState.DEPLOYED,
        ):
            manager._terminate_and_unbond(sftxb, service, _CHAIN, chain_data)

        sftxb.new_tx.assert_called_once()
        tx = sftxb.new_tx.return_value
        assert tx.add.call_count == 2
        sftxb.get_terminate_data.assert_called_once_with(service_id=42)
        sftxb.get_unbond_data.assert_called_once_with(service_id=42)
        tx.settle.assert_called_once()

    def test_terminate_and_unbond_only_unbonds_when_terminated_bonded(
        self, tmp_path: Path
    ) -> None:
        """When already TERMINATED_BONDED, only unbond is called."""
        manager = _make_manager(tmp_path)
        sftxb = self._make_sftxb()
        service = MagicMock()
        chain_data = MagicMock()
        chain_data.token = 42

        with patch.object(
            manager,
            "_get_on_chain_state",
            return_value=OnChainState.TERMINATED_BONDED,
        ):
            manager._terminate_and_unbond(sftxb, service, _CHAIN, chain_data)

        sftxb.new_tx.assert_called_once()
        tx = sftxb.new_tx.return_value
        assert tx.add.call_count == 1
        sftxb.get_unbond_data.assert_called_once_with(service_id=42)
        sftxb.get_terminate_data.assert_not_called()
        tx.settle.assert_called_once()

    def test_terminate_and_unbond_terminate_only_when_active_registration(
        self, tmp_path: Path
    ) -> None:
        """When ACTIVE_REGISTRATION, only terminate is called (no unbond)."""
        manager = _make_manager(tmp_path)
        sftxb = self._make_sftxb()
        service = MagicMock()
        chain_data = MagicMock()
        chain_data.token = 42

        with patch.object(
            manager,
            "_get_on_chain_state",
            return_value=OnChainState.ACTIVE_REGISTRATION,
        ):
            manager._terminate_and_unbond(sftxb, service, _CHAIN, chain_data)

        sftxb.new_tx.assert_called_once()
        tx = sftxb.new_tx.return_value
        assert tx.add.call_count == 1
        sftxb.get_terminate_data.assert_called_once_with(service_id=42)
        sftxb.get_unbond_data.assert_not_called()
        tx.settle.assert_called_once()

    def test_terminate_and_unbond_noop_when_pre_registration(
        self, tmp_path: Path
    ) -> None:
        """When already PRE_REGISTRATION, nothing happens."""
        manager = _make_manager(tmp_path)
        sftxb = self._make_sftxb()
        service = MagicMock()
        chain_data = MagicMock()

        with patch.object(
            manager,
            "_get_on_chain_state",
            return_value=OnChainState.PRE_REGISTRATION,
        ):
            manager._terminate_and_unbond(sftxb, service, _CHAIN, chain_data)

        sftxb.new_tx.assert_not_called()


class TestTerminateBatching:
    """Tests for batched terminate flow in terminate_service_on_chain_from_safe."""

    def _setup_manager(
        self, tmp_path: Path
    ) -> t.Tuple[ServiceManager, MagicMock, MagicMock]:
        manager = _make_manager(tmp_path)
        service = MagicMock()
        chain_data = MagicMock()
        chain_data.token = 42
        chain_data.multisig = "0xMultisig"
        chain_data.user_params.use_staking = True
        chain_data.user_params.staking_program_id = "pearl_beta"
        chain_data.user_params.fund_requirements = {ZERO_ADDRESS: MagicMock(agent=100)}
        chain_config = MagicMock()
        chain_config.chain_data = chain_data
        chain_config.ledger_config = _make_ledger_config()
        service.chain_configs = {_CHAIN: chain_config}
        service.agent_addresses = ["0xAgentAddr"]

        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet

        sftxb = MagicMock()
        tx_mock = MagicMock()
        tx_mock.add.return_value = tx_mock
        sftxb.new_tx.return_value = tx_mock
        sftxb.get_unstaking_data.return_value = {"to": "0xS", "data": "0xU"}
        sftxb.get_terminate_data.return_value = {"to": "0xR", "data": "0xT"}
        sftxb.get_unbond_data.return_value = {"to": "0xR", "data": "0xB"}
        sftxb.get_service_safe_owners.return_value = ["0xMasterSafe"]

        return manager, service, sftxb

    def test_staked_service_batches_unstake_terminate_unbond(
        self, tmp_path: Path
    ) -> None:
        """Staked + can_unstake → claim, then batch unstake+terminate+unbond."""
        manager, service, sftxb = self._setup_manager(tmp_path)

        sftxb.can_unstake.return_value = True
        sftxb.staking_status.return_value = StakingState.STAKED

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager,
                "_get_current_staking_program",
                return_value="pearl_beta",
            ),
            patch.object(manager, "claim_on_chain_from_safe") as claim_mock,
            patch(
                "operate.services.manage.get_staking_contract",
                return_value="0xStakingContract",
            ),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN
            )

        # Claim is called separately first
        claim_mock.assert_called_once()

        # Batch: unstake + terminate + unbond = 3 adds
        tx = sftxb.new_tx.return_value
        assert tx.add.call_count == 3
        sftxb.get_unstaking_data.assert_called_once()
        sftxb.get_terminate_data.assert_called_once()
        sftxb.get_unbond_data.assert_called_once()
        tx.settle.assert_called_once()

    def test_other_service_manager_stops_before_the_claim(self, tmp_path: Path) -> None:
        """Another service manager is refused before the rewards are claimed."""
        manager, service, sftxb = self._setup_manager(tmp_path)
        sftxb.check_service_manager.side_effect = ReplyRefusedError(
            "other service manager"
        )
        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "_get_current_staking_program", return_value="pearl_beta"
            ),
            patch.object(manager, "claim_on_chain_from_safe") as claim,
            pytest.raises(ReplyRefusedError),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN, staking_locked=False
            )

        claim.assert_not_called()
        sftxb.new_tx.assert_not_called()

    def test_terminate_goes_on_after_a_failed_claim(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A claim that raises is logged; unstake → terminate → unbond is still sent."""
        manager, service, sftxb = self._setup_manager(tmp_path)
        sftxb.can_unstake.return_value = True
        sftxb.staking_status.return_value = StakingState.STAKED

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "_get_current_staking_program", return_value="pearl_beta"
            ),
            patch.object(
                manager,
                "claim_on_chain_from_safe",
                side_effect=RuntimeError("ZeroValue()"),
            ) as claim,
            patch(
                "operate.services.manage.get_staking_contract",
                return_value="0xStakingContract",
            ),
            caplog.at_level(logging.ERROR, logger="test"),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN
            )

        claim.assert_called_once_with(service_config_id="sc-test", chain=_CHAIN)
        assert f"sc-test on {_CHAIN}" in caplog.text
        assert "ZeroValue()" in caplog.text
        tx = sftxb.new_tx.return_value
        assert tx.add.call_count == 3
        tx.settle.assert_called_once()

    def test_cannot_unstake_returns_early(self, tmp_path: Path) -> None:
        """Staked but can_unstake=False → return without terminating."""
        manager, service, sftxb = self._setup_manager(tmp_path)

        sftxb.can_unstake.return_value = False

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager,
                "_get_current_staking_program",
                return_value="pearl_beta",
            ),
            patch(
                "operate.services.manage.get_staking_contract",
                return_value="0xStakingContract",
            ),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN
            )

        # No txs should be built
        sftxb.new_tx.assert_not_called()

    @pytest.mark.parametrize(
        ("staking_locked", "can_unstake"),
        [(True, True), (False, False)],
        ids=["told-locked-chain-says-unlocked", "told-unlocked-chain-says-locked"],
    )
    def test_acts_on_the_callers_lock_answer_without_reading_it_again(
        self, tmp_path: Path, staking_locked: bool, can_unstake: bool
    ) -> None:
        """Terminate does what the deploy decided, even if the chain now says otherwise."""
        manager, service, sftxb = self._setup_manager(tmp_path)
        sftxb.can_unstake.return_value = can_unstake
        sftxb.staking_status.return_value = StakingState.STAKED

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "_get_current_staking_program", return_value="pearl_beta"
            ),
            patch.object(manager, "claim_on_chain_from_safe") as claim_mock,
            patch(
                "operate.services.manage.get_staking_contract",
                return_value="0xStakingContract",
            ),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN, staking_locked=staking_locked
            )

        sftxb.can_unstake.assert_not_called()
        if staking_locked:
            claim_mock.assert_not_called()
            sftxb.new_tx.assert_not_called()
        else:
            claim_mock.assert_called_once()
            sftxb.new_tx.return_value.settle.assert_called_once()

    def test_a_service_no_longer_staked_terminates_despite_a_locked_answer(
        self, tmp_path: Path
    ) -> None:
        """The caller read it as locked, but it has left staking since: terminate goes on."""
        manager, service, sftxb = self._setup_manager(tmp_path)

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_get_current_staking_program", return_value=None),
            patch.object(manager, "_terminate_and_unbond") as tab_mock,
            patch("operate.services.manage.get_staking_contract", return_value=None),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN, staking_locked=True
            )

        tab_mock.assert_called_once()

    def test_not_staked_batches_terminate_unbond(self, tmp_path: Path) -> None:
        """Not staked → batch terminate+unbond via _terminate_and_unbond."""
        manager, service, sftxb = self._setup_manager(tmp_path)

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager,
                "_get_current_staking_program",
                return_value=None,
            ),
            patch.object(manager, "_terminate_and_unbond") as tab_mock,
            patch(
                "operate.services.manage.get_staking_contract",
                return_value=None,
            ),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN
            )

        tab_mock.assert_called_once()

    def test_swap_runs_when_recovery_module_cannot_be_enabled(
        self, tmp_path: Path
    ) -> None:
        """The Safe owner swap still runs, so the next deploy can enable the module."""
        manager, service, sftxb = self._setup_manager(tmp_path)
        sftxb.get_service_safe_owners.return_value = ["0xAgentAddr"]

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_get_current_staking_program", return_value=None),
            patch.object(manager, "_terminate_and_unbond"),
            patch("operate.services.manage.get_staking_contract", return_value=None),
            patch("operate.services.manage.get_asset_balance", return_value=10**18),
            patch.object(
                manager,
                "_enable_recovery_module",
                side_effect=RecoveryModuleNotEnabledError("agent tx failed"),
            ),
            patch.object(manager, "logger") as logger,
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN
            )

        sftxb.swap.assert_called_once()
        assert sftxb.swap.call_args.kwargs["new_owner_address"] == "0xMasterSafe"
        assert logger.error.call_args.kwargs["exc_info"] is True

    def test_a_service_unstaked_after_the_claim_terminates_stepwise(
        self, tmp_path: Path
    ) -> None:
        """Staked program but no longer staked after the claim: no batch, stepwise terminate."""
        manager, service, sftxb = self._setup_manager(tmp_path)
        sftxb.staking_status.return_value = StakingState.UNSTAKED

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "_get_current_staking_program", return_value="pearl_beta"
            ),
            patch.object(manager, "_claim_on_chain_from_safe_best_effort"),
            patch.object(manager, "_terminate_and_unbond") as tab_mock,
            patch(
                "operate.services.manage.get_staking_contract", return_value=_STAKING
            ),
        ):
            manager.terminate_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN, staking_locked=False
            )

        tab_mock.assert_called_once()
        sftxb.get_unstaking_data.assert_not_called()

    @pytest.mark.parametrize("module_enabled", [True, False])
    def test_unfundable_agent_eoa_before_the_swap(
        self, tmp_path: Path, module_enabled: bool
    ) -> None:
        """The swap is skipped if the recovery module is enabled; otherwise the funding error is raised."""
        manager, service, sftxb = self._setup_manager(tmp_path)
        sftxb.get_service_safe_owners.return_value = ["0xAgentAddr"]
        manager.funding_manager.fund_chain_amounts.side_effect = (  # type: ignore[attr-defined]
            InsufficientFundsException("no gas", chain=_CHAIN)
        )

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_get_current_staking_program", return_value=None),
            patch.object(manager, "_terminate_and_unbond"),
            patch("operate.services.manage.get_staking_contract", return_value=None),
            patch("operate.services.manage.get_asset_balance", return_value=0),
            patch.object(
                manager, "_is_recovery_module_enabled", return_value=module_enabled
            ),
        ):
            if module_enabled:
                manager.terminate_service_on_chain_from_safe(
                    service_config_id="sc-test", chain=_CHAIN
                )
            else:
                with pytest.raises(InsufficientFundsException):
                    manager.terminate_service_on_chain_from_safe(
                        service_config_id="sc-test", chain=_CHAIN
                    )

        sftxb.swap.assert_not_called()


class TestStakeBatching:
    """Tests for batched approve+stake in stake_service_on_chain_from_safe."""

    @staticmethod
    def _stake(
        tmp_path: Path,
        params: t.Dict[str, t.Any],
        staking_contract: str = _STAKING_CONTRACT,
        allow_custom_staking: bool = False,
        current_program: t.Optional[str] = None,
        use_staking: bool = True,
    ) -> t.Tuple[MagicMock, t.Optional[Exception]]:
        """Stake a deployed service into a contract that answers with ``params``."""
        raised: t.Optional[Exception] = None
        manager = _make_manager(tmp_path)
        manager.allow_custom_staking = allow_custom_staking
        service = MagicMock()
        chain_data = MagicMock()
        chain_data.token = 42
        chain_data.user_params.use_staking = use_staking
        chain_data.user_params.staking_program_id = "omenstrat_viii"
        chain_config = MagicMock()
        chain_config.chain_data = chain_data
        chain_config.ledger_config = _make_ledger_config()
        service.chain_configs = {_CHAIN: chain_config}

        wallet = MagicMock()
        wallet.safes = {Chain.GNOSIS: "0xMasterSafe"}
        manager.wallet_manager.load.return_value = wallet

        sftxb = MagicMock()
        tx_mock = MagicMock()
        tx_mock.add.return_value = tx_mock
        sftxb.new_tx.return_value = tx_mock
        sftxb.staking_status.return_value = StakingState.UNSTAKED
        sftxb.staking_rewards_available.return_value = True
        sftxb.staking_slots_available.return_value = True
        sftxb.can_unstake.return_value = current_program is not None
        sftxb.get_staking_params.return_value = params
        sftxb.get_staking_approval_data.return_value = {"to": "0xR", "data": "a"}
        sftxb.get_erc20_approval_data.return_value = {"to": "0xO", "data": "b"}
        sftxb.get_staking_data.return_value = {"to": "0xS", "data": "c"}

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager,
                "_get_on_chain_state",
                return_value=OnChainState.DEPLOYED,
            ),
            patch.object(
                manager,
                "_get_current_staking_program",
                return_value=current_program,
            ),
            patch(
                "operate.services.manage.get_staking_contract",
                return_value=staking_contract,
            ),
        ):
            try:
                manager.stake_service_on_chain_from_safe(
                    service_config_id="sc-test", chain=_CHAIN
                )
            except ReplyRefusedError as e:
                raised = e
        return sftxb, raised

    def test_approvals_and_stake_in_one_tx(self, tmp_path: Path) -> None:
        """NFT approve + additional token approves + stake in one tx."""
        sftxb, raised = self._stake(
            tmp_path,
            {**_STAKING_PARAMS, "additional_staking_tokens": {_OLAS_TOKEN: 1000}},
            staking_contract=_NEW_SAFE,
            allow_custom_staking=True,
        )

        assert raised is None
        # Single tx with NFT approve + token approve + stake = 3 adds
        sftxb.new_tx.assert_called_once()
        tx = sftxb.new_tx.return_value
        assert tx.add.call_count == 3
        tx.settle.assert_called_once()
        sftxb.get_erc20_approval_data.assert_called_once_with(
            spender=_NEW_SAFE, amount=1000, erc20_contract=_OLAS_TOKEN
        )

    @pytest.mark.parametrize(
        ("changed", "staking_contract"),
        [
            ({"staking_token": _OLAS_TOKEN}, _STAKING_CONTRACT),
            ({"additional_staking_tokens": {_OLAS_TOKEN: 1}}, _STAKING_CONTRACT),
            ({}, _NEW_SAFE),
        ],
        ids=["other-token", "other-second-token", "unknown-contract"],
    )
    def test_refused_stake_builds_no_transaction(
        self, tmp_path: Path, changed: t.Dict[str, t.Any], staking_contract: str
    ) -> None:
        """A target that isn't as expected is refused before the current contract is left."""
        sftxb, raised = self._stake(
            tmp_path,
            {**_STAKING_PARAMS, **changed},
            staking_contract,
            current_program="omenstrat_i",
        )

        assert raised is not None
        sftxb.new_tx.assert_not_called()

    def test_without_staking_no_staking_contract_is_checked(
        self, tmp_path: Path
    ) -> None:
        """A service that doesn't stake has no contract to compare with the table."""
        sftxb, raised = self._stake(
            tmp_path, {}, staking_contract=_NEW_SAFE, use_staking=False
        )

        assert raised is None
        sftxb.get_staking_params.assert_not_called()

    def test_refused_staking_params_are_read_again(self, tmp_path: Path) -> None:
        """A wrong answer is refused once; the next attempt asks the RPC again."""
        answers = [{**_STAKING_PARAMS, "min_staking_deposit": 1}, _STAKING_PARAMS]
        manager = _make_manager(tmp_path)
        sftxb = StakingManager(chain=Chain.GNOSIS)
        StakingManager.forget_staking_params()
        check = partial(
            manager._get_checked_staking_params, sftxb, _CHAIN, _STAKING_CONTRACT
        )
        with (
            patch("operate.services.protocol.get_default_ledger_api"),
            patch.object(StakingManager, "dual_staking_ctr"),
            patch.object(StakingManager, "staking_ctr"),
            patch(
                "operate.services.protocol.concurrent_execute",
                side_effect=[
                    (
                        answer["agent_ids"],
                        answer["service_registry"],
                        answer["staking_token"],
                        answer["service_registry_token_utility"],
                        answer["min_staking_deposit"],
                        answer["activity_checker"],
                        None,
                        None,
                    )
                    for answer in answers
                ],
            ),
        ):
            with pytest.raises(ReplyRefusedError):
                check()
            check()["agent_ids"].append(999)
            # Accepted ones are kept, and callers can't change them.
            assert check() == _STAKING_PARAMS
        StakingManager.forget_staking_params()

    def test_does_not_stake_on_a_retired_target(self, tmp_path: Path) -> None:
        """An evicted re-stake must not put the service back on a retired program."""
        manager = _make_manager(tmp_path)
        service = MagicMock()
        chain_config = MagicMock()
        chain_config.chain_data.token = 42
        chain_config.chain_data.user_params.use_staking = True
        chain_config.chain_data.user_params.staking_program_id = "omenstrat_vii"
        chain_config.ledger_config = _make_ledger_config()
        service.chain_configs = {_CHAIN: chain_config}
        sftxb = MagicMock()
        sftxb.staking_status.return_value = StakingState.UNSTAKED
        sftxb.staking_rewards_available.return_value = True
        sftxb.staking_slots_available.return_value = True

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "_get_on_chain_state", return_value=OnChainState.DEPLOYED
            ),
            patch.object(manager, "_get_current_staking_program", return_value=None),
        ):
            outcome = manager.stake_service_on_chain_from_safe(
                service_config_id="sc-test", chain=_CHAIN
            )

        assert outcome == StakeFlowOutcome.RETIRED_TARGET

        sftxb.get_staking_data.assert_not_called()
        sftxb.new_tx.assert_not_called()


def _make_staking_service(
    use_staking: bool = True, chains: t.Optional[t.List[str]] = None
) -> MagicMock:
    """Create a mock service with staking-enabled chain configs."""
    service = _make_mock_service()
    service.chain_configs = {
        chain: MagicMock(
            **{
                "ledger_config.rpc": _RPC,
                "ledger_config.chain": Chain(chain),
                "chain_data.token": 32,
                "chain_data.user_params.use_staking": use_staking,
            }
        )
        for chain in (chains or [_CHAIN])
    }
    return service


class TestIsServiceEvictedOnChain:
    """Tests for is_service_evicted_on_chain()."""

    @staticmethod
    def _patched_staking(
        staking_state: StakingState, unstaking_error: t.Optional[Exception] = None
    ) -> MagicMock:
        """Build a StakingManager mock with the given on-chain answers."""
        staking_manager = MagicMock()
        staking_manager.staking_state.return_value = staking_state
        staking_manager.check_if_unstaking_possible.side_effect = unstaking_error
        return staking_manager

    def _run(
        self,
        tmp_path: Path,
        service: MagicMock,
        staking_manager: MagicMock,
        staking_program: t.Optional[str] = "staking_v1",
    ) -> t.Dict[str, t.Any]:
        """Run is_service_evicted_on_chain against mocked chain reads."""
        manager = _make_manager(tmp_path)
        manager.load = MagicMock(return_value=service)  # type: ignore[method-assign]
        with (
            patch(
                "operate.services.manage.StakingManager", return_value=staking_manager
            ),
            patch(
                "operate.services.manage.get_staking_contract",
                return_value="0xstaking",
            ),
            patch.object(
                ServiceManager,
                "_get_current_staking_program",
                return_value=staking_program,
            ),
        ):
            return manager.is_service_evicted_on_chain(service_config_id="sc-test-id")

    def test_skips_chains_that_do_not_stake(self, tmp_path: Path) -> None:
        """A chain with use_staking off cannot be evicted."""
        result = self._run(
            tmp_path,
            _make_staking_service(use_staking=False),
            self._patched_staking(StakingState.EVICTED),
        )

        assert result == {}

    def test_unstaked_service_is_not_evicted(self, tmp_path: Path) -> None:
        """No current staking program means nothing to reconcile."""
        result = self._run(
            tmp_path,
            _make_staking_service(),
            self._patched_staking(StakingState.EVICTED),
            staking_program=None,
        )

        assert result == {_CHAIN: StakingEvictionState.NOT_EVICTED}

    def test_staked_service_is_not_evicted(self, tmp_path: Path) -> None:
        """A healthy staked service reports not evicted."""
        result = self._run(
            tmp_path,
            _make_staking_service(),
            self._patched_staking(StakingState.STAKED),
        )

        assert result == {_CHAIN: StakingEvictionState.NOT_EVICTED}

    def test_evicted_and_unstakable(self, tmp_path: Path) -> None:
        """Past minStakingDuration, the eviction can be cleared."""
        result = self._run(
            tmp_path,
            _make_staking_service(),
            self._patched_staking(StakingState.EVICTED),
        )

        assert result == {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE}

    def test_evicted_and_locked(self, tmp_path: Path) -> None:
        """Inside minStakingDuration with rewards outstanding, it cannot."""
        result = self._run(
            tmp_path,
            _make_staking_service(),
            self._patched_staking(
                StakingState.EVICTED,
                unstaking_error=ValueError("Service cannot be unstaked yet."),
            ),
        )

        assert result == {_CHAIN: StakingEvictionState.EVICTED_LOCKED}

    def test_reports_every_staking_chain(self, tmp_path: Path) -> None:
        """A multi-chain service is answered per chain."""
        result = self._run(
            tmp_path,
            _make_staking_service(chains=[_CHAIN, "base"]),
            self._patched_staking(StakingState.EVICTED),
        )

        assert result == {
            _CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE,
            "base": StakingEvictionState.EVICTED_UNSTAKABLE,
        }

    def test_loads_no_wallet(self, tmp_path: Path) -> None:
        """The read runs on a background thread where no password may be set."""
        manager = _make_manager(tmp_path)
        manager.load = MagicMock(  # type: ignore[method-assign]
            return_value=_make_staking_service()
        )
        manager.get_eth_safe_tx_builder = MagicMock()  # type: ignore[method-assign]

        with (
            patch(
                "operate.services.manage.StakingManager",
                return_value=self._patched_staking(StakingState.EVICTED),
            ),
            patch(
                "operate.services.manage.get_staking_contract",
                return_value="0xstaking",
            ),
            patch.object(
                ServiceManager,
                "_get_current_staking_program",
                return_value="staking_v1",
            ),
        ):
            manager.is_service_evicted_on_chain(service_config_id="sc-test-id")

        manager.get_eth_safe_tx_builder.assert_not_called()
        manager.wallet_manager.load.assert_not_called()


class TestReconcileStakingForRestart:
    """Tests for reconcile_staking_for_restart()."""

    @staticmethod
    def _manager(
        tmp_path: Path,
        eviction_states: t.Dict[str, StakingEvictionState],
        after_restake: t.Optional[t.Dict[str, StakingEvictionState]] = None,
        stake_outcome: StakeFlowOutcome = StakeFlowOutcome.RAN,
    ) -> ServiceManager:
        """Create a manager whose eviction read returns the given states.

        The reconciliation re-reads the chain after delegating, so the second
        read reports what the re-stake actually achieved — by default, an
        eviction that cleared.
        """
        manager = _make_manager(tmp_path)
        cleared = (
            after_restake
            if after_restake is not None
            else {chain: StakingEvictionState.NOT_EVICTED for chain in eviction_states}
        )
        first_read = iter([eviction_states])
        manager.is_service_evicted_on_chain = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda **_kwargs: next(first_read, cleared)
        )
        manager.stake_service_on_chain_from_safe = MagicMock(  # type: ignore[method-assign]
            return_value=stake_outcome
        )
        return manager

    def test_a_retired_target_is_reported_as_unstaked_not_restaked(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The stake flow's own outcome decides: unstaked, not re-staked."""
        manager = self._manager(
            tmp_path,
            {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE},
            stake_outcome=StakeFlowOutcome.RETIRED_TARGET,
        )

        with caplog.at_level(logging.INFO, logger="test"):
            outcome = manager.reconcile_staking_for_restart(
                service_config_id="sc-test-id"
            )

        assert outcome == StakingReconcileOutcome.RECONCILED
        assert "re-staked on []" in caplog.text
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "not re-staked on ['gnosis']" in warnings[0].getMessage()

    def test_not_evicted_touches_nothing(self, tmp_path: Path) -> None:
        """A healthy service must not reach a wallet at all."""
        manager = self._manager(tmp_path, {_CHAIN: StakingEvictionState.NOT_EVICTED})

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.NOTHING_TO_DO
        manager.stake_service_on_chain_from_safe.assert_not_called()  # type: ignore[attr-defined]

    def test_unstakable_eviction_is_delegated(self, tmp_path: Path) -> None:
        """The existing staking flow performs the unstake and the re-stake."""
        manager = self._manager(
            tmp_path, {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE}
        )

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.RECONCILED
        manager.stake_service_on_chain_from_safe.assert_called_once_with(  # type: ignore[attr-defined]
            service_config_id="sc-test-id", chain=_CHAIN, blocking=False
        )

    def test_reconciled_is_verified_against_the_chain(self, tmp_path: Path) -> None:
        """Having run the staking flow is not proof the eviction cleared.

        It returns without sending anything when the service is not on-chain
        DEPLOYED, and its stake branch also needs rewards and a free slot.
        Reporting RECONCILED there would redeploy into the same eviction and
        clear the failfast budget on every cycle.
        """
        manager = self._manager(
            tmp_path,
            {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE},
            after_restake={_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE},
        )

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.EVICTED_CANNOT_RESTAKE
        manager.stake_service_on_chain_from_safe.assert_called_once()  # type: ignore[attr-defined]

    def test_locked_eviction_sends_no_transaction(self, tmp_path: Path) -> None:
        """The staking flow is a no-op for a locked eviction; skip the wallet load."""
        manager = self._manager(tmp_path, {_CHAIN: StakingEvictionState.EVICTED_LOCKED})

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.EVICTED_CANNOT_RESTAKE
        manager.stake_service_on_chain_from_safe.assert_not_called()  # type: ignore[attr-defined]

    def test_one_locked_chain_spends_no_gas_on_the_others(self, tmp_path: Path) -> None:
        """The agent exits while any staking chain is evicted.

        Re-staking the chains that can be cleared cannot bring it up before the
        locked window ends, so nothing is sent.
        """
        manager = self._manager(
            tmp_path,
            {
                _CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE,
                "base": StakingEvictionState.EVICTED_LOCKED,
            },
        )

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.EVICTED_CANNOT_RESTAKE
        manager.stake_service_on_chain_from_safe.assert_not_called()  # type: ignore[attr-defined]

    def test_lock_contention_is_reported_as_skipped(self, tmp_path: Path) -> None:
        """A start already reconciling this chain is doing the same work."""
        manager = self._manager(
            tmp_path, {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE}
        )
        manager.stake_service_on_chain_from_safe.return_value = (  # type: ignore[attr-defined]
            StakeFlowOutcome.LOCK_BUSY
        )

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.SKIPPED

    def test_failing_read_returns_an_outcome_not_an_exception(
        self, tmp_path: Path
    ) -> None:
        """A chain read must never wedge the health checker's restart loop."""
        manager = self._manager(tmp_path, {})
        manager.is_service_evicted_on_chain.side_effect = RuntimeError(  # type: ignore[attr-defined]
            "rpc down"
        )

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.FAILED

    def test_failing_verification_read_returns_failed(self, tmp_path: Path) -> None:
        """An RPC that dies after the re-stake leaves the outcome unknown, not good."""
        manager = self._manager(
            tmp_path, {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE}
        )
        manager.is_service_evicted_on_chain.side_effect = [  # type: ignore[attr-defined]
            {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE},
            RuntimeError("rpc down"),
        ]

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.FAILED

    def test_failing_restake_returns_an_outcome_not_an_exception(
        self, tmp_path: Path
    ) -> None:
        """Same for a transaction that reverts."""
        manager = self._manager(
            tmp_path, {_CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE}
        )
        manager.stake_service_on_chain_from_safe.side_effect = RuntimeError(  # type: ignore[attr-defined]
            "reverted"
        )

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.FAILED

    def test_a_failing_chain_does_not_abandon_the_others(self, tmp_path: Path) -> None:
        """Chains settle on their own Safes, so one revert must not skip the rest."""
        manager = self._manager(
            tmp_path,
            {
                _CHAIN: StakingEvictionState.EVICTED_UNSTAKABLE,
                "base": StakingEvictionState.EVICTED_UNSTAKABLE,
            },
        )
        manager.stake_service_on_chain_from_safe.side_effect = [  # type: ignore[attr-defined]
            RuntimeError("reverted"),
            True,
        ]

        outcome = manager.reconcile_staking_for_restart(service_config_id="sc-test-id")

        assert outcome == StakingReconcileOutcome.FAILED
        assert [
            call.kwargs["chain"]
            for call in manager.stake_service_on_chain_from_safe.call_args_list  # type: ignore[attr-defined]
        ] == [_CHAIN, "base"]


class TestChainTransactionLock:
    """Tests for the per-chain lock serialising master-Safe transactions."""

    def test_lock_is_per_chain_and_stable(self, tmp_path: Path) -> None:
        """One lock per chain, reused across calls.

        Keyed on the chain because that is what the master Safe is scoped to:
        two services staking on Gnosis share a Safe and therefore a nonce, and
        one service staking on Gnosis and Base does not.
        """
        manager = _make_manager(tmp_path)

        assert manager.get_chain_tx_lock(_CHAIN) is manager.get_chain_tx_lock(_CHAIN)
        assert manager.get_chain_tx_lock(_CHAIN) is not manager.get_chain_tx_lock(
            "base"
        )

    def test_blocking_caller_runs_the_staking_flow(self, tmp_path: Path) -> None:
        """The deploy path must never silently skip staking."""
        manager = _make_manager(tmp_path)
        manager._stake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            return_value=StakeFlowOutcome.RAN
        )

        assert (
            manager.stake_service_on_chain_from_safe(
                service_config_id="sc-a", chain=_CHAIN
            )
            == StakeFlowOutcome.RAN
        )
        manager._stake_service_on_chain_from_safe_unlocked.assert_called_once_with(  # type: ignore[attr-defined]
            service_config_id="sc-a", chain=_CHAIN
        )

    def test_non_blocking_caller_skips_on_contention(self, tmp_path: Path) -> None:
        """A background reconciliation must not queue behind a foreground start."""
        manager = _make_manager(tmp_path)
        manager._stake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            return_value=StakeFlowOutcome.RAN
        )

        with manager.get_chain_tx_lock(_CHAIN):
            ran = manager.stake_service_on_chain_from_safe(
                service_config_id="sc-a", chain=_CHAIN, blocking=False
            )

        assert ran == StakeFlowOutcome.LOCK_BUSY
        manager._stake_service_on_chain_from_safe_unlocked.assert_not_called()  # type: ignore[attr-defined]

    def test_non_blocking_unstake_skips_on_contention(self, tmp_path: Path) -> None:
        """The background retired-program unstake must not queue behind a start."""
        manager = _make_manager(tmp_path)
        manager._unstake_service_on_chain_from_safe_unlocked = MagicMock()  # type: ignore[method-assign]

        with manager.get_chain_tx_lock(_CHAIN):
            ran = manager.unstake_service_on_chain_from_safe(
                service_config_id="sc-a",
                chain=_CHAIN,
                staking_program_id="omenstrat_i",
                blocking=False,
            )

        assert ran is False
        manager._unstake_service_on_chain_from_safe_unlocked.assert_not_called()  # type: ignore[attr-defined]

    def test_unstake_releases_the_lock_when_the_flow_raises(
        self, tmp_path: Path
    ) -> None:
        """A failed unstake must not leave the chain locked for the next check."""
        manager = _make_manager(tmp_path)
        manager._unstake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("rpc down")
        )

        with pytest.raises(RuntimeError):
            manager.unstake_service_on_chain_from_safe(
                service_config_id="sc-a", chain=_CHAIN, blocking=False
            )

        assert manager.get_chain_tx_lock(_CHAIN).acquire(blocking=False) is True

    def test_another_service_on_the_same_chain_is_blocked(self, tmp_path: Path) -> None:
        """The Safe is shared, so a different service is still a collision."""
        manager = _make_manager(tmp_path)
        manager._stake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            return_value=StakeFlowOutcome.RAN
        )

        with manager.get_chain_tx_lock(_CHAIN):
            ran = manager.stake_service_on_chain_from_safe(
                service_config_id="sc-b", chain=_CHAIN, blocking=False
            )

        assert ran == StakeFlowOutcome.LOCK_BUSY

    def test_another_chain_is_not_blocked(self, tmp_path: Path) -> None:
        """Different chain, different Safe, different nonce."""
        manager = _make_manager(tmp_path)
        manager._stake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            return_value=StakeFlowOutcome.RAN
        )

        with manager.get_chain_tx_lock(_CHAIN):
            ran = manager.stake_service_on_chain_from_safe(
                service_config_id="sc-a", chain="base", blocking=False
            )

        assert ran == StakeFlowOutcome.RAN

    def test_lock_is_released_when_the_staking_flow_raises(
        self, tmp_path: Path
    ) -> None:
        """A reverted transaction must not wedge every later start."""
        manager = _make_manager(tmp_path)
        manager._stake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("reverted")
        )

        with pytest.raises(RuntimeError, match="reverted"):
            manager.stake_service_on_chain_from_safe(
                service_config_id="sc-a", chain=_CHAIN
            )

        assert manager.get_chain_tx_lock(_CHAIN).acquire(blocking=False) is True

    def test_the_whole_onchain_deploy_sequence_holds_the_lock(
        self, tmp_path: Path
    ) -> None:
        """Registration, bonding and funding send from the same Safe as staking.

        Locking only the staking leaf would leave a reconciliation free to
        interleave with the rest of the deploy path.
        """
        manager = _make_manager(tmp_path)
        service = MagicMock()
        service.chain_configs = {_CHAIN: MagicMock()}
        manager.load = MagicMock(return_value=service)  # type: ignore[method-assign]
        held = []

        def _deploy(**_kwargs: object) -> None:
            held.append(
                manager.get_chain_tx_lock(_CHAIN).acquire(blocking=False) is False
            )

        manager._deploy_service_onchain_from_safe = MagicMock(  # type: ignore[method-assign]
            side_effect=_deploy
        )

        manager.deploy_service_onchain_from_safe(service_config_id="sc-a")

        assert held == [True]
        assert manager.get_chain_tx_lock(_CHAIN).acquire(blocking=False) is True

    def test_unstaking_is_serialised_with_staking(self, tmp_path: Path) -> None:
        """`unstake_service_on_chain_from_safe` is public and reachable on its own.

        `quickstart/reset_staking.py` calls it directly, from the same Safe.
        """
        manager = _make_manager(tmp_path)
        manager._unstake_service_on_chain_from_safe_unlocked = MagicMock()  # type: ignore[method-assign]
        manager._stake_service_on_chain_from_safe_unlocked = MagicMock(  # type: ignore[method-assign]
            return_value=StakeFlowOutcome.RAN
        )

        def _unstake(**_kwargs: object) -> None:
            assert (
                manager.stake_service_on_chain_from_safe(
                    service_config_id="sc-b", chain=_CHAIN, blocking=False
                )
                == StakeFlowOutcome.LOCK_BUSY
            )

        manager._unstake_service_on_chain_from_safe_unlocked.side_effect = (  # type: ignore[attr-defined]
            _unstake
        )

        manager.unstake_service_on_chain_from_safe(
            service_config_id="sc-a", chain=_CHAIN, staking_program_id="staking_v1"
        )

        manager._unstake_service_on_chain_from_safe_unlocked.assert_called_once_with(  # type: ignore[attr-defined]
            service_config_id="sc-a",
            chain=_CHAIN,
            staking_program_id="staking_v1",
            force=False,
        )


class TestUnstakeAfterClaim:
    """Tests for _unstake_service_on_chain_from_safe_unlocked around its best-effort claim."""

    def _unstake(
        self,
        tmp_path: Path,
        claim_side_effect: t.Any = None,
        settle_side_effect: t.Any = None,
    ) -> t.Tuple[MagicMock, MagicMock]:
        """Unstake a staked service with the given claim and settle behaviour."""
        manager, service, _ = _make_manager_with_service(tmp_path, token=42)
        sftxb = MagicMock()
        sftxb.staking_status.return_value = StakingState.STAKED
        sftxb.new_tx.return_value.add.return_value.settle.side_effect = (
            settle_side_effect
        )

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(
                manager, "claim_on_chain_from_safe", side_effect=claim_side_effect
            ) as claim,
            patch(
                "operate.services.manage.get_staking_contract",
                return_value=_STAKING,
            ),
        ):
            manager._unstake_service_on_chain_from_safe_unlocked(
                service_config_id="sc-test-id",
                chain=_CHAIN,
                staking_program_id="polygon_beta_4",
            )
        return claim, sftxb

    def _unstake_with_real_claim(self, tmp_path: Path, sftxb: MagicMock) -> MagicMock:
        """Unstake through the real claim_on_chain_from_safe; return the sweep mock."""
        manager, service, chain_config = _make_manager_with_service(tmp_path, token=42)
        chain_config.chain_data.multisig = _SERVICE_SAFE

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_get_current_staking_program"),
            patch(
                "operate.services.manage.get_staking_contract",
                return_value=_STAKING,
            ),
            patch("operate.services.manage.get_asset_balance", return_value=900),
            patch("operate.services.manage.transfer_erc20_from_safe") as sweep,
        ):
            manager._unstake_service_on_chain_from_safe_unlocked(
                service_config_id="sc-test-id",
                chain=_CHAIN,
                staking_program_id="polygon_beta_4",
            )
        return sweep

    @pytest.mark.parametrize(
        "claim_error",
        [RuntimeError("ZeroValue()"), ConnectionError("rpc down")],
        ids=["claim-reverts", "claim-raises-connection-error"],
    )
    def test_unstake_goes_on_after_a_failed_claim(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        claim_error: Exception,
    ) -> None:
        """A claim that raises is logged, and the unstake transaction is still sent."""
        with caplog.at_level(logging.ERROR, logger="test"):
            claim, sftxb = self._unstake(tmp_path, claim_side_effect=claim_error)

        claim.assert_called_once_with(service_config_id="sc-test-id", chain=_CHAIN)
        assert f"sc-test-id on {_CHAIN}" in caplog.text
        assert str(claim_error) in caplog.text
        sftxb.get_unstaking_data.assert_called_once_with(
            service_id=42, staking_contract=_STAKING, force=False
        )
        sftxb.new_tx.return_value.add.return_value.settle.assert_called_once()

    def test_unstake_after_failed_claim_leaves_the_agent_safe_reward_in_place(
        self, tmp_path: Path
    ) -> None:
        """The real claim fails before its sweep; the unstake is sent and sweeps nothing."""
        sftxb = MagicMock()
        sftxb.staking_status.return_value = StakingState.STAKED
        sftxb.staking_rewards_claimable.side_effect = ConnectionError("rpc down")

        sweep = self._unstake_with_real_claim(tmp_path, sftxb)

        sftxb.get_claiming_data.assert_not_called()
        sftxb.get_unstaking_data.assert_called_once_with(
            service_id=42, staking_contract=_STAKING, force=False
        )
        sftxb.new_tx.return_value.add.return_value.settle.assert_called_once()
        sweep.assert_not_called()

    def test_no_claim_and_no_unstake_for_an_unstaked_service(
        self, tmp_path: Path
    ) -> None:
        """An unstaked service's getServiceInfo is all zero: nothing is claimed or unstaked."""
        chain_util = _ChainUtil(
            rpc="http://localhost:8545",
            wallet=MagicMock(),
            contracts={},
            chain_type=ChainType.GNOSIS,
        )
        sftxb = MagicMock()
        sftxb.staking_status.return_value = StakingState.UNSTAKED
        sftxb.staking_rewards_claimable.side_effect = (
            chain_util.staking_rewards_claimable
        )

        with (
            patch.object(_ChainUtil, "_patch"),
            patch.object(
                StakingManager,
                "service_info",
                return_value=(ZERO_ADDRESS, ZERO_ADDRESS, [], 0, 0, 0),
            ),
        ):
            sweep = self._unstake_with_real_claim(tmp_path, sftxb)

        sftxb.get_claiming_data.assert_not_called()
        sweep.assert_not_called()
        sftxb.get_unstaking_data.assert_not_called()
        sftxb.new_tx.assert_not_called()

    def test_no_staking_program_sends_nothing(self, tmp_path: Path) -> None:
        """Without a staking program id, nothing is unstaked."""
        manager, service, _ = _make_manager_with_service(tmp_path, token=42)
        sftxb = MagicMock()

        with (
            patch.object(manager, "load", return_value=service),
            patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
            patch.object(manager, "_claim_on_chain_from_safe_best_effort"),
        ):
            manager._unstake_service_on_chain_from_safe_unlocked(
                service_config_id="sc-test-id", chain=_CHAIN, staking_program_id=None
            )

        sftxb.new_tx.assert_not_called()

    def test_unstake_errors_are_not_swallowed(self, tmp_path: Path) -> None:
        """Only the claim is best-effort: an unstake that fails still raises."""
        with pytest.raises(RuntimeError, match="unstake reverted"):
            self._unstake(tmp_path, settle_side_effect=RuntimeError("unstake reverted"))
