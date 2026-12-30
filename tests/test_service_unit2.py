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

"""Unit tests for operate/services/service.py (coverage completion)."""

import json
import multiprocessing
import os
import shutil
import sys
import time
import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from autonomy.deploy.base import NotValidKeysFile

from operate import redaction
from operate.constants import (
    AGENT_RELEASE_ENV_VAR,
    DEPLOYMENT_DIR,
    DEPLOYMENT_JSON,
    HEALTHCHECK_JSON,
    ZERO_ADDRESS,
)
from operate.exceptions import EnvVariableNotAllowedError
from operate.ledger.profiles import USDC
from operate.operate_http.exceptions import NotAllowed
from operate.operate_types import (
    Chain,
    ChainAmounts,
    DeployedNodes,
    DeploymentStatus,
    LedgerConfig,
    ServiceEnvProvisionType,
)
from operate.serialization import BigInt
from operate.services.service import (
    Deployment,
    HostDeploymentGenerator,
    Service,
    ServiceHelper,
    agent_release_version,
    remove_service_network,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_AGENT_ADDR = "0x" + "a" * 40
KEY_SECRET = "per-start-key-secret"  # nosec B105
_MULTISIG_ADDR = "0x" + "b" * 40
_HASH = "bafybeidicxsruh3r4a2xarawzan6ocwyvpn3ofv42po5kxf7x6ck7kn22u"


def _write_service_config(service_dir: Path, **overrides: t.Any) -> None:
    """Write a minimal v9 service config.json to service_dir."""
    cfg: t.Dict[str, t.Any] = {
        "version": 9,
        "service_config_id": "sc-00000000-0000-0000-0000-000000000000",
        "hash": _HASH,
        "hash_history": {str(int(time.time())): _HASH},
        "agent_addresses": [_AGENT_ADDR],
        "home_chain": "gnosis",
        "chain_configs": {
            "gnosis": {
                "ledger_config": {"rpc": "https://rpc.gnosis.io", "chain": "gnosis"},
                "chain_data": {
                    "instances": [_AGENT_ADDR],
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


def _make_service(tmp_path: Path, **overrides: t.Any) -> Service:
    """Create a Service on disk and load it."""
    service_dir = tmp_path / "sc-test"
    service_dir.mkdir(parents=True)
    _write_service_config(service_dir, **overrides)
    return Service.load(path=service_dir)


def _write_agent_run_log(service_path: Path, content: str) -> None:
    """Write the current agent run's log inside a service directory."""
    agent_dir = service_path / DEPLOYMENT_DIR / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "log.txt").write_text(content, encoding="utf-8")


def _make_deployment(tmp_path: Path, status: DeploymentStatus) -> Deployment:
    """Create a Deployment with given status, stored on disk."""
    depl = Deployment(
        status=status,
        nodes=DeployedNodes(agent=[], tendermint=[]),
        path=tmp_path,
    )
    depl.store()
    return depl


# ---------------------------------------------------------------------------
# tests for remove_service_network
# ---------------------------------------------------------------------------


class TestRemoveServiceNetwork:
    """Tests for remove_service_network()."""

    def test_matching_network_force_kills_and_removes(self) -> None:
        """Matching network with force=True calls kill() and remove_network()."""
        mock_network = MagicMock()
        mock_network.attrs = {
            "Name": "deployment_service_myservice_localnet",
            "Containers": {"container1": {}},
            "Id": "net123",
        }
        mock_client = MagicMock()
        mock_client.networks.list.return_value = [mock_network]

        with patch("operate.services.service.from_env", return_value=mock_client):
            remove_service_network("myservice", force=True)

        mock_client.api.kill.assert_called_once_with(container="container1")
        mock_client.api.remove_network.assert_called_once_with(net_id="net123")

    def test_matching_network_no_force_skips_kill(self) -> None:
        """Matching network with force=False skips kill() but still removes."""
        mock_network = MagicMock()
        mock_network.attrs = {
            "Name": "abci_build_service_myservice_localnet",
            "Containers": {"container1": {}},
            "Id": "net456",
        }
        mock_client = MagicMock()
        mock_client.networks.list.return_value = [mock_network]

        with patch("operate.services.service.from_env", return_value=mock_client):
            remove_service_network("myservice", force=False)

        mock_client.api.kill.assert_not_called()
        mock_client.api.remove_network.assert_called_once_with(net_id="net456")

    def test_non_matching_network_not_removed(self) -> None:
        """Network with a different name is not removed."""
        mock_network = MagicMock()
        mock_network.attrs = {
            "Name": "some_other_network",
            "Containers": {},
            "Id": "net789",
        }
        mock_client = MagicMock()
        mock_client.networks.list.return_value = [mock_network]

        with patch("operate.services.service.from_env", return_value=mock_client):
            remove_service_network("myservice", force=True)

        mock_client.api.kill.assert_not_called()
        mock_client.api.remove_network.assert_not_called()

    def test_multiple_containers_all_killed(self) -> None:
        """All containers in a matching network are killed."""
        mock_network = MagicMock()
        mock_network.attrs = {
            "Name": "deployment_service_svc_localnet",
            "Containers": {"c1": {}, "c2": {}, "c3": {}},
            "Id": "netabc",
        }
        mock_client = MagicMock()
        mock_client.networks.list.return_value = [mock_network]

        with patch("operate.services.service.from_env", return_value=mock_client):
            remove_service_network("svc", force=True)

        assert mock_client.api.kill.call_count == 3
        mock_client.api.remove_network.assert_called_once()


# ---------------------------------------------------------------------------
# tests for ServiceHelper
# ---------------------------------------------------------------------------


class TestServiceHelper:
    """Tests for ServiceHelper.__init__, ledger_configs, deployment_config."""

    def test_init_loads_config(self, tmp_path: Path) -> None:
        """ServiceHelper.__init__ calls load_service_config and apply_env_variables."""
        mock_config = MagicMock()
        mock_config.overrides = []

        with (
            patch(
                "operate.services.service.load_service_config", return_value=mock_config
            ) as mock_load,
            patch(
                "operate.services.service.apply_env_variables", return_value=[]
            ) as mock_apply,
        ):
            helper = ServiceHelper(path=tmp_path)

        mock_load.assert_called_once_with(service_path=tmp_path)
        mock_apply.assert_called_once()
        assert helper.config is mock_config

    def test_ledger_configs_returns_chain_rpc(self, tmp_path: Path) -> None:
        """ledger_configs() parses valory/ledger overrides and returns LedgerConfigs."""
        mock_config = MagicMock()
        mock_config.overrides = [
            {
                "type": "connection",
                "public_id": "valory/ledger:0.19.0",
                "config": {
                    "ledger_apis": {
                        "gnosis": {"chain_id": 100, "address": "https://rpc.gnosis.io"}
                    }
                },
            }
        ]

        with (
            patch(
                "operate.services.service.load_service_config", return_value=mock_config
            ),
            patch(
                "operate.services.service.apply_env_variables",
                return_value=mock_config.overrides,
            ),
        ):
            helper = ServiceHelper(path=tmp_path)

        result = helper.ledger_configs()
        assert "gnosis" in result
        assert result["gnosis"].rpc == "https://rpc.gnosis.io"
        assert result["gnosis"].chain == Chain.GNOSIS

    def test_ledger_configs_override_index_zero_format(self, tmp_path: Path) -> None:
        """ledger_configs() handles the override[0] dict format (multi-override)."""
        inner_override = {
            "type": "connection",
            "public_id": "valory/ledger:0.19.0",
            "config": {
                "ledger_apis": {
                    "gnosis": {"chain_id": 100, "address": "https://rpc2.gnosis.io"}
                }
            },
        }
        # override has an integer key 0 -- triggers the "take values from first config" branch
        outer_override = {
            0: inner_override,
            "type": "connection",
            "public_id": "valory/ledger:0.19.0",
        }
        mock_config = MagicMock()
        mock_config.overrides = [outer_override]

        with (
            patch(
                "operate.services.service.load_service_config", return_value=mock_config
            ),
            patch(
                "operate.services.service.apply_env_variables",
                return_value=mock_config.overrides,
            ),
        ):
            helper = ServiceHelper(path=tmp_path)

        result = helper.ledger_configs()
        assert "gnosis" in result
        assert result["gnosis"].rpc == "https://rpc2.gnosis.io"

    def test_ledger_configs_non_ledger_override_skipped(self, tmp_path: Path) -> None:
        """ledger_configs() ignores overrides that are not valory/ledger connections."""
        mock_config = MagicMock()
        mock_config.overrides = [
            {"type": "skill", "public_id": "valory/abstract_round_abci:0.1.0"}
        ]

        with (
            patch(
                "operate.services.service.load_service_config", return_value=mock_config
            ),
            patch(
                "operate.services.service.apply_env_variables",
                return_value=mock_config.overrides,
            ),
        ):
            helper = ServiceHelper(path=tmp_path)

        result = helper.ledger_configs()
        assert result == {}

    def test_deployment_config_returns_deployment_dict(self, tmp_path: Path) -> None:
        """deployment_config() returns DeploymentConfig from config.json 'deployment' key."""
        mock_config = MagicMock()
        mock_config.overrides = []
        mock_config.json = {"deployment": {"image": "myimage:latest"}}

        with (
            patch(
                "operate.services.service.load_service_config", return_value=mock_config
            ),
            patch("operate.services.service.apply_env_variables", return_value=[]),
        ):
            helper = ServiceHelper(path=tmp_path)

        result = helper.deployment_config()
        assert result == {"image": "myimage:latest"}

    def test_deployment_config_missing_key_returns_empty(self, tmp_path: Path) -> None:
        """deployment_config() returns empty DeploymentConfig when no 'deployment' key."""
        mock_config = MagicMock()
        mock_config.overrides = []
        mock_config.json = {}

        with (
            patch(
                "operate.services.service.load_service_config", return_value=mock_config
            ),
            patch("operate.services.service.apply_env_variables", return_value=[]),
        ):
            helper = ServiceHelper(path=tmp_path)

        result = helper.deployment_config()
        assert result == {}


# ---------------------------------------------------------------------------
# Regression: named env-var placeholders in Pearl deployments
# ---------------------------------------------------------------------------


class TestPearlNamedEnvVarRegression:
    """Pin the upstream contract for Pearl named env-var placeholders.

    Background: PR #432 removed a middleware-side workaround
    (``_inject_named_env_vars_into_agent_json``) that was injecting named
    placeholder defaults into ``agent.json`` after generation. Removal was
    justified by open-autonomy 0.21.20
    ([#2494](https://github.com/valory-xyz/open-autonomy/pull/2494)) shipping
    ``Service._extract_named_env_var_defaults`` and merging the surfaced
    names into the env-var dict inside ``process_component_overrides``.

    These tests fail loudly if the upstream contract regresses, so the
    Pearl-shaped named-template path (e.g. market-creator / market-resolver
    using fully-qualified ``SKILL_*`` / ``CONNECTION_*`` names) keeps
    working without re-introducing the middleware workaround.
    """

    def test_extract_named_env_var_defaults_finds_named_placeholders(self) -> None:
        """Surface ``{NAME: default}`` for every Pearl-shaped placeholder.

        Walks the override tree (top-level or deeply nested) and pulls out
        each ``${NAME:type:default}`` entry by name.
        """
        from autonomy.configurations.base import Service as AutonomyService

        pearl_override = {
            "models": {
                "params": {
                    "args": {
                        "message": "${HELLO_WORLD_MESSAGE:str:hi_default}",
                        "nested": {
                            "deep_key": "${DEEP_VAR:str:deep_default}",
                        },
                    }
                }
            },
            "store_path": "${STORE_PATH:str:/data/store}",
            "list_field": ["${LIST_VAR:str:list_default}"],
        }

        result = AutonomyService._extract_named_env_var_defaults(pearl_override)

        assert result == {
            "HELLO_WORLD_MESSAGE": "hi_default",
            "DEEP_VAR": "deep_default",
            "STORE_PATH": "/data/store",
            "LIST_VAR": "list_default",
        }

    def test_extract_named_env_var_defaults_ignores_path_only_placeholders(
        self,
    ) -> None:
        """Skip anonymous placeholders that have no leading ``NAME:`` segment.

        Only the path-keyed entry built later by
        ``generate_env_vars_recursively`` covers those.
        """
        from autonomy.configurations.base import Service as AutonomyService

        anonymous_only = {"key": "${str:anon_default}"}

        result = AutonomyService._extract_named_env_var_defaults(anonymous_only)

        assert result == {}

    def test_extract_named_env_var_defaults_handles_missing_default(self) -> None:
        """Map a placeholder with no inline default (``${NAME:type}``) to ``None``.

        Lets callers decide how to fill it (env override, skip, etc.).
        """
        from autonomy.configurations.base import Service as AutonomyService

        no_default = {"key": "${REQUIRED_VAR:str}"}

        result = AutonomyService._extract_named_env_var_defaults(no_default)

        assert result == {"REQUIRED_VAR": None}

    def test_host_deployment_generator_writes_named_env_vars_to_agent_json(
        self, tmp_path: Path
    ) -> None:
        """Persist named env-var keys all the way to ``agent.json``.

        When ``service_builder.generate_agent`` returns named env-var keys
        (as upstream does after merging ``_extract_named_env_var_defaults``
        output into ``env_var_dict``), they must land in ``agent.json`` for
        the agent runner to consume. Pins the property the removed
        ``_inject_named_env_vars_into_agent_json`` workaround used to
        guarantee at the middleware layer.
        """
        mock_sb = MagicMock()
        mock_sb.generate_agent.return_value = {
            # Path-keyed entry from generate_env_vars_recursively
            "SKILL_DUMMY_SKILL_MODELS_PARAMS_ARGS_MESSAGE": "hi_default",
            # Named placeholder surfaced via _extract_named_env_var_defaults
            "HELLO_WORLD_MESSAGE": "hi_default",
            "STORE_PATH": "/data/store",
            "ITEM_COUNT": 42,
        }
        mock_sb.keys = [{"private_key": "0xdeadbeef", "ledger": "ethereum"}]
        mock_sb.multiledger = False

        gen = HostDeploymentGenerator.__new__(HostDeploymentGenerator)
        gen.service_builder = mock_sb  # type: ignore[attr-defined]
        gen.build_dir = tmp_path / "build"  # type: ignore[attr-defined]

        gen.generate()

        agent_json = json.loads(
            (tmp_path / "build" / "agent.json").read_text(encoding="utf-8")
        )
        # Named keys must be present alongside path-keyed entries — without
        # this Pearl deployments using ${HELLO_WORLD_MESSAGE:str:hi_default}
        # would silently fall back to YAML defaults at agent boot.
        assert agent_json["HELLO_WORLD_MESSAGE"] == "hi_default"
        assert agent_json["STORE_PATH"] == "/data/store"
        assert agent_json["ITEM_COUNT"] == "42"  # str-coerced by generate()
        assert (
            agent_json["SKILL_DUMMY_SKILL_MODELS_PARAMS_ARGS_MESSAGE"] == "hi_default"
        )


# ---------------------------------------------------------------------------
# tests for HostDeploymentGenerator (generate, _populate_keys, populate_private_keys)
# ---------------------------------------------------------------------------


class TestHostDeploymentGenerator:
    """Tests for HostDeploymentGenerator methods."""

    def _make_generator(self, tmp_path: Path) -> HostDeploymentGenerator:
        """Create a HostDeploymentGenerator with a mocked service_builder."""
        mock_sb = MagicMock()
        mock_sb.generate_agent.return_value = {"key1": "val1", "key2": 42}
        mock_sb.keys = [{"private_key": "0xdeadbeef", "ledger": "ethereum"}]
        mock_sb.multiledger = False

        gen = HostDeploymentGenerator.__new__(HostDeploymentGenerator)
        gen.service_builder = mock_sb  # type: ignore[attr-defined]
        gen.build_dir = tmp_path / "build"  # type: ignore[attr-defined]
        return gen

    def test_generate_creates_agent_json(self, tmp_path: Path) -> None:
        """generate() writes agent.json with all values converted to strings."""
        gen = self._make_generator(tmp_path)
        gen.generate()

        agent_json_path = tmp_path / "build" / "agent.json"
        assert agent_json_path.exists()
        data = json.loads(agent_json_path.read_text(encoding="utf-8"))
        assert data == {"key1": "val1", "key2": "42"}

    def test_generate_creates_agent_subdir(self, tmp_path: Path) -> None:
        """generate() creates the 'agent' subdirectory."""
        gen = self._make_generator(tmp_path)
        gen.generate()

        assert (tmp_path / "build" / "agent").is_dir()

    def test_generate_returns_self(self, tmp_path: Path) -> None:
        """generate() returns self for chaining."""
        gen = self._make_generator(tmp_path)
        result = gen.generate()
        assert result is gen

    def test_populate_keys_writes_private_key_file(self, tmp_path: Path) -> None:
        """_populate_keys() writes the private key to the correct file path."""
        gen = self._make_generator(tmp_path)
        gen.build_dir.mkdir(parents=True)
        gen._populate_keys()

        key_file = gen.build_dir / "ethereum_private_key.txt"
        assert key_file.exists()
        assert key_file.read_text(encoding="utf-8") == "0xdeadbeef"

    def test_populate_keys_default_ledger(self, tmp_path: Path) -> None:
        """_populate_keys() uses DEFAULT_LEDGER when ledger key is missing."""
        gen = self._make_generator(tmp_path)
        gen.service_builder.keys = [{"private_key": "0xabcdef"}]
        gen.build_dir.mkdir(parents=True)
        gen._populate_keys()

        # DEFAULT_LEDGER is 'ethereum'
        key_file = gen.build_dir / "ethereum_private_key.txt"
        assert key_file.exists()

    def test_populate_private_keys_calls_populate_keys_when_not_multiledger(
        self, tmp_path: Path
    ) -> None:
        """populate_private_keys() calls _populate_keys() when multiledger=False."""
        gen = self._make_generator(tmp_path)
        gen.build_dir.mkdir(parents=True)

        with (
            patch.object(gen, "_populate_keys") as mock_pk,
            patch.object(gen, "_populate_keys_multiledger") as mock_pkm,
        ):
            gen.populate_private_keys()

        mock_pk.assert_called_once()
        mock_pkm.assert_not_called()

    def test_populate_private_keys_calls_multiledger_when_multiledger(
        self, tmp_path: Path
    ) -> None:
        """populate_private_keys() calls _populate_keys_multiledger() when multiledger=True."""
        gen = self._make_generator(tmp_path)
        gen.service_builder.multiledger = True

        with (
            patch.object(gen, "_populate_keys") as mock_pk,
            patch.object(gen, "_populate_keys_multiledger") as mock_pkm,
        ):
            gen.populate_private_keys()

        mock_pkm.assert_called_once()
        mock_pk.assert_not_called()


# ---------------------------------------------------------------------------
# tests for Deployment (new, load, copy_previous_agent_run_logs, start, stop, delete)
# ---------------------------------------------------------------------------


class TestDeploymentNew:
    """Tests for Deployment.new()."""

    def test_new_creates_deployment_json(self, tmp_path: Path) -> None:
        """Deployment.new() creates deployment.json with CREATED status."""
        depl = Deployment.new(path=tmp_path)

        assert (tmp_path / DEPLOYMENT_JSON).exists()
        assert depl.status == DeploymentStatus.CREATED

    def test_new_returns_deployment_instance(self, tmp_path: Path) -> None:
        """Deployment.new() returns a Deployment object."""
        depl = Deployment.new(path=tmp_path)
        assert isinstance(depl, Deployment)

    def test_new_has_empty_nodes(self, tmp_path: Path) -> None:
        """Deployment.new() creates nodes with empty agent and tendermint lists."""
        depl = Deployment.new(path=tmp_path)
        assert depl.nodes.agent == []
        assert depl.nodes.tendermint == []


class TestDeploymentLoad:
    """Tests for Deployment.load()."""

    def test_load_returns_deployment(self, tmp_path: Path) -> None:
        """Deployment.load() loads a previously stored deployment."""
        Deployment.new(path=tmp_path)
        loaded = Deployment.load(path=tmp_path)
        assert isinstance(loaded, Deployment)
        assert loaded.status == DeploymentStatus.CREATED


class TestDeploymentCopyLogs:
    """Tests for Deployment.copy_previous_agent_run_logs()."""

    def test_copies_log_when_source_exists(self, tmp_path: Path) -> None:
        """copy_previous_agent_run_logs() copies log.txt when it exists."""
        depl = Deployment.new(path=tmp_path)
        source_dir = tmp_path / DEPLOYMENT_DIR / "agent"
        source_dir.mkdir(parents=True)
        source_log = source_dir / "log.txt"
        source_log.write_text("log data", encoding="utf-8")

        depl.copy_previous_agent_run_logs()

        dest = tmp_path / "prev_log.txt"
        assert dest.exists()
        assert dest.read_text(encoding="utf-8") == "log data"

    def test_no_error_when_source_missing(self, tmp_path: Path) -> None:
        """copy_previous_agent_run_logs() does nothing when log.txt doesn't exist."""
        depl = Deployment.new(path=tmp_path)
        # No source log file created
        depl.copy_previous_agent_run_logs()  # should not raise

        assert not (tmp_path / "prev_log.txt").exists()

    def test_second_run_ages_the_first_instead_of_erasing_it(
        self, tmp_path: Path
    ) -> None:
        """A second retained run must not overwrite the run before it.

        This is OPE-1941's "Gap in the evidence" exactly: two forced restarts
        inside one Auto-Run window, and the single retained slot left only the
        second one on disk.
        """
        depl = Deployment.new(path=tmp_path)

        _write_agent_run_log(tmp_path, "run one")
        depl.copy_previous_agent_run_logs()
        _write_agent_run_log(tmp_path, "run two")
        depl.copy_previous_agent_run_logs()

        assert (tmp_path / "prev_log.txt").read_text(encoding="utf-8") == "run two"
        assert (tmp_path / "prev_log_2.txt").read_text(encoding="utf-8") == "run one"

    def test_an_empty_run_log_is_not_retained(self, tmp_path: Path) -> None:
        """An empty log must not age a real previous run out of retention."""
        depl = Deployment.new(path=tmp_path)

        _write_agent_run_log(tmp_path, "run one")
        depl.copy_previous_agent_run_logs()
        _write_agent_run_log(tmp_path, "")
        depl.copy_previous_agent_run_logs()

        assert (tmp_path / "prev_log.txt").read_text(encoding="utf-8") == "run one"
        assert not (tmp_path / "prev_log_2.txt").exists()

    def test_retention_stops_at_the_configured_number_of_runs(
        self, tmp_path: Path
    ) -> None:
        """Retention keeps the configured runs and drops anything older."""
        depl = Deployment.new(path=tmp_path)

        with patch("operate.services.service.AGENT_LOG_RETAINED_RUNS", 2):
            for run in ("run one", "run two", "run three"):
                _write_agent_run_log(tmp_path, run)
                depl.copy_previous_agent_run_logs()

        assert (tmp_path / "prev_log.txt").read_text(encoding="utf-8") == "run three"
        assert (tmp_path / "prev_log_2.txt").read_text(encoding="utf-8") == "run two"
        assert not (tmp_path / "prev_log_3.txt").exists()

    def test_an_eleven_minute_restart_loop_keeps_hours_of_history(
        self, tmp_path: Path
    ) -> None:
        """A restart loop keeps runs until the byte cap, not just the last two.

        With a health-check restart every 11 minutes, two retained runs
        covered about 30 minutes.
        """
        depl = Deployment.new(path=tmp_path)
        restarts_in_three_hours = 3 * 60 // 11

        for run in range(1, restarts_in_three_hours + 1):
            _write_agent_run_log(tmp_path, f"run {run}")
            depl.copy_previous_agent_run_logs()

        oldest = tmp_path / f"prev_log_{restarts_in_three_hours}.txt"
        assert oldest.read_text(encoding="utf-8") == "run 1"

    def test_cap_drops_the_oldest_retained_run(self, tmp_path: Path) -> None:
        """The per-service cap is enforced, not advisory."""
        depl = Deployment.new(path=tmp_path)

        with patch("operate.services.service.AGENT_LOG_RETENTION_MAX_BYTES", 200):
            _write_agent_run_log(tmp_path, "a" * 150)
            depl.copy_previous_agent_run_logs()
            _write_agent_run_log(tmp_path, "b" * 150)
            depl.copy_previous_agent_run_logs()

        assert (tmp_path / "prev_log.txt").read_text(encoding="utf-8") == "b" * 150
        assert not (tmp_path / "prev_log_2.txt").exists()

    def test_a_run_over_the_cap_is_kept_as_a_marked_tail(self, tmp_path: Path) -> None:
        """A single oversized run is tail-truncated and says so."""
        depl = Deployment.new(path=tmp_path)

        with patch("operate.services.service.AGENT_LOG_RETENTION_MAX_BYTES", 200):
            _write_agent_run_log(tmp_path, "early entries" + "z" * 300)
            depl.copy_previous_agent_run_logs()

        retained_path = tmp_path / "prev_log.txt"
        retained = retained_path.read_text(encoding="utf-8")
        assert retained.startswith("[truncated: the run wrote 313 bytes]\n")
        assert retained.endswith("z" * 10)
        assert "early entries" not in retained
        # The notice counts against the cap rather than pushing the file past it.
        assert retained_path.stat().st_size == 200


class TestDeploymentStart:
    """Tests for Deployment.start()."""

    def test_start_raises_not_allowed_when_not_built(self, tmp_path: Path) -> None:
        """start() raises NotAllowed when status != BUILT."""
        depl = _make_deployment(tmp_path, DeploymentStatus.DEPLOYED)

        with pytest.raises(NotAllowed):
            depl.start(key_secret="pw")  # nosec B106

    def test_start_docker_mode_calls_run_deployment(self, tmp_path: Path) -> None:
        """start() calls run_deployment when use_docker=True."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)

        with patch("operate.services.service.run_deployment") as mock_run:
            depl.start(key_secret="pw", use_docker=True)  # nosec B106

        mock_run.assert_called_once()
        assert depl.status == DeploymentStatus.DEPLOYED

    def test_start_host_mode_calls_run_host_deployment(self, tmp_path: Path) -> None:
        """start() calls run_host_deployment when use_docker=False."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)

        with patch("operate.services.service.run_host_deployment") as mock_run:
            depl.start(key_secret="mypassword", use_docker=False)  # nosec B106

        mock_run.assert_called_once()
        call_kwargs = mock_run.call_args
        assert call_kwargs.kwargs["key_secret"] == "mypassword"
        assert depl.status == DeploymentStatus.DEPLOYED

    def test_start_exception_resets_status_to_built(self, tmp_path: Path) -> None:
        """start() resets status to BUILT and re-raises when run fails."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)

        with patch(
            "operate.services.service.run_host_deployment",
            side_effect=RuntimeError("fail"),
        ):
            with pytest.raises(RuntimeError):
                depl.start(key_secret="pw")  # nosec B106

        assert depl.status == DeploymentStatus.BUILT

    def test_start_sets_deploying_then_deployed(self, tmp_path: Path) -> None:
        """start() transitions through DEPLOYING to DEPLOYED on success."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)
        states: t.List[DeploymentStatus] = []

        original_store = depl.store

        def _capture_store() -> None:
            states.append(depl.status)
            original_store()

        depl.store = _capture_store  # type: ignore[method-assign]

        with patch("operate.services.service.run_host_deployment"):
            depl.start(key_secret="pw")  # nosec B106

        assert DeploymentStatus.DEPLOYING in states
        assert depl.status == DeploymentStatus.DEPLOYED


class TestDeploymentStop:
    """Tests for Deployment.stop()."""

    def test_stop_returns_early_if_not_deployed_and_no_force(
        self, tmp_path: Path
    ) -> None:
        """stop() returns early if status != DEPLOYED and force=False."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)

        with (
            patch("operate.services.service.stop_deployment") as mock_stop,
            patch("operate.services.service.stop_host_deployment") as mock_hstop,
        ):
            depl.stop(force=False)

        mock_stop.assert_not_called()
        mock_hstop.assert_not_called()
        # Status unchanged
        assert depl.status == DeploymentStatus.BUILT

    def test_stop_force_proceeds_even_if_not_deployed(self, tmp_path: Path) -> None:
        """stop() proceeds when force=True even if status != DEPLOYED."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)

        with patch("operate.services.service.stop_host_deployment") as mock_hstop:
            depl.stop(force=True)

        mock_hstop.assert_called_once()
        assert depl.status == DeploymentStatus.BUILT

    def test_stop_docker_mode_calls_stop_deployment(self, tmp_path: Path) -> None:
        """stop() calls stop_deployment when use_docker=True."""
        depl = _make_deployment(tmp_path, DeploymentStatus.DEPLOYED)

        with patch("operate.services.service.stop_deployment") as mock_stop:
            depl.stop(use_docker=True)

        mock_stop.assert_called_once()
        assert depl.status == DeploymentStatus.BUILT

    def test_stop_host_mode_calls_stop_host_deployment(self, tmp_path: Path) -> None:
        """stop() calls stop_host_deployment when use_docker=False."""
        depl = _make_deployment(tmp_path, DeploymentStatus.DEPLOYED)

        with patch("operate.services.service.stop_host_deployment") as mock_hstop:
            depl.stop(use_docker=False, is_aea=True)

        mock_hstop.assert_called_once()
        assert depl.status == DeploymentStatus.BUILT

    def test_stop_exception_resets_status_to_built(self, tmp_path: Path) -> None:
        """stop() resets status to BUILT and re-raises when the stop fails.

        Guards against wedging the service in the transient STOPPING state when
        stop_host_deployment raises (e.g. "Service already in transition").
        """
        depl = _make_deployment(tmp_path, DeploymentStatus.DEPLOYED)

        with patch(
            "operate.services.service.stop_host_deployment",
            side_effect=ValueError("Service already in transition"),
        ):
            with pytest.raises(ValueError, match="already in transition"):
                depl.stop(force=True)

        assert depl.status == DeploymentStatus.BUILT
        # The recoverable status is persisted, not just held in memory.
        assert Deployment.load(path=tmp_path).status == DeploymentStatus.BUILT


class TestDeploymentRecoverStaleStatus:
    """Tests for Deployment.recover_stale_transition_status()."""

    @pytest.mark.parametrize(
        "stale_status",
        [DeploymentStatus.DEPLOYING, DeploymentStatus.STOPPING],
    )
    def test_resets_transient_status_to_built(
        self, tmp_path: Path, stale_status: DeploymentStatus
    ) -> None:
        """A status left mid-transition by a crash is reset to BUILT."""
        depl = _make_deployment(tmp_path, stale_status)

        assert depl.recover_stale_transition_status() is True
        assert depl.status == DeploymentStatus.BUILT
        # Persisted, so the recovery survives the next load.
        assert Deployment.load(path=tmp_path).status == DeploymentStatus.BUILT

    @pytest.mark.parametrize(
        "stable_status",
        [
            DeploymentStatus.CREATED,
            DeploymentStatus.BUILT,
            DeploymentStatus.DEPLOYED,
            DeploymentStatus.STOPPED,
            DeploymentStatus.DELETED,
        ],
    )
    def test_leaves_non_transient_status_untouched(
        self, tmp_path: Path, stable_status: DeploymentStatus
    ) -> None:
        """Statuses that are not mid-transition are left as-is."""
        depl = _make_deployment(tmp_path, stable_status)

        assert depl.recover_stale_transition_status() is False
        assert depl.status == stable_status


class TestDeploymentDelete:
    """Tests for Deployment.delete()."""

    def test_delete_removes_build_dir(self, tmp_path: Path) -> None:
        """delete() removes the build directory and sets status to DELETED."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)
        build_dir = tmp_path / DEPLOYMENT_DIR
        build_dir.mkdir(parents=True)

        depl.delete()

        assert not build_dir.exists()
        assert depl.status == DeploymentStatus.DELETED

    def test_delete_raises_when_deployed(self, tmp_path: Path) -> None:
        """delete() raises ValueError when the service is currently DEPLOYED."""
        depl = _make_deployment(tmp_path, DeploymentStatus.DEPLOYED)

        with pytest.raises(ValueError, match="Cannot delete.*Stop the service first"):
            depl.delete()

    def test_delete_missing_build_dir_is_graceful(self, tmp_path: Path) -> None:
        """delete() with no build directory still marks status DELETED without error."""
        depl = _make_deployment(tmp_path, DeploymentStatus.BUILT)
        # deliberately do NOT create the build dir

        depl.delete()

        assert depl.status == DeploymentStatus.DELETED


# ---------------------------------------------------------------------------
# tests for Deployment.build() routing logic
# ---------------------------------------------------------------------------


class TestDeploymentBuild:
    """Tests for Deployment.build() routing logic."""

    def _make_mock_service(self) -> MagicMock:
        """Return a MagicMock mimicking Service."""
        mock_service = MagicMock()
        mock_service.path = Path("/fake/path")
        mock_service.agent_release = {"is_aea": True}
        mock_service.update_env_variables_values = MagicMock()
        mock_service.consume_env_variables = MagicMock()
        return mock_service

    def test_build_docker_mode_calls_build_docker(self, tmp_path: Path) -> None:
        """build() with use_docker=True calls _build_docker()."""
        depl = Deployment.new(path=tmp_path)
        mock_service = self._make_mock_service()
        mock_km = MagicMock()

        with (
            patch("operate.services.service.Service.load", return_value=mock_service),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
            patch.object(depl, "_build_docker") as mock_bd,
            patch.object(depl, "_build_kubernetes") as mock_bk,
        ):
            depl.build(keys_manager=mock_km, key_secret=KEY_SECRET, use_docker=True)

        mock_bd.assert_called_once_with(keys_manager=mock_km, force=True, chain=None)
        mock_bk.assert_not_called()

    def test_build_kubernetes_mode_calls_build_kubernetes(self, tmp_path: Path) -> None:
        """build() with use_kubernetes=True calls _build_kubernetes()."""
        depl = Deployment.new(path=tmp_path)
        mock_service = self._make_mock_service()
        mock_km = MagicMock()

        with (
            patch("operate.services.service.Service.load", return_value=mock_service),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
            patch.object(depl, "_build_docker") as mock_bd,
            patch.object(depl, "_build_kubernetes") as mock_bk,
        ):
            depl.build(keys_manager=mock_km, key_secret=KEY_SECRET, use_kubernetes=True)

        mock_bk.assert_called_once_with(keys_manager=mock_km, force=True)
        mock_bd.assert_not_called()

    @pytest.mark.parametrize("is_aea", [True, False])
    def test_build_host_mode_builds_in_child_process(
        self, tmp_path: Path, is_aea: bool
    ) -> None:
        """build() host mode builds in a child process with the service env and keys."""
        depl = Deployment.new(path=tmp_path)
        mock_service = self._make_mock_service()
        mock_service.agent_release = {"is_aea": is_aea}
        mock_service.agent_addresses = [_AGENT_ADDR]
        mock_service.env_variables_as_environment.return_value = {"TEMPLATE": "1"}
        mock_km = MagicMock()
        mock_km.get_encrypted_with.return_value = {"address": _AGENT_ADDR}

        with (
            patch("operate.services.service.Service.load", return_value=mock_service),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
            patch.object(depl, "_clear_host_build", return_value=True) as mock_clear,
            patch.object(depl, "_build_host_in_child_process") as mock_child,
        ):
            depl.build(
                keys_manager=mock_km,
                key_secret=KEY_SECRET,
                use_docker=False,
                use_kubernetes=False,
            )

        mock_clear.assert_called_once_with(force=True)
        mock_child.assert_called_once_with(
            env={**os.environ, "TEMPLATE": "1"},
            keys=[{"address": _AGENT_ADDR}],
            chain=None,
            with_tm=is_aea,
        )
        mock_service.consume_env_variables.assert_not_called()
        mock_km.get_encrypted_with.assert_called_once_with(_AGENT_ADDR, KEY_SECRET)

    def test_build_host_keeps_existing_build_without_force(
        self, tmp_path: Path
    ) -> None:
        """build(force=False) keeps an existing host build and starts no child."""
        depl = Deployment.new(path=tmp_path)
        (tmp_path / DEPLOYMENT_DIR).mkdir()
        mock_service = self._make_mock_service()

        with (
            patch("operate.services.service.Service.load", return_value=mock_service),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
            patch("operate.services.service.stop_host_deployment") as mock_stop,
            patch.object(depl, "_build_host_in_child_process") as mock_child,
        ):
            depl.build(keys_manager=MagicMock(), key_secret=KEY_SECRET, force=False)

        mock_stop.assert_not_called()
        mock_child.assert_not_called()
        assert (tmp_path / DEPLOYMENT_DIR).exists()

    def test_build_docker_restores_env(self, tmp_path: Path) -> None:
        """build() in docker mode restores os.environ after the build."""
        depl = Deployment.new(path=tmp_path)
        mock_service = self._make_mock_service()
        mock_km = MagicMock()

        original_key = "BUILD_TEST_VAR"
        os.environ[original_key] = "original"

        with (
            patch("operate.services.service.Service.load", return_value=mock_service),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
            patch.object(depl, "_build_docker"),
        ):

            def _add_env_var() -> None:
                os.environ[original_key] = "changed_by_service"

            mock_service.consume_env_variables = _add_env_var
            depl.build(keys_manager=mock_km, key_secret=KEY_SECRET, use_docker=True)

        assert os.environ.get(original_key) == "original"
        del os.environ[original_key]

    @pytest.mark.parametrize("use_docker", [False, True])
    def test_build_refuses_forbidden_env_name(
        self, tmp_path: Path, use_docker: bool
    ) -> None:
        """A stored service with a forbidden env name fails to build, naming it, and leaves the existing build running."""
        depl = Deployment.new(path=tmp_path)
        (tmp_path / DEPLOYMENT_DIR).mkdir()
        mock_service = self._make_mock_service()
        mock_service.env_variables = {
            "GENAI_API_KEY": {"value": "x", "provision_type": "user"},
            "Ld_Preload": {"value": "/tmp/x.so", "provision_type": "fixed"},  # nosec
        }

        with (
            patch("operate.services.service.Service.load", return_value=mock_service),
            patch("operate.services.service.stop_host_deployment") as mock_stop,
            patch.object(depl, "_build_host_in_child_process") as mock_child,
            patch.object(depl, "_build_docker") as mock_docker,
            pytest.raises(EnvVariableNotAllowedError, match="Ld_Preload"),
        ):
            depl.build(
                keys_manager=MagicMock(), key_secret=KEY_SECRET, use_docker=use_docker
            )

        mock_stop.assert_not_called()
        assert (tmp_path / DEPLOYMENT_DIR).exists()
        mock_child.assert_not_called()
        mock_docker.assert_not_called()


def _fake_host_build_writing_env(self: Deployment, **kwargs: t.Any) -> None:
    (self.path / "seen.json").write_text(
        json.dumps(
            {
                "TEMPLATE_VAR": os.environ.get("TEMPLATE_VAR"),
                "PARENT_VAR": os.environ.get("PARENT_VAR"),
                "keys": kwargs["keys"],
            }
        ),
        encoding="utf-8",
    )
    self.status = DeploymentStatus.BUILT
    self.store()


def _fake_host_build_failing(self: Deployment, **kwargs: t.Any) -> None:
    """Stand in for _build_host: fail the way a broken package does."""
    del kwargs
    os.environ["TEMPLATE_VAR"] = "leaked"
    raise ValueError(f"cannot build {self.path.name}")


def _fake_host_build_unpicklable(self: Deployment, **kwargs: t.Any) -> None:
    """Stand in for _build_host: raise an error that cannot cross processes."""
    del self, kwargs

    class _LocalError(Exception):
        pass

    raise _LocalError("local failure")


class _TwoArgumentError(Exception):
    """An error that pickles but does not unpickle: its `__init__` does not take its `args`."""

    def __init__(self, first: str, second: str) -> None:  # noqa: B042
        """Initialize from two parts."""
        super().__init__(f"{first} {second}")


def _fake_host_build_unloadable(self: Deployment, **kwargs: t.Any) -> None:
    """Stand in for _build_host: raise an error that pickles but cannot be unpickled."""
    del self, kwargs
    raise _TwoArgumentError("two", "parts")


def _fake_host_build_dying(self: Deployment, **kwargs: t.Any) -> None:
    """Stand in for _build_host: the child dies without reporting."""
    del self, kwargs
    os._exit(3)  # pylint: disable=protected-access


def _fake_host_build_exiting_0(self: Deployment, **kwargs: t.Any) -> None:
    """Stand in for _build_host: the child exits cleanly without reporting."""
    del self, kwargs
    os._exit(0)  # pylint: disable=protected-access


def _report_success_then_exit_1(self: Deployment, sender: t.Any, *args: t.Any) -> None:
    """Stand in for Deployment._run_host_build: report success, store BUILT, then exit 1."""
    del args
    self.status = DeploymentStatus.BUILT
    self.store()
    sender.send((None, None))
    sender.close()
    os._exit(1)  # pylint: disable=protected-access


class TestClearHostBuild:
    """Deployment._clear_host_build stops and removes a build in this process."""

    def test_no_build_dir_builds(self, tmp_path: Path) -> None:
        """With no build dir, a build follows and nothing is stopped."""
        depl = Deployment.new(path=tmp_path)

        with patch("operate.services.service.stop_host_deployment") as mock_stop:
            assert depl._clear_host_build(force=False) is True

        mock_stop.assert_not_called()

    def test_force_stops_and_removes_build(self, tmp_path: Path) -> None:
        """With force, the running deployment is stopped and the build dir removed."""
        depl = Deployment.new(path=tmp_path)
        (tmp_path / DEPLOYMENT_DIR).mkdir()

        with (
            patch("operate.services.service.stop_host_deployment") as mock_stop,
            patch("operate.services.service.time.sleep"),
            patch.object(depl, "copy_previous_agent_run_logs") as mock_copy,
        ):
            assert depl._clear_host_build(force=True) is True

        mock_stop.assert_called_once_with(build_dir=tmp_path / DEPLOYMENT_DIR)
        mock_copy.assert_called_once_with()
        assert not (tmp_path / DEPLOYMENT_DIR).exists()

    def test_force_survives_log_copy_and_first_removal_failures(
        self, tmp_path: Path
    ) -> None:
        """A failed log copy is logged, and a failed first removal is retried."""
        depl = Deployment.new(path=tmp_path)
        (tmp_path / DEPLOYMENT_DIR).mkdir()
        real_rmtree = shutil.rmtree
        attempts: t.List[Path] = []

        def _flaky_rmtree(path: Path) -> None:
            attempts.append(path)
            if len(attempts) == 1:
                raise OSError("busy")
            real_rmtree(path)

        with (
            patch("operate.services.service.stop_host_deployment"),
            patch("operate.services.service.time.sleep"),
            patch.object(
                depl, "copy_previous_agent_run_logs", side_effect=OSError("full")
            ),
            patch("operate.services.service.shutil.rmtree", side_effect=_flaky_rmtree),
        ):
            assert depl._clear_host_build(force=True) is True

        assert len(attempts) == 2
        assert not (tmp_path / DEPLOYMENT_DIR).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs the fork start method")
class TestHostBuildChildProcess:
    """The host build runs in a child process."""

    @pytest.fixture(autouse=True)
    def _fork(self) -> t.Iterator[None]:
        """Fork, so the patched _build_host is the one the child runs."""
        with patch(
            "operate.services.service.multiprocessing",
            multiprocessing.get_context("fork"),
        ):
            yield

    def _build(self, tmp_path: Path, fake: t.Callable) -> t.Tuple[Deployment, Path]:
        service = _make_service(
            tmp_path,
            env_variables={
                "TEMPLATE_VAR": {
                    "name": "Template var",
                    "description": "",
                    "value": "from-template",
                    "provision_type": "fixed",
                }
            },
        )
        depl = Deployment.new(path=service.path)
        keys_manager = MagicMock()
        keys_manager.get_encrypted_with.return_value = {"address": _AGENT_ADDR}
        with (
            patch.object(Deployment, "_build_host", fake),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
        ):
            depl.build(keys_manager=keys_manager, key_secret=KEY_SECRET)
        return depl, service.path

    def test_host_build_leaves_environment_unchanged(self, tmp_path: Path) -> None:
        """Template variables reach the build over the middleware's own; this process's environment does not change."""
        environment = dict(os.environ)
        parent = {"PARENT_VAR": "parent", "TEMPLATE_VAR": "stale"}
        with (
            patch.dict(os.environ, parent),
            patch("operate.services.service.logger") as mock_logger,
        ):
            depl, path = self._build(tmp_path, _fake_host_build_writing_env)
            assert dict(os.environ) == {**environment, **parent}

        mock_logger.warning.assert_not_called()
        mock_logger.error.assert_not_called()

        assert json.loads((path / "seen.json").read_text(encoding="utf-8")) == {
            "TEMPLATE_VAR": "from-template",
            "PARENT_VAR": "parent",
            "keys": [{"address": _AGENT_ADDR}],
        }
        assert depl.status == DeploymentStatus.BUILT

    def test_host_build_error_reaches_caller(self, tmp_path: Path) -> None:
        """A failing host build fails the caller as an in-process build would."""
        environment = dict(os.environ)

        with (
            patch("operate.services.service.logger") as mock_logger,
            pytest.raises(ValueError, match="cannot build sc-test"),
        ):
            self._build(tmp_path, _fake_host_build_failing)

        assert dict(os.environ) == environment
        logged = mock_logger.error.call_args.args[0]
        assert "_fake_host_build_failing" in logged
        assert "sc-test" in logged

    def test_host_build_unpicklable_error_reaches_caller(self, tmp_path: Path) -> None:
        """An error that cannot cross processes arrives as a RuntimeError naming it."""
        with pytest.raises(RuntimeError, match="_LocalError: local failure"):
            self._build(tmp_path, _fake_host_build_unpicklable)

    def test_host_build_unloadable_error_reaches_caller(self, tmp_path: Path) -> None:
        """An error that pickles but cannot be unpickled arrives as a RuntimeError naming it."""
        with pytest.raises(RuntimeError, match="_TwoArgumentError: two parts"):
            self._build(tmp_path, _fake_host_build_unloadable)

    def test_host_build_reported_success_wins_over_exit_code(
        self, tmp_path: Path
    ) -> None:
        """A child that reports success and then exits non-zero builds, with a warning naming the code."""
        with (
            patch.object(Deployment, "_run_host_build", _report_success_then_exit_1),
            patch("operate.services.service.logger") as mock_logger,
        ):
            # The stand-in for `_run_host_build` never calls `_build_host`.
            depl, _ = self._build(tmp_path, _fake_host_build_failing)

        assert depl.status == DeploymentStatus.BUILT
        mock_logger.error.assert_not_called()
        warning = mock_logger.warning.call_args.args[0]
        assert "sc-test" in warning
        assert "exited with code 1" in warning

    @pytest.mark.parametrize(
        ("fake", "code"),
        [(_fake_host_build_dying, 3), (_fake_host_build_exiting_0, 0)],
    )
    def test_host_build_child_exit_reaches_caller(
        self, tmp_path: Path, fake: t.Callable, code: int
    ) -> None:
        """A child that exits without reporting raises, and logs, its exit code and the service."""
        with (
            patch("operate.services.service.logger") as mock_logger,
            pytest.raises(
                RuntimeError, match=f"exited with code {code} without reporting"
            ) as error,
        ):
            self._build(tmp_path, fake)

        assert "sc-test" in str(error.value)
        mock_logger.error.assert_called_once_with(str(error.value))


def test_host_build_error_reaches_caller_under_spawn(tmp_path: Path) -> None:
    """Under `spawn` (macOS, Windows), the real build's error reaches the caller and the environment is unchanged."""
    service = _make_service(tmp_path)
    # The child gets none of this test's patches: give it the package so it needs no download.
    shutil.copytree(
        Path(__file__).parent / "packages" / "trader_pearl",
        service.path / service.package_path,
    )
    keys_manager = MagicMock()
    keys_manager.get_encrypted_with.return_value = {"address": _AGENT_ADDR}
    environment = dict(os.environ)

    with (
        patch(
            "operate.services.service.multiprocessing",
            multiprocessing.get_context("spawn"),
        ),
        patch(
            "operate.services.service.create_ssl_certificate",
            return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
        ),
        pytest.raises(NotValidKeysFile, match="Key file incorrectly formatted."),
    ):
        Deployment.new(path=service.path).build(
            keys_manager=keys_manager, key_secret=KEY_SECRET
        )

    assert dict(os.environ) == environment


_RELEASE: t.Dict[str, t.Any] = {
    "is_aea": True,
    "repository": {"owner": "valory-xyz", "name": "trader", "version": "v0.43.1"},
}
_BUILD_PATHS = pytest.mark.parametrize(
    ("use_docker", "use_kubernetes"),
    [(False, False), (True, False), (False, True)],
    ids=["host", "docker", "kubernetes"],
)


def _build_and_capture_env(
    service: Service,
    use_docker: bool = False,
    use_kubernetes: bool = False,
) -> t.Dict[str, str]:
    """Run build() on a real Service and return the environment the build step got: os.environ for docker and k8s, the child's env for host."""
    depl = Deployment.new(path=service.path)
    seen: t.Dict[str, str] = {}

    def _capture(**_: t.Any) -> None:
        seen.update(os.environ)

    def _capture_child_env(env: t.Dict[str, str], **_: t.Any) -> None:
        seen.update(env)

    with (
        patch("operate.services.service.Service.load", return_value=service),
        patch(
            "operate.services.service.create_ssl_certificate",
            return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
        ),
        patch.object(depl, "_clear_host_build", return_value=True),
        patch.object(
            depl, "_build_host_in_child_process", side_effect=_capture_child_env
        ),
        patch.object(depl, "_build_docker", side_effect=_capture),
        patch.object(depl, "_build_kubernetes", side_effect=_capture),
    ):
        depl.build(
            keys_manager=MagicMock(),
            key_secret=KEY_SECRET,
            use_docker=use_docker,
            use_kubernetes=use_kubernetes,
        )
    return seen


class TestDeploymentBuildAgentReleaseEnv:
    """Tests for the agent release tag Deployment.build() hands to the service."""

    @pytest.mark.parametrize("version", ["v0.43.1", "v0.44.0-rc1"])
    @_BUILD_PATHS
    def test_build_sets_the_release_tag_as_is(
        self, tmp_path: Path, version: str, use_docker: bool, use_kubernetes: bool
    ) -> None:
        """Every deployment path sees the template's release tag, unparsed."""
        service = _make_service(
            tmp_path, agent_release={"is_aea": True, "repository": {"version": version}}
        )

        seen = _build_and_capture_env(
            service, use_docker=use_docker, use_kubernetes=use_kubernetes
        )

        assert seen[AGENT_RELEASE_ENV_VAR] == version

    @pytest.mark.parametrize(
        "agent_release",
        [
            {"is_aea": True},
            {"is_aea": True, "repository": {}},
            {"is_aea": True, "repository": {"version": ""}},
            {"is_aea": True, "repository": {"version": None}},
        ],
        ids=["no-repository", "no-version", "empty-version", "null-version"],
    )
    @_BUILD_PATHS
    def test_build_leaves_the_variable_unset_without_a_version(
        self,
        tmp_path: Path,
        agent_release: t.Dict[str, t.Any],
        use_docker: bool,
        use_kubernetes: bool,
    ) -> None:
        """No release tag on the service: the daemon's own value is dropped, and nothing, not even empty, is set."""
        service = _make_service(tmp_path, agent_release=agent_release)

        with patch.dict(os.environ, {AGENT_RELEASE_ENV_VAR: "stale"}):
            seen = _build_and_capture_env(
                service,
                use_docker=use_docker,
                use_kubernetes=use_kubernetes,
            )

        assert AGENT_RELEASE_ENV_VAR not in seen

    @_BUILD_PATHS
    def test_release_tag_overrides_a_same_named_service_variable(
        self, tmp_path: Path, use_docker: bool, use_kubernetes: bool
    ) -> None:
        """A user or template variable of the same name loses to agent_release."""
        service = _make_service(
            tmp_path,
            agent_release=_RELEASE,
            env_variables={
                AGENT_RELEASE_ENV_VAR: {"value": "user-value", "provision_type": "user"}
            },
        )

        seen = _build_and_capture_env(
            service, use_docker=use_docker, use_kubernetes=use_kubernetes
        )

        assert seen[AGENT_RELEASE_ENV_VAR] == "v0.43.1"

    @_BUILD_PATHS
    def test_build_puts_back_a_preset_release_variable(
        self, tmp_path: Path, use_docker: bool, use_kubernetes: bool
    ) -> None:
        """The daemon's own value is unchanged after any build."""
        service = _make_service(tmp_path, agent_release=_RELEASE)

        with patch.dict(os.environ, {AGENT_RELEASE_ENV_VAR: "prior"}):
            seen = _build_and_capture_env(
                service,
                use_docker=use_docker,
                use_kubernetes=use_kubernetes,
            )
            after = os.environ[AGENT_RELEASE_ENV_VAR]

        assert seen[AGENT_RELEASE_ENV_VAR] == "v0.43.1"
        assert after == "prior"

    def test_failed_build_leaves_no_release_variable_behind(
        self, tmp_path: Path
    ) -> None:
        """A docker or k8s build that raises does not leak its tag into the next service's build."""
        service = _make_service(tmp_path, agent_release=_RELEASE)
        depl = Deployment.new(path=service.path)

        with (
            patch.dict(os.environ, clear=False),
            patch("operate.services.service.Service.load", return_value=service),
            patch(
                "operate.services.service.create_ssl_certificate",
                return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
            ),
            patch.object(depl, "_build_docker", side_effect=RuntimeError("boom")),
        ):
            os.environ.pop(AGENT_RELEASE_ENV_VAR, None)
            with pytest.raises(RuntimeError, match="boom"):
                depl.build(
                    keys_manager=MagicMock(), key_secret=KEY_SECRET, use_docker=True
                )
            leaked = os.environ.get(AGENT_RELEASE_ENV_VAR)

        assert leaked is None


class TestEnvVariablesAsEnvironmentRelease:
    """Tests for the release tag in Service.env_variables_as_environment()."""

    def test_tag_follows_the_service_variables(self, tmp_path: Path) -> None:
        """The tag is added after the service's own entries, which stay as they are."""
        service = _make_service(
            tmp_path,
            agent_release=_RELEASE,
            env_variables={"OTHER": {"value": "x", "provision_type": "fixed"}},
        )

        environment = service.env_variables_as_environment()

        assert list(environment.items()) == [
            ("OTHER", "x"),
            (AGENT_RELEASE_ENV_VAR, "v0.43.1"),
        ]

    def test_no_tag_without_a_version(self, tmp_path: Path) -> None:
        """A service with no release version gets no entry, not even an empty one."""
        service = _make_service(tmp_path, agent_release={"is_aea": True})

        assert service.env_variables_as_environment() == {}

    def test_own_variable_is_dropped_without_a_version(self, tmp_path: Path) -> None:
        """Without a release version, a same-named service variable is not passed on either."""
        service = _make_service(
            tmp_path,
            agent_release={"is_aea": True},
            env_variables={
                AGENT_RELEASE_ENV_VAR: {"value": "", "provision_type": "user"},
                "OTHER": {"value": "x", "provision_type": "fixed"},
            },
        )

        assert service.env_variables_as_environment() == {"OTHER": "x"}


class TestAgentReleaseVersion:
    """Tests for agent_release_version()."""

    @staticmethod
    def _service(agent_release: t.Any) -> MagicMock:
        """Return a MagicMock Service with the given agent_release."""
        mock_service = MagicMock()
        mock_service.service_config_id = "sc-test-id"
        mock_service.agent_release = agent_release
        return mock_service

    @pytest.mark.parametrize(
        ("agent_release", "expected"),
        [
            ({"is_aea": True, "repository": {"version": "v0.43.1"}}, "v0.43.1"),
            ({"is_aea": True, "repository": {"version": "v0.44.0-rc1"}}, "v0.44.0-rc1"),
            ({"is_aea": True}, None),
            ({"is_aea": True, "repository": None}, None),
            ({"is_aea": True, "repository": {}}, None),
            ({"is_aea": True, "repository": {"version": None}}, None),
            ({}, None),
            (None, None),
        ],
    )
    def test_reads_the_repository_version_and_is_silent_when_absent(
        self, agent_release: t.Any, expected: t.Optional[str]
    ) -> None:
        """A tag is returned as written; an absent repository or version is None with no warning."""
        with patch("operate.services.service.logger") as mock_logger:
            assert agent_release_version(self._service(agent_release)) == expected

        mock_logger.warning.assert_not_called()

    @pytest.mark.parametrize(
        ("repository", "field", "shown"),
        [
            ({"version": 43}, "repository.version", "43 (int)"),
            ({"version": ""}, "repository.version", "'' (str)"),
            ({"version": ["v1"]}, "repository.version", "['v1'] (list)"),
            ("v0.43.1", "repository", "'v0.43.1' (str)"),
        ],
        ids=["int-version", "empty-version", "list-version", "str-repository"],
    )
    def test_unusable_version_is_none_and_warns(
        self, repository: t.Any, field: str, shown: str
    ) -> None:
        """A present but unusable value is None and logged with the service id and the value."""
        service = self._service({"is_aea": True, "repository": repository})

        with patch("operate.services.service.logger") as mock_logger:
            assert agent_release_version(service) is None

        mock_logger.warning.assert_called_once()
        warning = mock_logger.warning.call_args.args[0]
        assert "sc-test-id" in warning
        assert f"agent_release.{field} {shown}" in warning
        assert AGENT_RELEASE_ENV_VAR in warning

    def test_logged_value_is_cut_to_64_characters(self) -> None:
        """A huge stored value does not flood the log."""
        service = self._service(
            {"is_aea": True, "repository": {"version": ["v" * 100]}}
        )

        with patch("operate.services.service.logger") as mock_logger:
            agent_release_version(service)

        warning = mock_logger.warning.call_args.args[0]
        assert "['" + "v" * 62 + " (list)" in warning


# ---------------------------------------------------------------------------
# tests for Service.helper and Service.deployment properties
# ---------------------------------------------------------------------------


class TestServiceHelperProperty:
    """Tests for Service.helper lazy property."""

    def test_helper_created_on_first_access(self, tmp_path: Path) -> None:
        """Service.helper creates ServiceHelper on first access."""
        service = _make_service(tmp_path)
        mock_helper = MagicMock()

        with (
            patch("operate.services.service.ServiceHelper", return_value=mock_helper),
            patch.object(service, "_ensure_package_exists"),
        ):
            result = service.helper

        assert result is mock_helper

    def test_helper_cached_after_first_access(self, tmp_path: Path) -> None:
        """Service.helper returns the same instance on repeated access."""
        service = _make_service(tmp_path)
        mock_helper = MagicMock()

        with (
            patch(
                "operate.services.service.ServiceHelper", return_value=mock_helper
            ) as mock_sh_cls,
            patch.object(service, "_ensure_package_exists"),
        ):
            first = service.helper
            second = service.helper

        assert first is second
        # ServiceHelper constructor called only once
        assert mock_sh_cls.call_count == 1


class TestServiceDeploymentProperty:
    """Tests for Service.deployment property."""

    def test_deployment_creates_new_if_missing(self, tmp_path: Path) -> None:
        """Deployment property calls Deployment.new() when deployment.json missing."""
        service = _make_service(tmp_path)
        # Ensure no deployment.json
        depl_json = service.path / DEPLOYMENT_JSON
        if depl_json.exists():
            depl_json.unlink()

        depl = service.deployment
        assert isinstance(depl, Deployment)
        assert depl_json.exists()

    def test_deployment_loads_existing(self, tmp_path: Path) -> None:
        """Deployment property loads existing deployment.json."""
        service = _make_service(tmp_path)
        # Create a deployment first
        Deployment.new(path=service.path)

        depl = service.deployment
        assert depl.status == DeploymentStatus.CREATED

    def test_deployment_handles_json_decode_error(self, tmp_path: Path) -> None:
        """Deployment property falls back to Deployment.new() on JSONDecodeError."""
        service = _make_service(tmp_path)
        depl_json = service.path / DEPLOYMENT_JSON
        depl_json.write_text("not valid json", encoding="utf-8")

        depl = service.deployment
        assert isinstance(depl, Deployment)


# ---------------------------------------------------------------------------
# tests for Service._ensure_package_exists
# ---------------------------------------------------------------------------


class TestServiceEnsurePackageExists:
    """Tests for Service._ensure_package_exists()."""

    def test_no_download_when_package_exists(self, tmp_path: Path) -> None:
        """_ensure_package_exists() does not call IPFSTool when package dir exists."""
        service = _make_service(tmp_path)
        # Create the package directory with service.yaml
        pkg_dir = service.path / service.package_path
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "service.yaml").touch()

        with patch("operate.services.service.IPFSTool") as mock_ipfs:
            service._ensure_package_exists()

        mock_ipfs.assert_not_called()

    def test_downloads_when_package_missing(self, tmp_path: Path) -> None:
        """_ensure_package_exists() downloads the verified package when it is missing."""
        service = _make_service(tmp_path)

        with (
            patch(
                "operate.services.service.download_verified",
                return_value=service.path / "downloaded_pkg",
            ) as mock_download,
            patch.object(service, "store") as mock_store,
        ):
            service._ensure_package_exists()

        mock_download.assert_called_once_with(hash_id=_HASH, target_dir=service.path)
        assert service.package_path == Path("downloaded_pkg")
        mock_store.assert_called_once()


# ---------------------------------------------------------------------------
# tests for Service.get_service_public_id (static)
# ---------------------------------------------------------------------------


class TestGetServicePublicId:
    """Tests for Service.get_service_public_id()."""

    def _make_download_dir(self, tmp_path: Path) -> t.Tuple[MagicMock, Path]:
        """Create a fake download directory with service.yaml and return (mock_download, pkg_path)."""
        download_path = tmp_path / "pkg"
        download_path.mkdir()
        # Write a minimal service.yaml so the real file open works
        service_yaml = "author: valory\nname: trader\nversion: 0.1.0\n"
        (download_path / "service.yaml").write_text(service_yaml, encoding="utf-8")
        mock_download = MagicMock(return_value=download_path)
        return mock_download, download_path

    def test_returns_public_id_with_version(self, tmp_path: Path) -> None:
        """get_service_public_id() returns 'author/name:version' by default."""
        mock_download, _ = self._make_download_dir(tmp_path)

        with patch("operate.services.service.download_verified", mock_download):
            result = Service.get_service_public_id(
                hash="fakehash", temp_dir=tmp_path, include_version=True
            )

        assert result == "valory/trader:0.1.0"

    def test_returns_public_id_without_version(self, tmp_path: Path) -> None:
        """get_service_public_id() returns 'author/name' when include_version=False."""
        mock_download, _ = self._make_download_dir(tmp_path)

        with patch("operate.services.service.download_verified", mock_download):
            result = Service.get_service_public_id(
                hash="fakehash", temp_dir=tmp_path, include_version=False
            )

        assert result == "valory/trader"
        assert ":" not in result


# ---------------------------------------------------------------------------
# tests for Service.remove_latest_healthcheck
# ---------------------------------------------------------------------------


class TestRemoveLatestHealthcheck:
    """Tests for Service.remove_latest_healthcheck()."""

    def test_removes_healthcheck_file_when_exists(self, tmp_path: Path) -> None:
        """remove_latest_healthcheck() deletes HEALTHCHECK_JSON when it exists."""
        service = _make_service(tmp_path)
        hc_path = service.path / HEALTHCHECK_JSON
        hc_path.write_text("{}", encoding="utf-8")

        service.remove_latest_healthcheck()

        assert not hc_path.exists()

    def test_no_error_when_healthcheck_missing(self, tmp_path: Path) -> None:
        """remove_latest_healthcheck() does nothing when file doesn't exist."""
        service = _make_service(tmp_path)
        # File doesn't exist
        service.remove_latest_healthcheck()  # should not raise

    def test_exception_during_unlink_prints_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """remove_latest_healthcheck() prints an exception message on unlink failure."""
        service = _make_service(tmp_path)
        hc_path = service.path / HEALTHCHECK_JSON
        hc_path.write_text("{}", encoding="utf-8")

        with patch.object(
            hc_path.__class__, "unlink", side_effect=OSError("cannot delete")
        ):
            service.remove_latest_healthcheck()

        captured = capsys.readouterr()
        assert "Exception" in captured.out or "cannot delete" in captured.out


# ---------------------------------------------------------------------------
# tests for Service.update
# ---------------------------------------------------------------------------


_CURRENT_PUBLIC_ID = "valory/test_service:1.0.0"


def patch_update_deps(service: Service, public_id: str = _CURRENT_PUBLIC_ID) -> t.Any:
    """Return a context manager that patches all update() dependencies."""
    mock_helper = MagicMock()
    mock_helper.ledger_configs.return_value = {
        "gnosis": LedgerConfig(rpc="https://rpc.gnosis.io", chain=Chain.GNOSIS),
        "base": LedgerConfig(rpc="https://rpc.base.io", chain=Chain.BASE),
    }

    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(
        patch(
            "operate.services.service.Service.get_service_public_id",
            return_value=public_id,
        )
    )
    stack.enter_context(
        patch.object(service, "service_public_id", return_value=public_id)
    )
    stack.enter_context(patch.object(service, "_ensure_package_exists"))
    stack.enter_context(patch.object(service, "store"))
    stack.enter_context(
        patch("operate.services.service.ServiceHelper", return_value=mock_helper)
    )
    stack.enter_context(
        patch(
            "operate.services.service.download_verified",
            return_value=service.path / "new_pkg",
        )
    )
    stack.enter_context(patch("operate.services.service.shutil.rmtree"))
    stack.enter_context(patch("operate.services.service.shutil.move"))
    # These tests cover the stored fields; the env rule has its own tests.
    stack.enter_context(patch("operate.services.service._env_check"))
    return stack


def update_template(service: Service, **overrides: t.Any) -> t.Dict[str, t.Any]:
    """Return a minimal update template."""
    tpl: t.Dict[str, t.Any] = {
        "hash": _HASH,
        "name": "Test",
        "description": "desc",
        "home_chain": "gnosis",
        "env_variables": {},
        "configurations": {},
        "agent_release": service.agent_release,
    }
    tpl.update(overrides)
    return tpl


class TestServiceUpdate:
    """Tests for Service.update()."""

    def test_update_raises_on_different_public_id(self, tmp_path: Path) -> None:
        """update() raises ValueError when public IDs differ and allow=False."""
        service = _make_service(tmp_path)

        with (
            patch(
                "operate.services.service.Service.get_service_public_id",
                return_value="different/service:1.0.0",
            ),
            patch.object(service, "service_public_id", return_value=_CURRENT_PUBLIC_ID),
            patch.object(service, "_ensure_package_exists"),
            patch("operate.services.service.IPFSTool"),
            patch("operate.services.service.ServiceHelper"),
            patch.object(service, "store"),
        ):
            with pytest.raises(ValueError, match="different public id"):
                service.update(
                    update_template(service, hash="newHash123"),
                    allow_different_service_public_id=False,
                )

    def test_update_allows_different_public_id_when_flag_set(
        self, tmp_path: Path
    ) -> None:
        """update() succeeds when allow_different_service_public_id=True."""
        service = _make_service(tmp_path)

        with (
            patch(
                "operate.services.service.Service.get_service_public_id",
                return_value="different/service:1.0.0",
            ),
            patch.object(service, "service_public_id", return_value=_CURRENT_PUBLIC_ID),
            patch.object(service, "_ensure_package_exists"),
            patch.object(service, "store"),
            patch(
                "operate.services.service.download_verified",
                return_value=service.path / "new_pkg",
            ),
            patch("operate.services.service.ServiceHelper"),
            patch("operate.services.service.shutil.rmtree"),
            patch("operate.services.service.shutil.move"),
        ):
            service.update(
                update_template(service, hash="newHash123"),
                allow_different_service_public_id=True,
            )

    def test_build_after_update_sets_the_new_tag(self, tmp_path: Path) -> None:
        """A template that moves the service to a new hash and tag gives the next build the new tag."""
        service = _make_service(tmp_path, agent_release=_RELEASE)
        new_release = {
            **_RELEASE,
            "repository": {**_RELEASE["repository"], "version": "v0.44.0"},
        }

        with patch_update_deps(service):
            service.update(
                update_template(
                    service, hash="brandNewHash456", agent_release=new_release
                )
            )

        assert _build_and_capture_env(service)[AGENT_RELEASE_ENV_VAR] == "v0.44.0"

    def test_update_adds_new_hash_to_history(self, tmp_path: Path) -> None:
        """update() appends new hash to hash_history when hash changes."""
        service = _make_service(tmp_path)
        original_history_len = len(service.hash_history)

        with patch_update_deps(service):
            service.update(update_template(service, hash="brandNewHash456"))

        assert len(service.hash_history) == original_history_len + 1
        assert "brandNewHash456" in service.hash_history.values()

    def test_update_does_not_duplicate_hash_in_history(self, tmp_path: Path) -> None:
        """update() does not append to hash_history when hash is unchanged."""
        service = _make_service(tmp_path)
        original_history_len = len(service.hash_history)

        with patch_update_deps(service):
            service.update(update_template(service, hash=_HASH))

        assert len(service.hash_history) == original_history_len

    def test_update_partial_env_variables_uses_setdefault(self, tmp_path: Path) -> None:
        """update() with partial_update=True merges env_variables via setdefault."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "EXISTING": {
                "value": "old",
                "provision_type": "fixed",
                "name": "X",
                "description": "X",
            }
        }

        template = update_template(
            service,
            env_variables={
                "NEW_VAR": {
                    "value": "new",
                    "provision_type": "fixed",
                    "name": "Y",
                    "description": "Y",
                }
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=True)

        assert "EXISTING" in service.env_variables
        assert "NEW_VAR" in service.env_variables

    def test_update_full_env_variables_replaces_completely(
        self, tmp_path: Path
    ) -> None:
        """update() with partial_update=False replaces env_variables entirely."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "EXISTING": {
                "value": "old",
                "provision_type": "fixed",
                "name": "X",
                "description": "X",
            }
        }

        template = update_template(
            service,
            env_variables={
                "ONLY_NEW": {
                    "value": "new",
                    "provision_type": "fixed",
                    "name": "Y",
                    "description": "Y",
                }
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=False)

        assert "EXISTING" not in service.env_variables
        assert "ONLY_NEW" in service.env_variables

    def test_update_existing_chain_keeps_on_chain_data(self, tmp_path: Path) -> None:
        """update() keeps on-chain data for existing chains."""
        service = _make_service(tmp_path)
        service.chain_configs["gnosis"].chain_data.token = 999

        template = update_template(
            service,
            configurations={
                "gnosis": {
                    "rpc": "https://new-rpc.io",
                    "staking_program_id": "new_staking",
                    "nft": "bafybeinewnft",
                    "agent_id": 25,
                    "cost_of_bond": 1000,
                    "fund_requirements": {ZERO_ADDRESS: {"agent": 100, "safe": 500}},
                }
            },
        )

        with patch_update_deps(service):
            service.update(template)

        assert service.chain_configs["gnosis"].chain_data.token == 999

    def test_update_new_chain_adds_full_config(self, tmp_path: Path) -> None:
        """update() adds full chain config for chains not in existing chain_configs."""
        service = _make_service(tmp_path)

        template = update_template(
            service,
            configurations={
                "base": {
                    "rpc": "https://rpc.base.io",
                    "staking_program_id": "no_staking",
                    "nft": "bafybeinewnft",
                    "agent_id": 25,
                    "cost_of_bond": 1000,
                    "fund_requirements": {ZERO_ADDRESS: {"agent": 100, "safe": 500}},
                }
            },
        )

        with patch_update_deps(service):
            service.update(template)

        assert "base" in service.chain_configs

    def test_update_replaces_the_previous_package(self, tmp_path: Path) -> None:
        """update() passes the previous package dir to download_verified as `replaces`."""
        service = _make_service(tmp_path)
        old_pkg_dir = service.path / service.package_path

        with (
            patch_update_deps(service),
            patch(
                "operate.services.service.download_verified",
                return_value=service.path / "new_pkg",
            ) as download,
        ):
            service.update(update_template(service))

        assert download.call_args.kwargs["replaces"] == old_pkg_dir

    def test_update_partial_existing_chain_merges_user_params(
        self, tmp_path: Path
    ) -> None:
        """update() with partial_update=True merges existing chain's user_params."""
        service = _make_service(tmp_path)
        original_staking = service.chain_configs[
            "gnosis"
        ].chain_data.user_params.staking_program_id

        template = update_template(
            service,
            configurations={
                "gnosis": {
                    "rpc": "https://new-rpc.io",
                    "staking_program_id": "updated_staking_partial",
                    "nft": "bafybeinewnft",
                    "agent_id": 25,
                    "cost_of_bond": 1000,
                    "fund_requirements": {ZERO_ADDRESS: {"agent": 100, "safe": 500}},
                }
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=True)

        # staking_program_id should be updated via partial merge
        new_staking = service.chain_configs[
            "gnosis"
        ].chain_data.user_params.staking_program_id
        assert new_staking != original_staking
        assert new_staking == "updated_staking_partial"

    @pytest.mark.parametrize("partial_update", [True, False])
    def test_update_existing_chain_applies_rpc(
        self, tmp_path: Path, partial_update: bool
    ) -> None:
        """update() sets an existing chain's ledger rpc and keeps its on-chain data."""
        service = _make_service(tmp_path)
        chain_data = service.chain_configs["gnosis"].chain_data
        chain_data.token = 999
        chain_data.multisig = _MULTISIG_ADDR
        original_user_params = chain_data.user_params.json

        template = update_template(
            service,
            configurations={
                "gnosis": {
                    "rpc": "https://proxy.autonolas.tech/pearl/gnosis-rpc",
                    **original_user_params,
                }
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=partial_update)

        chain_config = service.chain_configs["gnosis"]
        assert (
            chain_config.ledger_config.rpc
            == "https://proxy.autonolas.tech/pearl/gnosis-rpc"
        )
        assert chain_config.chain_data.token == 999
        assert chain_config.chain_data.multisig == _MULTISIG_ADDR
        assert chain_config.chain_data.instances == [_AGENT_ADDR]
        assert chain_config.chain_data.user_params.json == original_user_params

    def test_update_partial_with_only_rpc_keeps_user_params(
        self, tmp_path: Path
    ) -> None:
        """A partial update carrying only rpc changes the rpc and no user_params."""
        service = _make_service(tmp_path)
        original_user_params = service.chain_configs[
            "gnosis"
        ].chain_data.user_params.json

        template = update_template(
            service,
            configurations={
                "gnosis": {"rpc": "https://proxy.autonolas.tech/pearl/gnosis-rpc"}
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=True)

        chain_config = service.chain_configs["gnosis"]
        assert (
            chain_config.ledger_config.rpc
            == "https://proxy.autonolas.tech/pearl/gnosis-rpc"
        )
        assert chain_config.chain_data.user_params.json == original_user_params

    @pytest.mark.parametrize("partial_update", [True, False])
    def test_update_without_rpc_keeps_existing_rpc(
        self, tmp_path: Path, partial_update: bool
    ) -> None:
        """An update without rpc keeps the saved rpc rather than the package default."""
        service = _make_service(tmp_path)
        service.chain_configs["gnosis"].ledger_config.rpc = "https://saved.example"
        user_params = service.chain_configs["gnosis"].chain_data.user_params.json

        template = update_template(
            service,
            configurations={
                "gnosis": {**user_params, "staking_program_id": "updated_staking"}
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=partial_update)

        chain_config = service.chain_configs["gnosis"]
        assert chain_config.ledger_config.rpc == "https://saved.example"
        assert chain_config.chain_data.user_params.staking_program_id == (
            "updated_staking"
        )

    @pytest.mark.parametrize("rpc", [None, ""])
    def test_update_with_empty_rpc_keeps_existing_rpc(
        self, tmp_path: Path, rpc: t.Optional[str]
    ) -> None:
        """An empty or null rpc does not replace the saved rpc."""
        service = _make_service(tmp_path)
        service.chain_configs["gnosis"].ledger_config.rpc = "https://saved.example"

        template = update_template(service, configurations={"gnosis": {"rpc": rpc}})

        with patch_update_deps(service):
            service.update(template, partial_update=True)

        assert (
            service.chain_configs["gnosis"].ledger_config.rpc == "https://saved.example"
        )

    def test_update_new_chain_uses_template_rpc(self, tmp_path: Path) -> None:
        """update() gives a new chain the template's rpc."""
        service = _make_service(tmp_path)

        template = update_template(
            service,
            configurations={
                "base": {
                    "rpc": "https://proxy.autonolas.tech/pearl/base-rpc",
                    "staking_program_id": "no_staking",
                    "nft": "bafybeinewnft",
                    "agent_id": 25,
                    "cost_of_bond": 1000,
                    "fund_requirements": {ZERO_ADDRESS: {"agent": 100, "safe": 500}},
                }
            },
        )

        with patch_update_deps(service):
            service.update(template)

        assert (
            service.chain_configs["base"].ledger_config.rpc
            == "https://proxy.autonolas.tech/pearl/base-rpc"
        )


# ---------------------------------------------------------------------------
# tests for the spelling of saved token addresses
# ---------------------------------------------------------------------------


class TestSavedTokenSpelling:
    """Token addresses are corrected in memory, and in the file on the next save."""

    CHECKSUM = USDC[Chain.GNOSIS]
    SAVED = "0x" + CHECKSUM[2:].swapcase()
    REQUIREMENTS = {
        ZERO_ADDRESS: {"agent": 1, "safe": 2},
        SAVED: {"agent": 3, "safe": 4},
    }

    @staticmethod
    def _config(service_dir: Path) -> t.Dict[str, t.Any]:
        return json.loads((service_dir / "config.json").read_text(encoding="utf-8"))

    @staticmethod
    def _tokens(config: t.Dict[str, t.Any]) -> t.Dict[str, t.Any]:
        return config["chain_configs"]["gnosis"]["chain_data"]["user_params"][
            "fund_requirements"
        ]

    def _service_dir(self, tmp_path: Path) -> Path:
        """A service directory whose saved file has the wrong spelling."""
        service_dir = tmp_path / "sc-test"
        service_dir.mkdir()
        _write_service_config(service_dir)
        config = self._config(service_dir)
        self._tokens(config).update(self.REQUIREMENTS)
        (service_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
        return service_dir

    def _assert_corrected(self, service: Service) -> None:
        requirements = service.chain_configs[
            "gnosis"
        ].chain_data.user_params.fund_requirements
        assert {k: (v.agent, v.safe) for k, v in requirements.items()} == {
            ZERO_ADDRESS: (1, 2),
            self.CHECKSUM: (3, 4),
        }

    def test_load_leaves_the_file_untouched(self, tmp_path: Path) -> None:
        """Every load corrects the spelling in memory only."""
        service_dir = self._service_dir(tmp_path)
        before = (service_dir / "config.json").read_bytes()

        for _ in range(2):
            self._assert_corrected(Service.load(path=service_dir))

        assert (service_dir / "config.json").read_bytes() == before

    def test_save_corrects_the_file_and_keeps_its_version(self, tmp_path: Path) -> None:
        """The first save after a load writes the checksum spelling."""
        service_dir = self._service_dir(tmp_path)
        version = self._config(service_dir)["version"]

        Service.load(path=service_dir).store()

        saved = self._config(service_dir)
        assert set(self._tokens(saved)) == {ZERO_ADDRESS, self.CHECKSUM}
        assert saved["version"] == version

    @pytest.mark.parametrize("partial_update", [True, False])
    def test_update_corrects_the_template(
        self, tmp_path: Path, partial_update: bool
    ) -> None:
        """A full and a partial update both correct the template's spelling."""
        service = _make_service(tmp_path)
        template = update_template(
            service,
            configurations={
                "gnosis": {
                    "rpc": "https://rpc.gnosis.io",
                    "staking_program_id": "no_staking",
                    "nft": "bafybeinft",
                    "agent_id": 25,
                    "cost_of_bond": 1000,
                    "fund_requirements": self.REQUIREMENTS,
                }
            },
        )

        with patch_update_deps(service):
            service.update(template, partial_update=partial_update)

        self._assert_corrected(service)

    def test_create_corrects_the_template(
        self, tmp_path: Path, mock_ipfs_download: t.Any
    ) -> None:
        """A new service is saved with the checksum spelling."""
        service = Service.new(
            agent_addresses=[_AGENT_ADDR],
            service_template={
                "name": "Test",
                "hash": _HASH,
                "description": "desc",
                "home_chain": "gnosis",
                "env_variables": {},
                "agent_release": {
                    "is_aea": True,
                    "repository": {
                        "owner": "valory-xyz",
                        "name": "trader",
                        "version": "v0.0.1",
                    },
                },
                "configurations": {
                    "gnosis": {
                        "rpc": "https://rpc.gnosis.io",
                        "staking_program_id": "no_staking",
                        "nft": "bafybeinft",
                        "agent_id": 25,
                        "cost_of_bond": 1000,
                        "fund_requirements": self.REQUIREMENTS,
                    }
                },
            },
            storage=tmp_path,
            check_env=False,
        )

        self._assert_corrected(service)
        assert set(self._tokens(self._config(service.path))) == {
            ZERO_ADDRESS,
            self.CHECKSUM,
        }


# ---------------------------------------------------------------------------
# tests for Service.update_user_params_from_template
# ---------------------------------------------------------------------------


class TestUpdateUserParamsFromTemplate:
    """Tests for Service.update_user_params_from_template()."""

    def test_updates_rpc_and_user_params(self, tmp_path: Path) -> None:
        """update_user_params_from_template() updates rpc and user_params for each chain."""
        service = _make_service(tmp_path)
        original_rpc = service.chain_configs["gnosis"].ledger_config.rpc

        template: t.Dict[str, t.Any] = {
            "configurations": {
                "gnosis": {
                    "rpc": "https://new-rpc.gnosis.io",
                    "staking_program_id": "updated_staking",
                    "nft": "bafybeinewnft",
                    "agent_id": 99,
                    "cost_of_bond": 9999,
                    "fund_requirements": {ZERO_ADDRESS: {"agent": 1, "safe": 2}},
                }
            }
        }

        service.update_user_params_from_template(template)

        assert (
            service.chain_configs["gnosis"].ledger_config.rpc
            == "https://new-rpc.gnosis.io"
        )
        assert service.chain_configs["gnosis"].ledger_config.rpc != original_rpc
        assert (
            service.chain_configs["gnosis"].chain_data.user_params.staking_program_id
            == "updated_staking"
        )


# ---------------------------------------------------------------------------
# tests for Service.consume_env_variables
# ---------------------------------------------------------------------------


class TestConsumeEnvVariables:
    """Tests for Service.consume_env_variables()."""

    @pytest.fixture(autouse=True)
    def _restore_environ(self) -> t.Iterator[None]:
        """Undo every variable consume_env_variables() sets, the release tag included."""
        with patch.dict(os.environ):
            yield

    def test_sets_env_variables_from_service(self, tmp_path: Path) -> None:
        """consume_env_variables() sets each env_variable into os.environ."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "MY_TEST_VAR_UNIT2": {
                "value": "hello_world",
                "provision_type": "fixed",
                "name": "MY_TEST_VAR_UNIT2",
                "description": "test",
            }
        }

        service.consume_env_variables()

        try:
            assert os.environ["MY_TEST_VAR_UNIT2"] == "hello_world"
        finally:
            del os.environ["MY_TEST_VAR_UNIT2"]

    def test_converts_non_string_value_to_string(self, tmp_path: Path) -> None:
        """consume_env_variables() converts non-string values to strings."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "INT_VAR_UNIT2": {
                "value": 42,
                "provision_type": "fixed",
                "name": "INT_VAR_UNIT2",
                "description": "test",
            }
        }

        service.consume_env_variables()

        try:
            assert os.environ["INT_VAR_UNIT2"] == "42"
        finally:
            del os.environ["INT_VAR_UNIT2"]

    def test_missing_value_key_sets_empty_string(self, tmp_path: Path) -> None:
        """consume_env_variables() sets empty string when 'value' key is absent."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "EMPTY_VAR_UNIT2": {
                "provision_type": "computed",
                "name": "EMPTY_VAR_UNIT2",
                "description": "test",
            }
        }

        service.consume_env_variables()

        try:
            assert os.environ["EMPTY_VAR_UNIT2"] == ""
        finally:
            del os.environ["EMPTY_VAR_UNIT2"]


# ---------------------------------------------------------------------------
# tests for Service.update_env_variables_values
# ---------------------------------------------------------------------------


class TestUpdateEnvVariablesValues:
    """Tests for Service.update_env_variables_values()."""

    def _make_service_with_computed_var(self, tmp_path: Path) -> Service:
        """Return a Service with a COMPUTED env variable."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "COMPUTED_VAR": {
                "value": "oldval",
                "provision_type": ServiceEnvProvisionType.COMPUTED,
                "name": "COMPUTED_VAR",
                "description": "test",
            }
        }
        return service

    def test_updates_computed_var_with_different_value(self, tmp_path: Path) -> None:
        """update_env_variables_values() updates a COMPUTED variable with new value."""
        service = self._make_service_with_computed_var(tmp_path)

        service.update_env_variables_values({"COMPUTED_VAR": "newval"})

        assert service.env_variables["COMPUTED_VAR"]["value"] == "newval"

    def test_does_not_update_when_value_unchanged(self, tmp_path: Path) -> None:
        """update_env_variables_values() does not store when value is unchanged."""
        service = self._make_service_with_computed_var(tmp_path)

        with patch.object(service, "store") as mock_store:
            service.update_env_variables_values({"COMPUTED_VAR": "oldval"})

        mock_store.assert_not_called()

    def test_does_not_update_fixed_provision_type(self, tmp_path: Path) -> None:
        """update_env_variables_values() ignores FIXED variables."""
        service = _make_service(tmp_path)
        service.env_variables = {
            "FIXED_VAR": {
                "value": "fixedval",
                "provision_type": ServiceEnvProvisionType.FIXED,
                "name": "FIXED_VAR",
                "description": "test",
            }
        }

        with patch.object(service, "store") as mock_store:
            service.update_env_variables_values({"FIXED_VAR": "newval"})

        mock_store.assert_not_called()
        assert service.env_variables["FIXED_VAR"]["value"] == "fixedval"

    def test_raises_when_undefined_var_and_except_flag(self, tmp_path: Path) -> None:
        """update_env_variables_values() raises ValueError for undefined var when except_if_undefined=True."""
        service = _make_service(tmp_path)

        with pytest.raises(ValueError, match="not present on service configuration"):
            service.update_env_variables_values(
                {"NONEXISTENT_VAR": "value"}, except_if_undefined=True
            )

    def test_silent_when_undefined_var_and_no_except_flag(self, tmp_path: Path) -> None:
        """update_env_variables_values() is silent for undefined var when except_if_undefined=False."""
        service = _make_service(tmp_path)

        service.update_env_variables_values(
            {"NONEXISTENT_VAR": "value"}, except_if_undefined=False
        )
        # No exception raised


# ---------------------------------------------------------------------------
# tests for Service.get_balances (fallback and wrapped-token branches)
# ---------------------------------------------------------------------------


class TestServiceGetBalances:
    """Tests for Service.get_balances() wrapped-token and fallback branches."""

    def test_fallback_chain_uses_default_ledger_api(self, tmp_path: Path) -> None:
        """get_balances() uses get_default_ledger_api for chains not in chain_configs."""
        service = _make_service(tmp_path)

        # Override get_initial_funding_amounts to return a chain not in chain_configs
        service.chain_configs = {}  # Clear chain_configs
        mock_amounts = ChainAmounts(
            {"gnosis": {_AGENT_ADDR: {ZERO_ADDRESS: BigInt(0)}}}
        )

        mock_ledger_api = MagicMock()
        mock_ledger_api.api.eth.get_balance.return_value = 0

        with (
            patch.object(
                service, "get_initial_funding_amounts", return_value=mock_amounts
            ),
            patch(
                "operate.services.service.get_default_ledger_api",
                return_value=mock_ledger_api,
            ) as mock_default_api,
            patch("operate.services.service.get_asset_balance", return_value=0),
            patch(
                "operate.services.service.WRAPPED_NATIVE_ASSET",
                {Chain.GNOSIS: "0x" + "e" * 40},
            ),
        ):
            service.get_balances(unify_wrapped_native_tokens=False)

        mock_default_api.assert_called_once()

    def test_wrapped_token_zero_address_initialized_and_deleted(
        self, tmp_path: Path
    ) -> None:
        """get_balances() initializes ZERO_ADDRESS to 0 and deletes wrapped asset."""
        wrapped_asset = "0x" + "e" * 40
        service = _make_service(tmp_path)

        mock_amounts = ChainAmounts(
            {"gnosis": {_AGENT_ADDR: {wrapped_asset: BigInt(500)}}}
        )

        mock_ledger_api = MagicMock()

        with (
            patch.object(
                service, "get_initial_funding_amounts", return_value=mock_amounts
            ),
            patch(
                "operate.services.service.make_chain_ledger_api",
                return_value=mock_ledger_api,
            ),
            patch("operate.services.service.get_asset_balance", return_value=500),
            patch(
                "operate.services.service.WRAPPED_NATIVE_ASSET",
                {Chain.GNOSIS: wrapped_asset},
            ),
        ):
            result = service.get_balances(unify_wrapped_native_tokens=True)

        # wrapped_asset should be removed, ZERO_ADDRESS should have 500 (0 + 500)
        gnosis_assets = result["gnosis"][_AGENT_ADDR]
        assert wrapped_asset not in gnosis_assets
        assert ZERO_ADDRESS in gnosis_assets
        assert gnosis_assets[ZERO_ADDRESS] == 500

    def test_wrapped_token_combined_when_both_present(self, tmp_path: Path) -> None:
        """get_balances() adds wrapped asset to ZERO_ADDRESS when both present."""
        wrapped_asset = "0x" + "e" * 40
        service = _make_service(tmp_path)

        # Both ZERO_ADDRESS and wrapped_asset in initial amounts
        mock_amounts = ChainAmounts(
            {
                "gnosis": {
                    _AGENT_ADDR: {ZERO_ADDRESS: BigInt(100), wrapped_asset: BigInt(200)}
                }
            }
        )

        mock_ledger_api = MagicMock()

        with (
            patch.object(
                service, "get_initial_funding_amounts", return_value=mock_amounts
            ),
            patch(
                "operate.services.service.make_chain_ledger_api",
                return_value=mock_ledger_api,
            ),
            patch(
                "operate.services.service.get_asset_balance",
                side_effect=[100, 200],  # First call returns native, second wrapped
            ),
            patch(
                "operate.services.service.WRAPPED_NATIVE_ASSET",
                {Chain.GNOSIS: wrapped_asset},
            ),
        ):
            result = service.get_balances(unify_wrapped_native_tokens=True)

        gnosis_assets = result["gnosis"][_AGENT_ADDR]
        assert wrapped_asset not in gnosis_assets
        # 100 (ZERO_ADDRESS) + 200 (wrapped) = 300
        assert gnosis_assets[ZERO_ADDRESS] == 300


# ---------------------------------------------------------------------------
# tests for Service.get_funding_requests
# ---------------------------------------------------------------------------


class TestServiceGetFundingRequests:
    """Tests for Service.get_funding_requests()."""

    def test_returns_empty_when_not_deployed(self, tmp_path: Path) -> None:
        """get_funding_requests() returns empty ChainAmounts when not DEPLOYED."""
        service = _make_service(tmp_path)

        with patch.object(
            type(service),
            "deployment",
            new_callable=lambda: property(
                lambda self: MagicMock(status=DeploymentStatus.BUILT)
            ),
        ):
            result = service.get_funding_requests()

        assert result == {}

    def test_http_exception_returns_empty(self, tmp_path: Path) -> None:
        """get_funding_requests() returns empty ChainAmounts on HTTP exception."""
        service = _make_service(tmp_path)

        mock_deployment = MagicMock()
        mock_deployment.status = DeploymentStatus.DEPLOYED

        with (
            patch.object(
                type(service),
                "deployment",
                new_callable=lambda: property(lambda self: mock_deployment),
            ),
            patch(
                "operate.services.service.requests.get",
                side_effect=ConnectionError("timeout"),
            ),
        ):
            result = service.get_funding_requests()

        assert result == {}

    def test_http_success_populates_funding_requests(self, tmp_path: Path) -> None:
        """get_funding_requests() parses HTTP response into ChainAmounts."""
        service = _make_service(tmp_path)
        service.chain_configs["gnosis"].chain_data.multisig = _MULTISIG_ADDR

        mock_deployment = MagicMock()
        mock_deployment.status = DeploymentStatus.DEPLOYED

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "gnosis": {_AGENT_ADDR: {ZERO_ADDRESS: {"deficit": "5000000000000000000"}}}
        }

        with (
            patch.object(
                type(service),
                "deployment",
                new_callable=lambda: property(lambda self: mock_deployment),
            ),
            patch("operate.services.service.requests.get", return_value=mock_resp),
        ):
            result = service.get_funding_requests()

        assert "gnosis" in result
        assert _AGENT_ADDR in result["gnosis"]
        assert ZERO_ADDRESS in result["gnosis"][_AGENT_ADDR]

    def test_unknown_chain_logs_warning_and_skips(self, tmp_path: Path) -> None:
        """get_funding_requests() logs a warning and skips unknown chains."""
        service = _make_service(tmp_path)

        mock_deployment = MagicMock()
        mock_deployment.status = DeploymentStatus.DEPLOYED

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "ethereum": {_AGENT_ADDR: {ZERO_ADDRESS: {"deficit": "1000"}}}
        }

        with (
            patch("operate.services.service.logger") as mock_logger,
            patch.object(
                type(service),
                "deployment",
                new_callable=lambda: property(lambda self: mock_deployment),
            ),
            patch("operate.services.service.requests.get", return_value=mock_resp),
        ):
            result = service.get_funding_requests()

        # No exception raised — unknown chain is skipped gracefully
        assert result == {}
        # Warning should mention the unknown chain name
        warning_calls = str(mock_logger.warning.call_args_list)
        assert "ethereum" in warning_calls

    def test_unknown_address_raises_value_error(self, tmp_path: Path) -> None:
        """get_funding_requests() raises ValueError for unknown address in response."""
        service = _make_service(tmp_path)
        unknown_addr = "0x" + "f" * 40

        mock_deployment = MagicMock()
        mock_deployment.status = DeploymentStatus.DEPLOYED

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "gnosis": {unknown_addr: {ZERO_ADDRESS: {"deficit": "1000"}}}
        }

        with (
            patch.object(
                type(service),
                "deployment",
                new_callable=lambda: property(lambda self: mock_deployment),
            ),
            patch("operate.services.service.requests.get", return_value=mock_resp),
        ):
            with pytest.raises(ValueError, match="unknown address"):
                service.get_funding_requests()

    def test_invalid_deficit_logs_warning_and_sets_zero(self, tmp_path: Path) -> None:
        """get_funding_requests() sets deficit to 0 and logs warning on invalid value."""
        service = _make_service(tmp_path)
        service.chain_configs["gnosis"].chain_data.multisig = _MULTISIG_ADDR

        mock_deployment = MagicMock()
        mock_deployment.status = DeploymentStatus.DEPLOYED

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "gnosis": {_AGENT_ADDR: {ZERO_ADDRESS: {"deficit": "NOT_A_NUMBER"}}}
        }

        with (
            patch.object(
                type(service),
                "deployment",
                new_callable=lambda: property(lambda self: mock_deployment),
            ),
            patch("operate.services.service.requests.get", return_value=mock_resp),
            patch("operate.services.service.logger") as mock_logger,
        ):
            result = service.get_funding_requests()

        # Should not raise; deficit set to 0
        assert result["gnosis"][_AGENT_ADDR][ZERO_ADDRESS] == 0
        # Warning should have been logged for the invalid deficit value
        mock_logger.warning.assert_called_once()


# ---------------------------------------------------------------------------
# tests for holding user env values for redaction
# ---------------------------------------------------------------------------

_USER_ENV = {
    "GENAI_API_KEY": {
        "name": "GenAI key",
        "description": "",
        "value": "fake-genai-0002",
        "provision_type": "user",
    }
}


@pytest.mark.usefixtures("fresh_redaction_registry")
class TestUserEnvValuesHeld:
    """Service holds its user env values for redaction whenever it learns them."""

    @staticmethod
    def _held() -> bool:
        return redaction.redact("v fake-genai-0002") == (
            "v [REDACTED:env:GENAI_API_KEY]"
        )

    def test_load_holds_user_env_values(self, tmp_path: Path) -> None:
        """A stored service's user env values are held once it is loaded."""
        _make_service(tmp_path, env_variables=_USER_ENV)
        assert self._held()

    def test_new_holds_user_env_values(self, tmp_path: Path) -> None:
        """A newly created service's user env values are held."""
        built = MagicMock(spec=Service)
        built.env_variables = _USER_ENV
        built.register_user_env_values.side_effect = lambda: (
            Service.register_user_env_values(built)
        )
        with patch.object(Service, "_new_in", return_value=built):
            Service.new(
                agent_addresses=[],
                service_template=MagicMock(),
                storage=tmp_path,
            )
        assert self._held()

    @pytest.mark.parametrize("partial_update", [True, False])
    def test_update_holds_new_user_env_values(
        self, tmp_path: Path, partial_update: bool
    ) -> None:
        """User env values a service gets in a partial or full update are held."""
        service = _make_service(tmp_path)
        assert not self._held()
        with patch_update_deps(service):
            service.update(
                update_template(service, env_variables=_USER_ENV),
                partial_update=partial_update,
            )
        assert self._held()
