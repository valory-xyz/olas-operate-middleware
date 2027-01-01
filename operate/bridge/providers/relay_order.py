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
"""The id of a Relay order, worked out from the order itself."""

import typing as t

from eth_account.messages import encode_typed_data

ORDER_VERSION = "v1"

# `ORDER_EIP712_TYPES` of the npm package @relay-protocol/settlement-sdk 0.0.166.
_ORDER_TYPES: t.Dict[str, t.List[t.Dict[str, str]]] = {
    "Order": [
        {"name": "version", "type": "string"},
        {"name": "solverChainId", "type": "string"},
        {"name": "solver", "type": "address"},
        {"name": "salt", "type": "uint256"},
        {"name": "inputs", "type": "Input[]"},
        {"name": "output", "type": "Output"},
        {"name": "fees", "type": "Fee[]"},
    ],
    "Input": [
        {"name": "payment", "type": "InputPayment"},
        {"name": "refunds", "type": "InputRefund[]"},
    ],
    "InputPayment": [
        {"name": "chainId", "type": "string"},
        {"name": "currency", "type": "bytes"},
        {"name": "amount", "type": "uint256"},
        {"name": "weight", "type": "uint256"},
    ],
    "InputRefund": [
        {"name": "chainId", "type": "string"},
        {"name": "recipient", "type": "bytes"},
        {"name": "currency", "type": "bytes"},
        {"name": "minimumAmount", "type": "uint256"},
        {"name": "deadline", "type": "uint32"},
        {"name": "extraData", "type": "bytes"},
    ],
    "Output": [
        {"name": "chainId", "type": "string"},
        {"name": "payments", "type": "OutputPayment[]"},
        {"name": "deadline", "type": "uint32"},
        {"name": "calls", "type": "bytes[]"},
        {"name": "extraData", "type": "bytes"},
    ],
    "OutputPayment": [
        {"name": "recipient", "type": "bytes"},
        {"name": "currency", "type": "bytes"},
        {"name": "minimumAmount", "type": "uint256"},
        {"name": "expectedAmount", "type": "uint256"},
    ],
    "Fee": [
        {"name": "recipientChainId", "type": "string"},
        {"name": "recipient", "type": "bytes"},
        {"name": "currencyChainId", "type": "string"},
        {"name": "currency", "type": "bytes"},
        {"name": "amount", "type": "uint256"},
    ],
}


def _typed_value(type_name: str, value: t.Any) -> t.Any:
    """`value` as the encoder takes it: the reply writes numbers and bytes as text."""
    if type_name.endswith("[]"):
        return [_typed_value(type_name[:-2], item) for item in value]
    if type_name in _ORDER_TYPES:
        return {
            field["name"]: _typed_value(field["type"], value[field["name"]])
            for field in _ORDER_TYPES[type_name]
        }
    if type_name.startswith("uint"):
        return int(value, 0) if isinstance(value, str) else int(value)
    if type_name == "bytes":
        return bytes.fromhex(value.removeprefix("0x"))
    return value


def relay_order_id(order: t.Dict[str, t.Any]) -> str:
    """Id of a version 1 order: its EIP-712 struct hash, without a domain."""
    if order["version"] != ORDER_VERSION:
        raise ValueError(f"Unknown Relay order version {order['version']!r}.")
    message = encode_typed_data(
        domain_data={},
        message_types=_ORDER_TYPES,
        message_data=_typed_value("Order", order),
    )
    return "0x" + message.body.hex()
