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
"""Tests for operate/services/service_env.py and the env rule on create and update."""

import shutil
import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from operate.exceptions import EnvVariableNotAllowedError, PackageServiceConfigError
from operate.services.service import Service, ServiceHelper
from operate.services.service_env import (
    ENV_VALUE_MAX_BYTES,
    check_env_names,
    check_env_variables,
    declared_env_names,
)

from tests.test_manage_unit import _make_manager
from tests.test_service_package_download import (
    PACKAGES_DIR,
    TRADER_PEARL_CID,
    serve_fixture_then_fail,
)
from tests.test_service_unit2 import _make_service

TRADER_PEARL = PACKAGES_DIR / "trader_pearl"
# The forbidden names, plus names under each forbidden prefix, some not upper case.
FORBIDDEN = [
    "NODE_OPTIONS",
    "PATH",
    "HOME",
    "TMPDIR",
    "SHELL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "SSLKEYLOGFILE",
    "LD_PRELOAD",
    "Ld_Preload",
    "DYLD_INSERT_LIBRARIES",
    "PYTHONPATH",
    "pythonstartup",
]
DECLARED = frozenset({"GENAI_API_KEY", "MECH_URL"})


def _var(value: t.Any, provision_type: str = "user") -> t.Dict[str, t.Any]:
    return {
        "name": "Variable",
        "description": "",
        "provision_type": provision_type,
        "value": value,
    }


def _package(tmp_path: Path, overrides: str) -> Path:
    """A package whose service.yaml has one service document and the given override documents."""
    package = tmp_path / "package"
    package.mkdir()
    (package / "service.yaml").write_text(
        "name: svc\nauthor: valory\nversion: 0.1.0\n"
        "description: ${IN_SERVICE_DOCUMENT:str:x}\n---\n" + overrides,
        encoding="utf-8",
    )
    return package


class TestDeclaredEnvNames:
    """The names a package declares are its explicit ${NAME…} placeholders."""

    def test_reads_explicit_placeholders_of_a_real_package(self) -> None:
        """trader_pearl declares the names Pearl's Omenstrat template sets, not MECH_REQUEST_PRICE."""
        declared = declared_env_names(TRADER_PEARL)

        assert {"GENAI_API_KEY", "SAFE_CONTRACT_ADDRESSES", "ALL_PARTICIPANTS"} <= (
            declared
        )
        assert "MECH_REQUEST_PRICE" not in declared

    def test_derived_placeholder_names_not_declared(self, tmp_path: Path) -> None:
        """A placeholder with no name, text around a placeholder, and the service document declare nothing."""
        package = _package(
            tmp_path,
            "public_id: valory/x:0.1.0\ntype: skill\nmodels:\n  params:\n    args:\n"
            "      derived: ${str:value}\n"
            "      embedded: prefix ${EMBEDDED:str:x}\n"
            "      listed:\n        - ${IN_LIST:int:1}\n"
            "      plain: ${PLAIN}\n"
            "      number: 3\n",
        )

        assert declared_env_names(package) == frozenset({"IN_LIST", "PLAIN"})

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(None, id="missing"),
            pytest.param(b"", id="empty"),
            pytest.param(b"name: [unclosed\n", id="invalid-yaml"),
            pytest.param(b"name: \xff\xfe\n", id="undecodable"),
        ],
    )
    def test_unreadable_service_yaml_is_a_package_error(
        self, tmp_path: Path, content: t.Optional[bytes]
    ) -> None:
        """A service.yaml that cannot be read as YAML raises the package error the API maps, not a bare one."""
        package = tmp_path / "package"
        package.mkdir()
        if content is not None:
            (package / "service.yaml").write_bytes(content)

        with pytest.raises(PackageServiceConfigError, match="service.yaml"):
            declared_env_names(package)


class TestCheckEnvVariables:
    """The env rule on the variables a request sends."""

    def test_accepts_declared_variables(self) -> None:
        """Declared variables with string values pass."""
        check_env_variables(
            {"GENAI_API_KEY": _var("key"), "MECH_URL": _var("", "computed")},
            DECLARED,
        )
        check_env_variables({}, DECLARED)

    def test_fixed_value_not_pinned(self) -> None:
        """A declared fixed variable passes whatever value it carries."""
        check_env_variables(
            {"MECH_URL": _var("https://another.mech", "fixed")}, DECLARED
        )

    def test_refuses_undeclared_variable(self) -> None:
        """A name the package does not declare is refused, naming it."""
        with pytest.raises(EnvVariableNotAllowedError) as error:
            check_env_variables({"MECH_REQUEST_PRICE": _var("1")}, DECLARED)

        assert error.value.variable == "MECH_REQUEST_PRICE"
        assert str(error.value) == (
            "Environment variable 'MECH_REQUEST_PRICE' is not declared by the package."
        )

    @pytest.mark.parametrize(
        ("name", "variable", "reason"),
        [
            ("LD_PRELOAD", _var("/x.so"), "may not be set"),
            ("path", _var("/tmp"), "may not be set"),  # nosec
            ("GENAI_API_KEY", _var("x" * (ENV_VALUE_MAX_BYTES + 1)), "at most"),
            ("GENAI_API_KEY", _var("é" * (ENV_VALUE_MAX_BYTES // 2 + 1)), "at most"),
            ("GENAI_API_KEY", _var("\ud800"), "at most"),
            ("GENAI_API_KEY", _var(1), "at most"),
            ("GENAI_API_KEY", {"provision_type": "user"}, "at most"),
            ("GENAI_API_KEY", "key", "JSON object"),
        ],
        ids=[
            "forbidden",
            "forbidden-any-case",
            "over-cap",
            "over-cap-utf8",
            "not-utf8",
            "non-string",
            "no-value",
            "non-object",
        ],
    )
    def test_env_rule_forbidden_and_size(
        self, name: str, variable: t.Any, reason: str
    ) -> None:
        """A forbidden name, an oversized or non-string value, or a non-object variable is refused, naming it."""
        declared = DECLARED | {"LD_PRELOAD", "path"}
        with pytest.raises(EnvVariableNotAllowedError, match=reason) as error:
            check_env_variables({name: variable}, declared)

        assert error.value.variable == name

    def test_accepts_value_at_cap(self) -> None:
        """A value of exactly the cap passes."""
        check_env_variables(
            {"GENAI_API_KEY": _var("x" * ENV_VALUE_MAX_BYTES)}, DECLARED
        )

    def test_refuses_non_object_env(self) -> None:
        """env_variables must be an object."""
        with pytest.raises(EnvVariableNotAllowedError, match="JSON object"):
            check_env_variables(["GENAI_API_KEY"], DECLARED)

    @pytest.mark.parametrize("name", FORBIDDEN)
    def test_refuses_forbidden_name_even_if_declared(self, name: str) -> None:
        """A forbidden name is refused even when the package declares it."""
        with pytest.raises(EnvVariableNotAllowedError, match="may not be set"):
            check_env_variables({name: _var("x")}, DECLARED | {name})

    @pytest.mark.parametrize("name", FORBIDDEN)
    def test_check_env_names_guards_builds(self, name: str) -> None:
        """The build-time name check refuses every forbidden name."""
        with pytest.raises(EnvVariableNotAllowedError, match="may not be set"):
            check_env_names(["GENAI_API_KEY", name])

    def test_check_env_names_accepts_ordinary_names(self) -> None:
        """Names that only contain a forbidden one, or a prefix not at the start, pass."""
        check_env_names(["MY_PATH", "SAFE_HOME", "GENAI_API_KEY", "XPYTHON", "OLD_X"])


@pytest.fixture(name="ipfs")
def fixture_ipfs() -> t.Iterator[MagicMock]:
    """IPFSTool, serving the trader_pearl fixture package for any hash."""
    with patch("operate.services.service.IPFSTool") as tool:
        tool.return_value.download.side_effect = serve_fixture_then_fail(
            0, AssertionError("never raised")
        )
        yield tool


def _template(**env_variables: t.Any) -> t.Dict[str, t.Any]:
    return {
        "name": "Trader",
        "description": "Trader",
        "hash": TRADER_PEARL_CID,
        "home_chain": "gnosis",
        "configurations": {},
        "agent_release": {
            "is_aea": True,
            "repository": {
                "owner": "valory-xyz",
                "name": "trader",
                "version": "v0.44.0",
            },
        },
        "env_variables": env_variables,
    }


@pytest.mark.usefixtures("ipfs")
class TestServiceEnvCheck:
    """With `check_env`, create and update apply the env rule to the package they end on."""

    def test_create_env_refusal_cleans_up(self, tmp_path: Path) -> None:
        """A create with an undeclared variable is refused and leaves no service folder."""
        with pytest.raises(EnvVariableNotAllowedError):
            Service.new(
                agent_addresses=[],
                service_template=_template(MECH_REQUEST_PRICE=_var("1")),  # type: ignore[arg-type]
                storage=tmp_path,
                check_env=True,
            )

        assert not list(tmp_path.iterdir())

    def test_create_accepts_declared_variables(self, tmp_path: Path) -> None:
        """A create whose variables the package declares is stored."""
        service = Service.new(
            agent_addresses=[],
            service_template=_template(GENAI_API_KEY=_var("key")),  # type: ignore[arg-type]
            storage=tmp_path,
            check_env=True,
        )

        assert Service.load(service.path).env_variables == {
            "GENAI_API_KEY": _var("key")
        }

    def test_hash_change_env_refusal_leaves_service_unchanged(
        self, tmp_path: Path
    ) -> None:
        """A hash-changing update with an undeclared variable changes neither the stored service nor its package."""
        service = _make_service(tmp_path, package_path="old_package")
        old_package = service.path / "old_package"
        shutil.copytree(TRADER_PEARL, old_package)
        stored = Service.load(service.path).json

        with (
            patch.object(
                Service, "service_public_id", return_value="valory/trader_pearl:0.1.0"
            ),
            pytest.raises(EnvVariableNotAllowedError),
        ):
            service.update(
                {
                    "hash": TRADER_PEARL_CID,
                    "name": "Renamed",
                    "env_variables": {"MECH_REQUEST_PRICE": _var("1")},
                },  # type: ignore[typeddict-item]
                allow_different_service_public_id=True,
                partial_update=True,
                check_env=True,
            )

        assert (old_package / "service.yaml").exists()
        assert not (service.path / "trader_pearl").exists()
        assert Service.load(service.path).json == stored
        assert service.hash == stored["hash"]

    def test_refusal_keeps_a_same_named_stored_package(self, tmp_path: Path) -> None:
        """The env rule runs before a stored package with the download's directory name is replaced, so a refusal keeps it."""
        service = _make_service(tmp_path, package_path="trader_pearl")
        assert service.hash != TRADER_PEARL_CID
        stored_package = service.path / "trader_pearl"
        shutil.copytree(TRADER_PEARL, stored_package)
        (stored_package / "marker").write_text("stored", "utf-8")
        stored = Service.load(service.path).json

        with (
            patch.object(
                Service, "service_public_id", return_value="valory/trader_pearl:0.1.0"
            ),
            pytest.raises(EnvVariableNotAllowedError),
        ):
            service.update(
                {
                    "hash": TRADER_PEARL_CID,
                    "env_variables": {"MECH_REQUEST_PRICE": _var("1")},
                },  # type: ignore[typeddict-item]
                allow_different_service_public_id=True,
                partial_update=True,
                check_env=True,
            )

        assert (stored_package / "marker").read_text("utf-8") == "stored"
        assert (stored_package / "service.yaml").exists()
        assert Service.load(service.path).json == stored

    def test_hash_change_checks_the_new_package(self, tmp_path: Path) -> None:
        """A hash-changing update checks names against the package it moves to, not the stored one."""
        service = _make_service(tmp_path, package_path="old_package")
        old_package = service.path / "old_package"
        shutil.copytree(TRADER_PEARL, old_package)
        (old_package / "service.yaml").write_text(
            "name: old\n---\nx: ${ONLY_IN_OLD:str:x}\n", encoding="utf-8"
        )

        with (
            patch.object(
                Service, "service_public_id", return_value="valory/trader_pearl:0.1.0"
            ),
            patch.object(ServiceHelper, "ledger_configs", return_value={}),
        ):
            with pytest.raises(EnvVariableNotAllowedError, match="ONLY_IN_OLD"):
                service.update(
                    {
                        "hash": TRADER_PEARL_CID,
                        "env_variables": {"ONLY_IN_OLD": _var("x")},
                    },  # type: ignore[typeddict-item]
                    allow_different_service_public_id=True,
                    partial_update=True,
                    check_env=True,
                )
            service.update(
                {
                    "hash": TRADER_PEARL_CID,
                    "env_variables": {"GENAI_API_KEY": _var("key")},
                },  # type: ignore[typeddict-item]
                allow_different_service_public_id=True,
                partial_update=True,
                check_env=True,
            )

        assert Service.load(service.path).hash == TRADER_PEARL_CID

    @pytest.mark.parametrize("sent_hash", [True, False], ids=["same-hash", "no-hash"])
    def test_unchanged_hash_reads_names_from_disk(
        self, tmp_path: Path, ipfs: t.Any, sent_hash: bool
    ) -> None:
        """An update keeping the hash checks names from the stored package before any download."""
        service = _make_service(
            tmp_path, package_path="trader_pearl", hash=TRADER_PEARL_CID
        )
        shutil.copytree(TRADER_PEARL, service.path / "trader_pearl")
        template: t.Dict[str, t.Any] = {"env_variables": {"UNDECLARED": _var("1")}}
        if sent_hash:
            template["hash"] = TRADER_PEARL_CID

        with pytest.raises(EnvVariableNotAllowedError, match="UNDECLARED"):
            service.update(template, partial_update=True, check_env=True)  # type: ignore[arg-type]
        ipfs.return_value.download.assert_not_called()

        template["env_variables"] = {"GENAI_API_KEY": _var("new")}
        with patch.object(ServiceHelper, "ledger_configs", return_value={}):
            service.update(template, partial_update=True, check_env=True)  # type: ignore[arg-type]

        assert Service.load(service.path).env_variables["GENAI_API_KEY"] == _var("new")

    def test_unreadable_stored_package_checks_the_download(
        self, tmp_path: Path, ipfs: t.Any
    ) -> None:
        """An update keeping the hash, whose stored service.yaml is unreadable, applies the rule to the fresh download that replaces it."""
        service = _make_service(
            tmp_path, package_path="trader_pearl", hash=TRADER_PEARL_CID
        )
        shutil.copytree(TRADER_PEARL, service.path / "trader_pearl")
        (service.path / "trader_pearl" / "service.yaml").write_text("", "utf-8")
        template: t.Dict[str, t.Any] = {"env_variables": {"UNDECLARED": _var("1")}}

        with (
            pytest.raises(EnvVariableNotAllowedError, match="UNDECLARED"),
            patch("operate.services.service.logger") as logger,
        ):
            service.update(template, partial_update=True)  # type: ignore[arg-type]
        ipfs.return_value.download.assert_called_once()
        assert "is unreadable" in logger.warning.call_args.args[0]

        template["env_variables"] = {"GENAI_API_KEY": _var("new")}
        with patch.object(ServiceHelper, "ledger_configs", return_value={}):
            service.update(template, partial_update=True)  # type: ignore[arg-type]

        assert declared_env_names(service.path / "trader_pearl")

    def test_service_applies_env_rule_by_default(self, tmp_path: Path) -> None:
        """Service.new and Service.update without `check_env` refuse an undeclared variable."""
        with pytest.raises(EnvVariableNotAllowedError, match="MECH_REQUEST_PRICE"):
            Service.new(
                agent_addresses=[],
                service_template=_template(MECH_REQUEST_PRICE=_var("1")),  # type: ignore[arg-type]
                storage=tmp_path,
            )
        service = _make_service(
            tmp_path, package_path="trader_pearl", hash=TRADER_PEARL_CID
        )
        shutil.copytree(TRADER_PEARL, service.path / "trader_pearl")

        with pytest.raises(EnvVariableNotAllowedError, match="UNDECLARED"):
            service.update({"env_variables": {"UNDECLARED": _var("1")}}, partial_update=True)  # type: ignore[arg-type,typeddict-item]

    def test_manager_create_forwards_check_env(self, tmp_path: Path) -> None:
        """ServiceManager.create with check_env refuses an undeclared variable and leaves no service folder."""
        manager = _make_manager(tmp_path)
        manager.path.mkdir()

        with pytest.raises(EnvVariableNotAllowedError, match="MECH_REQUEST_PRICE"):
            manager.create(
                _template(MECH_REQUEST_PRICE=_var("1")),  # type: ignore[arg-type]
                agent_addresses=["0x" + "a" * 40],
                check_env=True,
            )

        assert not list(manager.path.iterdir())

    def test_manager_applies_env_rule_by_default(self, tmp_path: Path) -> None:
        """A create or update that does not pass `check_env` refuses an undeclared variable."""
        manager = _make_manager(tmp_path)
        manager.path.mkdir()
        with pytest.raises(EnvVariableNotAllowedError, match="MECH_REQUEST_PRICE"):
            manager.create(
                _template(MECH_REQUEST_PRICE=_var("1")),  # type: ignore[arg-type]
                agent_addresses=["0x" + "a" * 40],
            )
        service = manager.create(
            _template(),  # type: ignore[arg-type]
            agent_addresses=["0x" + "a" * 40],
        )

        with pytest.raises(EnvVariableNotAllowedError, match="UNDECLARED"):
            manager.update(
                service.service_config_id,
                {"env_variables": {"UNDECLARED": _var("2")}},  # type: ignore[typeddict-item]
            )

    def test_quickstart_skips_api_env_rule(self, tmp_path: Path) -> None:
        """With `check_env=False`, as Quickstart calls them, create and update keep undeclared variables."""
        manager = _make_manager(tmp_path)
        manager.path.mkdir()
        service = manager.create(
            _template(MECH_REQUEST_PRICE=_var("1")),  # type: ignore[arg-type]
            agent_addresses=["0x" + "a" * 40],
            check_env=False,
        )
        with patch.object(ServiceHelper, "ledger_configs", return_value={}):
            manager.update(
                service.service_config_id,
                {"env_variables": {"QUICKSTART_ONLY": _var("2")}},  # type: ignore[typeddict-item]
                check_env=False,
            )

        assert set(Service.load(service.path).env_variables) == {
            "MECH_REQUEST_PRICE",
            "QUICKSTART_ONLY",
        }
