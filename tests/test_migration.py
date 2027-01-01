# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025 Valory AG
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

"""Tests for operate.migration module."""

import errno
import json
import logging
import shutil
import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from operate.constants import PEARL_STORE_JSON
from operate.exceptions import PackageCidMismatchError
from operate.keys import KeysManager
from operate.migration import DEFAULT_TRADER_ENV_VARS, MigrationManager
from operate.operate_types import Chain, LedgerType, PEARL_STORE_VERSION
from operate.services.service import SERVICE_CONFIG_PREFIX, SERVICE_CONFIG_VERSION

from tests.stored_files import full_disk
from tests.test_service_package_download import OTHER_CID, _serve_fixture

RETIRED_GNOSIS_RPC = "https://rpc-gate.autonolas.tech/gnosis-rpc/"
CUSTOM_RPC = "https://my-node.example.org/gnosis"
GNOSIS_DEFAULT_RPC = "https://default.example.org/gnosis-rpc"
BASE_DEFAULT_RPC = "https://default.example.org/base-rpc"
OPTIMISM_DEFAULT_RPC = "https://default.example.org/optimism-rpc"


@pytest.fixture
def default_rpcs(monkeypatch: pytest.MonkeyPatch) -> t.Dict[Chain, str]:
    """Pin the default RPCs, which the environment can override."""
    rpcs = {
        Chain.GNOSIS: GNOSIS_DEFAULT_RPC,
        Chain.BASE: BASE_DEFAULT_RPC,
        Chain.OPTIMISM: OPTIMISM_DEFAULT_RPC,
    }
    monkeypatch.setattr("operate.ledger.DEFAULT_RPCS", rpcs)
    return rpcs


def _write_service_with_rpcs(
    tmp_path: Path, rpcs: t.Dict[str, str], name: str = "Test Service"
) -> Path:
    """Write a service config whose chains save the given RPCs; return its dir."""
    service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}rpc"
    service_dir.mkdir()
    config_data = {
        "name": name,
        "version": SERVICE_CONFIG_VERSION,
        "service_config_id": service_dir.name,
        "chain_configs": {
            chain: {"ledger_config": {"rpc": rpc, "chain": chain}}
            for chain, rpc in rpcs.items()
        },
    }
    (service_dir / "config.json").write_text(json.dumps(config_data), encoding="utf-8")
    return service_dir


def _saved_rpcs(service_dir: Path) -> t.Dict[str, str]:
    """Read each chain's saved RPC back from disk."""
    data = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
    return {
        chain: config["ledger_config"]["rpc"]
        for chain, config in data["chain_configs"].items()
    }


def _write_v7_service_with_rpc(tmp_path: Path, chain: str, rpc: str) -> Path:
    """Write a version-7 service config saving one chain's RPC, with its package dir."""
    service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}v7rpc"
    service_dir.mkdir()
    config_data = {
        "name": "Test Service",
        "version": 7,
        "hash": "bafybeiFakeHash",
        "package_path": "trader_pearl",
        "agent_addresses": [],
        "home_chain": chain,
        "chain_configs": {
            chain: {
                "ledger_config": {"rpc": rpc, "chain": chain},
                "chain_data": {"multisig": "0xm"},
            }
        },
        "env_variables": {},
    }
    (service_dir / "config.json").write_text(json.dumps(config_data), encoding="utf-8")
    (service_dir / "trader_pearl").mkdir()
    return service_dir


def _migrate_v7_service(manager: MigrationManager, service_dir: Path) -> bool:
    """Migrate a config from _write_v7_service_with_rpc without downloading its package."""
    with patch(
        "operate.migration.download_verified", return_value=service_dir / "trader_pearl"
    ):
        return manager._migrate_service(service_dir)  # pylint: disable=protected-access


def _assert_logs_host_not_url(log_method: t.Any) -> None:
    """Assert the log names the retired host but not the full RPC URL."""
    logged = str(log_method.call_args_list)
    assert "rpc-gate.autonolas.tech" in logged
    assert RETIRED_GNOSIS_RPC not in logged


def _assert_rpc_kept_without_write(tmp_path: Path, rpc: str) -> None:
    """Assert a Gnosis RPC survives migration and config.json is not rewritten."""
    manager = MigrationManager(home=tmp_path, logger=MagicMock())
    service_dir = _write_service_with_rpcs(tmp_path, {"gnosis": rpc})
    config_file = service_dir / "config.json"
    before = config_file.read_text(encoding="utf-8")

    with patch("operate.migration.replace_file_text") as write:
        manager._migrate_service(service_dir)  # pylint: disable=protected-access

    write.assert_not_called()
    assert config_file.read_text(encoding="utf-8") == before


@pytest.mark.usefixtures("default_rpcs")
class TestMigrateServiceRetiredRpc:
    """Tests for the retired-RPC step of MigrationManager._migrate_service."""

    def test_migrate_service_replaces_retired_rpc(self, tmp_path: Path) -> None:
        """Test a Gnosis RPC on the retired host is replaced by the Gnosis default."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(tmp_path, {"gnosis": RETIRED_GNOSIS_RPC})

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        assert _saved_rpcs(service_dir) == {"gnosis": GNOSIS_DEFAULT_RPC}
        _assert_logs_host_not_url(manager.logger.info)

    def test_migrate_service_replaces_retired_rpc_at_current_version(
        self, tmp_path: Path
    ) -> None:
        """Test the step runs on a current-version config and keeps its version."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(tmp_path, {"gnosis": RETIRED_GNOSIS_RPC})

        result = manager._migrate_service(  # pylint: disable=protected-access
            service_dir
        )

        assert result is False
        data = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        assert data["version"] == SERVICE_CONFIG_VERSION
        assert _saved_rpcs(service_dir) == {"gnosis": GNOSIS_DEFAULT_RPC}

    def test_migrate_service_replaces_retired_rpc_for_trader(
        self, tmp_path: Path
    ) -> None:
        """Test a trader gets both the RPC rewrite and its missing env vars."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(
            tmp_path, {"gnosis": RETIRED_GNOSIS_RPC}, name="Trader Agent"
        )

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        assert _saved_rpcs(service_dir) == {"gnosis": GNOSIS_DEFAULT_RPC}
        data = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        assert data["env_variables"] == DEFAULT_TRADER_ENV_VARS

    def test_migrate_service_keeps_default_rpc(self, tmp_path: Path) -> None:
        """Test the default RPC is kept and the file not rewritten."""
        _assert_rpc_kept_without_write(tmp_path, GNOSIS_DEFAULT_RPC)

    def test_migrate_service_keeps_custom_rpc(self, tmp_path: Path) -> None:
        """Test a user's own RPC on another host is kept and the file not rewritten."""
        _assert_rpc_kept_without_write(tmp_path, CUSTOM_RPC)

    def test_migrate_service_replaces_only_retired_chains(self, tmp_path: Path) -> None:
        """Test only the chains on the retired host are replaced."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(
            tmp_path,
            {
                "gnosis": RETIRED_GNOSIS_RPC,
                "base": "https://rpc-gate.autonolas.tech/base-rpc",
                "optimism": CUSTOM_RPC,
            },
        )

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        assert _saved_rpcs(service_dir) == {
            "gnosis": GNOSIS_DEFAULT_RPC,
            "base": BASE_DEFAULT_RPC,
            "optimism": CUSTOM_RPC,
        }

    def test_migrate_service_retired_rpc_idempotent(self, tmp_path: Path) -> None:
        """Test a second start after the rewrite changes nothing."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(tmp_path, {"gnosis": RETIRED_GNOSIS_RPC})
        manager._migrate_service(service_dir)  # pylint: disable=protected-access
        after_first = (service_dir / "config.json").read_text(encoding="utf-8")

        with patch("operate.migration.json.dump") as dump:
            manager._migrate_service(service_dir)  # pylint: disable=protected-access

        dump.assert_not_called()
        assert (service_dir / "config.json").read_text(encoding="utf-8") == after_first

    def test_migrate_service_skips_when_default_is_retired(
        self, tmp_path: Path, default_rpcs: t.Dict[Chain, str]
    ) -> None:
        """Test a default RPC that is itself on a retired host is not written, and is logged."""
        default_rpcs[Chain.GNOSIS] = "https://rpc-gate.autonolas.tech/other/"
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(tmp_path, {"gnosis": RETIRED_GNOSIS_RPC})

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        assert _saved_rpcs(service_dir) == {"gnosis": RETIRED_GNOSIS_RPC}
        _assert_logs_host_not_url(manager.logger.error)

    def test_migrate_service_skips_unknown_chain(self, tmp_path: Path) -> None:
        """Test a chain key with no known chain keeps its RPC and does not stop the others."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(
            tmp_path, {"optimistic": RETIRED_GNOSIS_RPC, "gnosis": RETIRED_GNOSIS_RPC}
        )

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        assert _saved_rpcs(service_dir) == {
            "optimistic": RETIRED_GNOSIS_RPC,
            "gnosis": GNOSIS_DEFAULT_RPC,
        }
        _assert_logs_host_not_url(manager.logger.error)

    def test_migrate_service_replaces_retired_rpc_with_version_upgrade(
        self, tmp_path: Path
    ) -> None:
        """Test an older config gets the rewrite and still runs its older-version steps."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_v7_service_with_rpc(tmp_path, "gnosis", RETIRED_GNOSIS_RPC)

        result = _migrate_v7_service(manager, service_dir)

        assert result is True
        data = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        assert data["version"] == SERVICE_CONFIG_VERSION
        assert data["chain_configs"]["gnosis"]["chain_data"]["multisig"] != "0xm"
        assert data["chain_configs"]["gnosis"]["ledger_config"]["rpc"] == (
            GNOSIS_DEFAULT_RPC
        )

    def test_migrate_service_skips_chain_without_default_rpc(
        self, tmp_path: Path
    ) -> None:
        """Test a known chain with no default RPC keeps its RPC and does not stop the others."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_service_with_rpcs(
            tmp_path, {"mode": RETIRED_GNOSIS_RPC, "gnosis": RETIRED_GNOSIS_RPC}
        )

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        assert _saved_rpcs(service_dir) == {
            "mode": RETIRED_GNOSIS_RPC,
            "gnosis": GNOSIS_DEFAULT_RPC,
        }
        _assert_logs_host_not_url(manager.logger.error)

    def test_migrate_service_replaces_retired_rpc_on_chain_renamed_by_upgrade(
        self, tmp_path: Path
    ) -> None:
        """Test a chain an older-version step renames gets its retired RPC replaced in one start."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = _write_v7_service_with_rpc(
            tmp_path, "optimistic", "https://rpc-gate.autonolas.tech/optimism-rpc/"
        )

        _migrate_v7_service(manager, service_dir)

        assert _saved_rpcs(service_dir) == {"optimism": OPTIMISM_DEFAULT_RPC}
        manager.logger.error.assert_not_called()  # type: ignore[attr-defined]


class TestMigrateWallets:
    """Tests for MigrationManager.migrate_wallets."""

    def test_migrate_wallets_skips_when_wallet_class_is_none(
        self, tmp_path: Path
    ) -> None:
        """Test that migrate_wallets skips ledger types without a wallet class."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.path = tmp_path

        # Patch LEDGER_TYPE_TO_WALLET_CLASS to be empty so wallet_class is None
        with patch("operate.migration.LEDGER_TYPE_TO_WALLET_CLASS", {}):
            manager.migrate_wallets(mock_wallet_manager)

        info_calls = str(manager.logger.info.call_args_list)  # type: ignore[attr-defined]
        assert "has been migrated" not in info_calls

    def test_migrate_wallets_logs_info_on_successful_migration(
        self, tmp_path: Path
    ) -> None:
        """Test that migrate_wallets logs info when a wallet migration succeeds."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        mock_wallet_class = MagicMock()
        mock_wallet_class.migrate_format.return_value = True

        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = True
        mock_wallet_manager.path = tmp_path

        with patch(
            "operate.migration.LEDGER_TYPE_TO_WALLET_CLASS",
            {LedgerType.ETHEREUM: mock_wallet_class},
        ):
            manager.migrate_wallets(mock_wallet_manager)

        info_calls = str(manager.logger.info.call_args_list)  # type: ignore[attr-defined]
        assert "has been migrated" in info_calls

    def test_migrate_wallets_skips_nonexistent_ledger(self, tmp_path: Path) -> None:
        """Test that migrate_wallets skips ledger types that do not exist in wallet_manager."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        mock_wallet_manager = MagicMock()
        mock_wallet_manager.exists.return_value = False  # No ledger type exists

        manager.migrate_wallets(mock_wallet_manager)

        info_calls = str(manager.logger.info.call_args_list)  # type: ignore[attr-defined]
        assert "has been migrated" not in info_calls


class TestMigrateService:
    """Tests for MigrationManager._migrate_service."""

    def test_migrate_service_not_a_directory_returns_false(
        self, tmp_path: Path
    ) -> None:
        """Test _migrate_service returns False when path is not a directory."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        # Create a file (not a directory)
        not_a_dir = tmp_path / "not_a_dir.txt"
        not_a_dir.write_text("content", encoding="utf-8")

        result = manager._migrate_service(not_a_dir)  # pylint: disable=protected-access

        assert result is False
        manager.logger.warning.assert_called()  # type: ignore[attr-defined]
        warning_str = str(manager.logger.warning.call_args)  # type: ignore[attr-defined]
        assert "not a directory" in warning_str.lower()

    def test_migrate_service_invalid_prefix_returns_false(self, tmp_path: Path) -> None:
        """Test _migrate_service returns False when path has an invalid prefix."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        # Create a directory with invalid prefix
        invalid_dir = tmp_path / "invalid_prefix_dir"
        invalid_dir.mkdir()

        result = manager._migrate_service(
            invalid_dir
        )  # pylint: disable=protected-access

        assert result is False
        manager.logger.warning.assert_called()  # type: ignore[attr-defined]
        warning_str = str(manager.logger.warning.call_args)  # type: ignore[attr-defined]
        assert "valid service config" in warning_str.lower()

    def test_migrate_service_newer_version_raises_runtime_error(
        self, tmp_path: Path
    ) -> None:
        """Test _migrate_service raises RuntimeError for service configs with newer version."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}test"
        service_dir.mkdir()

        config_data = {
            "name": "test_service",
            "version": SERVICE_CONFIG_VERSION + 1,
        }
        (service_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )

        with pytest.raises(RuntimeError, match="newer version"):
            manager._migrate_service(service_dir)  # pylint: disable=protected-access

    def test_migrate_service_trader_adds_missing_env_vars(self, tmp_path: Path) -> None:
        """Test _migrate_service adds missing env vars for trader services."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}trader"
        service_dir.mkdir()

        config_data = {
            "name": "Trader Agent",
            "version": SERVICE_CONFIG_VERSION,  # Already current
            "env_variables": {},  # Missing env vars
        }
        config_file = service_dir / "config.json"
        config_file.write_text(json.dumps(config_data), encoding="utf-8")

        result = manager._migrate_service(
            service_dir
        )  # pylint: disable=protected-access

        # Already at current version, so returns False after adding env vars
        assert result is False

        # Env vars should have been written to disk
        updated = json.loads(config_file.read_text(encoding="utf-8"))
        assert "GNOSIS_LEDGER_RPC" in updated["env_variables"]
        assert "USE_MECH_MARKETPLACE" in updated["env_variables"]
        assert "MECH_REQUEST_PRICE" not in updated["env_variables"]

    def test_migrate_service_trader_does_not_overwrite_existing_env_vars(
        self, tmp_path: Path
    ) -> None:
        """Test _migrate_service does not overwrite existing env vars for trader services."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}trader2"
        service_dir.mkdir()

        existing_rpc = "https://my-custom-rpc.example.com"
        config_data = {
            "name": "Trader Pearl",
            "version": SERVICE_CONFIG_VERSION,
            "env_variables": {
                "GNOSIS_LEDGER_RPC": {
                    "name": "Gnosis RPC",
                    "description": "",
                    "value": existing_rpc,
                    "provision_type": "computed",
                }
            },
        }
        config_file = service_dir / "config.json"
        config_file.write_text(json.dumps(config_data), encoding="utf-8")

        manager._migrate_service(service_dir)  # pylint: disable=protected-access

        updated = json.loads(config_file.read_text(encoding="utf-8"))
        # Existing value should not be overwritten
        assert updated["env_variables"]["GNOSIS_LEDGER_RPC"]["value"] == existing_rpc


class TestMigrateServices:
    """Tests for MigrationManager.migrate_services."""

    def test_migrate_services_multiple_bafybei_raises_runtime_error(
        self, tmp_path: Path
    ) -> None:
        """Test migrate_services raises RuntimeError when multiple bafybei folders exist."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        services_dir = tmp_path / "services"
        services_dir.mkdir()

        # Create two bafybei folders
        (services_dir / "bafybei123abc").mkdir()
        (services_dir / "bafybei456def").mkdir()

        mock_service_manager = MagicMock()
        mock_service_manager.path = services_dir

        with pytest.raises(RuntimeError, match="bafybei"):
            manager.migrate_services(mock_service_manager)

    def test_one_failed_service_does_not_stop_the_others(self, tmp_path: Path) -> None:
        """The failure is logged with its folder, and the next one is migrated."""
        folders = [tmp_path / "sc-1", tmp_path / "sc-2"]
        for folder in folders:
            folder.mkdir()
        logger = MagicMock()
        manager = MigrationManager(home=tmp_path, logger=logger)
        with patch.object(
            manager, "_migrate_service", side_effect=[ValueError("bad config"), True]
        ) as migrate:
            manager.migrate_services(MagicMock(path=tmp_path))

        failed, migrated = (call.args[0] for call in migrate.call_args_list)
        assert {failed, migrated} == set(folders)
        (error,) = (call.args[0] for call in logger.error.call_args_list)
        assert f"Failed to migrate service: {failed.name}." in error
        assert "bad config" in error
        logger.info.assert_any_call(f"Folder {migrated} has been migrated.")


class TestMigratePearlStore:
    """Tests for MigrationManager.migrate_pearl_store."""

    def test_migrate_pearl_store_missing_file_is_noop(self, tmp_path: Path) -> None:
        """migrate_pearl_store does nothing when pearl_store.json is missing."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        manager.migrate_pearl_store()

        assert not (tmp_path / PEARL_STORE_JSON).exists()

    def test_migrate_pearl_store_private_helper_missing_file_returns_false(
        self, tmp_path: Path
    ) -> None:
        """_migrate_pearl_store returns False when the target file is missing."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        migrated = manager._migrate_pearl_store(  # pylint: disable=protected-access
            tmp_path / PEARL_STORE_JSON
        )

        assert migrated is False

    def test_migrate_pearl_store_rewrites_legacy_flat_file(
        self, tmp_path: Path
    ) -> None:
        """migrate_pearl_store rewrites legacy flat PearlStore files."""
        legacy_data = {"foo": "bar", "path": {"inner": 123}}
        store_path = tmp_path / PEARL_STORE_JSON
        store_path.write_text(json.dumps(legacy_data), encoding="utf-8")
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        manager.migrate_pearl_store()

        assert json.loads(store_path.read_text(encoding="utf-8")) == {
            "version": PEARL_STORE_VERSION,
            "data": legacy_data,
        }

    def test_migrate_pearl_store_leaves_current_wrapped_file_unchanged(
        self, tmp_path: Path
    ) -> None:
        """migrate_pearl_store leaves current wrapped PearlStore files unchanged."""
        wrapped_data = {"version": PEARL_STORE_VERSION, "data": {"foo": "bar"}}
        store_path = tmp_path / PEARL_STORE_JSON
        original_content = json.dumps(wrapped_data)
        store_path.write_text(original_content, encoding="utf-8")
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        manager.migrate_pearl_store()

        assert store_path.read_text(encoding="utf-8") == original_content

    def test_migrate_pearl_store_newer_version_raises(self, tmp_path: Path) -> None:
        """migrate_pearl_store raises for files created with a newer version."""
        store_path = tmp_path / PEARL_STORE_JSON
        store_path.write_text(
            json.dumps({"version": PEARL_STORE_VERSION + 1, "data": {}}),
            encoding="utf-8",
        )
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        with pytest.raises(RuntimeError, match="newer version"):
            manager.migrate_pearl_store()

    def test_migrate_pearl_store_non_dict_root_raises(self, tmp_path: Path) -> None:
        """migrate_pearl_store raises when the root JSON value is not an object."""
        store_path = tmp_path / PEARL_STORE_JSON
        store_path.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        with pytest.raises(RuntimeError, match="JSON object"):
            manager.migrate_pearl_store()

    def test_migrate_pearl_store_non_integer_version_raises(
        self, tmp_path: Path
    ) -> None:
        """migrate_pearl_store raises when the version field is not an integer."""
        store_path = tmp_path / PEARL_STORE_JSON
        store_path.write_text(
            json.dumps({"version": "1", "data": {}}),
            encoding="utf-8",
        )
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        with pytest.raises(RuntimeError, match="integer"):
            manager.migrate_pearl_store()


class TestMigrateQsConfigs:
    """Tests for MigrationManager.migrate_qs_configs."""

    def test_migrate_qs_configs_renames_optimistic_to_optimism(
        self, tmp_path: Path
    ) -> None:
        """Test migrate_qs_configs renames 'optimistic' to 'optimism' in rpc and principal_chain."""
        config_data = {
            "rpc": {"optimistic": "https://optimism-rpc.example.com"},
            "principal_chain": "optimistic",
            "other_key": "unchanged",
        }
        config_file = tmp_path / "test-quickstart-config.json"
        config_file.write_text(json.dumps(config_data), encoding="utf-8")

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_qs_configs()

        updated = json.loads(config_file.read_text(encoding="utf-8"))
        assert "optimism" in updated["rpc"]
        assert "optimistic" not in updated["rpc"]
        assert updated["principal_chain"] == "optimism"
        assert updated["other_key"] == "unchanged"

        manager.logger.info.assert_called()  # type: ignore[attr-defined]

    def test_migrate_qs_configs_no_migration_when_already_correct(
        self, tmp_path: Path
    ) -> None:
        """Test migrate_qs_configs does not modify file when no migration is needed."""
        config_data = {
            "rpc": {"optimism": "https://optimism-rpc.example.com"},
            "principal_chain": "optimism",
        }
        config_file = tmp_path / "service-quickstart-config.json"
        original_content = json.dumps(config_data)
        config_file.write_text(original_content, encoding="utf-8")

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_qs_configs()

        # File should be unchanged
        assert config_file.read_text(encoding="utf-8") == original_content

    def test_migrate_qs_configs_only_principal_chain(self, tmp_path: Path) -> None:
        """Test migrate_qs_configs handles case where only principal_chain needs renaming."""
        config_data = {
            "rpc": {"optimism": "https://rpc.example.com"},
            "principal_chain": "optimistic",
        }
        config_file = tmp_path / "myservice-quickstart-config.json"
        config_file.write_text(json.dumps(config_data), encoding="utf-8")

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_qs_configs()

        updated = json.loads(config_file.read_text(encoding="utf-8"))
        assert updated["principal_chain"] == "optimism"
        # rpc should be unchanged
        assert "optimism" in updated["rpc"]

    @pytest.mark.parametrize("content", ["", "[]", '{"rpc": null}'])
    def test_migrate_qs_configs_skips_a_damaged_one(
        self, tmp_path: Path, content: str
    ) -> None:
        """Pearl does not use quickstart configs, so a damaged one stays as it is."""
        config = tmp_path / "a-quickstart-config.json"
        config.write_text(content, encoding="utf-8")
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_qs_configs()
        assert config.read_text(encoding="utf-8") == content
        message = manager.logger.warning.call_args.args[0]  # type: ignore[attr-defined]
        assert "Skipped the quickstart config" in message

    def test_migrate_qs_configs_skips_one_that_cannot_be_opened(
        self, tmp_path: Path
    ) -> None:
        """A folder with the name of a config does not stop the start."""
        (tmp_path / "a-quickstart-config.json").mkdir()
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_qs_configs()
        message = manager.logger.warning.call_args.args[0]  # type: ignore[attr-defined]
        assert "Skipped the quickstart config" in message


class TestMigrateKeys:
    """Tests for MigrationManager.migrate_keys."""

    def test_migrate_keys_skips_bak_files(self, tmp_path: Path) -> None:
        """Test migrate_keys skips .bak files without processing them."""
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()

        # Create a .bak file
        bak_file = keys_dir / "0xaabbccddeeff00112233445566778899aabbccdd.bak"
        bak_file.write_text('{"ledger": "ethereum"}', encoding="utf-8")

        mock_keys_manager = MagicMock()
        mock_keys_manager.path = keys_dir
        mock_keys_manager.password = None

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_keys(mock_keys_manager)

        # .bak file should not be read for migration (no error logged)
        error_calls = str(manager.logger.error.call_args_list)  # type: ignore[attr-defined]
        assert "Failed to read key file" not in error_calls

    def test_migrate_keys_malformed_json_raises(self, tmp_path: Path) -> None:
        """Test migrate_keys raises on malformed JSON key file."""
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()

        # Valid Ethereum address as filename but invalid JSON content
        address = "0x" + "a" * 40
        invalid_key = keys_dir / address
        invalid_key.write_text("not valid json at all {{{", encoding="utf-8")

        mock_keys_manager = MagicMock()
        mock_keys_manager.path = keys_dir
        mock_keys_manager.password = None

        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        with pytest.raises(json.JSONDecodeError):
            manager.migrate_keys(mock_keys_manager)

        manager.logger.error.assert_called()  # type: ignore[attr-defined]
        logged = str(manager.logger.mock_calls)  # type: ignore[attr-defined]
        assert "not valid json at all" not in logged

    @pytest.mark.parametrize("ledger", ["ethereum", 0])
    def test_migrate_keys_keeps_the_key_when_the_disk_is_full(
        self, tmp_path: Path, ledger: t.Any
    ) -> None:
        """The key file is intact, since its backup is already deleted by then."""
        km = KeysManager(
            path=tmp_path, logger=MagicMock(spec=logging.Logger), password=None
        )
        address = km.create()
        key_file = tmp_path / address
        data = {**json.loads(key_file.read_text()), "ledger": ledger}
        key_file.write_text(json.dumps(data), encoding="utf-8")
        km.password = "testpassword123"  # nosec B105
        before = key_file.read_bytes()

        with (
            patch("operate.utils.write_private_file", full_disk),
            pytest.raises(OSError, match="No space left"),
        ):
            MigrationManager(home=tmp_path, logger=MagicMock()).migrate_keys(km)

        assert key_file.read_bytes() == before

    def test_migrate_keys_encrypts_unencrypted_key_when_password_set(
        self, tmp_path: Path
    ) -> None:
        """Test migrate_keys encrypts plain-text private keys when password is configured."""
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()

        password = "testpassword123"  # nosec B105
        km = KeysManager(
            path=keys_dir, logger=MagicMock(spec=logging.Logger), password=password
        )
        address = km.create()

        # Retrieve the raw (decrypted) private key
        crypto = km.get_crypto_instance(address)
        raw_private_key = crypto.private_key

        # Write unencrypted version of the key
        with open(keys_dir / address, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ledger": "ethereum",
                    "address": address,
                    "private_key": raw_private_key,
                },
                f,
            )

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_keys(km)

        # Key should now be encrypted (no longer starts with 0x)
        with open(keys_dir / address, "r", encoding="utf-8") as f:
            updated = json.load(f)

        assert not updated["private_key"].startswith(
            "0x"
        ), "Private key should be encrypted after migration"

    def test_migrate_keys_creates_backup_when_missing(self, tmp_path: Path) -> None:
        """Test migrate_keys creates a .bak file if one does not exist."""
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()

        km = KeysManager(
            path=keys_dir, logger=MagicMock(spec=logging.Logger), password=None
        )
        address = km.create()

        # Remove the .bak file
        bak = keys_dir / f"{address}.bak"
        if bak.exists():
            bak.unlink()

        assert not bak.exists()

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_keys(km)

        # .bak file should be re-created
        assert bak.exists()

    def test_migrate_keys_makes_the_backup_after_a_copy_that_stopped(
        self, tmp_path: Path
    ) -> None:
        """A copy that fails halfway leaves no backup, so the next sign in makes it."""
        km = KeysManager(
            path=tmp_path, logger=MagicMock(spec=logging.Logger), password=None
        )
        key_file = tmp_path / km.create()
        backup = key_file.with_suffix(".bak")
        backup.unlink()
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        def _half_copy(src: Path, dst: Path) -> None:
            dst.write_bytes(src.read_bytes()[:20])
            full_disk()

        with (
            patch("operate.migration.shutil.copyfile", _half_copy),
            pytest.raises(OSError, match="No space left"),
        ):
            manager.migrate_keys(km)
        assert list(tmp_path.iterdir()) == [key_file]

        manager.migrate_keys(km)
        assert backup.read_bytes() == key_file.read_bytes()


class TestMigrateServiceBafybei:
    """Tests for _migrate_service with bafybei-prefixed paths."""

    def test_migrate_service_bafybei_removes_deployment_dir_from_backup(
        self, tmp_path: Path
    ) -> None:
        """Test _migrate_service removes the deployment dir from bafybei backup (line 189)."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        bafybei_dir = tmp_path / "bafybeitest"
        bafybei_dir.mkdir()

        # The bafybei dir has a 'deployment' subdir
        deployment_dir = bafybei_dir / "deployment"
        deployment_dir.mkdir()

        # Provide a config.json at current version so migration returns False immediately
        config_data = {
            "name": "some_service",
            "version": SERVICE_CONFIG_VERSION,
            "env_variables": {},
        }
        (bafybei_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )

        result = manager._migrate_service(
            bafybei_dir
        )  # pylint: disable=protected-access

        assert result is False

        # A backup directory should have been created
        backups = list(tmp_path.glob("backup_*"))
        assert len(backups) == 1, "Exactly one backup should be created"

        # The backup should NOT contain the deployment subdir (it was removed)
        backup_deployment = backups[0] / "deployment"
        assert not backup_deployment.exists()

    def test_migrate_service_bafybei_unreadable_deployment_is_not_copied(
        self, tmp_path: Path
    ) -> None:
        """Only the service's own `deployment` folder is left out."""
        path = tmp_path / "bafybeitest"
        for file in ("deployment/agent", "package/deployment/keep"):
            (path / file).parent.mkdir(parents=True)
            (path / file).write_text("x")
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        with patch("operate.migration.shutil.rmtree", side_effect=PermissionError):
            manager._copy_legacy_service(path)  # pylint: disable=protected-access
        (backup,) = tmp_path.glob("backup_*")
        copied = [p.relative_to(backup) for p in backup.rglob("*") if p.is_file()]
        assert copied == [Path("package/deployment/keep")]

    def test_migrate_service_bafybei_incomplete_copy_that_stays_is_logged(
        self, tmp_path: Path
    ) -> None:
        """It looks like a good copy otherwise."""
        path = tmp_path / "bafybeitest"
        path.mkdir()
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        def _copytree(_: Path, target: Path, **__: t.Any) -> None:
            target.mkdir()
            raise shutil.Error([])

        with (
            patch("operate.migration.shutil.copytree", side_effect=_copytree),
            patch("operate.migration.shutil.rmtree"),
            pytest.raises(shutil.Error),
        ):
            manager._copy_legacy_service(path)  # pylint: disable=protected-access
        (left,) = tmp_path.glob("backup_*")
        manager.logger.error.assert_called_once_with(  # type: ignore[attr-defined]
            f"Could not delete the incomplete {left}."
        )

    @pytest.mark.parametrize("content", ["", '{"version": 99}'])
    def test_migrate_service_bafybei_unusable_config_is_not_copied(
        self, tmp_path: Path, content: str
    ) -> None:
        """A folder that cannot be upgraded would be copied again at every start."""
        service_dir = tmp_path / "bafybeitest"
        service_dir.mkdir()
        (service_dir / "config.json").write_text(content, encoding="utf-8")
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        with pytest.raises((ValueError, RuntimeError)):
            manager._migrate_service(service_dir)  # pylint: disable=protected-access
        assert list(tmp_path.iterdir()) == [service_dir]

    @pytest.mark.parametrize(
        "error", [OSError(errno.ENOSPC, "No space left"), KeyboardInterrupt()]
    )
    def test_migrate_service_bafybei_deletes_a_partial_copy(
        self, tmp_path: Path, error: BaseException
    ) -> None:
        """It would fill a full disk further at each start, and look complete."""
        service_dir = tmp_path / "bafybeitest"
        service_dir.mkdir()
        (service_dir / "config.json").write_text(
            json.dumps({"name": "a", "version": 0}), encoding="utf-8"
        )
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        def _copytree(_: Path, target: Path, **__: t.Any) -> None:
            target.mkdir()
            raise error

        with (
            patch("operate.migration.shutil.copytree", side_effect=_copytree),
            pytest.raises(type(error)),
        ):
            manager._migrate_service(service_dir)  # pylint: disable=protected-access
        assert list(tmp_path.iterdir()) == [service_dir]


class TestMigrateServiceV9UnsupportedPackagePath:
    """Tests for _migrate_service with an unsupported package_path in v<9 configs."""

    def test_migrate_service_v9_unsupported_package_path_raises(
        self, tmp_path: Path
    ) -> None:
        """Test _migrate_service raises RuntimeError for unknown package_path (lines 391-392)."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}v9test"
        service_dir.mkdir()

        # version=8 triggers the v<9 block; "unknown_package" is not in agents_supported
        config_data = {
            "name": "Test Service",
            "version": 8,
            "hash": "bafybeiXXX",
            "package_path": "unknown_package",
            "agent_addresses": ["0x1234567890123456789012345678901234567890"],
            "home_chain": "gnosis",
            "chain_configs": {
                "gnosis": {
                    "ledger_config": {"chain": "gnosis"},
                    "chain_data": {
                        "instances": [],
                        "token": 1,  # nosec
                        "multisig": "0xmultisig",
                        "staked": False,
                        "on_chain_state": 3,
                        "user_params": {
                            "staking_program_id": "no_staking",
                            "nft": "QmXXX",
                            "cost_of_bond": 10000000000000000,
                            "fund_requirements": {
                                "0x0000000000000000000000000000000000000000": 10000000000000000
                            },
                        },
                    },
                }
            },
            "env_variables": {},
        }
        (service_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )

        with pytest.raises(RuntimeError, match="Found unsupported"):
            manager._migrate_service(service_dir)  # pylint: disable=protected-access


class TestMigrateKeysNonKeyFile:
    """Tests for migrate_keys non-key file handling (line 504)."""

    def test_migrate_keys_non_key_non_bak_file_logs_warning(
        self, tmp_path: Path
    ) -> None:
        """Test migrate_keys logs a warning for files that are not addresses and not .bak (line 504)."""
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()

        # Create a file with a non-address name and no .bak extension
        (keys_dir / "readme.txt").write_text("not a key", encoding="utf-8")

        mock_keys_manager = MagicMock()
        mock_keys_manager.path = keys_dir
        mock_keys_manager.password = None

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_keys(mock_keys_manager)

        warning_calls = str(
            manager.logger.warning.call_args_list  # type: ignore[attr-defined]
        )
        assert "Skipping non-key file" in warning_calls


class TestMigrateServiceVersionMigrationPaths:
    """Tests for _migrate_service version migration paths with the download mocked."""

    def test_migrate_service_v7_replaces_0xm_multisig(self, tmp_path: Path) -> None:
        """Test v<7 migration replaces '0xm' multisig with NON_EXISTENT_MULTISIG (line 347)."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}v6test"
        service_dir.mkdir()

        config_data = {
            "name": "Test Service",
            "version": 6,
            "hash": "bafybeiFakeHash",
            "package_path": "trader_pearl",
            "keys": [{"address": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1"}],
            "home_chain": "gnosis",
            "chain_configs": {
                "gnosis": {
                    "ledger_config": {"chain": "gnosis"},
                    "chain_data": {
                        "multisig": "0xm",
                        "instances": [],
                        "token": 1,  # nosec
                        "staked": False,
                        "on_chain_state": 3,
                        "user_params": {
                            "staking_program_id": "no_staking",
                            "nft": "QmXXX",
                            "cost_of_bond": 10000000000000000,
                            "fund_requirements": {
                                "0x0000000000000000000000000000000000000000": 10000000000000000
                            },
                        },
                    },
                }
            },
            "env_variables": {},
        }
        (service_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )

        mock_pkg = service_dir / "trader_pearl"
        mock_pkg.mkdir(exist_ok=True)

        with patch("operate.migration.download_verified", return_value=mock_pkg):
            result = manager._migrate_service(  # pylint: disable=protected-access
                service_dir
            )

        assert result is True
        assert mock_pkg.exists()
        updated = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        # multisig should have been replaced (no longer "0xm")
        assert updated["chain_configs"]["gnosis"]["chain_data"]["multisig"] != "0xm"

    def test_migrate_service_v8_replaces_0xm_and_migrates_keys(
        self, tmp_path: Path
    ) -> None:
        """Test v<8 migration replaces '0xm' multisig (line 355) and migrates keys (lines 358-359)."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}v7test"
        service_dir.mkdir()

        config_data = {
            "name": "Test Service",
            "version": 7,
            "hash": "bafybeiFakeHash",
            "package_path": "trader_pearl",
            "keys": [{"address": "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}],
            "home_chain": "gnosis",
            "chain_configs": {
                "gnosis": {
                    "ledger_config": {"chain": "gnosis"},
                    "chain_data": {
                        "multisig": "0xm",
                        "instances": [],
                        "token": 1,  # nosec
                        "staked": False,
                        "on_chain_state": 3,
                        "user_params": {
                            "staking_program_id": "no_staking",
                            "nft": "QmXXX",
                            "cost_of_bond": 10000000000000000,
                            "fund_requirements": {
                                "0x0000000000000000000000000000000000000000": 10000000000000000
                            },
                        },
                    },
                }
            },
            "env_variables": {},
        }
        (service_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )

        mock_pkg = service_dir / "trader_pearl"
        mock_pkg.mkdir(exist_ok=True)

        with patch("operate.migration.download_verified", return_value=mock_pkg):
            result = manager._migrate_service(  # pylint: disable=protected-access
                service_dir
            )

        assert result is True
        updated = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        # multisig "0xm" replaced with NON_EXISTENT_MULTISIG (None) (line 355)
        assert updated["chain_configs"]["gnosis"]["chain_data"]["multisig"] is None
        # keys migrated to agent_addresses (lines 358-359)
        assert updated["agent_addresses"] == [
            "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        ]
        assert "keys" not in updated

    def test_migrate_service_service_path_in_final_cleanup_and_rmtree(
        self, tmp_path: Path
    ) -> None:
        """Test final cleanup uses service_path and has `download_verified` replace the existing package dir."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())

        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}v8sptest"
        service_dir.mkdir()

        config_data = {
            "name": "Test Service",
            "version": 8,
            "hash": "bafybeiFakeHash",
            "package_path": "trader_pearl",
            "service_path": "old/path/to/trader_pearl",
            "agent_addresses": ["0xcccccccccccccccccccccccccccccccccccccccc"],
            "home_chain": "gnosis",
            "chain_configs": {},
            "env_variables": {},
        }
        (service_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )

        existing_pkg = service_dir / "trader_pearl"
        existing_pkg.mkdir()

        mock_new_pkg = service_dir / "trader_pearl_new"
        mock_new_pkg.mkdir()

        with patch(
            "operate.migration.download_verified", return_value=mock_new_pkg
        ) as download:
            result = manager._migrate_service(  # pylint: disable=protected-access
                service_dir
            )

        assert result is True
        download.assert_called_once_with(
            hash_id="bafybeiFakeHash", target_dir=service_dir, replaces=existing_pkg
        )
        stored = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        assert stored["package_path"] == "trader_pearl_new"

    def test_migrate_service_keeps_package_when_download_is_rejected(
        self, tmp_path: Path
    ) -> None:
        """A rejected download propagates and leaves the stored package and config as they were."""
        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        service_dir = tmp_path / f"{SERVICE_CONFIG_PREFIX}v8sptest"
        service_dir.mkdir()
        config_data = {
            "name": "Test Service",
            "version": 8,
            "hash": OTHER_CID,
            "package_path": "trader_pearl",
            "agent_addresses": ["0xcccccccccccccccccccccccccccccccccccccccc"],
            "home_chain": "gnosis",
            "chain_configs": {},
            "env_variables": {},
        }
        (service_dir / "config.json").write_text(
            json.dumps(config_data), encoding="utf-8"
        )
        existing_pkg = service_dir / "trader_pearl"
        existing_pkg.mkdir()

        with patch("operate.services.service.IPFSTool") as ipfs:
            ipfs.return_value.download.side_effect = _serve_fixture
            with pytest.raises(PackageCidMismatchError):
                manager._migrate_service(
                    service_dir
                )  # pylint: disable=protected-access

        assert existing_pkg.is_dir()
        stored = json.loads((service_dir / "config.json").read_text(encoding="utf-8"))
        assert stored["package_path"] == "trader_pearl"


class TestMigrateKeysIntegerLedger:
    """Tests for migrate_keys integer-ledger-type migration (lines 524-528)."""

    def test_migrate_keys_converts_integer_ledger_to_string(
        self, tmp_path: Path
    ) -> None:
        """Test migrate_keys converts integer ledger type (0→'ethereum') in old key files (lines 524-528)."""
        keys_dir = tmp_path / "keys"
        keys_dir.mkdir()

        # Create a key file with an integer ledger type (old format: 0 = ethereum)
        address = "0x" + "a" * 40
        key_data = {
            "ledger": 0,
            "address": address,
            "private_key": "0xdeadbeef",
        }
        (keys_dir / address).write_text(json.dumps(key_data), encoding="utf-8")

        mock_keys_manager = MagicMock()
        mock_keys_manager.path = keys_dir
        mock_keys_manager.password = None  # no encryption path

        manager = MigrationManager(home=tmp_path, logger=MagicMock())
        manager.migrate_keys(mock_keys_manager)

        updated = json.loads((keys_dir / address).read_text(encoding="utf-8"))
        assert updated["ledger"] == "ethereum"
