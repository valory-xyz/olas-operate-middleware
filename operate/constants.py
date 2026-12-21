# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023 Valory AG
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

"""Constants."""

import re
from pathlib import Path

import argon2
from aea.configurations.constants import DEFAULT_LEDGER, PRIVATE_KEY_PATH_SCHEMA
from web3 import Web3

from operate.serialization import BigInt

OPERATE = ".operate"
OPERATE_HOME = Path.cwd() / OPERATE
SERVICES_DIR = "services"
KEYS_DIR = "keys"
KILL_FILE = "operate.kill"
WALLETS_DIR = "wallets"
WALLET_RECOVERY_DIR = "wallet_recovery"
FUNDING_RUNS_DIR = "funding_runs"
DEPLOYMENT_DIR = "deployment"
DEPLOYMENT_AGENT_DIR = "agent"
# The agent key file a host build writes; host deployments run on the default ledger.
KEY_COPY_FILE = PRIVATE_KEY_PATH_SCHEMA.format(DEFAULT_LEDGER)
DEPLOYMENT_JSON = "deployment.json"
CONFIG_JSON = "config.json"
USER_JSON = "user.json"
HEALTHCHECK_JSON = "healthcheck.json"
FEED_JSONL = "feed.jsonl"
FEED_PAGE_LIMIT_DEFAULT = 20
FEED_PAGE_LIMIT_MAX = 50
FEED_READ_BLOCK_SIZE = 64 * 1024
ACHIEVEMENTS_NOTIFICATIONS_JSON = "achievements_notifications.json"
PEARL_STORE_JSON = "pearl_store.json"
VERSION_FILE = "operate.version"
SETTINGS_JSON = "settings.json"
OPERATE_USER_PASSWORD_ENV_VAR = "OPERATE_USER_PASSWORD"  # nosec B105
OPERATE_PASSWORD_ENV_VAR = "OPERATE_PASSWORD"  # nosec B105
OLD_OPERATE_PASSWORD_ENV_VAR = "OLD_OPERATE_PASSWORD"  # nosec B105
# Dropped from the environment of every child process that runs agent or dependency code.
ACCOUNT_PASSWORD_ENV_VARS = (
    OPERATE_USER_PASSWORD_ENV_VAR,
    OPERATE_PASSWORD_ENV_VAR,
    OLD_OPERATE_PASSWORD_ENV_VAR,
)
FUNDING_REQUIREMENTS_JSON = "funding_requirements.json"
DEFAULT_TOPUP_THRESHOLD = 0.5

MASTER_EOA_PLACEHOLDER = "master_eoa"
MASTER_SAFE_PLACEHOLDER = "master_safe"
AGENT_EOA_PLACEHOLDER = "agent_eoa"
SERVICE_SAFE_PLACEHOLDER = "service_safe"

FERNET_KEY_LENGTH = 32

AGENT_PERSISTENT_STORAGE_DIR = "persistent_data"
AGENT_PERSISTENT_STORAGE_ENV_VAR = "STORE_PATH"
AGENT_RELEASE_ENV_VAR = "AGENT_RELEASE_VERSION"
AGENT_LOG_DIR = "benchmarks"
AGENT_LOG_ENV_VAR = "LOG_DIR"
AGENT_RUNNER_PREFIX = "agent_runner"
AGENT_RUNNER_LOG = "agent_runner.log"
TENDERMINT_LOG = "tm.log"
AGENT_PID_FILE = "agent.pid"
# The agent runner writes the PID file; the health checker reads it back to tell
# a live agent from a dead one, so both sides must agree on these two values.
AGENT_PROCESS_NAMES = ["python", "agent", "aea"]

# Previous agent runs kept per service beside the current run's
# `deployment/agent/log.txt`. The health checker can restart an agent every few
# minutes, and with only two slots an 11-minute restart loop left about 30 minutes
# of history. Twenty runs of that loop fill the byte cap below, so the cap rather
# than the run count bounds the history.
AGENT_LOG_RETAINED_RUNS = 20
# Cap on the retained runs per service. At the ~90 KB/min a trading agent writes,
# 20 MB spans 3-4 hours, which covers a ~70 min Auto-Run slot and the runs either
# side of it. These files sit in the operate home directory on the user's disk, so
# the bound is enforced rather than advisory.
AGENT_LOG_RETENTION_MAX_BYTES = 20 * 1024 * 1024
# Bound on `agent_runner.log` / `tm.log`, which are per operate home rather than
# per service. Matches the 10 MB Pearl already applies to `cli.log` and
# `electron.log` (`electron/logger.js`); one rotated generation is kept.
DEPLOYMENT_LOG_MAX_BYTES = 10 * 1024 * 1024

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
TRANSFER_EVENT_TOPIC = Web3.keccak(text="Transfer(address,address,uint256)")

DEFAULT_TIMEOUT = 30
MIN_AGENT_BOND = BigInt(1)
MIN_SECURITY_DEPOSIT = BigInt(1)

ON_CHAIN_INTERACT_TIMEOUT = 600.0
ON_CHAIN_INTERACT_RETRIES = 60
ON_CHAIN_INTERACT_SLEEP = 5.0
BRIDGE_GAS_ESTIMATE_MULTIPLIER = 1.2
# Arbitrum's estimate for the type-4 clearing tx leaves out the L1 data cost.
CLEAR_DELEGATION_GAS_ESTIMATE_MULTIPLIER = 1.5
# Clearing runs under the funding-run lock: the worst case stays under LOCK_TIMEOUT.
CLEAR_DELEGATION_RETRIES = 3
CLEAR_DELEGATION_TIMEOUT = 10.0
MIN_PASSWORD_LENGTH = 8
DEFAULT_FUNDING_REQUESTS_COOLDOWN_SECONDS = 300  # Seconds to wait after an agent has been funded during which it will not be asked for fund requirements again

AGENT_HTTP_PORT = 8716  # agent HTTP server (healthcheck / funds-status / chat)
TENDERMINT_COM_PORT = 8080  # Tendermint manager (flask) control server

HEALTH_CHECK_URL = f"http://127.0.0.1:{AGENT_HTTP_PORT}/healthcheck"  # possible DNS issues on windows so use IP address
AGENT_FUNDS_STATUS_URL = f"http://127.0.0.1:{AGENT_HTTP_PORT}/funds-status"
AGENT_CHAT_URL = f"http://127.0.0.1:{AGENT_HTTP_PORT}/api/v1/chat"
# The agent replies to a chat message synchronously, after an LLM call.
AGENT_CHAT_TIMEOUT_SECONDS = 60
SAFE_WEBAPP_URL = "https://app.safe.global/home?safe=gno:"
TM_CONTROL_URL = f"http://localhost:{TENDERMINT_COM_PORT}"
IPFS_ADDRESS = "https://gateway.autonolas.tech/ipfs/f01701220{hash}"

# TODO: These links may break in the future, use a more robust approach
MECH_CONTRACT_JSON_URL = "https://raw.githubusercontent.com/valory-xyz/mech/refs/tags/v0.8.0/packages/valory/contracts/agent_mech/build/AgentMech.json"
STAKING_TOKEN_INSTANCE_ABI_PATH = "https://raw.githubusercontent.com/valory-xyz/trader/refs/tags/v0.23.0/packages/valory/contracts/staking_token/build/StakingToken.json"  # nosec
MECH_ACTIVITY_CHECKER_JSON_URL = "https://raw.githubusercontent.com/valory-xyz/autonolas-staking-programmes/refs/heads/main/abis/0.8.25/SingleMechActivityChecker.json"
SERVICE_REGISTRY_TOKEN_UTILITY_JSON_URL = "https://raw.githubusercontent.com/valory-xyz/open-autonomy/refs/tags/v0.18.4/packages/valory/contracts/service_registry_token_utility/build/ServiceRegistryTokenUtility.json"  # nosec
MECH_AGENT_FACTORY_JSON_URL = "https://raw.githubusercontent.com/valory-xyz/autonolas-marketplace/main/abis/0.8.25/AgentFactory.json"
NO_STAKING_PROGRAM_ID = "no_staking"
# The (owner, repository) pairs whose releases the create and update API accept, lowercased here so the case-insensitive match holds.
TRUSTED_AGENT_REPOS: frozenset[tuple[str, str]] = frozenset(
    (owner.lower(), repo.lower())
    for owner, repo in (
        ("valory-xyz", "trader"),
        ("valory-xyz", "optimus"),
        ("valory-xyz", "connect"),
    )
)
# A file at the PyInstaller bundle root that only Pearl RC builds carry.
RC_BUILD_MARKER = "pearl_rc_build"
# An agent release tag is a single path segment of plain characters.
AGENT_RELEASE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

DEPLOYMENT_START_TRIES_NUM = 3
IPFS_CHECK_URL = "https://gateway.autonolas.tech/ipfs/bafybeigcllaxn4ycjjvika3zd6eicksuriez2wtg67gx7pamhcazl3tv54/echo/README.md"
MSG_NEW_PASSWORD_MISSING = "'new_password' is required."  # nosec
MSG_INVALID_PASSWORD = "Password is not valid."  # nosec
MSG_INVALID_MNEMONIC = "Seed phrase is not valid."  # nosec
# The ``error`` code of a password try the limiter refuses; clients match it exactly.
MSG_TOO_MANY_ATTEMPTS = "too_many_attempts"

# Shared by the account hash and the seed phrase file, so neither is cheaper to guess.
PASSWORD_HASHER = argon2.PasswordHasher(
    time_cost=3,
    memory_cost=128 * 1024,  # KiB
    parallelism=4,
    type=argon2.Type.ID,
)

MSG_SAFE_CREATION_FAILED = "Failed to create Safe."
MSG_SAFE_CREATED_TRANSFER_COMPLETED = "Safe created and funded successfully."
MSG_SAFE_CREATED_TRANSFER_FAILED = "Safe created but some funding transactions failed."
MSG_SAFE_EXISTS_TRANSFER_COMPLETED = "Safe already exists and funded successfully."
MSG_SAFE_EXISTS_TRANSFER_FAILED = (
    "Safe already exists but some funding transactions failed."
)
MSG_SAFE_EXISTS_AND_FUNDED = "Safe already exists and is sufficiently funded."

POLY_SAFE_SERVICE_NAMES: frozenset[str] = frozenset()
