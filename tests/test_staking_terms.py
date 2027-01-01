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
"""Tests for operate.ledger.staking_terms."""

import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from operate.cli import OperateApp
from operate.constants import ZERO_ADDRESS
from operate.exceptions import ReplyRefusedError
from operate.ledger.profiles import CONTRACTS, SERVICE_MANAGERS, STAKING
from operate.ledger.staking_terms import (
    STAKING_TERMS,
    check_staking_params,
    get_staking_terms,
    is_known_mech,
)
from operate.operate_types import Chain, OnChainState
from operate.services.manage import ServiceManager
from operate.services.protocol import StakingState

_CHAIN = Chain.GNOSIS
_UNKNOWN_CONTRACT = "0x5a4e000000000000000000000000000000000004"


def _params(**changed: t.Any) -> t.Dict[str, t.Any]:
    terms = get_staking_terms(_CHAIN, STAKING[_CHAIN]["omenstrat_viii"])
    assert terms is not None
    return {
        "service_registry": CONTRACTS[_CHAIN]["service_registry"],
        "service_registry_token_utility": CONTRACTS[_CHAIN][
            "service_registry_token_utility"
        ],
        "staking_token": terms.staking_token,
        "min_staking_deposit": terms.min_staking_deposit,
        "additional_staking_tokens": {},
        "agent_ids": list(terms.agent_ids),
        **changed,
    }


def test_every_staking_contract_has_terms() -> None:
    """Each contract Pearl can stake into has its terms and a mech."""
    for chain, programs in STAKING.items():
        assert set(STAKING_TERMS.get(chain, {})) == set(programs.values()), chain
        for contract in programs.values():
            terms = get_staking_terms(chain, contract.lower())
            assert terms is not None
            assert terms.min_staking_deposit > 0
            assert is_known_mech(terms.mech.mech.lower())
    assert get_staking_terms(_CHAIN, None) is None


def test_every_chain_has_a_service_manager() -> None:
    """A chain with contracts has a service manager in the table."""
    assert set(SERVICE_MANAGERS) == set(CONTRACTS)


def test_addresses_are_compared_in_any_case() -> None:
    """Lower-case addresses from an RPC are the same ones."""
    params = {
        name: value.lower() if isinstance(value, str) else value
        for name, value in _params().items()
    }
    check_staking_params(
        _CHAIN, STAKING[_CHAIN]["omenstrat_viii"], params, allow_custom=False
    )


def test_contract_without_agent_ids_accepts_none() -> None:
    """An agent ID reported for a contract that has none is refused."""
    contract = STAKING[_CHAIN]["mech_marketplace"]
    terms = get_staking_terms(_CHAIN, contract)
    assert terms is not None
    assert terms.agent_ids == ()
    params = _params(
        staking_token=terms.staking_token,
        min_staking_deposit=terms.min_staking_deposit,
        additional_staking_tokens=terms.additional_staking_tokens,
        agent_ids=[],
    )
    check_staking_params(_CHAIN, contract, params, allow_custom=False)
    with pytest.raises(ReplyRefusedError, match="agent_ids"):
        check_staking_params(
            _CHAIN, contract, {**params, "agent_ids": [999]}, allow_custom=False
        )


@pytest.mark.parametrize("name", ["service_registry", "service_registry_token_utility"])
def test_custom_contract_uses_the_known_registry(name: str) -> None:
    """Even a contract outside the table can't name another registry or spender."""
    check_staking_params(_CHAIN, _UNKNOWN_CONTRACT, _params(), allow_custom=True)
    with pytest.raises(ReplyRefusedError, match=name):
        check_staking_params(
            _CHAIN,
            _UNKNOWN_CONTRACT,
            _params(**{name: ZERO_ADDRESS}),
            allow_custom=True,
        )


def test_unstake_from_unknown_contract(tmp_path: Path) -> None:
    """A service leaves a contract outside the table, though Pearl wouldn't stake into it."""
    manager = ServiceManager(
        path=tmp_path,
        keys_manager=MagicMock(),
        wallet_manager=MagicMock(),
        funding_manager=MagicMock(),
        logger=MagicMock(),
    )
    service = MagicMock()
    service.chain_configs = {
        _CHAIN.value: MagicMock(
            **{"ledger_config.chain": _CHAIN, "chain_data.token": 7}
        )
    }
    sftxb = MagicMock()
    sftxb.staking_status.return_value = StakingState.STAKED
    sftxb.can_unstake.return_value = True
    with (
        patch.object(manager, "load", return_value=service),
        patch.object(manager, "get_eth_safe_tx_builder", return_value=sftxb),
        patch.object(
            manager, "_get_on_chain_state", return_value=OnChainState.DEPLOYED
        ),
    ):
        manager.unstake_service_on_chain_from_safe(
            service_config_id="sc-test",
            chain=_CHAIN.value,
            staking_program_id=_UNKNOWN_CONTRACT,
        )

    assert (
        sftxb.get_unstaking_data.call_args.kwargs["staking_contract"]
        == _UNKNOWN_CONTRACT
    )
    sftxb.new_tx.return_value.add.return_value.settle.assert_called_once()


@pytest.mark.parametrize("allowed", [None, True])
def test_custom_staking_is_off_unless_asked_for(allowed: t.Optional[bool]) -> None:
    """Only a caller that asks for it gets a manager that allows custom contracts."""
    kwargs = {} if allowed is None else {"allow_custom_staking": allowed}
    manager = OperateApp.service_manager(MagicMock(_services=Path()), **kwargs)
    assert manager.allow_custom_staking is bool(allowed)
