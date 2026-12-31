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

"""Fork test: a no-staking service deploys on Connect's new chains."""

import pytest

from operate.cli import OperateApp
from operate.constants import ZERO_ADDRESS
from operate.ledger import get_default_ledger_api
from operate.operate_types import Chain, OnChainState
from operate.utils.gnosis import get_asset_balance

from tests.conftest import OnFork, deploy_connect_like_service, fork_add_balance


class TestNoStakingDeployOnNewChains(OnFork):
    """Pearl Safe and Agent Safe are created and a no-staking service deploys."""

    @pytest.mark.integration
    @pytest.mark.parametrize("chain", [Chain.ETHEREUM, Chain.CELO, Chain.ARBITRUM_ONE])
    def test_no_staking_service_deploys(
        self, chain: Chain, test_operate: OperateApp
    ) -> None:
        """Create the Master Safe, then deploy a no-staking service on chain."""
        service_manager = test_operate.service_manager()
        service = deploy_connect_like_service(test_operate, chain)
        assert (
            service_manager._get_on_chain_state(  # noqa: SLF001
                service=service, chain=chain.value
            )
            == OnChainState.DEPLOYED
        )
        agent_safe = service.chain_configs[chain.value].chain_data.multisig
        assert agent_safe not in (None, "", ZERO_ADDRESS)

        # On Celo the wrapped-native address is CELO itself; it must count once.
        fork_add_balance(chain, agent_safe)
        native = get_asset_balance(
            ledger_api=get_default_ledger_api(chain),
            asset_address=ZERO_ADDRESS,
            address=agent_safe,
        )
        balances = service.get_balances()
        assert balances[chain.value][agent_safe][ZERO_ADDRESS] == native
