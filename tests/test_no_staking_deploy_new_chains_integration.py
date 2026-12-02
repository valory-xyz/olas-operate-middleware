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
from operate.constants import NO_STAKING_PROGRAM_ID, ZERO_ADDRESS
from operate.ledger import get_default_ledger_api, get_default_rpc
from operate.ledger.profiles import USDC
from operate.operate_types import (
    Chain,
    ConfigurationTemplate,
    FundRequirementsTemplate,
    LedgerType,
    OnChainState,
    ServiceTemplate,
)
from operate.utils.gnosis import get_asset_balance

from tests.conftest import OnFork, create_wallets, fork_add_balance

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


class TestNoStakingDeployOnNewChains(OnFork):
    """Pearl Safe and Agent Safe are created and a no-staking service deploys."""

    @pytest.mark.integration
    @pytest.mark.parametrize("chain", [Chain.ETHEREUM, Chain.CELO, Chain.ARBITRUM_ONE])
    def test_no_staking_service_deploys(
        self, chain: Chain, test_operate: OperateApp
    ) -> None:
        """Create the Master Safe, then deploy a no-staking service on chain."""
        wallet_manager = test_operate.wallet_manager
        create_wallets(wallet_manager=wallet_manager)
        wallet = wallet_manager.load(ledger_type=LedgerType.ETHEREUM)
        backup_owner = test_operate.keys_manager.create()

        # The first fork lookup skips the test when the chain's *_RPC is unset.
        fork_add_balance(chain, wallet.address)
        wallet.create_safe(chain=chain, backup_owner=backup_owner)
        master_safe = wallet.safes[chain]
        fork_add_balance(chain, master_safe)
        fork_add_balance(chain, master_safe, token=USDC[chain], amount=int(1000e6))

        service_manager = test_operate.service_manager()
        service = service_manager.create(service_template=_connect_like_template(chain))
        service_manager.deploy_service_onchain_from_safe(
            service_config_id=service.service_config_id
        )

        service = service_manager.load(service_config_id=service.service_config_id)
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
