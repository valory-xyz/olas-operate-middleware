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

"""Fork test: an agent is emptied whatever spelling its token address was saved in."""

import json
import typing as t
from unittest.mock import patch

import pytest

from operate.cli import OperateApp, create_app
from operate.constants import CONFIG_JSON, ZERO_ADDRESS
from operate.ledger import get_default_ledger_api
from operate.ledger.profiles import DUST, USDC
from operate.operate_types import Chain, DeploymentStatus, OnChainState
from operate.services.manage import ServiceManager
from operate.services.service import Service
from operate.utils.gnosis import get_asset_balance

from tests.conftest import OnFork, deploy_connect_like_service, fork_add_balance
from tests.constants import TEST_LAUNCH_CONFIG, launch_client

CHAIN = Chain.ETHEREUM
WRONG_USDC = "0x" + USDC[CHAIN][2:].swapcase()

SAFE_USDC = int(5e6)
SIGNER_USDC = int(2e6)
SAFE_ETH = int(5e16)
SIGNER_ETH = int(5e16)
# Below both amounts, so the Pearl Safe's gain shows that each of them arrived.
GAS_ALLOWANCE = int(3e16)


def _saved_tokens(service: Service) -> t.Dict[str, t.Any]:
    """The token list in the service's saved file."""
    config = json.loads((service.path / CONFIG_JSON).read_text(encoding="utf-8"))
    return config["chain_configs"][CHAIN.value]["chain_data"]["user_params"][
        "fund_requirements"
    ]


def _save_wrong_spelling(service: Service) -> None:
    """Put the wrong USDC spelling straight into the saved file, as an old Pearl left it."""
    path = service.path / CONFIG_JSON
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(USDC[CHAIN], WRONG_USDC), encoding="utf-8")
    assert WRONG_USDC in _saved_tokens(service)
    assert USDC[CHAIN] not in _saved_tokens(service)


def _balance(asset: str, address: str) -> int:
    return get_asset_balance(
        ledger_api=get_default_ledger_api(CHAIN), asset_address=asset, address=address
    )


class TestWithdrawSavedSpelling(OnFork):
    """Terminate-and-withdraw moves all USDC and ETH to the Pearl Safe, each once."""

    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("wrong_spelling", "running", "already_ended"),
        [
            pytest.param(False, False, False, id="new"),
            pytest.param(True, True, False, id="existing-running"),
            pytest.param(True, False, False, id="existing-stopped"),
            pytest.param(True, False, True, id="existing-already-ended"),
        ],
    )
    def test_agent_is_emptied(
        self,
        wrong_spelling: bool,
        running: bool,
        already_ended: bool,
        test_operate: OperateApp,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The Safe and the Signer are emptied, without starting the agent."""
        # Login queues maintenance, which would drain an ended agent on its own.
        monkeypatch.setattr(ServiceManager, "service_maintenance", lambda _self: {})
        service_manager = test_operate.service_manager()
        service = deploy_connect_like_service(test_operate, CHAIN)
        service_config_id = service.service_config_id
        master_safe = test_operate.wallet_manager.load(CHAIN.ledger_type).safes[CHAIN]
        agent_safe = service.chain_configs[CHAIN.value].chain_data.multisig
        signer = service.agent_addresses[0]
        fork_add_balance(CHAIN, agent_safe, SAFE_ETH)
        fork_add_balance(CHAIN, agent_safe, SAFE_USDC, token=USDC[CHAIN])
        fork_add_balance(CHAIN, signer, SIGNER_ETH)
        fork_add_balance(CHAIN, signer, SIGNER_USDC, token=USDC[CHAIN])

        if already_ended:
            service_manager.terminate_service_on_chain_from_safe(
                service_config_id=service_config_id, chain=CHAIN.value
            )

        client = launch_client(
            create_app(home=test_operate._path, launch=TEST_LAUNCH_CONFIG)
        )
        login = client.post(
            "/api/account/login", json={"password": test_operate.password}
        )
        assert login.status_code == 200

        # After the app start, which may save the file or stop a running service.
        if wrong_spelling:
            _save_wrong_spelling(service)
        if running:
            deployment = service.deployment
            deployment.status = DeploymentStatus.DEPLOYED
            deployment.store()

        safe_usdc = _balance(USDC[CHAIN], agent_safe)
        signer_usdc = _balance(USDC[CHAIN], signer)
        safe_eth = _balance(ZERO_ADDRESS, agent_safe)
        signer_eth = _balance(ZERO_ADDRESS, signer)
        assert safe_usdc >= SAFE_USDC
        assert signer_usdc >= SIGNER_USDC
        assert safe_eth >= SAFE_ETH
        assert signer_eth >= SIGNER_ETH
        master_usdc = _balance(USDC[CHAIN], master_safe)
        master_eth = _balance(ZERO_ADDRESS, master_safe)

        with patch("operate.services.service.stop_host_deployment") as stop_process:
            response = client.post(
                f"/api/v2/service/{service_config_id}/terminate_and_withdraw"
            )

        assert response.status_code == 200, response.text
        stop_process.assert_called_once()
        assert service.deployment.status == DeploymentStatus.BUILT
        assert (
            service_manager._get_on_chain_state(  # noqa: SLF001
                service=service, chain=CHAIN.value
            )
            == OnChainState.PRE_REGISTRATION
        )
        assert _balance(USDC[CHAIN], agent_safe) == 0
        assert _balance(ZERO_ADDRESS, agent_safe) == 0
        assert _balance(USDC[CHAIN], signer) == 0
        assert _balance(ZERO_ADDRESS, signer) <= DUST[CHAIN]
        assert (
            _balance(USDC[CHAIN], master_safe) - master_usdc == safe_usdc + signer_usdc
        )
        assert (
            _balance(ZERO_ADDRESS, master_safe) - master_eth
            >= safe_eth + signer_eth - GAS_ALLOWANCE
        )
