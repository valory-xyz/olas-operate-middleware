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

"""Service files for the unit tests."""

import json
import time
import typing as t
from pathlib import Path

from operate.constants import ZERO_ADDRESS
from operate.services.service import Service

AGENT_ADDR = "0x" + "a" * 40
HASH = "bafybeidicxsruh3r4a2xarawzan6ocwyvpn3ofv42po5kxf7x6ck7kn22u"


def write_service_config(service_dir: Path, **overrides: t.Any) -> None:
    """Write a minimal v9 service config.json to service_dir."""
    cfg: t.Dict[str, t.Any] = {
        "version": 9,
        "service_config_id": "sc-00000000-0000-0000-0000-000000000000",
        "hash": HASH,
        "hash_history": {str(int(time.time())): HASH},
        "agent_addresses": [AGENT_ADDR],
        "home_chain": "gnosis",
        "chain_configs": {
            "gnosis": {
                "ledger_config": {"rpc": "https://rpc.gnosis.io", "chain": "gnosis"},
                "chain_data": {
                    "instances": [AGENT_ADDR],
                    "token": -1,
                    "multisig": None,
                    "staked": False,
                    "on_chain_state": 1,
                    "user_params": {
                        "staking_program_id": "no_staking",
                        "nft": "bafybeinft",
                        "agent_id": 25,
                        "cost_of_bond": 10000000000000000,
                        "fund_requirements": {
                            ZERO_ADDRESS: {
                                "agent": 100000000000000000,
                                "safe": 5000000000000000000,
                            }
                        },
                    },
                },
            }
        },
        "description": "Test service",
        "env_variables": {},
        "package_path": "trader_pearl",
        "name": "Test",
        "agent_release": {
            "is_aea": True,
            "repository": {
                "owner": "valory-xyz",
                "name": "trader",
                "version": "v0.0.1",
            },
        },
    }
    cfg.update(overrides)
    (service_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


def make_service(tmp_path: Path, **overrides: t.Any) -> Service:
    """Create a Service on disk and load it."""
    service_dir = tmp_path / "sc-test"
    service_dir.mkdir(parents=True)
    write_service_config(service_dir, **overrides)
    return Service.load(path=service_dir)
