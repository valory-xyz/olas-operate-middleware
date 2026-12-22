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
"""The env variables a service may set."""

import typing as t
from pathlib import Path

import yaml
from aea.configurations.constants import DEFAULT_SERVICE_CONFIG_FILE
from aea.helpers.env_vars import ENV_VARIABLE_RE
from aea.helpers.yaml_utils import yaml_load_all

from operate.exceptions import EnvVariableNotAllowedError, PackageServiceConfigError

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


def is_forbidden_env_name(name: str) -> bool:
    """Whether an env variable name may never be set for a service."""
    upper = name.upper()
    return upper in FORBIDDEN_ENV_NAMES or upper.startswith(FORBIDDEN_ENV_PREFIXES)


def check_env_names(names: t.Iterable[str]) -> None:
    """Raise unless every env variable name may be set for a service."""
    for name in names:
        if is_forbidden_env_name(name):
            raise EnvVariableNotAllowedError(name, "may not be set for a service")


def _string_values(node: t.Any) -> t.Iterator[str]:
    """Every string value nested in a YAML document."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _string_values(value)
    elif isinstance(node, list):
        for value in node:
            yield from _string_values(value)


def service_yaml_documents(package_path: Path) -> t.List[t.Any]:
    """Every document of the package's service.yaml, as written: the service, then its overrides.

    :raises PackageServiceConfigError: when the file can't be read or parsed.
    """
    config_path = package_path / DEFAULT_SERVICE_CONFIG_FILE
    try:
        with config_path.open("r", encoding="utf-8") as fp:
            documents = yaml_load_all(fp)
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise PackageServiceConfigError(
            f"{config_path} is not a readable service configuration: {e}"
        ) from e
    if not documents:
        raise PackageServiceConfigError(f"{config_path} has no service document")
    return documents


def declared_env_names(package_path: Path) -> frozenset[str]:
    """The names of whole-value ${NAME…} placeholders in the override documents of the package's service.yaml."""
    names = set()
    for value in _string_values(service_yaml_documents(package_path)[1:]):
        match = ENV_VARIABLE_RE.fullmatch(value)
        if match is not None and match.group(2):
            names.add(match.group(2))
    return frozenset(names)


def _utf8_size(value: str) -> t.Optional[int]:
    """The UTF-8 size of `value`; `None` when it is not valid text (e.g. a lone surrogate)."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def check_env_variables(env_variables: t.Any, declared: frozenset[str]) -> None:
    """Raise EnvVariableNotAllowedError unless every variable is declared, not forbidden, and a string within the size cap."""
    if not isinstance(env_variables, dict):
        raise EnvVariableNotAllowedError("env_variables", "must be a JSON object")
    for name, attributes in env_variables.items():
        check_env_names((name,))
        if name not in declared:
            raise EnvVariableNotAllowedError(name, "is not declared by the package")
        if not isinstance(attributes, dict):
            raise EnvVariableNotAllowedError(name, "must be a JSON object")
        value = attributes.get("value")
        size = _utf8_size(value) if isinstance(value, str) else None
        if size is None or size > ENV_VALUE_MAX_BYTES:
            raise EnvVariableNotAllowedError(
                name, f"must be a string of at most {ENV_VALUE_MAX_BYTES} bytes"
            )
