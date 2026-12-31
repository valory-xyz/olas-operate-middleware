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
"""Relay provider."""

import enum
import json
import math
import time
import typing as t
from http import HTTPStatus
from urllib.parse import urlencode

import requests
from eth_abi import encode
from web3 import Web3

from operate.bridge.providers.provider import (
    DEFAULT_MAX_QUOTE_RETRIES,
    ERC20_APPROVE_SELECTOR,
    MESSAGE_QUOTE_ZERO,
    Provider,
    ProviderRequest,
    ProviderRequestStatus,
    QuoteData,
    require,
)
from operate.bridge.providers.relay_order import relay_order_id
from operate.constants import BRIDGE_GAS_ESTIMATE_MULTIPLIER, ZERO_ADDRESS
from operate.ledger import update_tx_with_gas_estimate, update_tx_with_gas_pricing
from operate.ledger.profiles import RELAY_CONTRACTS, RELAY_SWAP_FIRST_TOKENS
from operate.operate_types import Chain
from operate.utils import same_address

GAS_ESTIMATE_FALLBACK_ADDRESS = "0x000000000000000000000000000000000000dEaD"

# Any other field of a reply's transaction is unchecked, so it isn't signed.
_TX_FIELDS = (
    "from",
    "to",
    "data",
    "value",
    "chainId",
    "gas",
    "maxFeePerGas",
    "maxPriorityFeePerGas",
)

# The following constants were determined empirically (+ margin) from the Relay API/Dapp.
RELAY_DEFAULT_GAS = {
    Chain.ETHEREUM: {
        "deposit": 50_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 400_000,
        "send": 1,
    },
    Chain.BASE: {
        "deposit": 50_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 400_000,
        "send": 1,
    },
    Chain.CELO: {
        "deposit": 50_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 400_000,
        "send": 1,
    },
    Chain.GNOSIS: {
        "deposit": 350_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 500_000,
        "send": 1,
    },
    Chain.MODE: {
        "deposit": 50_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 1_500_000,
        "send": 1,
    },
    Chain.OPTIMISM: {
        "deposit": 50_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 400_000,
        "send": 1,
    },
    Chain.ARBITRUM_ONE: {
        "deposit": 50_000,
        "approve": 200_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 400_000,
        "send": 1,
    },
    Chain.POLYGON: {
        "deposit": 950_000,
        "approve": 150_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 700_000,
        "send": 1,
    },
    Chain.ROBINHOOD: {
        "deposit": 450_000,
        "approve": 100_000,
        "authorize": 1,
        "authorize1": 1,
        "authorize2": 1,
        "swap": 450_000,
        "send": 1,
    },
}


RELAY_QUOTE_URL = "https://api.relay.link/quote"
# `/requests/v2` (lookup by tx hash) is retired on 24 Nov 2026. The v3 intents
# endpoint needs no API key, but is keyed by the quote's `requestId`.
RELAY_STATUS_URL = "https://api.relay.link/intents/status/v3"

# depositNative(address depositor, bytes32 orderId)
DEPOSIT_NATIVE_SELECTOR = "0x49290c1c"
# depositErc20(address depositor, address token, uint256 amount, bytes32 orderId)
DEPOSIT_ERC20_SELECTOR = "0xe8017952"


# https://docs.relay.link/references/api/get-intents-status-v3
class RelayExecutionStatus(str, enum.Enum):
    """Relay execution status."""

    REFUND = "refund"
    DELAYED = "delayed"
    WAITING = "waiting"
    DEPOSITING = "depositing"
    FAILURE = "failure"
    PENDING = "pending"
    SUBMITTED = "submitted"
    SUCCESS = "success"

    def __str__(self) -> str:
        """__str__"""
        return self.value


def _chain_name(chain: Chain) -> str:
    """Relay's name of a chain."""
    return "arbitrum" if chain == Chain.ARBITRUM_ONE else chain.value


def _calldata(selector: str, types: t.List[str], values: t.List[t.Any]) -> str:
    return selector + encode(types, values).hex()


def _approval_data(spender: str, amount: int) -> str:
    return _calldata(ERC20_APPROVE_SELECTOR, ["address", "uint256"], [spender, amount])


class RelayProvider(Provider):
    """Relay provider."""

    def description(self) -> str:
        """Get a human-readable description of the provider."""
        return "Relay Protocol https://www.relay.link/"

    def _quote(  # pylint: disable=too-many-locals, too-many-statements
        self, provider_request: ProviderRequest
    ) -> None:
        """Update the request with the quote."""
        from_chain = provider_request.params["from"]["chain"]
        from_address = provider_request.params["from"]["address"]
        from_token = provider_request.params["from"]["token"]
        to_chain = provider_request.params["to"]["chain"]
        to_address = provider_request.params["to"]["address"]
        to_token = provider_request.params["to"]["token"]
        to_amount = provider_request.params["to"]["amount"]
        # Exact-input requests spend `from.amount` and take whatever it buys.
        from_amount = provider_request.params["from"].get("amount")
        amount = to_amount if from_amount is None else from_amount

        if amount == 0:
            self.logger.info(f"[RELAY PROVIDER] {MESSAGE_QUOTE_ZERO}")
            self._set_zero_quote(provider_request)
            return

        url = RELAY_QUOTE_URL
        headers = {"Content-Type": "application/json"}
        payload = {
            "originChainId": Chain(from_chain).id,
            "user": from_address,
            "originCurrency": from_token,
            "destinationChainId": Chain(to_chain).id,
            "recipient": to_address,
            "destinationCurrency": to_token,
            "amount": str(amount),
            "tradeType": "EXACT_OUTPUT",
            "enableTrueExactOutput": False,
        }
        if from_amount is not None:
            payload["tradeType"] = "EXACT_INPUT"
            del payload["enableTrueExactOutput"]
        # Relay requires explicit deposits for 7702-delegated or zero-native
        # senders (e.g. a deposit submitted inside an ERC-4337 UserOperation).
        if provider_request.params.get("explicit_deposit"):
            payload["explicitDeposit"] = True
        for attempt in range(  # pylint: disable=too-many-nested-blocks
            1, DEFAULT_MAX_QUOTE_RETRIES + 1
        ):
            start = time.time()
            try:
                self.logger.info(f"[RELAY PROVIDER] POST {url}")
                self.logger.info(
                    f"[RELAY PROVIDER] BODY {json.dumps(payload, indent=2, sort_keys=True)}"
                )
                response = requests.post(
                    url=url, headers=headers, json=payload, timeout=30
                )
                response.raise_for_status()
                response_json = response.json()

                # Gas will be returned as 0 (unable to estimate) by the API endpoint when simulation fails.
                # This happens when 'from_address'
                #   * does not have enough funds/ERC20,
                #   * requires to approve an ERC20 before another transaction.
                # Call the API again using the default 'from_address' placeholder used by Relay DApp.
                gas_missing = any(
                    "gas" not in item.get("data", {})
                    for step in response_json.get("steps", [])
                    for item in step.get("items", [])
                )

                if gas_missing:
                    placeholder_payload = payload.copy()
                    placeholder_payload["user"] = GAS_ESTIMATE_FALLBACK_ADDRESS
                    self.logger.info(f"[RELAY PROVIDER] POST {url}")
                    self.logger.info(
                        f"[RELAY PROVIDER] BODY {json.dumps(placeholder_payload, indent=2, sort_keys=True)}"
                    )
                    placeholder_response = requests.post(
                        url=url, headers=headers, json=placeholder_payload, timeout=30
                    )
                    response_json_placeholder = placeholder_response.json()

                    for i, step in enumerate(response_json.get("steps", [])):
                        for j, item in enumerate(step.get("items", [])):
                            if "gas" not in item.get("data", {}):
                                placeholder_gas = (
                                    response_json_placeholder.get("steps", {i: {}})[i]
                                    .get("items", {j: {}})[j]
                                    .get("data", {})
                                    .get("gas")
                                )
                                item["data"]["gas"] = (
                                    placeholder_gas
                                    or RELAY_DEFAULT_GAS[Chain(from_chain)][step["id"]]
                                )

                quote_data = QuoteData(
                    eta=math.ceil(response_json["details"]["timeEstimate"]),
                    elapsed_time=time.time() - start,
                    message=None,
                    provider_data={
                        "attempts": attempt,
                        "response": response_json,
                        "response_status": response.status_code,
                    },
                    timestamp=int(time.time()),
                )
                provider_request.quote_data = quote_data
                provider_request.status = ProviderRequestStatus.QUOTE_DONE
                return
            except requests.Timeout as e:
                self.logger.warning(
                    f"[RELAY PROVIDER] Timeout request on attempt {attempt}/{DEFAULT_MAX_QUOTE_RETRIES}: {e}."
                )
                quote_data = self._failed_quote_data(
                    start,
                    str(e),
                    {
                        "attempts": attempt,
                        "response": None,
                        "response_status": HTTPStatus.GATEWAY_TIMEOUT,
                    },
                )
            except requests.HTTPError as e:
                response_json = response.json()
                self.logger.warning(
                    f"[RELAY PROVIDER] Request failed on attempt {attempt}/{DEFAULT_MAX_QUOTE_RETRIES}: {response_json}."
                )
                quote_data = self._failed_quote_data(
                    start,
                    response_json.get("message") or str(e),
                    {
                        "attempts": attempt,
                        "response": response_json,
                        "response_status": getattr(
                            response, "status_code", HTTPStatus.BAD_GATEWAY
                        ),
                    },
                )
            except Exception as e:  # pylint:disable=broad-except
                self.logger.warning(
                    f"[RELAY PROVIDER] Request failed on attempt {attempt}/{DEFAULT_MAX_QUOTE_RETRIES}: {e}."
                )
                quote_data = self._failed_quote_data(
                    start,
                    str(e),
                    {
                        "attempts": attempt,
                        "response": None,
                        "response_status": HTTPStatus.INTERNAL_SERVER_ERROR,
                    },
                )
            if attempt >= DEFAULT_MAX_QUOTE_RETRIES:
                self.logger.error(
                    f"[RELAY PROVIDER] Request failed after {DEFAULT_MAX_QUOTE_RETRIES} attempts."
                )
                provider_request.quote_data = quote_data
                provider_request.status = ProviderRequestStatus.QUOTE_FAILED
                return

            time.sleep(2)

    def min_output(self, provider_request: ProviderRequest) -> int:
        """Least amount of the `to` token a quoted request delivers; 0 if unknown."""
        quote_data = provider_request.quote_data
        response = (
            (quote_data.provider_data or {}).get("response") if quote_data else None
        )
        currency_out = ((response or {}).get("details") or {}).get("currencyOut") or {}
        amount = currency_out.get("minimumAmount", currency_out.get("amount"))
        return int(amount) if amount is not None else 0

    @staticmethod
    def _response(provider_request: ProviderRequest) -> t.Dict:
        """The reply stored with the quote."""
        quote_data = t.cast(QuoteData, provider_request.quote_data)
        return t.cast(t.Dict, quote_data.provider_data).get("response") or {}

    @staticmethod
    def _order(response: t.Dict) -> t.Optional[t.Dict]:
        """The order in a reply, if it has one."""
        v2 = (response.get("protocol") or {}).get("v2") or {}
        return v2.get("orderData")

    def _from_amount(
        self, provider_request: ProviderRequest, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> int:
        """Amount of the `from` token the transactions spend, without network fees."""
        spent = super()._from_amount(provider_request, txs)
        if spent or not txs or provider_request.params["from"]["token"] == ZERO_ADDRESS:
            return spent
        # Relay leaves out the approval while an earlier one covers the deposit.
        order = self._order(self._response(provider_request))
        chain = Chain(provider_request.params["from"]["chain"])
        _, payment = txs[-1]
        if order is not None and same_address(
            payment["to"], RELAY_CONTRACTS[chain].depository
        ):
            return int(order["inputs"][0]["payment"]["amount"])
        return 0

    def saved_amount(self, provider_request: ProviderRequest) -> t.Optional[int]:
        """Amount of the `from` token the saved quote spends."""
        quote_data = provider_request.quote_data
        if quote_data is None or not quote_data.provider_data:
            return None
        txs = self._reply_txs(provider_request)
        return self._from_amount(provider_request, txs) or None

    def _check_reply(
        self, provider_request: ProviderRequest, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> None:
        """Raise ReplyRefusedError unless the quote and its transactions match the request."""
        super()._check_reply(provider_request, txs)
        from_ = provider_request.params["from"]
        contracts = RELAY_CONTRACTS[Chain(from_["chain"])]
        is_native = from_["token"] == ZERO_ADDRESS
        is_bridge = from_["chain"] != provider_request.params["to"]["chain"]
        amount = self._from_amount(provider_request, txs)

        *approvals, payment = self._sent_by_user(from_, txs)
        require(len(approvals) <= (0 if is_native else 1), "unexpected transaction")

        is_deposit = is_bridge and same_address(payment["to"], contracts.depository)
        may_swap = (
            not is_bridge
            or from_["token"].lower() in RELAY_SWAP_FIRST_TOKENS[Chain(from_["chain"])]
        )
        require(
            is_deposit
            or (may_swap and payment["to"].lower() in contracts.swap_contracts),
            f"unknown target {payment['to']}",
        )
        for approval in approvals:
            self._check_approval(approval, from_["token"], amount, payment["to"])
        require(amount > 0, "the amount it spends is unknown")
        # Only an approval, or a deposit's own data, limits what a token payment takes.
        require(
            is_native or is_deposit or payment["to"].lower() in contracts.spenders,
            f"{payment['to']} can't take the token",
        )
        require(
            payment["value"] == (amount if is_native else 0),
            f"the payment sends {payment['value']} native",
        )

        response = self._response(provider_request)
        order = self._order(response)
        if order is None:
            require(not is_bridge, "it has no order")
            self._check_swap_details(provider_request, response["details"], amount)
            return
        self._check_order(provider_request, order)
        if not is_deposit:
            require(
                relay_order_id(order).removeprefix("0x") in payment["data"].lower(),
                "the payment is for another order",
            )
            return
        self._check_deposit(payment, order, from_, amount)

    @staticmethod
    def _sent_by_user(
        from_: t.Dict, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> t.List[t.Dict]:
        """The transactions, all of them the user's own on the request's chain."""
        require(bool(txs), "it has no payment")
        for _, tx in txs:
            require(
                int(tx["chainId"]) == Chain(from_["chain"]).id,
                f"it is for chain {tx['chainId']}",
            )
            require(
                same_address(tx["from"], from_["address"]),
                f"it has another sender: {tx['from']}",
            )
        return [tx for _, tx in txs]

    @staticmethod
    def _check_deposit(
        payment: t.Dict, order: t.Dict, from_: t.Dict, amount: int
    ) -> None:
        """Refuse a deposit that isn't of `amount` of the `from` token for the order."""
        order_input = order["inputs"][0]["payment"]
        require(
            same_address(order_input["currency"], from_["token"]),
            f"the order takes another token: {order_input['currency']}",
        )
        require(
            int(order_input["amount"]) == amount,
            f"the order takes another amount: {order_input['amount']}, not {amount}",
        )
        order_id = bytes.fromhex(relay_order_id(order)[2:])
        if from_["token"] == ZERO_ADDRESS:
            deposit = _calldata(
                DEPOSIT_NATIVE_SELECTOR,
                ["address", "bytes32"],
                [from_["address"], order_id],
            )
        else:
            deposit = _calldata(
                DEPOSIT_ERC20_SELECTOR,
                ["address", "address", "uint256", "bytes32"],
                [from_["address"], from_["token"], amount, order_id],
            )
        require(
            payment["data"].lower() == deposit,
            "the payment is not a deposit for the order",
        )

    @staticmethod
    def _check_approval(
        approval: t.Dict, token: str, amount: int, spender: str
    ) -> None:
        """Refuse anything but an approval of `amount` of the token to `spender`."""
        require(
            same_address(approval["to"], token),
            f"it approves another token: {approval['to']}",
        )
        require(
            approval["value"] == 0, f"the approval sends native: {approval['value']}"
        )
        require(
            approval["data"].lower() == _approval_data(spender, amount),
            f"it is not an approval of {amount} to {spender}",
        )

    @staticmethod
    def _min_amount(provider_request: ProviderRequest) -> int:
        """Least amount of the `to` token that must arrive."""
        to = provider_request.params["to"]
        if provider_request.params["from"].get("amount") is None:
            return int(to["amount"])
        min_amount = int(to.get("min_amount", to["amount"]))
        require(min_amount > 0, f"the request's minimum is {min_amount}")
        return min_amount

    def _check_order(self, provider_request: ProviderRequest, order: t.Dict) -> None:
        """Refuse an order whose chains, output or refunds differ from the request."""
        from_ = provider_request.params["from"]
        to = provider_request.params["to"]
        from_chain = _chain_name(Chain(from_["chain"]))
        to_chain = _chain_name(Chain(to["chain"]))

        (order_input,) = order["inputs"]
        require(
            order_input["payment"]["chainId"] == from_chain,
            f"the order takes from another chain: {order_input['payment']['chainId']}",
        )
        require(bool(order_input["refunds"]), "the order has no refund address")
        for refund in order_input["refunds"]:
            wallets = {from_["address"].lower()}
            if refund["chainId"] == to_chain:
                wallets.add(to["address"].lower())
            require(
                refund["recipient"].lower() in wallets,
                f"the order refunds another address: {refund['recipient']} "
                f"on {refund['chainId']}",
            )

        output = order["output"]
        (delivery,) = output["payments"]
        require(
            output["chainId"] == to_chain,
            f"the order delivers to another chain: {output['chainId']}",
        )
        require(
            same_address(delivery["recipient"], to["address"]),
            f"the order delivers to another address: {delivery['recipient']}",
        )
        require(
            same_address(delivery["currency"], to["token"]),
            f"the order delivers another token: {delivery['currency']}",
        )
        require(
            int(delivery["minimumAmount"]) >= self._min_amount(provider_request),
            f"the order delivers less than requested: {delivery['minimumAmount']}",
        )

    def _check_swap_details(
        self, provider_request: ProviderRequest, details: t.Dict, amount: int
    ) -> None:
        """Refuse a swap whose details differ from the request."""
        from_ = provider_request.params["from"]
        to = provider_request.params["to"]
        for side, wanted in (("currencyIn", from_), ("currencyOut", to)):
            currency = details[side]["currency"]
            require(
                same_address(currency["address"], wanted["token"])
                and int(currency["chainId"]) == Chain(wanted["chain"]).id,
                f"the {side} is another token: {currency['address']} "
                f"on chain {currency['chainId']}",
            )
        require(
            same_address(details["recipient"], to["address"]),
            f"the swap delivers to another address: {details['recipient']}",
        )
        require(
            int(details["currencyIn"]["amount"]) == amount,
            f"the swap takes another amount: {details['currencyIn']['amount']}",
        )
        require(
            int(details["currencyOut"]["minimumAmount"])
            >= self._min_amount(provider_request),
            "the swap delivers less than requested: "
            f"{details['currencyOut']['minimumAmount']}",
        )

    def _get_txs(
        self, provider_request: ProviderRequest, *args: t.Any, **kwargs: t.Any
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Get the sorted list of transactions to execute the quote."""

        if provider_request.params["to"]["amount"] == 0:
            return []

        quote_data = provider_request.quote_data
        if not quote_data:
            raise RuntimeError(
                f"Cannot get transaction builders {provider_request.id}: quote data not present."
            )

        provider_data = quote_data.provider_data
        if not provider_data:
            raise RuntimeError(
                f"Cannot get transaction builders {provider_request.id}: provider data not present."
            )

        txs = self._reply_txs(provider_request)
        from_ledger_api = self._from_ledger_api(provider_request)
        for _, tx in txs:
            tx["nonce"] = from_ledger_api.api.eth.get_transaction_count(tx["from"])
            update_tx_with_gas_pricing(tx, from_ledger_api)
            update_tx_with_gas_estimate(
                tx, from_ledger_api, BRIDGE_GAS_ESTIMATE_MULTIPLIER
            )
        return txs

    def _reply_txs(
        self, provider_request: ProviderRequest
    ) -> t.List[t.Tuple[str, t.Dict]]:
        """Transactions of the stored reply, without what an RPC adds."""
        txs: t.List[t.Tuple[str, t.Dict]] = []
        for step in self._response(provider_request).get("steps", []):
            for i, item in enumerate(step["items"]):
                tx = {k: v for k, v in item["data"].items() if k in _TX_FIELDS}
                tx["to"] = Web3.to_checksum_address(tx["to"])
                tx["value"] = int(tx.get("value", 0))
                tx["gas"] = int(tx.get("gas", 1))
                tx["maxFeePerGas"] = int(tx.get("maxFeePerGas", 0))
                tx["maxPriorityFeePerGas"] = int(tx.get("maxPriorityFeePerGas", 0))
                txs.append((f"{step['id']}-{i}", tx))

        approval = self._missing_approval(provider_request, txs)
        return txs if approval is None else [("approve-0", approval), *txs]

    def _missing_approval(
        self, provider_request: ProviderRequest, txs: t.List[t.Tuple[str, t.Dict]]
    ) -> t.Optional[t.Dict]:
        """Approval of the stated input, which limits a swap whose reply has none."""
        from_ = provider_request.params["from"]
        chain = Chain(from_["chain"])
        if from_["token"] == ZERO_ADDRESS or len(txs) != 1:
            return None
        ((_, payment),) = txs
        contracts = RELAY_CONTRACTS[chain]
        if payment["to"].lower() not in contracts.swap_contracts & contracts.spenders:
            return None
        details = self._response(provider_request).get("details") or {}
        amount = int((details.get("currencyIn") or {}).get("amount") or 0)
        return {
            "from": from_["address"],
            "to": from_["token"],
            "data": _approval_data(payment["to"], amount),
            "value": 0,
            "chainId": chain.id,
            "gas": RELAY_DEFAULT_GAS[chain]["approve"],
            "maxFeePerGas": payment["maxFeePerGas"],
            "maxPriorityFeePerGas": payment["maxPriorityFeePerGas"],
        }

    def _update_execution_status(  # pylint: disable=too-many-locals,too-many-statements
        self, provider_request: ProviderRequest
    ) -> None:
        """Update the execution status."""
        pending = self._begin_status_update(provider_request)
        if pending is None:
            return
        execution_data, from_tx_hash = pending

        request_id = self._get_request_id(provider_request)
        if not request_id:
            provider_request.status = ProviderRequestStatus.EXECUTION_UNKNOWN
            if self._bridge_tx_likely_failed(provider_request):
                provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
            return

        url = RELAY_STATUS_URL
        headers = {"accept": "application/json"}
        params = {"requestId": request_id}

        try:
            self.logger.info(f"[RELAY PROVIDER] GET {url}?{urlencode(params)}")
            response = requests.get(url=url, headers=headers, params=params, timeout=30)
            response.raise_for_status()
            response_json = response.json()
            relay_status = response_json.get("status")
            execution_data.message = str(relay_status)

            if relay_status == RelayExecutionStatus.SUCCESS:
                self.logger.info(
                    f"[RELAY PROVIDER] Execution done for {provider_request.id}."
                )
                from_ledger_api = self._from_ledger_api(provider_request)
                to_ledger_api = self._to_ledger_api(provider_request)

                out_tx_hashes = response_json.get("txHashes") or []
                if (
                    response_json.get("originChainId")
                    == response_json.get("destinationChainId")
                    or not out_tx_hashes
                ):
                    to_tx_hash = from_tx_hash
                else:
                    to_tx_hash = out_tx_hashes[0]

                execution_data.message = response_json.get("details", None)
                execution_data.to_tx_hash = to_tx_hash
                execution_data.elapsed_time = Provider._tx_timestamp(
                    to_tx_hash, to_ledger_api
                ) - Provider._tx_timestamp(from_tx_hash, from_ledger_api)
                provider_request.status = ProviderRequestStatus.EXECUTION_DONE
                execution_data.provider_data = {
                    "response": response_json,
                }
            elif relay_status in (
                RelayExecutionStatus.FAILURE,
                RelayExecutionStatus.REFUND,
            ):
                provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
            elif relay_status in (
                RelayExecutionStatus.PENDING,
                RelayExecutionStatus.DELAYED,
                RelayExecutionStatus.WAITING,
                RelayExecutionStatus.DEPOSITING,
                RelayExecutionStatus.SUBMITTED,
            ):
                provider_request.status = ProviderRequestStatus.EXECUTION_PENDING
            else:
                # Relay answers `unknown` for a requestId it has not indexed.
                provider_request.status = ProviderRequestStatus.EXECUTION_UNKNOWN
                if self._bridge_tx_likely_failed(provider_request):
                    provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
        except Exception as e:  # pylint:disable=broad-except
            self.logger.error(
                f"[RELAY PROVIDER] Failed to update status for request {provider_request.id}: {e}"
            )
            provider_request.status = ProviderRequestStatus.EXECUTION_UNKNOWN
            if self._bridge_tx_likely_failed(provider_request):
                provider_request.status = ProviderRequestStatus.EXECUTION_FAILED
            return

    def _reported_terminal_failure(self, provider_request: ProviderRequest) -> bool:
        """Whether Relay answered `failure` or `refund` for the request."""
        execution_data = provider_request.execution_data
        return execution_data is not None and execution_data.message in (
            RelayExecutionStatus.FAILURE.value,
            RelayExecutionStatus.REFUND.value,
        )

    @staticmethod
    def _get_request_id(provider_request: ProviderRequest) -> t.Optional[str]:
        """Get the Relay `requestId` stored with the quote response."""
        quote_data = provider_request.quote_data
        if not quote_data or not quote_data.provider_data:
            return None
        steps = (quote_data.provider_data.get("response") or {}).get("steps", [])
        if not steps:
            return None
        return steps[-1].get("requestId")

    def _quote_source(self, provider_request: ProviderRequest) -> str:
        """Relay and its `requestId`, if the reply has one."""
        source = super()._quote_source(provider_request)
        request_id = self._get_request_id(provider_request)
        return f"{source} (requestId {request_id})" if request_id else source

    def _get_explorer_link(self, provider_request: ProviderRequest) -> t.Optional[str]:
        """Get the explorer link for a transaction."""
        if not provider_request.execution_data:
            return None

        quote_data = provider_request.quote_data
        if not quote_data:
            raise RuntimeError(
                f"Cannot get explorer link for request {provider_request.id}: quote data not present."
            )

        provider_data = quote_data.provider_data
        if not provider_data:
            return None

        request_id = self._get_request_id(provider_request)
        if not request_id:
            return None

        return f"https://relay.link/transaction/{request_id}"
