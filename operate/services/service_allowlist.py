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
"""The service packages, agent releases and env variables the API accepts."""

import json
import re
import typing as t
from pathlib import Path

from aea.helpers.base import IPFS_HASH_REGEX
from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter, ValidationError
from typing_extensions import TypedDict

from operate.data import DATA_DIR
from operate.exceptions import (
    EnvVariableNotAllowedError,
    ServiceAllowlistError,
    ServicePackageNotAllowedError,
)
from operate.operate_types import Chain, ServiceEnvProvisionType

if t.TYPE_CHECKING:  # pragma: no cover
    from operate.services.service import Service


SERVICE_ALLOWLIST_PATH = DATA_DIR / "service_allowlist.json"
ENV_VALUE_MAX_BYTES = 16 * 1024

FORBIDDEN_ENV_NAMES = frozenset(
    {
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
    }
)
FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON")

_STRICT = ConfigDict(extra="forbid", strict=True)


def _package_cid(value: str) -> str:
    """Return `value` when it is a package CID."""
    if not re.fullmatch(IPFS_HASH_REGEX, value):
        raise ValueError(f"{value!r} is not a package CID")
    return value


def _allowed_env_name(name: str) -> str:
    """Return `name` when a service may set it."""
    if is_forbidden_env_name(name):
        raise ValueError(f"{name!r} may not be set for a service")
    return name


def _chain_name(value: str) -> str:
    """Return `value` when it names a chain."""
    Chain(value)
    return value


class FixedValueEnv(TypedDict):
    """A fixed env variable with one value."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    provision_type: t.Literal["fixed"]
    value: str


class FixedByChainEnv(TypedDict):
    """A fixed env variable with one value per home chain."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    provision_type: t.Literal["fixed"]
    value_by_chain: t.Annotated[
        t.Dict[t.Annotated[str, AfterValidator(_chain_name)], str], Field(min_length=1)
    ]


class OpenEnv(TypedDict):
    """A user or computed env variable, whose value is not fixed."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    provision_type: t.Literal["user", "computed"]


class ListedRepository(TypedDict):
    """The repository of a listed agent release (`AgentReleaseRepo`, validated strictly)."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    owner: str
    name: str
    version: str


class ListedAgentRelease(TypedDict):
    """The agent release listed for a package (`AgentRelease`, validated strictly)."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    is_aea: bool
    repository: ListedRepository


FixedEnv = t.Union[FixedValueEnv, FixedByChainEnv]
EnvSpec = t.Dict[
    t.Annotated[str, AfterValidator(_allowed_env_name)], t.Union[FixedEnv, OpenEnv]
]


class AllowlistEntry(TypedDict):
    """One accepted service package."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    hash: t.Annotated[str, AfterValidator(_package_cid)]
    agent_release: ListedAgentRelease
    env_variables: EnvSpec


class ServiceAllowlistFile(TypedDict):
    """The shipped allowlist file."""

    __pydantic_config__ = _STRICT  # type: ignore[misc]

    version: t.Literal[1]
    services: t.List[AllowlistEntry]


_FILE_ADAPTER = TypeAdapter(ServiceAllowlistFile)
_ENTRIES_ADAPTER = TypeAdapter(t.List[AllowlistEntry])


def is_forbidden_env_name(name: str) -> bool:
    """Whether an env variable name may never be set for a service."""
    upper = name.upper()
    return upper in FORBIDDEN_ENV_NAMES or upper.startswith(FORBIDDEN_ENV_PREFIXES)


def check_env_names(names: t.Iterable[str]) -> None:
    """Raise unless every env variable name may be set for a service."""
    for name in names:
        if is_forbidden_env_name(name):
            raise EnvVariableNotAllowedError(name, "may not be set for a service")


def _stored_env_spec(service: "Service") -> EnvSpec:
    """The env spec a stored service carries, for packages no longer listed."""
    spec: EnvSpec = {}
    for name, attributes in service.env_variables.items():
        provision_type = attributes.get("provision_type")
        if provision_type == ServiceEnvProvisionType.FIXED:
            spec[name] = t.cast(
                FixedValueEnv,
                {
                    "provision_type": ServiceEnvProvisionType.FIXED.value,
                    "value": attributes.get("value", ""),
                },
            )
        else:
            spec[name] = t.cast(
                OpenEnv,
                {"provision_type": getattr(provision_type, "value", provision_type)},
            )
    return spec


def _check_fixed_value(
    name: str, value: t.Any, declared: FixedEnv, home_chain: t.Any
) -> None:
    """Raise unless `value` is the one `declared` lists for `home_chain`."""
    expected: t.Optional[str] = None
    if "value" in declared:
        expected = t.cast(FixedValueEnv, declared)["value"]
    elif isinstance(home_chain, str):
        expected = t.cast(FixedByChainEnv, declared)["value_by_chain"].get(home_chain)
    if expected is None:
        raise EnvVariableNotAllowedError(
            name, f"has no listed value for home chain {home_chain!r}"
        )
    if value != expected:
        raise EnvVariableNotAllowedError(
            name, "must keep the value the package declares"
        )


def _utf8_size(value: str) -> t.Optional[int]:
    """The UTF-8 size of `value`; `None` when it is not valid text (e.g. a lone surrogate)."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def check_env_variables(env_variables: t.Any, spec: EnvSpec, home_chain: t.Any) -> None:
    """Raise unless every sent env variable is declared by `spec` and keeps its rules."""
    if not isinstance(env_variables, dict):
        raise EnvVariableNotAllowedError("env_variables", "must be a JSON object")
    for name, attributes in env_variables.items():
        if is_forbidden_env_name(name):
            raise EnvVariableNotAllowedError(name, "may not be set for a service")
        declared = spec.get(name)
        if declared is None:
            raise EnvVariableNotAllowedError(name, "is not declared by the package")
        if not isinstance(attributes, dict):
            raise EnvVariableNotAllowedError(name, "must be a JSON object")
        provision_type = declared["provision_type"]
        if attributes.get("provision_type") != provision_type:
            raise EnvVariableNotAllowedError(
                name, f"must have provision type '{provision_type}'"
            )
        value = attributes.get("value")
        if provision_type == ServiceEnvProvisionType.FIXED.value:
            _check_fixed_value(name, value, t.cast(FixedEnv, declared), home_chain)
            continue
        size = _utf8_size(value) if isinstance(value, str) else None
        if size is None or size > ENV_VALUE_MAX_BYTES:
            raise EnvVariableNotAllowedError(
                name, f"must be a string of at most {ENV_VALUE_MAX_BYTES} bytes"
            )


class ServiceAllowlist:
    """The service packages the create and update API accept, by hash."""

    def __init__(self, entries: t.Iterable[AllowlistEntry]) -> None:
        """Initialize from entries, validated as `load` validates the file's."""
        try:
            validated = _ENTRIES_ADAPTER.validate_python(list(entries))
        except ValidationError as e:
            raise ServiceAllowlistError(
                f"Invalid service allowlist entries: {e}"
            ) from e
        self._entries: t.Dict[str, AllowlistEntry] = {}
        for entry in validated:
            if entry["hash"] in self._entries:
                raise ServiceAllowlistError(f"Duplicate hash {entry['hash']}.")
            self._entries[entry["hash"]] = entry

    @classmethod
    def load(cls, path: Path = SERVICE_ALLOWLIST_PATH) -> "ServiceAllowlist":
        """Load and validate the allowlist file."""
        try:
            data = _FILE_ADAPTER.validate_python(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, ValidationError) as e:
            raise ServiceAllowlistError(
                f"Invalid service allowlist at {path}: {e}"
            ) from e
        return cls(data["services"])

    def entry(self, service_hash: t.Any) -> t.Optional[AllowlistEntry]:
        """The entry for a package hash, if listed."""
        if not isinstance(service_hash, str):
            return None
        return self._entries.get(service_hash)

    def check_create(self, template: t.Dict) -> None:
        """Raise unless a create request names a listed package, its release and env."""
        entry = self.entry(template.get("hash"))
        if entry is None or template.get("agent_release") != entry["agent_release"]:
            raise ServicePackageNotAllowedError(
                f"The service package {template.get('hash')} and its agent release must be a listed pair."
            )
        check_env_variables(
            template.get("env_variables", {}),
            entry["env_variables"],
            template.get("home_chain"),
        )

    def check_update(
        self, template: t.Dict, service: "Service", *, partial: bool
    ) -> None:
        """Raise unless an update moves only to a listed package and keeps the release and env rules of the package it ends on."""
        resulting_hash = template.get("hash", service.hash)
        hash_changed = resulting_hash != service.hash
        resulting_home_chain = template.get("home_chain", service.home_chain)
        entry = self.entry(resulting_hash)
        if hash_changed and entry is None:
            raise ServicePackageNotAllowedError(
                f"The service package {resulting_hash} must be a listed package."
            )

        expected_release = (
            entry["agent_release"] if entry is not None else service.agent_release
        )
        if ("agent_release" in template or hash_changed) and template.get(
            "agent_release", service.agent_release
        ) != expected_release:
            raise ServicePackageNotAllowedError(
                f"The agent release must be the one listed for the service package {resulting_hash}."
            )

        spec = (
            entry["env_variables"] if entry is not None else _stored_env_spec(service)
        )
        sent = template.get("env_variables", {})
        check_env_variables(sent, spec, resulting_home_chain)
        if partial and (hash_changed or resulting_home_chain != service.home_chain):
            for name, attributes in service.env_variables.items():
                declared = spec.get(name)
                if (
                    name in sent
                    or declared is None
                    or declared["provision_type"] != ServiceEnvProvisionType.FIXED.value
                ):
                    continue
                _check_fixed_value(
                    name,
                    attributes.get("value"),
                    t.cast(FixedEnv, declared),
                    resulting_home_chain,
                )
