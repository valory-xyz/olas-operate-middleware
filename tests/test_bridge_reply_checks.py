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
"""Tests of the checks between a bridge service's reply and the request."""

import copy
import json
import logging
import typing as t
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from eth_abi import encode
from web3 import Web3

from operate.bridge.bridge_manager import (
    BALANCER_PROVIDER_ID,
    BridgeManager,
    MAYAN_PROVIDER_ID,
    ProviderRequestBundle,
    RELAY_PROVIDER_ID,
)
from operate.bridge.providers.balancer_provider import BALANCER_VAULT, _VAULT_ABI
from operate.bridge.providers.mayan_provider import MayanProvider
from operate.bridge.providers.provider import (
    MESSAGE_EXECUTION_FAILED_QUOTE_FAILED,
    MESSAGE_QUOTE_FAILED,
    MESSAGE_REQUIREMENTS_QUOTE_FAILED,
    Provider,
    ProviderRequest,
    ProviderRequestStatus,
)
from operate.bridge.providers.relay_order import relay_order_id
from operate.constants import ZERO_ADDRESS
from operate.exceptions import ReplyRefusedError
from operate.ledger.profiles import (
    OLAS,
    RELAY_CONTRACTS,
    RELAY_SWAP_FIRST_TOKENS,
    SERVICE_MANAGERS,
    USDC,
)
from operate.operate_types import Chain, ChainAmounts
from operate.serialization import BigInt

Reply = t.Dict[str, t.Any]
Edit = t.Callable[[Reply], t.Any]

PROVIDERS = "operate.bridge.providers"
#: Relay's replies, recorded with throwaway addresses and cut to what Pearl reads.
QUOTES: t.Dict[str, t.Dict[str, Reply]] = json.loads(
    (Path(__file__).parent / "relay_quotes.json").read_text(encoding="utf-8")
)
#: Mayan's replies, recorded and cut in the same way.
MAYAN_QUOTES: t.Dict[str, t.Dict[str, Reply]] = json.loads(
    (Path(__file__).parent / "mayan_quotes.json").read_text(encoding="utf-8")
)
OTHER = "0x" + "9" * 40
EOA = "0x" + "a" * 40
SAFE = "0x" + "b" * 40
BRIDGES = [name for name in QUOTES if name.startswith("bridge")]
DEPOSITS = [name for name in BRIDGES if "swap_first" not in name]
SWAPS = [name for name in QUOTES if name.startswith("swap")]


def _decimals(chain: Chain, token: str) -> int:
    return 6 if token == USDC[chain] else 18


@pytest.fixture(autouse=True)
def _rpcs() -> t.Iterator[None]:
    """Answer the RPC calls made while building transactions."""
    vault = Web3().eth.contract(address=BALANCER_VAULT, abi=_VAULT_ABI)
    contract = MagicMock()
    contract.encode_abi.side_effect = vault.encode_abi
    contract.functions.queryBatchSwap.return_value.call.return_value = [4_000, -100]
    ledger_api = MagicMock()
    ledger_api.api.to_checksum_address = Web3.to_checksum_address
    ledger_api.api.eth.contract.side_effect = lambda address, abi: (
        contract
        if address == BALANCER_VAULT
        else Web3().eth.contract(address=address, abi=abi)
    )
    ledger_api.api.eth.get_transaction_count.return_value = 0
    with (
        patch(f"{PROVIDERS}.provider.get_default_ledger_api", return_value=ledger_api),
        patch(f"{PROVIDERS}.mayan_provider.get_asset_decimals", _decimals),
        patch(f"{PROVIDERS}.mayan_provider.update_tx_with_gas_pricing"),
        patch(f"{PROVIDERS}.mayan_provider.update_tx_with_gas_estimate"),
        patch(f"{PROVIDERS}.relay_provider.update_tx_with_gas_pricing"),
        patch(f"{PROVIDERS}.relay_provider.update_tx_with_gas_estimate"),
        patch(f"{PROVIDERS}.balancer_provider.update_tx_with_gas_pricing"),
        patch(f"{PROVIDERS}.balancer_provider.update_tx_with_gas_estimate"),
    ):
        yield


@pytest.fixture(name="manager")
def manager_(tmp_path: Path) -> BridgeManager:
    """Every bridge service, with a mocked wallet."""
    wallet_manager = MagicMock()
    wallet_manager.load.return_value.safes = {Chain.BASE: SAFE, Chain.POLYGON: SAFE}
    return BridgeManager(
        path=tmp_path, wallet_manager=wallet_manager, logger=logging.getLogger("test")
    )


def _quote_params(
    manager: BridgeManager, params: t.Dict, limit: t.Optional[int] = None
) -> ProviderRequest:
    """Quote through the manager, as the user who owns the `from` address."""
    wallet = manager.wallet_manager.load(Chain.BASE.ledger_type)
    wallet.address = params["from"]["address"]
    limits = None if limit is None else [BigInt(limit)]
    (request,) = manager.quote_requests(
        [copy.deepcopy(params)], limits
    ).provider_requests
    return request


def _relay(manager: BridgeManager) -> Provider:
    return manager._providers[RELAY_PROVIDER_ID]  # pylint: disable=protected-access


def _response(name: str, edit: t.Optional[Edit] = None) -> Reply:
    response = copy.deepcopy(QUOTES[name]["response"])
    if edit is not None:
        edit(response)
    return response


def _reply(response: Reply) -> t.Any:
    """Make Relay answer every quote with `response`."""
    reply = MagicMock(status_code=200)
    reply.json.side_effect = lambda: copy.deepcopy(response)
    return patch(f"{PROVIDERS}.relay_provider.requests.post", return_value=reply)


def _relay_quote(
    manager: BridgeManager,
    name: str,
    edit: t.Optional[Edit] = None,
    limit: t.Optional[int] = None,
    params: t.Optional[t.Dict] = None,
) -> ProviderRequest:
    """Quote the recorded or given request, answered by the (edited) recorded reply."""
    relay = _relay(manager)
    request = relay.create_request(copy.deepcopy(params or QUOTES[name]["params"]))
    request.max_from_amount = None if limit is None else BigInt(limit)
    with _reply(_response(name, edit)):
        relay.quote(request)
    return request


def _assert_refused(
    request: ProviderRequest, caplog: pytest.LogCaptureFixture, reason: str
) -> None:
    assert request.status == ProviderRequestStatus.QUOTE_FAILED
    assert request.quote_data is not None
    assert request.quote_data.message == MESSAGE_QUOTE_FAILED
    assert request.quote_data.provider_data is None
    assert reason in caplog.text


def _payment(response: Reply) -> t.Dict[str, t.Any]:
    return response["steps"][-1]["items"][0]["data"]


def _approval(response: Reply) -> t.Dict[str, t.Any]:
    return response["steps"][0]["items"][0]["data"]


def _order(response: Reply) -> t.Dict[str, t.Any]:
    return response["protocol"]["v2"]["orderData"]


def _spent(name: str) -> int:
    return int(QUOTES[name]["response"]["details"]["currencyIn"]["amount"])


def _with_order(change: t.Callable[[t.Dict[str, t.Any]], t.Any]) -> Edit:
    """Change the order, and put its new number in the payment."""

    def _edit(response: Reply) -> None:
        old = relay_order_id(_order(response))[2:]
        change(_order(response))
        payment = _payment(response)
        assert old in payment["data"]
        payment["data"] = payment["data"].replace(
            old, relay_order_id(_order(response))[2:]
        )

    return _edit


def _pay(target: str, approve: bool = False) -> Edit:
    """Pay `target`, and approve it too if asked."""

    def _edit(response: Reply) -> None:
        _payment(response)["to"] = target
        if approve:
            approval = _approval(response)
            approval["data"] = (
                approval["data"][:34] + target[2:] + approval["data"][74:]
            )

    return _edit


#: Relay's v3.2 router and v3 approval proxy.
_ROUTER = Web3.to_checksum_address("0x0729e2a4716d9f7dd17858d5d504426d228697f7")
_OTHER_PROXY = Web3.to_checksum_address("0xccc88a9d1b4ed6b0eaba998850414b24f1c315be")

# Relay


@pytest.mark.parametrize("name", BRIDGES + ["swap_with_order"])
def test_recorded_order_numbers(name: str) -> None:
    """The number worked out from an order is the one Relay gives it."""
    v2 = QUOTES[name]["response"]["protocol"]["v2"]
    assert relay_order_id(v2["orderData"]) == v2["orderId"]


@pytest.mark.parametrize("name", BRIDGES)
def test_relay_accepts_matching_bridge(manager: BridgeManager, name: str) -> None:
    """A bridge of a native coin or a token is accepted and sets the limit."""
    request = _relay_quote(manager, name)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == _spent(name)
    txs = _relay(manager).get_txs(request)
    assert len(txs) == len(QUOTES[name]["response"]["steps"])


@pytest.mark.parametrize("name", SWAPS)
def test_relay_accepts_matching_swap(manager: BridgeManager, name: str) -> None:
    """A swap is accepted, whether or not its reply has an order."""
    request = _relay_quote(manager, name)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == _spent(name)


@pytest.mark.parametrize(
    ("name", "transactions"), [("bridge_token", 1), ("swap_token", 2)]
)
def test_relay_accepts_reply_without_approval(
    manager: BridgeManager, name: str, transactions: int
) -> None:
    """Relay leaves out an approval that exists; only a swap gets it added, as its limit."""
    request = _relay_quote(manager, name, lambda r: r["steps"].pop(0))

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == _spent(name)
    assert len(_relay(manager).get_txs(request)) == transactions


def test_relay_accepts_the_sender_in_any_case(manager: BridgeManager) -> None:
    """The letter case of an address means nothing."""

    def _edit(response: Reply) -> None:
        _payment(response)["from"] = _payment(response)["from"].lower()

    request = _relay_quote(manager, "bridge_native", _edit)

    assert request.status == ProviderRequestStatus.QUOTE_DONE


def test_relay_transactions_have_only_checked_fields(manager: BridgeManager) -> None:
    """Any other field of the reply is left out of what is signed."""

    def _edit(response: Reply) -> None:
        for data in (_approval(response), _payment(response)):
            data.update(foo=1, accessList=[{"address": OTHER, "storageKeys": []}])

    request = _relay_quote(manager, "bridge_token", _edit)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    expected = {"from", "to", "data", "value", "chainId", "nonce"}
    expected |= {"gas", "maxFeePerGas", "maxPriorityFeePerGas"}
    txs = [tx for _, tx in _relay(manager).get_txs(request)]
    assert [set(tx) for tx in txs] == [expected, expected]
    assert [tx["gas"] for tx in txs] == [73112, 75910]


def test_relay_swap_without_approval_gets_one(manager: BridgeManager) -> None:
    """Pearl approves exactly the stated input, so the swap can't take more."""
    request = _relay_quote(manager, "swap_token", lambda r: r["steps"].pop(0))

    (_, approval), (_, payment) = _relay(manager).get_txs(request)

    recorded = _approval(QUOTES["swap_token"]["response"])
    assert approval["to"] == QUOTES["swap_token"]["params"]["from"]["token"]
    assert approval["data"] == recorded["data"].lower()
    assert approval["from"] == payment["from"]
    assert approval["value"] == 0
    assert approval["gas"] > 21_000
    assert approval["nonce"] == payment["nonce"]


@pytest.mark.parametrize("stated", [None, "0"])
def test_relay_refuses_a_swap_without_a_stated_input(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture, stated: t.Optional[str]
) -> None:
    """Without an approval and a stated input, nothing limits the swap."""

    def _edit(response: Reply) -> None:
        response["steps"].pop(0)
        response["details"]["currencyIn"]["amount"] = stated

    _assert_refused(
        _relay_quote(manager, "swap_token", _edit), caplog, "spends is unknown"
    )


@pytest.mark.parametrize(
    ("name", "edit", "reason"),
    [
        (
            "bridge_native",
            lambda r: _payment(r).update(to=OTHER),
            "unknown target",
        ),
        (
            "swap_native",
            lambda r: _payment(r).update(to=OTHER),
            "unknown target",
        ),
        (
            "swap_native",
            lambda r: _payment(r).update(to=RELAY_CONTRACTS[Chain.BASE].depository),
            "unknown target",
        ),
        (
            "bridge_token",
            lambda r: _approval(r).update(
                data="0x095ea7b3"
                + encode(["address", "uint256"], [OTHER, _spent("bridge_token")]).hex()
            ),
            "not an approval of 329022 to",
        ),
        (
            "swap_token",
            _pay(_ROUTER),
            f"not an approval of 1645135 to {_ROUTER}",
        ),
        (
            "swap_token",
            _pay(_ROUTER, approve=True),
            f"{_ROUTER} can't take the token",
        ),
        (
            "swap_token",
            _pay(_OTHER_PROXY),
            f"not an approval of 1645135 to {_OTHER_PROXY}",
        ),
        ("bridge_native", _pay(_ROUTER), "unknown target"),
        ("bridge_token", _pay(_ROUTER), "unknown target"),
        ("bridge_token", _pay(_OTHER_PROXY, approve=True), "unknown target"),
        (
            "bridge_token",
            lambda r: _approval(r).update(to=OTHER),
            "approves another token",
        ),
        (
            "bridge_native",
            lambda r: _payment(r).update(chainId=10),
            "it is for chain 10",
        ),
        (
            "bridge_token",
            lambda r: _approval(r).update(chainId=10),
            "it is for chain 10",
        ),
    ],
)
def test_relay_refuses_unknown_target(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    name: str,
    edit: Edit,
    reason: str,
) -> None:
    """Payments and approvals go to known contracts on the request's chain."""
    _assert_refused(_relay_quote(manager, name, edit), caplog, reason)


def test_relay_refuses_user_safe_as_target(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A Safe of the user is not a Relay contract."""
    request = _relay_quote(manager, "swap_token", lambda r: _payment(r).update(to=SAFE))

    _assert_refused(request, caplog, "unknown target")


def test_relay_approves_only_contracts_that_take_tokens() -> None:
    """The routers are paid, but take no approved tokens."""
    for contracts in RELAY_CONTRACTS.values():
        assert _ROUTER.lower() in contracts.swap_contracts
        assert _ROUTER.lower() not in contracts.spenders
        assert len(contracts.swap_contracts & contracts.spenders) == 2


def _add_step(position: int) -> Edit:
    return lambda r: r["steps"].insert(position, copy.deepcopy(r["steps"][position]))


@pytest.mark.parametrize(
    ("name", "edit", "reason"),
    [
        ("bridge_native", _add_step(0), "unexpected transaction"),
        ("bridge_token", _add_step(0), "unexpected transaction"),
        ("bridge_native", lambda r: r["steps"].clear(), "no payment"),
        (
            "bridge_token",
            lambda r: _approval(r).update(
                data="0xa9059cbb"
                + encode(["address", "uint256"], [OTHER, _spent("bridge_token")]).hex()
            ),
            "not an approval of",
        ),
        (
            "bridge_token",
            lambda r: _approval(r).update(value="1"),
            "the approval sends native",
        ),
        (
            "bridge_token",
            lambda r: _payment(r).update(value="1"),
            "the payment sends 1 native",
        ),
        (
            "bridge_native",
            lambda r: _payment(r).update(data="0x12345678" + _payment(r)["data"][10:]),
            "not a deposit for the order",
        ),
        (
            "bridge_native",
            lambda r: _payment(r).update({"from": OTHER}),
            "another sender",
        ),
        (
            "bridge_token",
            lambda r: _approval(r).update({"from": OTHER}),
            "another sender",
        ),
        ("bridge_native", lambda r: _payment(r).pop("chainId"), "unreadable"),
        ("bridge_native", lambda r: _payment(r).pop("to"), "unreadable"),
        ("bridge_native", lambda r: _payment(r).update(to="0x1"), "unreadable"),
        ("bridge_native", lambda r: _payment(r).update(value="much"), "unreadable"),
    ],
)
def test_relay_refuses_unexpected_transaction(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    name: str,
    edit: Edit,
    reason: str,
) -> None:
    """A reply holds at most one approval and exactly one payment."""
    _assert_refused(_relay_quote(manager, name, edit), caplog, reason)


@pytest.mark.parametrize("name", BRIDGES)
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            lambda o: o["output"]["payments"][0].update(recipient=OTHER),
            "delivers to another address",
        ),
        (
            lambda o: o["output"]["payments"][0].update(currency=OTHER),
            "delivers another token",
        ),
        (lambda o: o["output"].update(chainId="mode"), "delivers to another chain"),
        (
            lambda o: o["inputs"][0]["payment"].update(chainId="mode"),
            "takes from another chain",
        ),
        (
            lambda o: o["inputs"][0]["refunds"][-1].update(recipient=OTHER),
            "refunds another address",
        ),
        (
            lambda o: o["inputs"][0]["refunds"][0].update(recipient=OTHER),
            "refunds another address",
        ),
        (lambda o: o["inputs"][0]["refunds"].clear(), "no refund address"),
        (
            lambda o: o["inputs"].append(copy.deepcopy(o["inputs"][0])),
            "unreadable",
        ),
        (
            lambda o: o["output"]["payments"].append(o["output"]["payments"][0]),
            "unreadable",
        ),
    ],
)
def test_relay_refuses_order_mismatch(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    name: str,
    change: t.Callable[[t.Dict[str, t.Any]], t.Any],
    reason: str,
) -> None:
    """The order pays the user, and the payment is for that order."""
    request = _relay_quote(manager, name, _with_order(change))

    _assert_refused(request, caplog, reason)


@pytest.mark.parametrize("name", DEPOSITS)
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"currency": OTHER}, "takes another token"),
        ({"amount": "1"}, "takes another amount"),
        ({"amount": str(10**30)}, "takes another amount"),
    ],
)
def test_relay_refuses_deposit_for_another_input(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    name: str,
    change: t.Dict[str, str],
    reason: str,
) -> None:
    """A deposit is what its order takes."""
    request = _relay_quote(
        manager, name, _with_order(lambda o: o["inputs"][0]["payment"].update(change))
    )

    _assert_refused(request, caplog, reason)


def _refund_on_source_to(recipient: str) -> Edit:
    return _with_order(
        lambda o: o["inputs"][0]["refunds"][0].update(
            chainId=o["inputs"][0]["payment"]["chainId"], recipient=recipient
        )
    )


def test_relay_refuses_refund_to_recipient_on_a_third_chain(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """The recipient's address isn't known to be the user's on another chain."""
    request = _relay_quote(
        manager,
        "bridge_token",
        _with_order(lambda o: o["inputs"][0]["refunds"][0].update(chainId="mode")),
    )

    _assert_refused(request, caplog, "refunds another address")


def test_relay_accepts_refund_to_recipient_on_its_own_chain(
    manager: BridgeManager,
) -> None:
    """A same-chain swap may refund the Safe that it delivers to."""
    params = copy.deepcopy(QUOTES["swap_with_order"]["params"])
    params["to"]["address"] = SAFE

    def _change(order: t.Dict[str, t.Any]) -> None:
        order["output"]["payments"][0]["recipient"] = SAFE
        order["inputs"][0]["refunds"][0]["recipient"] = SAFE

    request = _relay_quote(
        manager, "swap_with_order", _with_order(_change), params=params
    )

    assert request.status == ProviderRequestStatus.QUOTE_DONE


def test_relay_refuses_refund_to_recipient_on_source_chain(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """The recipient's address is only known to be the user's on its own chain."""
    recipient = QUOTES["bridge_token"]["params"]["to"]["address"]
    request = _relay_quote(manager, "bridge_token", _refund_on_source_to(recipient))

    _assert_refused(request, caplog, "refunds another address")


@pytest.mark.parametrize("name", BRIDGES + ["swap_with_order"])
def test_relay_refuses_lower_minimum(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """The order delivers at least the requested amount."""
    amount = QUOTES[name]["params"]["to"]["amount"]
    request = _relay_quote(
        manager,
        name,
        _with_order(
            lambda o: o["output"]["payments"][0].update(minimumAmount=str(amount - 1))
        ),
    )

    _assert_refused(request, caplog, "delivers less than requested")


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("bridge_native", "not a deposit for the order"),
        ("bridge_token", "not a deposit for the order"),
        ("bridge_swap_first", "for another order"),
        ("bridge_swap_first_olas", "for another order"),
        ("swap_with_order", "for another order"),
    ],
)
def test_relay_refuses_other_order_number(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture, name: str, reason: str
) -> None:
    """The payment carries the number worked out from the order, not the stated one."""

    def _edit(response: Reply) -> None:
        _order(response)["salt"] = "1"

    _assert_refused(_relay_quote(manager, name, _edit), caplog, reason)


@pytest.mark.parametrize("name", BRIDGES)
@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (lambda r: r.pop("protocol"), "it has no order"),
        (lambda r: r["protocol"]["v2"].pop("orderData"), "it has no order"),
        (lambda r: _order(r).update(version="v2"), "Unknown Relay order version"),
        (lambda r: _order(r).pop("solver"), "unreadable"),
    ],
)
def test_relay_refuses_unreadable_order(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    name: str,
    edit: Edit,
    reason: str,
) -> None:
    """A bridge needs an order that Pearl can work out."""
    _assert_refused(_relay_quote(manager, name, edit), caplog, reason)


@pytest.mark.parametrize("name", ["swap_native", "swap_token"])
@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (lambda r: r["details"].update(recipient=OTHER), "to another address"),
        (
            lambda r: r["details"]["currencyOut"]["currency"].update(address=OTHER),
            "currencyOut is another token",
        ),
        (
            lambda r: r["details"]["currencyOut"]["currency"].update(chainId=10),
            "currencyOut is another token",
        ),
        (
            lambda r: r["details"]["currencyIn"]["currency"].update(address=OTHER),
            "currencyIn is another token",
        ),
        (
            lambda r: r["details"]["currencyIn"]["currency"].update(chainId=10),
            "currencyIn is another token",
        ),
        (
            lambda r: r["details"]["currencyIn"].update(amount="1"),
            "takes another amount",
        ),
        (
            lambda r: r["details"]["currencyIn"].update(amount=str(10**30)),
            "takes another amount",
        ),
        (
            lambda r: r["details"]["currencyOut"].update(minimumAmount="1"),
            "delivers less than requested",
        ),
        (lambda r: r["details"]["currencyOut"].pop("minimumAmount"), "unreadable"),
        (lambda r: r.update(details={"timeEstimate": 1}), "unreadable"),
    ],
)
def test_relay_refuses_swap_mismatch(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    name: str,
    edit: Edit,
    reason: str,
) -> None:
    """Without an order, the reply's details match the request."""
    _assert_refused(_relay_quote(manager, name, edit), caplog, reason)


@pytest.mark.parametrize(
    ("steps", "source"),
    [
        ([{"requestId": "0x12"}], "relay-provider (requestId 0x12)"),
        ([{}], "relay-provider"),
    ],
)
def test_relay_refusal_names_the_request_of_relay(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    steps: t.List[t.Any],
    source: str,
) -> None:
    """Relay's support needs its own ID; a reply without one is still logged."""
    request = _relay_quote(manager, "bridge_token", lambda r: r.update(steps=steps))

    _assert_refused(request, caplog, f"Refused the quote of {source} for {request.id}")


def test_relay_lists_every_supported_chain() -> None:
    """Every chain has Relay contracts, in lower case."""
    assert set(RELAY_CONTRACTS) == set(SERVICE_MANAGERS)
    for contracts in RELAY_CONTRACTS.values():
        addresses = {contracts.depository, *contracts.swap_contracts}
        addresses |= contracts.spenders
        assert all(address == address.lower() for address in addresses)


def test_relay_swaps_only_these_tokens_first() -> None:
    """OLAS on every chain, and the native coin only on Gnosis and Polygon."""
    native = ZERO_ADDRESS
    assert RELAY_SWAP_FIRST_TOKENS == {
        Chain.ARBITRUM_ONE: {"0x064f8b858c2a603e1b106a2039f5446d32dc81c1"},
        Chain.BASE: {"0x54330d28ca3357f294334bdc454a032e7f353416"},
        Chain.CELO: {"0xacffae8e57ec6e394eb1b41939a8cf7892dbdc51"},
        Chain.ETHEREUM: {"0x0001a500a6b18995b03f44bb040a5ffc28e45cb0"},
        Chain.GNOSIS: {"0xce11e14225575945b8e6dc0d4f2dd4c570f79d9f", native},
        Chain.MODE: {"0xcfd1d50ce23c46d3cf6407487b2f8934e96dc8f9"},
        Chain.OPTIMISM: {"0xfc2e6e6bcbd49ccf3a5f029c79984372dcbfe527"},
        Chain.POLYGON: {"0xfef5d947472e72efbb2e388c730b7428406f2f95", native},
        Chain.ROBINHOOD: {"0x092963938debd8013a2e545b3549f8a5ec0d2286"},
    }


# Mayan


def _mayan_response(name: str = "bridge_native", **changes: t.Any) -> Reply:
    return {**copy.deepcopy(MAYAN_QUOTES[name]["response"]), **changes}


def _mayan_reply(
    manager: BridgeManager, name: str = "bridge_native", **changes: t.Any
) -> t.Any:
    mayan = manager._providers[MAYAN_PROVIDER_ID]  # pylint: disable=protected-access
    return patch.object(
        mayan, "_call_quote_api", return_value=_mayan_response(name, **changes)
    )


def _mayan_quote(
    manager: BridgeManager,
    limit: t.Optional[int] = None,
    name: str = "bridge_native",
    **changes: t.Any,
) -> ProviderRequest:
    mayan = manager._providers[MAYAN_PROVIDER_ID]  # pylint: disable=protected-access
    request = mayan.create_request(MAYAN_QUOTES[name]["params"])
    request.max_from_amount = None if limit is None else BigInt(limit)
    with _mayan_reply(manager, name, **changes):
        mayan.quote(request)
    return request


@pytest.mark.parametrize("name", list(MAYAN_QUOTES))
def test_mayan_accepts_matching_reply(manager: BridgeManager, name: str) -> None:
    """A matching reply is accepted, and its input is the limit."""
    request = _mayan_quote(manager, name=name)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.quote_data is not None
    assert request.quote_data.provider_data is not None
    assert (
        request.max_from_amount == request.quote_data.provider_data["amount_in_final"]
    )


@pytest.mark.parametrize(
    ("to_token", "reason"),
    [
        ({"contract": OTHER, "decimals": 18}, "delivers another token"),
        ({"contract": ZERO_ADDRESS, "decimals": 6}, "has 18 decimals, not 6"),
    ],
)
def test_mayan_refuses_other_output_token(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    to_token: t.Dict,
    reason: str,
) -> None:
    """The reply names the requested token, with its decimals."""
    _assert_refused(_mayan_quote(manager, toToken=to_token), caplog, reason)


def test_mayan_accepts_the_requested_amount_as_minimum(manager: BridgeManager) -> None:
    """A reply that delivers exactly the requested amount is accepted."""
    amount = MAYAN_QUOTES["bridge_native"]["params"]["to"]["amount"]
    request = _mayan_quote(manager, minAmountOutBaseUnits=str(amount))

    assert request.status == ProviderRequestStatus.QUOTE_DONE


def _mayan_order(
    manager: BridgeManager, name: str, amount: int
) -> t.Tuple[t.Dict[str, t.Any], t.Dict[str, t.Any]]:
    """Arguments of the payment, and of the call to Mayan's own contract inside it."""
    mayan = t.cast(
        MayanProvider,
        manager._providers[MAYAN_PROVIDER_ID],  # pylint: disable=protected-access
    )
    params = copy.deepcopy(MAYAN_QUOTES[name]["params"])
    params["to"]["amount"] = amount
    request = mayan.create_request(params)
    with _mayan_reply(manager, name):
        mayan.quote(request)
    assert request.status == ProviderRequestStatus.QUOTE_DONE
    # pylint: disable=protected-access
    _, payment = mayan._forwarder_contract.decode_function_input(
        mayan.get_txs(request)[-1][1]["data"]
    )
    inner = mayan._mono_chain_contract if name == "swap" else mayan._swift_contract
    _, order = inner.decode_function_input(payment["protocolData"])
    return payment, order


@pytest.mark.parametrize(
    ("name", "amount", "minimum"),
    [
        # Mayan counts at most 8 decimals; the rest is rounded up.
        ("bridge_native", 5 * 10**12 + 1, 501),
        ("bridge_token", 1_000_000, 1_000_000),
    ],
)
def test_mayan_order_carries_the_requested_token_and_minimum(
    manager: BridgeManager, name: str, amount: int, minimum: int
) -> None:
    """A bridge order asks for the request's token and amount."""
    token = MAYAN_QUOTES[name]["params"]["to"]["token"]

    _, order = _mayan_order(manager, name, amount)

    values = list(order["params"].values())
    assert bytes.fromhex(token[2:]).rjust(32, b"\0") in values
    assert minimum in values


def test_mayan_swap_carries_the_requested_token_and_minimum(
    manager: BridgeManager,
) -> None:
    """A same-chain swap delivers the request's token and at least its amount."""
    token = MAYAN_QUOTES["swap"]["params"]["to"]["token"]

    payment, order = _mayan_order(manager, "swap", 1_000)

    assert [v for k, v in payment.items() if "iddle" in k] == [token, 1_000]
    assert token in order.values()
    assert 1_000 in order.values()


def test_mayan_refuses_lower_minimum(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A saved quote that delivers less than the request is refused too."""
    mayan = manager._providers[MAYAN_PROVIDER_ID]  # pylint: disable=protected-access
    request = _mayan_quote(manager)
    assert request.quote_data is not None
    assert request.quote_data.provider_data is not None
    request.quote_data.provider_data["response"]["minAmountOutBaseUnits"] = "999"

    with pytest.raises(ReplyRefusedError, match="less than requested"):
        mayan.get_txs(request)
    assert "less than requested" in caplog.text


@pytest.mark.parametrize(
    ("changes", "limit", "reason"),
    [
        ({"bridgeFee": 0.001}, None, "bridge fee"),
        ({"bridgeFee": 0.001}, 10**18, "bridge fee"),
        ({"referrerBps": 1}, None, "referrer fee"),
        ({}, 900, "more than the 900 shown"),
    ],
)
def test_mayan_refuses_fee_above_quote(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    changes: t.Dict,
    limit: t.Optional[int],
    reason: str,
) -> None:
    """The user pays the amount shown and no fee on top."""
    _assert_refused(_mayan_quote(manager, limit, **changes), caplog, reason)


# Balancer


def _balancer_quote(
    manager: BridgeManager, limit: t.Optional[int] = None
) -> ProviderRequest:
    chain, token = Chain.GNOSIS, OLAS[Chain.GNOSIS]
    params = {
        "from": {"chain": chain.value, "address": EOA, "token": ZERO_ADDRESS},
        "to": {"chain": chain.value, "address": SAFE, "token": token, "amount": 100},
    }
    balancer = manager._providers[  # pylint: disable=protected-access
        BALANCER_PROVIDER_ID
    ]
    request = balancer.create_request(params)
    request.max_from_amount = None if limit is None else BigInt(limit)
    balancer.quote(request)
    return request


@pytest.mark.parametrize(
    ("limit", "spends"), [(None, 4_040), (5_000, 4_040), (4_010, 4_010), (4_000, 4_000)]
)
def test_balancer_slippage_stays_within_amount_shown(
    manager: BridgeManager, limit: t.Optional[int], spends: int
) -> None:
    """The slippage may use up the amount shown, but no more."""
    request = _balancer_quote(manager, limit)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.quote_data is not None
    assert request.quote_data.provider_data is not None
    assert request.quote_data.provider_data["max_amount_in"] == spends


def test_balancer_refuses_price_above_shown(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A price above the amount shown is a failed quote."""
    _assert_refused(_balancer_quote(manager, 3_999), caplog, "above the 3999 shown")


# The amount shown


def _pay_more(response: Reply) -> None:
    """The recorded native bridge at twice the price."""
    amount = str(2 * _spent("bridge_native"))

    def _change(order: t.Dict[str, t.Any]) -> None:
        order["inputs"][0]["payment"]["amount"] = amount

    _with_order(_change)(response)
    _payment(response)["value"] = amount


def test_first_quote_sets_amount_shown(manager: BridgeManager) -> None:
    """The first quote is shown whatever it costs, and becomes the limit."""
    request = _relay_quote(manager, "bridge_native", _pay_more)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == 2 * _spent("bridge_native")


def test_new_quote_above_amount_shown_is_refused(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A later quote stays within the first, unless the user sees it too."""
    relay = _relay(manager)
    request = _relay_quote(manager, "bridge_native")
    shown = _spent("bridge_native")

    with _reply(_response("bridge_native", _pay_more)):
        relay.quote(request)
        _assert_refused(request, caplog, f"more than the {shown} shown")
        assert request.max_from_amount == shown

        relay.quote(request, shown_to_user=True)
    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == 2 * shown

    with _reply(_response("bridge_native")):
        relay.quote(request, shown_to_user=True)
    assert request.max_from_amount == 2 * shown


def test_refused_quote_that_is_shown_keeps_the_limit(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed quote shows no amount, so the earlier one still counts."""
    request = _relay_quote(manager, "bridge_native")

    with _reply(_response("bridge_native", lambda r: r.pop("protocol"))):
        _relay(manager).quote(request, shown_to_user=True)

    _assert_refused(request, caplog, "it has no order")
    assert request.max_from_amount == _spent("bridge_native")


def test_every_request_needs_its_own_limit(manager: BridgeManager) -> None:
    """An empty list of limits isn't the same as none."""
    with pytest.raises(ValueError, match="shorter"), _reply({}):
        manager._create_quoted_bundle(  # pylint: disable=protected-access
            [QUOTES["bridge_native"]["params"]], []
        )


@contextmanager
def _no_balances(manager: BridgeManager) -> t.Iterator[None]:
    """Leave out what a bundle needs and what the user has."""
    with (
        patch("operate.bridge.bridge_manager.get_assets_balances", return_value={}),
        patch.object(manager, "bridge_total_requirements", return_value=ChainAmounts()),
    ):
        yield


def _requirements(manager: BridgeManager, params: t.Dict, **kwargs: t.Any) -> t.Dict:
    """What the user is shown for a bundle with one request."""
    with _no_balances(manager):
        return manager.bridge_refill_requirements([copy.deepcopy(params)], **kwargs)


def _expired_bundle(
    manager: BridgeManager, params: t.Dict, response: t.Optional[Reply] = None
) -> ProviderRequestBundle:
    """A bundle of the wallet's owner that was requested once and has to be quoted again."""
    wallet = manager.wallet_manager.load(Chain.BASE.ledger_type)
    wallet.address = params["from"]["address"]
    with _reply(response or {}):
        _requirements(manager, params)
    bundle = manager.data.last_requested_bundle
    assert bundle is not None
    bundle.timestamp = 0
    return bundle


def test_expired_bundle_stays_within_the_amount_shown(manager: BridgeManager) -> None:
    """A bundle quoted again on execution does not spend more than was shown."""
    params = QUOTES["bridge_native"]["params"]
    bundle = _expired_bundle(manager, params, _response("bridge_native"))

    with (
        _reply(_response("bridge_native", _pay_more)),
        _no_balances(manager),
        patch(f"{PROVIDERS}.provider.TxSettler") as settler,
    ):
        manager.execute_bundle(bundle.id)

    (request,) = bundle.provider_requests
    assert request.status == ProviderRequestStatus.EXECUTION_FAILED
    settler.assert_not_called()


def test_expired_bundle_sends_nothing_the_user_has_not_seen(
    manager: BridgeManager,
) -> None:
    """A request without an amount shown stays failed on execution."""
    params = QUOTES["bridge_native"]["params"]
    bundle = _expired_bundle(
        manager, params, _response("bridge_native", lambda r: r.pop("protocol"))
    )

    with (
        _reply(_response("bridge_native")),
        _no_balances(manager),
        patch(f"{PROVIDERS}.provider.TxSettler") as settler,
    ):
        manager.execute_bundle(bundle.id)
        (request,) = bundle.provider_requests
        assert request.status == ProviderRequestStatus.EXECUTION_FAILED
        settler.assert_not_called()

        _requirements(manager, params)
    assert manager.data.last_requested_bundle is not None
    (request,) = manager.data.last_requested_bundle.provider_requests
    assert request.max_from_amount == _spent("bridge_native")


def test_saved_quote_without_a_known_amount_is_shown_before_it_is_sent(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A quote whose amount can't be read is only replaced by one the user is shown."""
    name = "bridge_swap_first_olas"
    params = QUOTES[name]["params"]
    wallet = manager.wallet_manager.load(Chain.BASE.ledger_type)
    wallet.safes[Chain(params["to"]["chain"])] = params["to"]["address"]
    bundle = _expired_bundle(manager, params, _response(name))
    (request,) = bundle.provider_requests
    assert request.quote_data is not None
    assert request.quote_data.provider_data is not None
    saved = request.quote_data.provider_data["response"]
    saved["steps"].pop(0)
    saved["details"]["currencyIn"].pop("amount")
    request.max_from_amount = None
    assert _relay(manager).shown_limit(request) is None

    with (
        _reply(_response(name)),
        _no_balances(manager),
        patch(f"{PROVIDERS}.provider.TxSettler") as settler,
    ):
        manager.execute_bundle(bundle.id)
        assert request.status == ProviderRequestStatus.EXECUTION_FAILED
        settler.assert_not_called()
        assert f"{request.id} ({RELAY_PROVIDER_ID}) isn't quoted again" in caplog.text

        _requirements(manager, params)
    assert manager.data.last_requested_bundle is not None
    (request,) = manager.data.last_requested_bundle.provider_requests
    assert request.max_from_amount == _spent(name)


def test_next_provider_is_not_asked_for_an_unseen_request(
    manager: BridgeManager,
) -> None:
    """Without an amount shown, no other bridge service may set one either."""
    relay = _relay(manager)
    request = relay.create_request(
        copy.deepcopy(MAYAN_QUOTES["bridge_native"]["params"]),
        fallback_provider_ids=[MAYAN_PROVIDER_ID],
    )
    request.status = ProviderRequestStatus.QUOTE_DONE
    bundle = MagicMock(provider_requests=[request])

    with _mayan_reply(manager) as mayan_api:
        manager.quote_bundle(bundle, shown_to_user=False)

    assert bundle.provider_requests == [request]
    assert request.provider_id == RELAY_PROVIDER_ID
    assert request.status == ProviderRequestStatus.QUOTE_FAILED
    mayan_api.assert_not_called()


@pytest.mark.parametrize(
    ("status", "saved", "message"),
    [
        (ProviderRequestStatus.QUOTE_DONE, None, MESSAGE_QUOTE_FAILED),
        (ProviderRequestStatus.QUOTE_FAILED, "unreachable", "unreachable"),
    ],
)
def test_an_unseen_quote_logs_why_it_failed(
    manager: BridgeManager,
    caplog: pytest.LogCaptureFixture,
    status: ProviderRequestStatus,
    saved: t.Optional[str],
    message: str,
) -> None:
    """The reason is logged; the message of an earlier failure stays."""
    request = _relay_quote(manager, "bridge_native")
    assert not _relay(manager).fail_unseen(request)
    assert request.quote_data is not None
    request.status, request.quote_data.message = status, saved

    with patch.object(_relay(manager), "shown_limit", return_value=None):
        assert _relay(manager).fail_unseen(request)

    assert request.status == ProviderRequestStatus.QUOTE_FAILED
    assert request.quote_data.message == message
    assert "the amount shown for it isn't known" in caplog.text


def test_requests_after_an_unseen_one_are_quoted(manager: BridgeManager) -> None:
    """Only the request without an amount shown stays failed."""
    unseen = _relay(manager).create_request(
        copy.deepcopy(MAYAN_QUOTES["bridge_native"]["params"])
    )
    unseen.status = ProviderRequestStatus.QUOTE_DONE
    seen = _relay_quote(manager, "bridge_native")
    seen.status = ProviderRequestStatus.QUOTE_FAILED

    with _reply(_response("bridge_native")):
        manager.quote_bundle(MagicMock(provider_requests=[unseen, seen]))

    assert unseen.status == ProviderRequestStatus.QUOTE_FAILED
    assert seen.status == ProviderRequestStatus.QUOTE_DONE


def test_sent_request_is_saved_if_the_next_one_cannot_be_built(
    manager: BridgeManager,
) -> None:
    """A failed gas read fails only its own request, and the hash of the first is kept."""
    params = QUOTES["bridge_native"]["params"]
    wallet = manager.wallet_manager.load(Chain.BASE.ledger_type)
    wallet.address = params["from"]["address"]
    with (
        _reply(_response("bridge_native")),
        _no_balances(manager),
        patch(f"{PROVIDERS}.provider.TxSettler") as settler,
    ):
        manager.bridge_refill_requirements(
            [copy.deepcopy(params), copy.deepcopy(params)]
        )
        bundle = manager.data.last_requested_bundle
        assert bundle is not None
        settler.return_value.transact.return_value.tx_hash = "0x12"
        with patch(
            f"{PROVIDERS}.relay_provider.update_tx_with_gas_pricing",
            side_effect=[None, RuntimeError("no gas price")],
        ):
            manager.execute_bundle(bundle.id)

    assert bundle.path is not None
    saved = t.cast(ProviderRequestBundle, ProviderRequestBundle.load(bundle.path))
    first, second = saved.provider_requests
    assert first.status == ProviderRequestStatus.EXECUTION_PENDING
    assert first.execution_data is not None
    assert first.execution_data.from_tx_hash == "0x12"
    assert second.status == ProviderRequestStatus.EXECUTION_FAILED
    assert second.execution_data is not None
    assert second.execution_data.from_tx_hash is None
    assert second.execution_data.message == "Execution failed: no gas price"


def test_expired_bundle_skips_a_request_for_nothing(manager: BridgeManager) -> None:
    """A zero amount has no limit, and still isn't a failure."""
    params = copy.deepcopy(QUOTES["bridge_native"]["params"])
    params["to"]["amount"] = 0
    bundle = _expired_bundle(manager, params)

    with _no_balances(manager):
        manager.execute_bundle(bundle.id)

    (request,) = bundle.provider_requests
    assert request.status == ProviderRequestStatus.EXECUTION_DONE


def test_refresh_quotes_a_failed_request_again(manager: BridgeManager) -> None:
    """A bridge service that works again is used once the user refreshes."""
    params = QUOTES["bridge_native"]["params"]
    bundle = _expired_bundle(
        manager, params, _response("bridge_native", lambda r: r.pop("protocol"))
    )
    (request,) = bundle.provider_requests
    assert request.status == ProviderRequestStatus.QUOTE_FAILED

    with _reply(_response("bridge_native")):
        _requirements(manager, params, force_update=True)

    assert manager.data.last_requested_bundle is bundle
    assert bundle.provider_requests == [request]
    assert request.status == ProviderRequestStatus.QUOTE_DONE


def test_failed_request_with_an_amount_shown_is_quoted_again(
    manager: BridgeManager,
) -> None:
    """On execution, a failed request is quoted within the amount the user has seen."""
    request = _relay_quote(manager, "bridge_native")
    request.status = ProviderRequestStatus.QUOTE_FAILED
    bundle = MagicMock(provider_requests=[request])

    with _reply(_response("bridge_native")):
        manager.quote_bundle(bundle, shown_to_user=False)

    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == _spent("bridge_native")


def test_next_provider_may_cost_more_if_the_user_sees_it(
    manager: BridgeManager,
) -> None:
    """A refreshed quote of the next bridge service is shown, whatever it costs."""
    params = MAYAN_QUOTES["bridge_native"]["params"]
    wallet = manager.wallet_manager.load(Chain.BASE.ledger_type)
    wallet.address = EOA
    refused = _response("bridge_native", lambda r: _payment(r).update(to=OTHER))
    with _reply(refused), _mayan_reply(manager):
        _requirements(manager, params)
        bundle = manager.data.last_requested_bundle
        assert bundle is not None
        (request,) = bundle.provider_requests
        paid = request.max_from_amount
        assert paid is not None
        request.max_from_amount = BigInt(1)
        request.fallback_provider_ids = [MAYAN_PROVIDER_ID]
        request.provider_id = RELAY_PROVIDER_ID

        _requirements(manager, params, force_update=True)

    (request,) = bundle.provider_requests
    assert request.provider_id == MAYAN_PROVIDER_ID
    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == paid


def test_refused_quote_uses_next_provider(manager: BridgeManager) -> None:
    """Mayan takes over a route whose Relay quote was refused, within the limit."""
    params = MAYAN_QUOTES["bridge_native"]["params"]
    response = _response("bridge_native", lambda r: _payment(r).update(to=OTHER))

    with _reply(response), _mayan_reply(manager):
        request = _quote_params(manager, params, limit=10**16)

    assert request.provider_id == MAYAN_PROVIDER_ID
    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == 10**16

    with _reply(response), _mayan_reply(manager):
        request = _quote_params(manager, params, limit=10**15)
    assert request.status == ProviderRequestStatus.QUOTE_FAILED


def test_refused_quote_reports_failure(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """With no other bridge service, the quote fails and the logs say why."""
    params = QUOTES["bridge_native"]["params"]

    with _reply(_response("bridge_native", lambda r: r.pop("protocol"))):
        request = _quote_params(manager, params)

    _assert_refused(request, caplog, "it has no order")
    assert request.max_from_amount is None


def test_unbuildable_quote_fails(manager: BridgeManager) -> None:
    """An RPC error while building the transactions is a failed quote."""
    with patch(
        f"{PROVIDERS}.relay_provider.update_tx_with_gas_pricing",
        side_effect=RuntimeError("no gas price"),
    ):
        request = _relay_quote(manager, "bridge_native")

    assert request.status == ProviderRequestStatus.QUOTE_FAILED
    assert request.quote_data is not None
    assert (
        request.quote_data.message
        == f"{MESSAGE_REQUIREMENTS_QUOTE_FAILED} no gas price"
    )


@pytest.mark.parametrize("path", ["execute", "get_txs"])
@pytest.mark.parametrize("change", ["payment", "limit"])
def test_check_runs_before_signing(
    manager: BridgeManager, path: str, change: str
) -> None:
    """A saved quote that no longer matches sends nothing, approval included."""
    relay = _relay(manager)
    request = _relay_quote(manager, "bridge_token")
    assert request.quote_data is not None
    assert request.quote_data.provider_data is not None
    if change == "payment":
        _payment(request.quote_data.provider_data["response"])["to"] = OTHER
    else:
        request.max_from_amount = BigInt(_spent("bridge_token") - 1)

    with patch(f"{PROVIDERS}.provider.TxSettler") as settler:
        if path == "get_txs":
            with pytest.raises(ReplyRefusedError):
                relay.get_txs(request)
        else:
            relay.execute(request)
            assert request.status == ProviderRequestStatus.EXECUTION_FAILED
            assert request.execution_data is not None
            assert (
                request.execution_data.message == MESSAGE_EXECUTION_FAILED_QUOTE_FAILED
            )
            assert request.execution_data.from_tx_hash is None
    settler.assert_not_called()


def test_request_without_limit_loads(manager: BridgeManager) -> None:
    """A request saved without a limit is limited by its own quote."""
    relay = _relay(manager)
    saved = _relay_quote(manager, "bridge_token").json
    del saved["max_from_amount"]

    request = t.cast(ProviderRequest, ProviderRequest.from_json(saved))
    assert request.max_from_amount is None
    assert relay.shown_limit(request) == _spent("bridge_token")

    with _reply(_response("bridge_token")):
        relay.quote(request)
    assert request.status == ProviderRequestStatus.QUOTE_DONE
    assert request.max_from_amount == _spent("bridge_token")


@pytest.mark.parametrize(("promised", "accepted"), [(0, True), (1, False)])
def test_exact_input_delivers_what_was_promised(
    manager: BridgeManager, promised: int, accepted: bool
) -> None:
    """A swept leg may deliver less than its input, but not less than promised."""
    params = copy.deepcopy(QUOTES["bridge_native"]["params"])
    params["to"]["min_amount"] = params["to"]["amount"] + promised
    params["to"]["amount"] *= 2
    params["from"]["amount"] = _spent("bridge_native")

    request = _relay_quote(manager, "bridge_native", params=params)

    assert (request.status == ProviderRequestStatus.QUOTE_DONE) is accepted


@pytest.mark.parametrize(("extra", "accepted"), [(0, True), (1, False)])
def test_exact_input_without_a_minimum_delivers_the_requested_amount(
    manager: BridgeManager, extra: int, accepted: bool
) -> None:
    """A sweep saved by an older version has no minimum of its own."""
    params = copy.deepcopy(QUOTES["bridge_native"]["params"])
    params["to"]["amount"] += extra
    params["from"]["amount"] = _spent("bridge_native")

    request = _relay_quote(manager, "bridge_native", params=params)

    assert (request.status == ProviderRequestStatus.QUOTE_DONE) is accepted


@pytest.mark.parametrize("minimum", [0, -1])
def test_exact_input_needs_a_positive_minimum(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture, minimum: int
) -> None:
    """A request can't ask for nothing."""
    params = copy.deepcopy(QUOTES["bridge_native"]["params"])
    params["to"]["min_amount"] = minimum
    params["from"]["amount"] = _spent("bridge_native")

    request = _relay_quote(manager, "bridge_native", params=params)

    _assert_refused(request, caplog, f"minimum is {minimum}")


def test_minimum_needs_an_exact_input(
    manager: BridgeManager, caplog: pytest.LogCaptureFixture
) -> None:
    """Without an exact input, the requested amount is the minimum."""
    params = copy.deepcopy(QUOTES["bridge_native"]["params"])
    params["to"]["min_amount"] = 1
    params["to"]["amount"] += 1

    request = _relay_quote(manager, "bridge_native", params=params)

    _assert_refused(request, caplog, "delivers less than requested")


def _saved_quotes(manager: BridgeManager) -> t.List[ProviderRequest]:
    """An accepted quote of each kind."""
    return [
        *(_relay_quote(manager, name) for name in QUOTES),
        _relay_quote(manager, "bridge_token", lambda r: r["steps"].pop(0)),
        _relay_quote(manager, "swap_token", lambda r: r["steps"].pop(0)),
        *(_mayan_quote(manager, name=name) for name in MAYAN_QUOTES),
        _balancer_quote(manager),
    ]


def test_saved_quote_limits_without_an_rpc(manager: BridgeManager) -> None:
    """The limit of a saved quote doesn't depend on an RPC."""
    for request in _saved_quotes(manager):
        limit, request.max_from_amount = request.max_from_amount, None
        provider = manager.provider_for(request)
        with (
            patch.object(provider, "_get_txs", side_effect=RuntimeError("rpc down")),
            patch(f"{PROVIDERS}.provider.get_default_ledger_api", side_effect=OSError),
        ):
            assert provider.shown_limit(request) == limit


def test_saved_native_bridge_quote_limits_to_the_bridged_amount(
    manager: BridgeManager,
) -> None:
    """A native bridge delivers what it takes, so that amount is the limit."""
    params = {
        "from": {"chain": "ethereum", "address": EOA, "token": OLAS[Chain.ETHEREUM]},
        "to": {
            "chain": "base",
            "address": EOA,
            "token": OLAS[Chain.BASE],
            "amount": 700,
        },
    }
    provider = manager._native_bridge_providers["native-ethereum-to-base"]
    request = ProviderRequest(
        params=params,
        provider_id="native-ethereum-to-base",
        id="r-1",
        status=ProviderRequestStatus.QUOTE_DONE,
        quote_data=MagicMock(message=None),
        execution_data=None,
    )
    assert provider.shown_limit(request) == 700


def test_no_limit_without_a_usable_quote(manager: BridgeManager) -> None:
    """A request that was never quoted, or whose quote is unusable, has no limit."""
    for request in _saved_quotes(manager):
        request.max_from_amount = None
        assert request.quote_data is not None
        request.quote_data.provider_data = None
        assert manager.provider_for(request).shown_limit(request) is None

    relay = _relay(manager)
    request = _relay_quote(manager, "bridge_native")
    request.max_from_amount = None
    request.status = ProviderRequestStatus.QUOTE_FAILED
    assert relay.shown_limit(request) is None
    request.quote_data = None
    assert relay.shown_limit(request) is None
