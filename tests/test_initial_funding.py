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
from operate.ledger.profiles import WRAPPED_NATIVE_ASSET
from operate.operate_types import Chain, ChainAmounts, OnChainFundRequirements
from operate.serialization import BigInt
from operate.services.funding_manager import FundingManager
from operate.services.service import Service
from operate.utils.gnosis import BatchResult, Transfer

from tests.service_files import AGENT_ADDR, make_service, write_service_config

_MODULE = "operate.services.funding_manager"
_WALLET = "0x" + "5" * 40
_TOKEN = Web3.to_checksum_address("0x" + "d" * 40)


class _Funding:
    """A funding manager whose Pearl Wallet sends what `dropped` doesn't name."""

    def __init__(self) -> None:
        self.balances: t.Dict[t.Tuple[str, str], int] = {}
        self.dropped: t.Set[str] = set()
        self.sent: t.List[t.Tuple[Chain, str, str, int]] = []
        self.logger = MagicMock()
        wallet_manager = MagicMock()
        wallet_manager.load.return_value.transfer_batch.side_effect = self._send
        self.manager = FundingManager(
            keys_manager=MagicMock(), wallet_manager=wallet_manager, logger=self.logger
        )

    def _send(self, chain: Chain, transfers: t.List[Transfer]) -> BatchResult:
        # Like the wallet, which refuses the placeholder of a wallet not yet created.
        sent = [
            Transfer(
                Web3.to_checksum_address(to), Web3.to_checksum_address(asset), amount
            )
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
            asset = Web3.to_checksum_address(asset_address)
            return self.balances.get((address.lower(), asset), 0)

        with (
            patch(f"{_MODULE}.get_asset_balance", side_effect=_balance),
            patch(
                f"{_MODULE}.make_chain_ledger_api",
                side_effect=lambda chain, rpc: {
                    (Chain.GNOSIS, "https://rpc.gnosis.io"): MagicMock()
                }[chain, rpc],
            ),
        ):
            self.manager.fund_service_initial(service, Chain.GNOSIS, retry=retry)
        return [(to, asset, amount) for _, to, asset, amount in self.sent]


@pytest.fixture(name="service")
def service_(tmp_path: Path) -> Service:
    """A service on two chains; only the one on Gnosis has its Agent Wallet, still to be funded."""
    service = make_service(tmp_path)
    config = json.loads((service.path / "config.json").read_text(encoding="utf-8"))
    gnosis = config["chain_configs"]["gnosis"]
    gnosis["chain_data"]["user_params"]["fund_requirements"] = {
        ZERO_ADDRESS: {"agent": 100, "safe": 3},
        _TOKEN: {"agent": 0, "safe": 7},
    }
    base = json.loads(json.dumps(gnosis))
    base["ledger_config"]["chain"] = "base"
    write_service_config(service.path, chain_configs={"gnosis": gnosis, "base": base})
    service = Service.load(service.path)
    service.set_wallet_to_fund("gnosis", _WALLET)
    service.store()
    return service


def _due(service: Service) -> t.Any:
    chain_data = Service.load(service.path).chain_configs["gnosis"].chain_data
    return chain_data.initial_funding_due


_AGENT_NATIVE = (AGENT_ADDR, ZERO_ADDRESS, 100)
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
    error = funding.logger.error
    error.assert_called_once()
    assert "on gnosis is incomplete" in error.call_args.args[0]

    funding.dropped = set()
    funding.balances = {}
    service = Service.load(service.path)
    assert funding.fund(service, retry=True) == [_WALLET_TOKEN]
    assert _due(service) is None
    error.assert_called_once()


def test_an_asset_is_known_in_any_letter_case(service: Service) -> None:
    """The wallet reports a checksummed token, whatever the spelling of the saved one."""
    chain_data = service.chain_configs["gnosis"].chain_data
    chain_data.initial_funding_due = {_WALLET: {_TOKEN.lower(): BigInt(7)}}

    assert _Funding().fund(service, retry=False) == [_WALLET_TOKEN]
    assert _due(service) is None


def test_what_is_due_is_sent_without_funding_requirements(service: Service) -> None:
    """The service's own addresses count, not what its requirements list now."""
    user_params = service.chain_configs["gnosis"].chain_data.user_params
    user_params.fund_requirements = {}

    assert sorted(_Funding().fund(service, retry=False)) == sorted(
        [_AGENT_NATIVE, _WALLET_NATIVE, _WALLET_TOKEN]
    )
    assert _due(service) is None


def test_a_payment_that_lists_a_token_twice_is_refused(service: Service) -> None:
    """Two spellings of one token can't be told apart afterwards, so nothing is sent."""
    funding = _Funding()
    due = _due(service)
    payment = {_WALLET: {_TOKEN: BigInt(5), _TOKEN.lower(): BigInt(100)}}

    with pytest.raises(ValueError, match=f"Duplicate tokens for address {_WALLET}"):
        funding.manager.fund_service(
            service, ChainAmounts({"base": payment, "gnosis": payment})
        )

    assert funding.sent == []
    assert _due(service) == due


def test_a_wrapped_native_token_that_arrived_is_not_sent_again(
    service: Service,
) -> None:
    """Its balance is compared with what is due of it, apart from the native coin."""
    wrapped = WRAPPED_NATIVE_ASSET[Chain.GNOSIS]
    user_params = service.chain_configs["gnosis"].chain_data.user_params
    user_params.fund_requirements = {
        ZERO_ADDRESS: OnChainFundRequirements(agent=BigInt(0), safe=BigInt(3)),
        wrapped: OnChainFundRequirements(agent=BigInt(0), safe=BigInt(9)),
    }
    service.set_wallet_to_fund("gnosis", _WALLET)
    funding = _Funding()
    funding.balances = {(_WALLET, wrapped): 9}

    assert funding.fund(service, retry=True) == [_WALLET_NATIVE]
    assert _due(service) is None


@pytest.mark.parametrize(
    ("amount", "due"), [(7, None), (8, None), (6, {_WALLET: {_TOKEN: 7}})]
)
def test_what_the_user_sent_is_not_due_anymore(
    service: Service, amount: int, due: t.Any
) -> None:
    """A payment of all that is due settles it, whatever the agent does with it later."""
    funding = _Funding()
    funding.dropped = {_TOKEN}
    funding.fund(service, retry=False)
    funding.dropped = set()

    funding.manager.fund_service(
        service, ChainAmounts({"gnosis": {_WALLET: {_TOKEN.lower(): BigInt(amount)}}})
    )

    assert _due(service) == due


def test_only_what_was_sent_of_a_payment_is_settled(service: Service) -> None:
    """A payment that fails in part leaves the rest due."""
    funding = _Funding()
    funding.dropped = {_TOKEN}

    with pytest.raises(ValueError, match="requested 2 .*, executed 1 on gnosis"):
        funding.manager.fund_service(
            service,
            ChainAmounts(
                {"gnosis": {_WALLET: {ZERO_ADDRESS: BigInt(3), _TOKEN: BigInt(7)}}}
            ),
        )

    assert _due(service) == {
        _WALLET: {_TOKEN: 7},
        AGENT_ADDR: {ZERO_ADDRESS: 100},
    }


@pytest.mark.parametrize("dropped", [False, True])
def test_each_chain_of_a_payment_is_settled_on_its_own(
    service: Service, dropped: bool
) -> None:
    """Only what was paid on a chain is settled there, even if the next chain fails."""
    service.set_wallet_to_fund("base", _WALLET)
    service.store()
    funding = _Funding()
    wallet = funding.manager.wallet_manager.load.return_value

    def _send(chain: Chain, transfers: t.List[Transfer]) -> BatchResult:
        sent = [] if dropped and chain == Chain.BASE else transfers
        return BatchResult(tx_hash="0x1", sent=sent)

    wallet.transfer_batch.side_effect = _send
    payment = ChainAmounts(
        {
            "gnosis": {_WALLET: {_TOKEN: BigInt(7)}},
            "base": {AGENT_ADDR: {ZERO_ADDRESS: BigInt(100)}},
        }
    )

    if dropped:
        with pytest.raises(ValueError, match="requested 1 .*, executed 0 on base"):
            funding.manager.fund_service(service, payment)
    else:
        funding.manager.fund_service(service, payment)

    saved = Service.load(service.path).chain_configs
    assert saved["gnosis"].chain_data.initial_funding_due == {
        _WALLET: {ZERO_ADDRESS: 3},
        AGENT_ADDR: {ZERO_ADDRESS: 100},
    }
    on_base = {_WALLET: {ZERO_ADDRESS: 3, _TOKEN: 7}}
    if dropped:
        on_base[AGENT_ADDR] = {ZERO_ADDRESS: 100}
    assert saved["base"].chain_data.initial_funding_due == on_base


def test_a_chain_the_service_lacks_gets_nothing(service: Service) -> None:
    """It is refused before anything is sent, on any chain."""
    funding = _Funding()
    payment = {AGENT_ADDR: {ZERO_ADDRESS: BigInt(1)}}

    with pytest.raises(ValueError, match="is not configured on optimism"):
        funding.manager.fund_service(
            service, ChainAmounts({"gnosis": payment, "optimism": payment})
        )

    assert funding.sent == []


def test_a_payment_goes_on_with_the_next_chain(service: Service) -> None:
    """What isn't sent on one chain stops no other one, and the error counts it for each chain."""
    funding = _Funding()
    funding.dropped = {_TOKEN}
    payment = {AGENT_ADDR: {ZERO_ADDRESS: BigInt(1), _TOKEN: BigInt(2)}}

    with pytest.raises(ValueError, match="Failed to fund") as error:
        funding.manager.fund_service(
            service, ChainAmounts({"gnosis": payment, "base": payment})
        )

    assert [(chain, asset) for chain, _, asset, _ in funding.sent] == [
        (Chain.GNOSIS, ZERO_ADDRESS),
        (Chain.BASE, ZERO_ADDRESS),
    ]
    assert str(error.value) == (
        "Failed to fund from Master Safe: requested 2 transfer(s), executed 1 on gnosis; "
        "requested 2 transfer(s), executed 1 on base."
    )


def test_unsent_transfers_to_one_address_are_counted_one_by_one(
    service: Service,
) -> None:
    """The error counts transfers, not addresses."""
    funding = _Funding()
    funding.dropped = {ZERO_ADDRESS, _TOKEN}
    payment = {AGENT_ADDR: {ZERO_ADDRESS: BigInt(1), _TOKEN: BigInt(2)}}

    with pytest.raises(ValueError, match="requested 2 .*, executed 0 on gnosis"):
        funding.manager.fund_service(service, ChainAmounts({"gnosis": payment}))


def test_a_zero_amount_is_no_requested_transfer(service: Service) -> None:
    """It is skipped, so the error doesn't count it."""
    funding = _Funding()
    funding.dropped = {_TOKEN}
    payment = {AGENT_ADDR: {ZERO_ADDRESS: BigInt(0), _TOKEN: BigInt(2)}}

    with pytest.raises(ValueError, match="requested 1 .*, executed 0 on gnosis"):
        funding.manager.fund_service(service, ChainAmounts({"gnosis": payment}))


def test_what_was_not_sent_is_logged_before_the_next_chain_fails(
    service: Service,
) -> None:
    """The error of the next chain is raised as it is, and the log has the rest."""
    funding = _Funding()
    wallet = funding.manager.wallet_manager.load.return_value
    wallet.transfer_batch.side_effect = [
        BatchResult(tx_hash=None, sent=[]),
        ConnectionError("rpc down"),
    ]
    payment = {AGENT_ADDR: {_TOKEN: BigInt(2)}}

    with pytest.raises(ConnectionError, match="rpc down"):
        funding.manager.fund_service(
            service, ChainAmounts({"gnosis": payment, "base": payment})
        )

    message = funding.logger.error.call_args_list[0].args[0]
    assert service.service_config_id in message
    assert str({"gnosis": {AGENT_ADDR: {_TOKEN: "2"}}}) in message


@pytest.mark.parametrize("dropped", [set(), {ZERO_ADDRESS}])
def test_a_payment_that_cannot_be_saved_is_not_reported_as_failed(
    service: Service, dropped: t.Set[str]
) -> None:
    """The coins were sent; only what wasn't sent makes the payment fail."""
    funding = _Funding()
    funding.dropped = dropped
    payment = {_WALLET: {ZERO_ADDRESS: BigInt(3), _TOKEN: BigInt(7)}}

    with patch.object(Service, "store", side_effect=OSError("disk full")):
        if dropped:
            with pytest.raises(
                ValueError, match="requested 2 .*, executed 1 on gnosis"
            ):
                funding.manager.fund_service(service, ChainAmounts({"gnosis": payment}))
        else:
            funding.manager.fund_service(service, ChainAmounts({"gnosis": payment}))

    funding.logger.exception.assert_called_once()
    message = funding.logger.exception.call_args.args[0]
    assert f"{service.service_config_id} on gnosis" in message
    assert _TOKEN in message


def test_a_settled_payment_that_was_not_written_is_logged(service: Service) -> None:
    """A file that can't be replaced keeps the old amounts, and that is not silent."""
    funding = _Funding()

    with patch("operate.resource.os.replace", side_effect=PermissionError("locked")):
        funding.manager.fund_service(
            service, ChainAmounts({"gnosis": {_WALLET: {_TOKEN: BigInt(7)}}})
        )

    funding.logger.exception.assert_called_once()
    assert _due(service)[_WALLET][_TOKEN] == 7


def test_an_initial_funding_that_was_not_written_is_logged(service: Service) -> None:
    """The deployment goes on, and saves again later that nothing is due anymore."""
    funding = _Funding()

    with patch("operate.resource.os.replace", side_effect=PermissionError("locked")):
        assert _WALLET_TOKEN in funding.fund(service, retry=False)

    funding.logger.exception.assert_called_once()
    message = funding.logger.exception.call_args.args[0]
    assert f"{service.service_config_id} on gnosis" in message
    assert _TOKEN in message
    assert _due(service)[_WALLET][_TOKEN] == 7
    service.store()
    assert _due(service) is None


def test_a_payment_keeps_what_a_deployment_saved_meanwhile(service: Service) -> None:
    """The service is read again after the transfer, before it is saved."""
    funding = _Funding()
    newer = Service.load(service.path)
    newer.chain_configs["gnosis"].chain_data.token = 55
    newer.store()

    funding.manager.fund_service(
        service, ChainAmounts({"gnosis": {_WALLET: {_TOKEN: BigInt(7)}}})
    )

    saved = Service.load(service.path).chain_configs["gnosis"].chain_data
    assert saved.token == 55
    assert saved.initial_funding_due == {
        _WALLET: {ZERO_ADDRESS: 3},
        AGENT_ADDR: {ZERO_ADDRESS: 100},
    }


def test_a_payment_settles_what_a_deployment_made_due_meanwhile(
    service: Service,
) -> None:
    """The service passed in is older than the funding that the deployment saved."""
    older = Service.load(service.path)
    older.chain_configs["gnosis"].chain_data.initial_funding_due = None

    _Funding().manager.fund_service(
        older, ChainAmounts({"gnosis": {_WALLET: {_TOKEN: BigInt(7)}}})
    )

    assert _due(service) == {
        _WALLET: {ZERO_ADDRESS: 3},
        AGENT_ADDR: {ZERO_ADDRESS: 100},
    }


def test_a_payment_with_nothing_due_saves_nothing(service: Service) -> None:
    """The service file isn't written again."""
    service.chain_configs["gnosis"].chain_data.initial_funding_due = None
    service.store()

    with patch("operate.resource.os.replace") as replace:
        _Funding().manager.fund_service(
            service, ChainAmounts({"gnosis": {_WALLET: {_TOKEN: BigInt(7)}}})
        )

    replace.assert_not_called()


@pytest.mark.parametrize("spelling", [_TOKEN, _TOKEN.lower()])
def test_a_retry_reads_the_balance_of_a_token_no_longer_required(
    service: Service, spelling: str
) -> None:
    """What arrived is found although the token was removed from the requirements."""
    chain_data = service.chain_configs["gnosis"].chain_data
    chain_data.initial_funding_due = {_WALLET: {spelling: BigInt(7)}}
    del chain_data.user_params.fund_requirements[_TOKEN]
    funding = _Funding()
    funding.balances = {(_WALLET, _TOKEN): 7}

    assert funding.fund(service, retry=True) == []
    assert _due(service) is None


def test_a_retry_leaves_out_what_arrived_unnoticed(service: Service) -> None:
    """A run that stopped right after the transfer doesn't make the next one repeat it."""
    funding = _Funding()
    funding.balances = {(AGENT_ADDR, ZERO_ADDRESS): 60, (_WALLET, ZERO_ADDRESS): 3}
    funding.dropped = {ZERO_ADDRESS}

    assert funding.fund(service, retry=True) == [_WALLET_TOKEN]
    # Still the whole amount, as the balance is taken off again next time.
    assert _due(service) == {AGENT_ADDR: {ZERO_ADDRESS: 100}}

    funding.dropped = set()
    assert funding.fund(service, retry=True) == [(AGENT_ADDR, ZERO_ADDRESS, 40)]
    assert _due(service) is None


def test_the_first_funding_is_sent_in_full(service: Service) -> None:
    """Coins that the agent's key already holds don't count towards it."""
    funding = _Funding()
    funding.balances = {(AGENT_ADDR, ZERO_ADDRESS): 60}

    assert _AGENT_NATIVE in funding.fund(service, retry=False)


def test_a_replaced_agent_key_is_not_funded(service: Service) -> None:
    """A key that the service no longer uses gets nothing, and that is logged."""
    service.agent_addresses = ["0x" + "b" * 40]
    funding = _Funding()

    assert funding.fund(service, retry=True) == [_WALLET_NATIVE, _WALLET_TOKEN]
    assert _due(service) is None
    message = funding.logger.warning.call_args_list[0].args[0]
    assert (
        f"{service.service_config_id} on gnosis: {AGENT_ADDR} was replaced" in message
    )
    assert "100" in message


def test_the_api_does_not_return_what_is_due(service: Service) -> None:
    """The saved value stays out of the JSON of the endpoints."""
    chain_data = service.json["chain_configs"]["gnosis"]["chain_data"]
    assert "initial_funding_due" not in chain_data
    assert chain_data["multisig"] == _WALLET

    service.store_confirmed()
    assert _due(service) == {
        _WALLET: {ZERO_ADDRESS: 3, _TOKEN: 7},
        AGENT_ADDR: {ZERO_ADDRESS: 100},
    }
