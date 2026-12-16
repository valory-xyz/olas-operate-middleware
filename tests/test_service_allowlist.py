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
"""Tests for operate/services/service_allowlist.py."""

import copy
import json
import typing as t
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from aea_cli_ipfs.exceptions import DownloadError
from aea_cli_ipfs.ipfs_client import IPFSError

from operate.exceptions import (
    EnvVariableNotAllowedError,
    PackageCidMismatchError,
    PackageFilesOutsideCidError,
    ServiceAllowlistError,
    ServicePackageDownloadError,
    ServicePackageNotAllowedError,
)
from operate.services.service_allowlist import (
    ENV_VALUE_MAX_BYTES,
    SERVICE_ALLOWLIST_PATH,
    ServiceAllowlist,
    check_env_names,
)

TRADER_HASH = "bafybeitraderhashaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
TRADER_NEXT_HASH = "bafybeitradernexthashaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
CONNECT_HASH = "bafybeiconnecthashaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

TRADER_RELEASE = {
    "is_aea": True,
    "repository": {"owner": "valory-xyz", "name": "trader", "version": "v0.1.0"},
}
TRADER_NEXT_RELEASE = {
    "is_aea": True,
    "repository": {"owner": "valory-xyz", "name": "trader", "version": "v0.2.0"},
}
CONNECT_RELEASE = {
    "is_aea": False,
    "repository": {"owner": "valory-xyz", "name": "connect", "version": "v0.1.0"},
}

TRADER_ENV = {
    "MECH_URL": {"provision_type": "fixed", "value": "https://mech"},
    "GENAI_API_KEY": {"provision_type": "user"},
    "SAFE_CONTRACT_ADDRESSES": {"provision_type": "computed"},
    "DISABLE_TRADING": {"provision_type": "user"},
}
TRADER_NEXT_ENV = {
    **TRADER_ENV,
    "MECH_URL": {"provision_type": "fixed", "value": "https://mech/v2"},
    "NEW_FIXED": {"provision_type": "fixed", "value": "1"},
}
CONNECT_FUND_REQUIREMENTS = {
    "gnosis": '{"gnosis": {"a": 1}}',
    "polygon": '{"polygon": {"a": 2}}',
}

ALLOWLIST_DATA: t.Dict[str, t.Any] = {
    "version": 1,
    "services": [
        {
            "hash": CONNECT_HASH,
            "agent_release": CONNECT_RELEASE,
            "env_variables": {
                "FUND_REQUIREMENTS": {
                    "provision_type": "fixed",
                    "value_by_chain": CONNECT_FUND_REQUIREMENTS,
                }
            },
        },
        {
            "hash": TRADER_HASH,
            "agent_release": TRADER_RELEASE,
            "env_variables": TRADER_ENV,
        },
        {
            "hash": TRADER_NEXT_HASH,
            "agent_release": TRADER_NEXT_RELEASE,
            "env_variables": TRADER_NEXT_ENV,
        },
    ],
}


def _var(provision_type: str, value: t.Any) -> t.Dict[str, t.Any]:
    return {
        "name": "Variable",
        "description": "",
        "provision_type": provision_type,
        "value": value,
    }


@pytest.fixture(name="allowlist")
def fixture_allowlist(tmp_path: Path) -> ServiceAllowlist:
    """An allowlist loaded from ALLOWLIST_DATA."""
    path = tmp_path / "service_allowlist.json"
    path.write_text(json.dumps(ALLOWLIST_DATA), encoding="utf-8")
    return ServiceAllowlist.load(path)


def _trader_create(**overrides: t.Any) -> t.Dict[str, t.Any]:
    template = {
        "name": "Trader",
        "hash": TRADER_HASH,
        "home_chain": "gnosis",
        "agent_release": copy.deepcopy(TRADER_RELEASE),
        "env_variables": {
            "MECH_URL": _var("fixed", "https://mech"),
            "GENAI_API_KEY": _var("user", "key"),
            "SAFE_CONTRACT_ADDRESSES": _var("computed", ""),
        },
    }
    template.update(overrides)
    return template


def _stored_service(
    service_hash: str = TRADER_HASH,
    agent_release: t.Optional[t.Dict] = None,
    env_variables: t.Optional[t.Dict] = None,
    home_chain: str = "gnosis",
) -> t.Any:
    return SimpleNamespace(
        hash=service_hash,
        agent_release=copy.deepcopy(agent_release or TRADER_RELEASE),
        env_variables=(
            env_variables
            if env_variables is not None
            else {
                "MECH_URL": _var("fixed", "https://mech"),
                "GENAI_API_KEY": _var("user", "key"),
            }
        ),
        home_chain=home_chain,
    )


class TestLoad:
    """Loading the allowlist file."""

    def test_shipped_allowlist_is_valid(self) -> None:
        """The allowlist shipped in the package loads."""
        assert ServiceAllowlist.load(SERVICE_ALLOWLIST_PATH) is not None

    @pytest.mark.parametrize(
        "content",
        [
            None,
            "not json",
            json.dumps({"version": 2, "services": []}),
            json.dumps({"services": []}),
            json.dumps({"version": 1, "services": [{"hash": TRADER_HASH}]}),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": {**TRADER_RELEASE, "is_aea": "true"},
                            "env_variables": {},
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {
                                "A": {"provision_type": "fixed"},
                            },
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {
                                "A": {
                                    "provision_type": "fixed",
                                    "value": "1",
                                    "value_by_chain": {"gnosis": "1"},
                                },
                            },
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {
                                "A": {"provision_type": "user", "value": "1"},
                            },
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {},
                        },
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {},
                        },
                    ],
                }
            ),
            *[
                json.dumps(
                    {
                        "version": 1,
                        "services": [
                            {
                                "hash": bad_hash,
                                "agent_release": TRADER_RELEASE,
                                "env_variables": {},
                            }
                        ],
                    }
                )
                for bad_hash in ("bafybeiabc/../x", "", "bafybeiunlisted")
            ],
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": "../not-a-cid",
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {},
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {
                                "A": {"provision_type": "fixed", "value_by_chain": {}},
                            },
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "services": [
                        {
                            "hash": TRADER_HASH,
                            "agent_release": TRADER_RELEASE,
                            "env_variables": {
                                "A": {
                                    "provision_type": "fixed",
                                    "value_by_chain": {"gnossis": "1"},
                                },
                            },
                        }
                    ],
                }
            ),
        ],
        ids=[
            "missing",
            "unparsable",
            "unknown-version",
            "no-version",
            "incomplete-entry",
            "non-bool-is-aea",
            "fixed-without-value",
            "fixed-with-both-values",
            "user-with-value",
            "duplicate-hash",
            "cid-followed-by-a-path",
            "empty-hash",
            "alphanumeric-non-cid-hash",
            "non-cid-hash",
            "empty-value-by-chain",
            "unknown-chain-key",
        ],
    )
    def test_startup_refuses_malformed_allowlist(
        self, tmp_path: Path, content: t.Optional[str]
    ) -> None:
        """A missing, unparsable or schema-invalid file raises ServiceAllowlistError."""
        path = tmp_path / "service_allowlist.json"
        if content is not None:
            path.write_text(content, encoding="utf-8")

        with pytest.raises(ServiceAllowlistError):
            ServiceAllowlist.load(path)


class TestCreate:
    """check_create."""

    def test_create_accepts_listed_package(self, allowlist: ServiceAllowlist) -> None:
        """A listed hash with its release and declared env passes."""
        allowlist.check_create(_trader_create())

    @pytest.mark.parametrize(
        "service_hash",
        ["bafybeiunlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", None, 1],
    )
    def test_create_refuses_unlisted_hash(
        self, allowlist: ServiceAllowlist, service_hash: t.Any
    ) -> None:
        """A hash not in the list is refused."""
        with pytest.raises(ServicePackageNotAllowedError):
            allowlist.check_create(_trader_create(hash=service_hash))

    @pytest.mark.parametrize(
        "agent_release",
        [
            {**TRADER_RELEASE, "is_aea": False},
            {
                "is_aea": True,
                "repository": {**TRADER_RELEASE["repository"], "owner": "other"},  # type: ignore[dict-item]
            },
            {
                "is_aea": True,
                "repository": {**TRADER_RELEASE["repository"], "name": "other"},  # type: ignore[dict-item]
            },
            {
                "is_aea": True,
                "repository": {**TRADER_RELEASE["repository"], "version": "v9"},  # type: ignore[dict-item]
            },
            TRADER_NEXT_RELEASE,
            None,
        ],
        ids=["is_aea", "owner", "name", "version", "other-listed", "absent"],
    )
    def test_create_refuses_release_mismatch(
        self, allowlist: ServiceAllowlist, agent_release: t.Any
    ) -> None:
        """A release differing in any field from the entry's is refused."""
        with pytest.raises(ServicePackageNotAllowedError):
            allowlist.check_create(_trader_create(agent_release=agent_release))

    def test_create_refuses_undeclared_env(self, allowlist: ServiceAllowlist) -> None:
        """An env variable the entry does not declare is refused, naming it."""
        template = _trader_create()
        template["env_variables"]["UNDECLARED"] = _var("user", "x")

        with pytest.raises(EnvVariableNotAllowedError) as e:
            allowlist.check_create(template)
        assert e.value.to_error_fields() == {
            "error_code": "ENV_VARIABLE_NOT_ALLOWED",
            "variable": "UNDECLARED",
        }

    def test_create_accepts_connect_value_for_home_chain(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """Connect's FUND_REQUIREMENTS is accepted per home chain, and refused for another."""
        for chain, value in CONNECT_FUND_REQUIREMENTS.items():
            allowlist.check_create(
                {
                    "hash": CONNECT_HASH,
                    "home_chain": chain,
                    "agent_release": CONNECT_RELEASE,
                    "env_variables": {"FUND_REQUIREMENTS": _var("fixed", value)},
                }
            )

        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_create(
                {
                    "hash": CONNECT_HASH,
                    "home_chain": "gnosis",
                    "agent_release": CONNECT_RELEASE,
                    "env_variables": {
                        "FUND_REQUIREMENTS": _var(
                            "fixed", CONNECT_FUND_REQUIREMENTS["polygon"]
                        )
                    },
                }
            )

    def test_create_refuses_connect_on_unlisted_chain(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A home chain with no listed value refuses the fixed variable."""
        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_create(
                {
                    "hash": CONNECT_HASH,
                    "home_chain": "base",
                    "agent_release": CONNECT_RELEASE,
                    "env_variables": {"FUND_REQUIREMENTS": _var("fixed", "{}")},
                }
            )


class TestEnvRule:
    """The env rule, through check_create."""

    @pytest.mark.parametrize(
        ("name", "variable"),
        [
            pytest.param(
                "GENAI_API_KEY", _var("computed", "key"), id="provision-type-change"
            ),
            pytest.param(
                "MECH_URL", _var("fixed", "https://other"), id="changed-fixed-value"
            ),
            pytest.param(
                "GENAI_API_KEY",
                _var("user", "a" * (ENV_VALUE_MAX_BYTES + 1)),
                id="one-byte-over-cap",
            ),
            pytest.param(
                "GENAI_API_KEY",
                _var("user", json.loads('"\\ud800"')),
                id="not-utf8-text",
            ),
            pytest.param(
                "GENAI_API_KEY",
                _var("user", "é" * (ENV_VALUE_MAX_BYTES // 2 + 1)),
                id="cap-in-utf8-bytes",
            ),
        ],
    )
    def test_env_refuses(
        self, allowlist: ServiceAllowlist, name: str, variable: t.Dict[str, t.Any]
    ) -> None:
        """A sent variable that breaks the env rule is refused, naming it."""
        template = _trader_create()
        template["env_variables"][name] = variable

        with pytest.raises(EnvVariableNotAllowedError) as e:
            allowlist.check_create(template)
        assert e.value.variable == name

    @pytest.mark.parametrize("value", [1, None, ["a"], {"a": "b"}, True])
    @pytest.mark.parametrize("name", ["GENAI_API_KEY", "SAFE_CONTRACT_ADDRESSES"])
    def test_env_refuses_non_string_value(
        self, allowlist: ServiceAllowlist, name: str, value: t.Any
    ) -> None:
        """A user or computed value that is not a string is refused."""
        template = _trader_create()
        template["env_variables"][name]["value"] = value

        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_create(template)

    def test_env_refuses_non_object_variable(self, allowlist: ServiceAllowlist) -> None:
        """A variable that is not an object, or env that is not an object, is refused."""
        template = _trader_create()
        template["env_variables"]["GENAI_API_KEY"] = "key"
        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_create(template)

        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_create(_trader_create(env_variables=["GENAI_API_KEY"]))

    def test_env_accepts_value_at_cap(self, allowlist: ServiceAllowlist) -> None:
        """A user value of exactly 16 KiB is accepted."""
        template = _trader_create()
        template["env_variables"]["GENAI_API_KEY"]["value"] = "a" * ENV_VALUE_MAX_BYTES

        allowlist.check_create(template)

    @pytest.mark.parametrize(
        "name",
        [
            "path",
            "Ld_Preload",
            "DYLD_INSERT_LIBRARIES",
            "PYTHONPATH",
            "pythonstartup",
            "NODE_OPTIONS",
            "HOME",
            "TMPDIR",
            "SHELL",
            "https_proxy",
            "HTTP_PROXY",
            "ALL_PROXY",
            "no_proxy",
            "REQUESTS_CA_BUNDLE",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "CURL_CA_BUNDLE",
            "NODE_EXTRA_CA_CERTS",
            "SSLKEYLOGFILE",
        ],
    )
    def test_env_refuses_forbidden_names(
        self, allowlist: ServiceAllowlist, name: str
    ) -> None:
        """A forbidden name is refused on create and update, even when the spec declares it."""
        spec_entry = {**ALLOWLIST_DATA["services"][1]}
        spec_entry["env_variables"] = {**TRADER_ENV, name: {"provision_type": "user"}}
        allowlist_with_name = ServiceAllowlist([spec_entry])  # type: ignore[list-item]
        template = _trader_create()
        template["env_variables"][name] = _var("user", "x")

        with pytest.raises(EnvVariableNotAllowedError) as e:
            allowlist_with_name.check_create(template)
        assert e.value.variable == name

        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_update(
                {"env_variables": {name: _var("user", "x")}},
                _stored_service(
                    service_hash="bafybeinolongerlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    env_variables={name: _var("user", "x")},
                ),
                partial=True,
            )

    def test_check_env_names_accepts_ordinary_names(self) -> None:
        """Names that only contain a forbidden word elsewhere are accepted."""
        check_env_names(["MY_PATH", "SAFE_HOME", "GENAI_API_KEY", "XPYTHON"])


class TestUpdate:
    """check_update."""

    @pytest.mark.parametrize(
        "template",
        [
            pytest.param(
                {
                    "hash": "bafybeiunlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "agent_release": TRADER_RELEASE,
                },
                id="unlisted-hash",
            ),
            pytest.param(
                {"hash": TRADER_NEXT_HASH, "agent_release": TRADER_RELEASE},
                id="hash-change-with-wrong-release",
            ),
            pytest.param(
                {"agent_release": TRADER_NEXT_RELEASE},
                id="release-change-on-same-hash",
            ),
            pytest.param(
                {"hash": TRADER_HASH, "agent_release": TRADER_NEXT_RELEASE},
                id="release-change-on-same-sent-hash",
            ),
        ],
    )
    def test_update_refuses(
        self, allowlist: ServiceAllowlist, template: t.Dict[str, t.Any]
    ) -> None:
        """An update to an unlisted package, or with a release other than the listed one, is refused."""
        with pytest.raises(ServicePackageNotAllowedError):
            allowlist.check_update(template, _stored_service(), partial=True)

    @pytest.mark.parametrize(
        ("template", "service", "partial"),
        [
            pytest.param(
                {
                    "hash": TRADER_NEXT_HASH,
                    "agent_release": TRADER_NEXT_RELEASE,
                    "env_variables": {
                        "MECH_URL": _var("fixed", "https://mech/v2"),
                        "NEW_FIXED": _var("fixed", "1"),
                    },
                },
                {},
                True,
                id="version-update",
            ),
            pytest.param(
                {
                    "hash": TRADER_NEXT_HASH,
                    "agent_release": TRADER_NEXT_RELEASE,
                    "env_variables": {"MECH_URL": _var("fixed", "https://mech/v2")},
                },
                {
                    "env_variables": {
                        "MECH_URL": _var("fixed", "https://mech"),
                        "DROPPED_FIXED": _var("fixed", "old"),
                        "GENAI_API_KEY": _var("user", "key"),
                    }
                },
                True,
                id="patch-leaves-kept-undeclared-variables-for-the-put",
            ),
            pytest.param(
                {
                    "hash": TRADER_NEXT_HASH,
                    "agent_release": TRADER_NEXT_RELEASE,
                    "env_variables": {"MECH_URL": _var("fixed", "https://mech/v2")},
                },
                {"env_variables": {"NEW_FIXED": _var("fixed", "stale")}},
                False,
                id="put-checks-only-the-sent-env",
            ),
            pytest.param(
                {"configurations": {"gnosis": {"rpc": "https://rpc"}}},
                {"env_variables": {"MECH_URL": _var("fixed", "https://old")}},
                True,
                id="patch-on-same-package-and-chain-checks-only-sent",
            ),
            pytest.param(
                {
                    "env_variables": {
                        "NEW_FIXED": _var("fixed", "1"),
                        "MECH_URL": _var("fixed", "https://mech/v2"),
                        "SAFE_CONTRACT_ADDRESSES": _var("computed", ""),
                    },
                },
                {
                    "service_hash": TRADER_NEXT_HASH,
                    "agent_release": TRADER_NEXT_RELEASE,
                    "env_variables": {
                        "MECH_URL": _var("fixed", "https://mech"),
                        "SAFE_CONTRACT_ADDRESSES": _var("fixed", "x"),
                    },
                },
                True,
                id="start-time-template-env-sync",
            ),
            pytest.param(
                {
                    "env_variables": {
                        "MECH_URL": _var("fixed", "https://mech"),
                        "GENAI_API_KEY": _var("user", "kept"),
                        "SAFE_CONTRACT_ADDRESSES": _var("computed", ""),
                        "DISABLE_TRADING": _var("user", "false"),
                    }
                },
                {
                    "env_variables": {
                        "MECH_URL": _var("fixed", "https://mech"),
                        "DROPPED": _var("fixed", "x"),
                    }
                },
                True,
                id="template-set-without-dropped-variables",
            ),
            pytest.param(
                {
                    "configurations": {"gnosis": {"staking_program_id": "no_staking"}},
                    "env_variables": {"DISABLE_TRADING": _var("user", "true")},
                },
                {},
                True,
                id="withdrawal-only-mode",
            ),
            pytest.param(
                {"configurations": {"gnosis": {"rpc": "https://rpc"}}},
                {},
                True,
                id="rpc-refresh",
            ),
            pytest.param(
                {"configurations": {"gnosis": {"rpc": "https://rpc"}}},
                {
                    "service_hash": "bafybeinolongerlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                },
                True,
                id="rpc-refresh-on-no-longer-listed-hash",
            ),
        ],
    )
    def test_update_accepts(
        self,
        allowlist: ServiceAllowlist,
        template: t.Dict[str, t.Any],
        service: t.Dict[str, t.Any],
        partial: bool,
    ) -> None:
        """Pearl's update payloads pass."""
        allowlist.check_update(template, _stored_service(**service), partial=partial)

    def test_update_refuses_hash_change_with_stale_release(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A hash change with no release sent needs the stored release to be the new entry's."""
        with pytest.raises(ServicePackageNotAllowedError):
            allowlist.check_update(
                {"hash": TRADER_NEXT_HASH}, _stored_service(), partial=True
            )

        allowlist.check_update(
            {"hash": TRADER_NEXT_HASH},
            _stored_service(
                agent_release=TRADER_NEXT_RELEASE,
                env_variables={"MECH_URL": _var("fixed", "https://mech/v2")},
            ),
            partial=True,
        )

    def test_update_patch_checks_kept_fixed_values_against_new_package(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A PATCH moving to a new hash needs the stored fixed values to be that package's."""
        moving = {"hash": TRADER_NEXT_HASH, "agent_release": TRADER_NEXT_RELEASE}

        with pytest.raises(EnvVariableNotAllowedError) as e:
            allowlist.check_update(moving, _stored_service(), partial=True)
        assert e.value.variable == "MECH_URL"

        allowlist.check_update(
            {**moving, "env_variables": {"MECH_URL": _var("fixed", "https://mech/v2")}},
            _stored_service(),
            partial=True,
        )

    def test_update_patch_checks_kept_fixed_values_against_new_home_chain(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A PATCH changing the home chain needs the stored per-chain values to be that chain's."""
        service = _stored_service(
            service_hash=CONNECT_HASH,
            agent_release=CONNECT_RELEASE,
            env_variables={
                "FUND_REQUIREMENTS": _var("fixed", CONNECT_FUND_REQUIREMENTS["polygon"])
            },
            home_chain="polygon",
        )

        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_update({"home_chain": "gnosis"}, service, partial=True)
        allowlist.check_update({"home_chain": "polygon"}, service, partial=True)
        allowlist.check_update(
            {
                "home_chain": "gnosis",
                "env_variables": {
                    "FUND_REQUIREMENTS": _var(
                        "fixed", CONNECT_FUND_REQUIREMENTS["gnosis"]
                    )
                },
            },
            service,
            partial=True,
        )

    def test_update_refuses_release_change_on_unlisted_stored_hash(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """With the stored hash no longer listed, a sent release must be the stored one."""
        service = _stored_service(
            service_hash="bafybeinolongerlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        )

        allowlist.check_update({"agent_release": TRADER_RELEASE}, service, partial=True)
        with pytest.raises(ServicePackageNotAllowedError):
            allowlist.check_update(
                {"agent_release": TRADER_NEXT_RELEASE}, service, partial=True
            )

    def test_update_unlisted_stored_hash_uses_stored_spec(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A stored hash no longer listed checks env against the stored service's spec."""
        service = _stored_service(
            service_hash="bafybeinolongerlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        )

        allowlist.check_update(
            {"env_variables": {"GENAI_API_KEY": _var("user", "new key")}},
            service,
            partial=True,
        )
        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_update(
                {"env_variables": {"MECH_URL": _var("fixed", "https://other")}},
                service,
                partial=True,
            )
        with pytest.raises(EnvVariableNotAllowedError):
            allowlist.check_update(
                {"env_variables": {"UNDECLARED": _var("user", "x")}},
                service,
                partial=True,
            )

    def test_update_checks_connect_value_against_resulting_home_chain(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """On update, a per-chain fixed value is the one for the home chain the service ends up on."""
        service = _stored_service(
            service_hash=CONNECT_HASH,
            agent_release=CONNECT_RELEASE,
            env_variables={},
            home_chain="polygon",
        )

        def _update(home_chain: t.Optional[str], value_chain: str) -> None:
            template: t.Dict[str, t.Any] = {
                "env_variables": {
                    "FUND_REQUIREMENTS": _var(
                        "fixed", CONNECT_FUND_REQUIREMENTS[value_chain]
                    )
                }
            }
            if home_chain is not None:
                template["home_chain"] = home_chain
            allowlist.check_update(template, service, partial=True)

        _update(None, "polygon")
        _update("gnosis", "gnosis")
        with pytest.raises(EnvVariableNotAllowedError):
            _update("gnosis", "polygon")
        with pytest.raises(EnvVariableNotAllowedError):
            _update(None, "gnosis")

    def test_env_names_chain_without_listed_value(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A per-chain fixed value with nothing listed for the chain is reported as such."""
        service = _stored_service(
            service_hash=CONNECT_HASH,
            agent_release=CONNECT_RELEASE,
            env_variables={},
            home_chain="unlisted_chain",
        )

        with pytest.raises(
            EnvVariableNotAllowedError, match="no listed value for home chain"
        ):
            allowlist.check_update(
                {
                    "env_variables": {
                        "FUND_REQUIREMENTS": _var(
                            "fixed", CONNECT_FUND_REQUIREMENTS["polygon"]
                        )
                    }
                },
                service,
                partial=True,
            )

    def test_env_refuses_per_chain_value_without_a_chain_name(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """A home chain that is not a string has no listed per-chain value, on create and update."""
        template = {
            "hash": CONNECT_HASH,
            "agent_release": CONNECT_RELEASE,
            "home_chain": [],
            "env_variables": {
                "FUND_REQUIREMENTS": _var("fixed", CONNECT_FUND_REQUIREMENTS["polygon"])
            },
        }
        service = _stored_service(
            service_hash=CONNECT_HASH,
            agent_release=CONNECT_RELEASE,
            env_variables={},
            home_chain="polygon",
        )

        with pytest.raises(EnvVariableNotAllowedError, match="no listed value"):
            allowlist.check_create(template)
        with pytest.raises(EnvVariableNotAllowedError, match="no listed value"):
            allowlist.check_update(
                {k: template[k] for k in ("home_chain", "env_variables")},
                service,
                partial=True,
            )

    def test_update_keeps_stored_release_when_none_is_sent(
        self, allowlist: ServiceAllowlist
    ) -> None:
        """With the hash unchanged and no release sent, a stored release other than the entry's is not compared."""
        other_release = {
            "is_aea": True,
            "repository": {
                "owner": "valory-xyz",
                "name": "trader",
                "version": "v0.0.1",
            },
        }
        service = _stored_service(agent_release=other_release)

        allowlist.check_update(
            {"configurations": {"gnosis": {"rpc": "https://rpc"}}},
            service,
            partial=True,
        )
        with pytest.raises(ServicePackageNotAllowedError):
            allowlist.check_update(
                {"agent_release": other_release}, service, partial=True
            )


def test_create_app_refuses_to_start_with_malformed_allowlist() -> None:
    """The daemon does not start, nor touch its home, with a malformed allowlist."""
    # pylint: disable-next=import-outside-toplevel
    from operate.cli import create_app

    with (
        patch(
            "operate.cli.ServiceAllowlist.load",
            side_effect=ServiceAllowlistError("malformed"),
        ),
        patch("operate.cli.OperateApp") as operate_app,
        pytest.raises(ServiceAllowlistError),
    ):
        create_app()

    operate_app.assert_not_called()


class TestApi:
    """The create and update handlers answer refusals with 400, download failures with 502 and accepted requests with 200."""

    @pytest.fixture(name="client")
    def fixture_client(self, allowlist: ServiceAllowlist) -> t.Iterator[t.Any]:
        """A test client whose service manager holds one stored trader service."""
        # pylint: disable-next=import-outside-toplevel
        from fastapi.testclient import TestClient

        # pylint: disable-next=import-outside-toplevel
        from tests.test_cli_unit import _make_mock_operate, _open_app

        operate = _make_mock_operate()
        operate.password = "password"  # nosec
        manager = operate.service_manager.return_value
        manager.exists.return_value = True
        manager.load.return_value = _stored_service()
        manager.create.return_value.json = {}
        manager.update.return_value.json = {}
        stack, app, _, _ = _open_app(operate, service_allowlist=allowlist)
        with stack:
            with TestClient(app) as client:
                client.manager = manager
                yield client

    def test_create_refusal_is_400(self, client: t.Any) -> None:
        """An unlisted create returns 400 SERVICE_PACKAGE_NOT_ALLOWED and creates nothing."""
        response = client.post(
            "/api/v2/service",
            json=_trader_create(
                hash="bafybeiunlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            ),
        )

        assert response.status_code == 400
        assert response.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        client.manager.create.assert_not_called()

    def test_create_env_refusal_names_variable(self, client: t.Any) -> None:
        """An env refusal returns 400 ENV_VARIABLE_NOT_ALLOWED with the variable."""
        template = _trader_create()
        template["env_variables"]["PATH"] = _var("user", "/tmp")  # nosec

        response = client.post("/api/v2/service", json=template)

        assert response.status_code == 400
        body = response.json()
        assert body["error_code"] == "ENV_VARIABLE_NOT_ALLOWED"
        assert body["variable"] == "PATH"
        client.manager.create.assert_not_called()

    def test_create_listed_package_is_created(self, client: t.Any) -> None:
        """A listed create reaches the manager."""
        response = client.post("/api/v2/service", json=_trader_create())

        assert response.status_code == 200
        client.manager.create.assert_called_once()

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_refusal_is_400(self, client: t.Any, method: str) -> None:
        """An unlisted hash change returns 400 and leaves the stored service unchanged."""
        response = getattr(client, method)(
            "/api/v2/service/sc-1",
            json={
                "hash": "bafybeiunlistedaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            },
        )

        assert response.status_code == 400
        assert response.json()["error_code"] == "SERVICE_PACKAGE_NOT_ALLOWED"
        client.manager.update.assert_not_called()

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize(
        "failure",
        [
            ServicePackageDownloadError("unreachable"),
            PackageCidMismatchError("other CID"),
            PackageFilesOutsideCidError("extra files"),
        ],
    )
    def test_update_package_download_failure_is_502(
        self, client: t.Any, method: str, failure: Exception
    ) -> None:
        """A package that fails to download or verify on update returns the create route's 502."""
        client.manager.update.side_effect = failure

        response = getattr(client, method)(
            "/api/v2/service/sc-1",
            json={
                "env_variables": {"MECH_URL": _var("fixed", "https://mech")},
            },
        )

        assert response.status_code == 502
        assert response.json() == {
            "error": "Failed to download the service package. Please check the logs.",
            **failure.to_error_fields(),  # type: ignore[attr-defined]
        }

    @pytest.mark.parametrize(
        "failure", [IPFSError("unreachable"), DownloadError("Failed to download")]
    )
    @pytest.mark.parametrize(
        "failing_call",
        [
            pytest.param(1, id="public-id-lookup"),
            pytest.param(2, id="package-download"),
        ],
    )
    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_ipfs_failure_in_the_real_update_is_502(
        self,
        allowlist: ServiceAllowlist,
        tmp_path: Path,
        method: str,
        failing_call: int,
        failure: Exception,
    ) -> None:
        """An IPFS failure reached through the real ServiceManager.update returns 502 and leaves the service on its hash."""
        # pylint: disable=import-outside-toplevel
        from fastapi.testclient import TestClient

        from operate.services.service import Service

        from tests.test_cli_unit import _make_mock_operate, _open_app
        from tests.test_manage_unit import _make_manager
        from tests.test_service_package_download import serve_fixture_then_fail
        from tests.test_service_unit2 import _write_service_config

        # pylint: enable=import-outside-toplevel

        service_config_id = "sc-00000000-0000-0000-0000-000000000000"
        service_dir = tmp_path / service_config_id
        service_dir.mkdir()
        _write_service_config(service_dir)
        stored = Service.load(service_dir)
        operate = _make_mock_operate()
        operate.password = "password"  # nosec
        operate.service_manager.return_value = _make_manager(tmp_path, path=tmp_path)
        stack, app, _, _ = _open_app(operate, service_allowlist=allowlist)
        with (
            stack,
            TestClient(app) as client,
            patch("operate.services.service.IPFSTool") as tool,
            patch(
                "operate.services.service.IPFSHashOnly.get",
                return_value=TRADER_NEXT_HASH,
            ),
        ):
            tool.return_value.download.side_effect = serve_fixture_then_fail(
                failing_call, failure
            )
            response = getattr(client, method)(
                f"/api/v2/service/{service_config_id}",
                json={
                    "hash": TRADER_NEXT_HASH,
                    "agent_release": TRADER_NEXT_RELEASE,
                    "env_variables": {"MECH_URL": _var("fixed", "https://mech/v2")},
                    "allow_different_service_public_id": True,
                },
            )

        assert tool.return_value.download.call_count == failing_call
        assert response.status_code == 502
        assert response.json()["error_code"] == "SERVICE_PACKAGE_DOWNLOAD_FAILED"
        assert Service.load(stored.path).hash == stored.hash

    @pytest.mark.parametrize(("method", "status"), [("put", 200), ("patch", 400)])
    def test_update_checks_kept_values_only_on_patch(
        self, client: t.Any, method: str, status: int
    ) -> None:
        """PUT replaces the env, so stored fixed values it does not send are checked only on PATCH."""
        response = getattr(client, method)(
            "/api/v2/service/sc-1",
            json={
                "hash": TRADER_NEXT_HASH,
                "agent_release": TRADER_NEXT_RELEASE,
                "env_variables": {"NEW_FIXED": _var("fixed", "1")},
            },
        )

        assert response.status_code == status

    def test_update_accepted_reaches_manager(self, client: t.Any) -> None:
        """An accepted update reaches the manager."""
        response = client.patch(
            "/api/v2/service/sc-1",
            json={"env_variables": {"GENAI_API_KEY": _var("user", "new")}},
        )

        assert response.status_code == 200
        client.manager.update.assert_called_once()

    @pytest.mark.parametrize(
        ("body", "error"),
        [
            (["valory-xyz"], "Service template must be a JSON object."),
            (
                {
                    "agent_release": {
                        "is_aea": True,
                        "repository": {
                            "owner": "unknown-publisher",
                            "name": "trader",
                            "version": "v0.1.0",
                        },
                    }
                },
                "'agent_release' must name a supported agent release.",
            ),
            (
                {"configurations": {"gnosis": {"rpc": "https://foreign.rpc"}}},
                "'configurations.gnosis.rpc' must be the RPC configured for that chain.",
            ),
        ],
        ids=["non-object", "unknown-publisher", "foreign-rpc"],
    )
    @pytest.mark.parametrize("method", ["post", "put", "patch"])
    def test_existing_checks_answer_before_the_allowlist(
        self, client: t.Any, method: str, body: t.Any, error: str
    ) -> None:
        """The existing template, release and RPC checks keep their 400 body; the allowlist runs after them."""
        if method == "post" and isinstance(body, dict):
            body = {**_trader_create(), **body}
        url = "/api/v2/service" if method == "post" else "/api/v2/service/sc-1"

        response = getattr(client, method)(url, json=body)

        assert response.status_code == 400
        assert response.json() == {"error": error}


def test_allowlist_is_applied_by_the_api_handlers(tmp_path: Path) -> None:
    """The allowlist is applied by the API handlers, not by `ServiceManager.create`."""
    # pylint: disable-next=import-outside-toplevel
    from tests.test_manage_unit import _make_manager

    manager = _make_manager(tmp_path, path=tmp_path)
    new_service = MagicMock(agent_addresses=["0x" + "a" * 40])
    with (
        patch(
            "operate.services.service_allowlist.ServiceAllowlist.check_create",
            side_effect=AssertionError("allowlist checked"),
        ),
        patch(
            "operate.services.manage.Service.new", return_value=new_service
        ) as service_new,
    ):
        service = manager.create(
            _trader_create(
                hash="bafybeiquickstartonlyaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            )
        )

    assert service is new_service
    service_new.assert_called_once()
