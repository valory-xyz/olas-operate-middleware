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

"""Tests of the initial funding of a new Agent Wallet, with a real service and funding manager."""

import json
import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from web3 import Web3

from operate.constants import ZERO_ADDRESS
from operate.operate_types import Chain
from operate.services.funding_manager import FundingManager
from operate.services.service import Service
from operate.utils.gnosis import BatchResult, Transfer

from tests.test_service_unit2 import _make_service, _write_service_config

_AGENT = "0x" + "a" * 40
_WALLET = "0x" + "5" * 40
_TOKEN = Web3.to_checksum_address("0x" + "d" * 40)


class _Funding:
    """A funding manager whose Pearl Wallet sends what `dropped` doesn't name."""

    def __init__(self) -> None:
        self.balances: t.Dict[t.Tuple[str, str], int] = {}
        self.dropped: t.Set[str] = set()
        self.sent: t.List[t.Tuple[Chain, str, str, int]] = []
        wallet_manager = MagicMock()
        wallet_manager.load.return_value.transfer_batch.side_effect = self._send
        self.manager = FundingManager(
            keys_manager=MagicMock(), wallet_manager=wallet_manager, logger=MagicMock()
        )

    def _send(self, chain: Chain, transfers: t.List[Transfer]) -> BatchResult:
        # Like the wallet, which refuses the placeholder of a wallet not yet created.
        sent = [
            Transfer(Web3.to_checksum_address(to), asset, amount)
            for to, asset, amount in transfers
            if asset not in self.dropped
        ]
        for to, asset, amount in sent:
            key = (to.lower(), asset)
            self.balances[key] = self.balances.get(key, 0) + amount
            self.sent.append((chain, *key, amount))
        return BatchResult(tx_hash="0x1", sent=sent)

    def fund(self, service: Service, retry: bool) -> t.List[t.Any]:
        """Fund on Gnosis; what was sent."""
        self.sent = []

        def _balance(asset_address: str, address: str, **_: t.Any) -> int:
            return self.balances.get((address.lower(), asset_address), 0)

        with (
            patch("operate.services.service.get_asset_balance", side_effect=_balance),
            patch(
                "operate.services.service.make_chain_ledger_api",
                side_effect=lambda chain, rpc: {Chain.GNOSIS: MagicMock()}[chain],
            ),
        ):
            self.manager.fund_service_initial(service, Chain.GNOSIS, retry=retry)
        return [(to, asset, amount) for _, to, asset, amount in self.sent]


@pytest.fixture(name="service")
def service_(tmp_path: Path) -> Service:
    """A service on two chains; only the one on Gnosis has its Agent Wallet, still to be funded."""
    service = _make_service(tmp_path)
    config = json.loads((service.path / "config.json").read_text(encoding="utf-8"))
    gnosis = config["chain_configs"]["gnosis"]
    gnosis["chain_data"]["user_params"]["fund_requirements"] = {
        ZERO_ADDRESS: {"agent": 100, "safe": 3},
        _TOKEN: {"agent": 0, "safe": 7},
    }
    base = json.loads(json.dumps(gnosis))
    base["ledger_config"]["chain"] = "base"
    _write_service_config(service.path, chain_configs={"gnosis": gnosis, "base": base})
    service = Service.load(service.path)
    service.set_wallet_to_fund("gnosis", _WALLET)
    service.store()
    return service


def _due(service: Service) -> t.Any:
    chain_data = Service.load(service.path).chain_configs["gnosis"].chain_data
    return chain_data.initial_funding_due


_AGENT_NATIVE = (_AGENT, ZERO_ADDRESS, 100)
_WALLET_NATIVE = (_WALLET, ZERO_ADDRESS, 3)
_WALLET_TOKEN = (_WALLET, _TOKEN, 7)


@pytest.mark.parametrize("retry", [False, True])
def test_only_the_deployed_chain_is_funded(service: Service, retry: bool) -> None:
    """The other chain has no Agent Wallet yet, and that doesn't stop this one."""
    funding = _Funding()

    assert sorted(funding.fund(service, retry)) == sorted(
        [_AGENT_NATIVE, _WALLET_NATIVE, _WALLET_TOKEN]
    )

    assert _due(service) is None


def test_an_asset_that_arrived_is_not_sent_again(service: Service) -> None:
    """Only the missing asset is sent later, even if the agent has spent the other one."""
    funding = _Funding()
    funding.dropped = {_TOKEN}
    assert funding.fund(service, retry=False) == [_WALLET_NATIVE, _AGENT_NATIVE]
    assert _due(service) == {_WALLET: {_TOKEN: 7}}

    funding.dropped = set()
    funding.balances = {}
    service = Service.load(service.path)
    assert funding.fund(service, retry=True) == [_WALLET_TOKEN]
    assert _due(service) is None


def test_a_retry_leaves_out_what_arrived_unnoticed(service: Service) -> None:
    """A run that stopped right after the transfer doesn't make the next one repeat it."""
    funding = _Funding()
    funding.balances = {(_AGENT, ZERO_ADDRESS): 60, (_WALLET, ZERO_ADDRESS): 3}
    funding.dropped = {ZERO_ADDRESS}

    assert funding.fund(service, retry=True) == [_WALLET_TOKEN]
    # Still the whole amount, as the balance is taken off again next time.
    assert _due(service) == {_AGENT: {ZERO_ADDRESS: 100}}

    funding.dropped = set()
    assert funding.fund(service, retry=True) == [(_AGENT, ZERO_ADDRESS, 40)]
    assert _due(service) is None


def test_the_first_funding_is_sent_in_full(service: Service) -> None:
    """Coins that the agent's key already holds don't count towards it."""
    funding = _Funding()
    funding.balances = {(_AGENT, ZERO_ADDRESS): 60}

    assert _AGENT_NATIVE in funding.fund(service, retry=False)


def test_a_replaced_agent_key_is_not_funded(service: Service) -> None:
    """A key that the service no longer uses gets nothing."""
    service.agent_addresses = ["0x" + "b" * 40]

    assert _Funding().fund(service, retry=True) == [_WALLET_NATIVE, _WALLET_TOKEN]
    assert _due(service) is None


def test_the_api_does_not_return_what_is_due(service: Service) -> None:
    """The saved value stays out of the JSON of the endpoints."""
    chain_data = service.json["chain_configs"]["gnosis"]["chain_data"]
    assert "initial_funding_due" not in chain_data
    assert chain_data["multisig"] == _WALLET

    service.store_confirmed()
    assert _due(service) == {
        _WALLET: {ZERO_ADDRESS: 3, _TOKEN: 7},
        _AGENT: {ZERO_ADDRESS: 100, _TOKEN: 0},
    }
