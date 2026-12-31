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

"""Service as HTTP resource."""

import json
import multiprocessing
import os
import pickle  # nosec
import platform
import re
import shutil
import stat
import subprocess  # nosec
import sys
import tempfile
import time
import traceback
import typing as t
import uuid
from copy import copy
from dataclasses import dataclass
from json import JSONDecodeError
from multiprocessing.connection import Connection
from pathlib import Path

import requests
from aea.configurations.constants import (
    PRIVATE_KEY,
    SKILL,
)
from aea.helpers.base import IPFS_HASH_REGEX
from aea.helpers.ipfs.base import IPFSHashOnly
from aea.helpers.logging import setup_logger
from aea.helpers.yaml_utils import yaml_dump, yaml_load, yaml_load_all
from aea_cli_ipfs.exceptions import DownloadError
from aea_cli_ipfs.ipfs_client import IPFSError
from aea_cli_ipfs.ipfs_utils import IPFSTool
from autonomy.cli.helpers.deployment import run_deployment, stop_deployment
from autonomy.configurations.constants import DEFAULT_SERVICE_CONFIG_FILE
from autonomy.configurations.loader import apply_env_variables, load_service_config
from autonomy.constants import DEFAULT_KEYS_FILE, DOCKER_COMPOSE_YAML
from autonomy.deploy.base import BaseDeploymentGenerator
from autonomy.deploy.base import ServiceBuilder as BaseServiceBuilder
from autonomy.deploy.constants import (
    AGENT_KEYS_DIR,
    BENCHMARKS_DIR,
    LOG_DIR,
    PERSISTENT_DATA_DIR,
    TM_STATE_DIR,
    VENVS_DIR,
)
from autonomy.deploy.generators.docker_compose.base import DockerComposeGenerator
from autonomy.deploy.generators.kubernetes.base import KubernetesGenerator
from docker import from_env

from operate.constants import (
    AGENT_FUNDS_STATUS_URL,
    AGENT_LOG_RETAINED_RUNS,
    AGENT_LOG_RETENTION_MAX_BYTES,
    AGENT_PERSISTENT_STORAGE_ENV_VAR,
    AGENT_RELEASE_ENV_VAR,
    CONFIG_JSON,
    DEPLOYMENT_AGENT_DIR,
    DEPLOYMENT_DIR,
    DEPLOYMENT_JSON,
    FEED_JSONL,
    FEED_PAGE_LIMIT_DEFAULT,
    FEED_READ_BLOCK_SIZE,
    HEALTHCHECK_JSON,
    KEY_COPY_FILE,
    SERVICE_SAFE_PLACEHOLDER,
    ZERO_ADDRESS,
)
from operate.exceptions import (
    PackageCidMismatchError,
    PackageFilesOutsideCidError,
    PackageOutsideTargetDirError,
    PackageServiceConfigError,
    ServicePackageDownloadError,
)
from operate.keys import KeysManager
from operate.ledger import (
    get_default_ledger_api,
    get_default_rpc,
    make_chain_ledger_api,
)
from operate.ledger.profiles import WRAPPED_NATIVE_ASSET, is_native_erc20_face
from operate.operate_http.exceptions import NotAllowed
from operate.operate_types import (
    AchievementNotification,
    AchievementsNotifications,
    AgentRelease,
    Chain,
    ChainAmounts,
    ChainConfig,
    ChainConfigs,
    DeployedNodes,
    DeploymentConfig,
    DeploymentStatus,
    EnvVariables,
    FeedPage,
    LedgerConfig,
    LedgerConfigs,
    OnChainData,
    OnChainUserParams,
    ServiceEnvProvisionType,
    ServiceTemplate,
)
from operate.redaction import register_user_env_value
from operate.resource import LocalResource
from operate.serialization import BigInt
from operate.services.deployment_runner import (
    run_host_deployment,
    stop_host_deployment,
    without_account_password,
)
from operate.services.service_env import (
    check_env_names,
    check_env_variables,
    declared_env_names,
)
from operate.services.utils import tendermint
from operate.utils import (
    delete_key_file,
    iter_lines_backwards,
    pyinstaller_bundle_root,
    secure_copy_private_key,
    unrecoverable_delete,
    write_private_file,
)
from operate.utils.gnosis import get_asset_balance
from operate.utils.ssl import create_ssl_certificate

# pylint: disable=no-member,redefined-builtin,too-many-instance-attributes,too-many-locals

SAFE_CONTRACT_ADDRESS = "safe_contract_address"
ALL_PARTICIPANTS = "all_participants"
CONSENSUS_THRESHOLD = "consensus_threshold"
SERVICE_CONFIG_VERSION = 9
SERVICE_CONFIG_PREFIX = "sc-"

NON_EXISTENT_MULTISIG = None
NON_EXISTENT_TOKEN = -1

AGENT_TYPE_IDS = {"mech": 37, "optimus": 40, "modius": 40, "trader": 25, "pett_ai": 80}

logger = setup_logger("operate.services.service")
_MAX_LOGGED_RELEASE_VALUE_LEN = 64


def _has_files_outside_cid(path: Path) -> bool:
    """Whether `path` holds files the package CID does not cover (`__pycache__`, `*.pyc`)."""
    return any(
        p.name == "__pycache__" or p.name.endswith(".pyc") for p in path.rglob("*")
    )


def direct_child_path(directory: Path, path: t.Union[str, Path]) -> t.Optional[str]:
    """`path` (relative to `directory`, or absolute) as an absolute path when it is a direct child of `directory`, else `None`."""
    root = os.path.join(os.path.abspath(directory), "")
    child = os.path.abspath(os.path.join(root, path))
    if child.startswith(root) and os.path.dirname(child) == os.path.dirname(root):
        return child
    return None


def download_verified(
    hash_id: str,
    target_dir: Path,
    replaces: t.Optional[Path] = None,
    check: t.Optional[t.Callable[[Path], None]] = None,
) -> Path:
    """Download a package into `target_dir` and, once its CID matches and `check` passes on it, replace any same-named package and `replaces` (a package directory in `target_dir`)."""
    if not re.fullmatch(IPFS_HASH_REGEX, hash_id):
        raise ServicePackageDownloadError(f"{hash_id!r} is not a package CID.")
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target_dir) as temp_dir:
        try:
            package_temp_path = Path(
                IPFSTool().download(hash_id=hash_id, target_dir=temp_dir)
            )
        except (IPFSError, DownloadError) as e:
            raise ServicePackageDownloadError(
                f"Failed to download package {hash_id}: {e}"
            ) from e
        cid = IPFSHashOnly.get(str(package_temp_path))
        if cid != hash_id:
            raise PackageCidMismatchError(
                f"Downloaded package hashes to {cid}, not {hash_id}."
            )
        if _has_files_outside_cid(package_temp_path):
            raise PackageFilesOutsideCidError(
                f"Downloaded package {hash_id} holds files its CID does not cover."
            )
        target = direct_child_path(target_dir, package_temp_path.name)
        if target is None:
            raise PackageOutsideTargetDirError(
                f"Downloaded package {hash_id} is not named as a directory in {target_dir}."
            )
        if check is not None:
            check(package_temp_path)
        if os.path.exists(target):
            shutil.rmtree(target)
        shutil.move(package_temp_path, target)
    if replaces is not None:
        old = direct_child_path(target_dir, replaces)
        if old is not None and old != target and os.path.isdir(old):
            shutil.rmtree(old)
    return Path(target)


def _repository(agent_release: t.Any) -> t.Any:
    """The `repository` an `agent_release` names, or `None`."""
    return agent_release.get("repository") if isinstance(agent_release, dict) else None


def resulting_package_source(
    service: "Service", service_template: t.Any
) -> t.Tuple[t.Any, t.Any]:
    """The package hash and `agent_release` an update with `service_template` leaves `service` on."""
    return (
        service_template.get("hash", service.hash),
        service_template.get("agent_release", service.agent_release),
    )


def changes_package_source(service: "Service", service_template: t.Any) -> bool:
    """Whether an update moves `service` to another package hash or agent release (`is_aea` aside)."""
    resulting_hash, resulting_release = resulting_package_source(
        service, service_template
    )
    return resulting_hash != service.hash or _repository(
        resulting_release
    ) != _repository(service.agent_release)


def _env_check(service_template: ServiceTemplate) -> t.Callable[[Path], None]:
    """A `download_verified` check applying the env rule (`check_env_variables`) to the template's env variables."""

    def check(package_path: Path) -> None:
        check_env_variables(
            service_template.get("env_variables", {}),
            declared_env_names(package_path),
        )

    return check


def mkdirs(build_dir: Path) -> None:
    """Build necessary directories."""
    build_dir.mkdir(exist_ok=True)
    for dir_path in [
        (PERSISTENT_DATA_DIR,),
        (PERSISTENT_DATA_DIR, LOG_DIR),
        (PERSISTENT_DATA_DIR, TM_STATE_DIR),
        (PERSISTENT_DATA_DIR, BENCHMARKS_DIR),
        (PERSISTENT_DATA_DIR, VENVS_DIR),
        (AGENT_KEYS_DIR,),
    ]:
        path = Path(build_dir, *dir_path)
        path.mkdir()
        try:
            os.chown(path, 1000, 1000)
        except (PermissionError, AttributeError):  # pragma: nocover
            continue


def remove_service_network(service_name: str, force: bool = True) -> None:
    """Remove service network cache."""
    client = from_env()
    network_names = (
        f"deployment_service_{service_name}_localnet",
        f"abci_build_service_{service_name}_localnet",
    )
    for network in client.networks.list(greedy=True):
        if network.attrs["Name"] not in network_names:
            continue

        if force:
            for container in network.attrs["Containers"]:
                print(f"Killing {container}")
                client.api.kill(container=container)

        print("Deleting network: " + network.attrs["Name"])
        client.api.remove_network(net_id=network.attrs["Id"])


# TODO: Backport to autonomy
class ServiceBuilder(BaseServiceBuilder):
    """Service builder patch."""

    def try_update_runtime_params(  # pragma: no cover
        self,
        multisig_address: t.Optional[str] = None,
        agent_instances: t.Optional[t.List[str]] = None,
        consensus_threshold: t.Optional[int] = None,
        service_id: t.Optional[int] = None,
    ) -> None:
        """Try and update setup parameters."""

        param_overrides: t.List[t.Tuple[str, t.Any]] = []
        if multisig_address is not None:
            param_overrides.append(
                (SAFE_CONTRACT_ADDRESS, multisig_address),
            )

        if agent_instances is not None:
            param_overrides.append(
                (ALL_PARTICIPANTS, agent_instances),
            )

        if consensus_threshold is not None:
            param_overrides.append(
                (CONSENSUS_THRESHOLD, consensus_threshold),
            )

        overrides = copy(self.service.overrides)
        for override in overrides:
            (
                override,
                component_id,
                has_multiple_overrides,
            ) = self.service.process_metadata(
                configuration=override,
            )

            if component_id.component_type.value == SKILL:
                self._try_update_setup_data(
                    data=param_overrides,
                    override=override,
                    skill_id=component_id.public_id,
                    has_multiple_overrides=has_multiple_overrides,
                )
                self._try_update_tendermint_params(
                    override=override,
                    skill_id=component_id.public_id,
                    has_multiple_overrides=has_multiple_overrides,
                )
                if service_id is not None:
                    if has_multiple_overrides:
                        os.environ["ON_CHAIN_SERVICE_ID"] = str(service_id)
                    else:
                        override["models"]["params"]["args"][
                            "on_chain_service_id"
                        ] = service_id

            override["type"] = component_id.package_type.value
            override["public_id"] = str(component_id.public_id)

        self.service.overrides = overrides


class ServiceHelper:
    """Service config helper."""

    def __init__(self, path: Path) -> None:
        """Initialize object."""
        self.path = path
        self.config = load_service_config(service_path=path)
        self.config.overrides = apply_env_variables(
            self.config.overrides, os.environ.copy()
        )

    def ledger_configs(self) -> LedgerConfigs:
        """Get ledger configs."""
        ledger_configs = {}
        for override in self.config.overrides:
            if (
                override["type"] == "connection"
                and "valory/ledger" in override["public_id"]
            ):
                if 0 in override:  # take the values from the first config
                    override = override[0]

                for _, config in override["config"]["ledger_apis"].items():
                    # TODO chain name is inferred from the chain_id. The actual id provided on service.yaml is ignored.
                    chain = Chain.from_id(chain_id=config["chain_id"])  # type: ignore
                    ledger_configs[chain.value] = LedgerConfig(
                        rpc=config["address"],
                        chain=chain,
                    )
        return ledger_configs

    def deployment_config(self) -> DeploymentConfig:
        """Returns deployment config."""
        return DeploymentConfig(self.config.json.get("deployment", {}))  # type: ignore


# TODO: Port back to open-autonomy
class HostDeploymentGenerator(BaseDeploymentGenerator):
    """Host deployment."""

    output_name: str = "runtime.json"
    deployment_type: str = "host"

    def generate_config_tendermint(
        self,
    ) -> "HostDeploymentGenerator":  # pragma: no cover
        """Generate tendermint configuration."""
        tmhome = str(self.build_dir / "node")
        tendermint_executable = str(
            shutil.which("tendermint"),
        )
        env = {}
        env["PATH"] = os.path.dirname(sys.executable) + ":" + os.environ["PATH"]
        tendermint_executable = str(
            Path(os.path.dirname(sys.executable)) / "tendermint"
        )

        if platform.system() == "Windows":
            env["PATH"] = os.path.dirname(sys.executable) + ";" + os.environ["PATH"]
            tendermint_executable = str(
                Path(os.path.dirname(sys.executable)) / "tendermint.exe"
            )

        if pyinstaller_bundle_root() is None:
            # we dont run inside pyinstaller, mean DEV mode!
            tendermint_executable = "tendermint"
            if platform.system() == "Windows":
                tendermint_executable = "tendermint.exe"

        subprocess.run(  # pylint: disable=subprocess-run-check # nosec
            args=[
                tendermint_executable,
                "--home",
                tmhome,
                "init",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        # TODO: Dynamic port allocation
        params = {
            "TMHOME": tmhome,
            "TMSTATE": str(self.build_dir / "tm_state"),
            "P2P_LADDR": "tcp://localhost:26656",
            "RPC_LADDR": "tcp://localhost:26657",
            "PROXY_APP": "tcp://localhost:26658",
            "CREATE_EMPTY_BLOCKS": "true",
            "USE_GRPC": "false",
            "FLASK_APP": "tendermint:create_server",
        }
        (self.build_dir / "tendermint.json").write_text(
            json.dumps(params, indent=2),
            encoding="utf-8",
        )
        shutil.copy(
            tendermint.__file__.replace(".pyc", ".py"),
            self.build_dir / "tendermint.py",
        )
        return self

    def generate(
        self,
        image_version: t.Optional[str] = None,
        use_hardhat: bool = False,
        use_acn: bool = False,
    ) -> "HostDeploymentGenerator":
        """Generate agent and tendermint configurations"""
        self.build_dir.mkdir(exist_ok=True, parents=True)
        (self.build_dir / DEPLOYMENT_AGENT_DIR).mkdir(exist_ok=True, parents=True)
        agent = self.service_builder.generate_agent(agent_n=0)
        agent = {key: f"{value}" for key, value in agent.items()}
        (self.build_dir / "agent.json").write_text(
            json.dumps(agent, indent=2),
            encoding="utf-8",
        )
        return self

    def _populate_keys(self) -> None:
        """Populate the keys directory"""
        # TODO: Add multiagent support
        kp, *_ = t.cast(t.List[t.Dict[str, str]], self.service_builder.keys)
        key = kp[PRIVATE_KEY]
        keys_file = self.build_dir / KEY_COPY_FILE
        write_private_file(keys_file, key)

    def _populate_keys_multiledger(self) -> None:
        """Populate the keys directory with multiple set of keys"""

    def populate_private_keys(self) -> "DockerComposeGenerator":
        """Populate the private keys to the build directory for host mapping."""
        if self.service_builder.multiledger:
            self._populate_keys_multiledger()
        else:
            self._populate_keys()
        return self


def key_copy_paths(service_path: Path) -> t.Tuple[Path, Path, Path]:
    """The keys JSON, the built key file and the agent's copy of it that a host build writes in a service folder."""
    build = service_path / DEPLOYMENT_DIR
    return (
        service_path / DEFAULT_KEYS_FILE,
        build / KEY_COPY_FILE,
        build / DEPLOYMENT_AGENT_DIR / KEY_COPY_FILE,
    )


def _is_link(path: Path) -> bool:
    """Whether ``path`` is a symlink or, on Windows, any reparse point, such as an NTFS directory junction; a path that cannot be checked counts as one."""
    try:
        status = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        logger.error(
            f"Could not check whether {path} is a link, so it is treated as one; private key material may remain on disk.",
            exc_info=True,
        )
        return True
    attributes = getattr(status, "st_file_attributes", 0)  # Set on Windows only.
    return stat.S_ISLNK(status.st_mode) or bool(
        attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _link_on_the_way(path: Path, service_path: Path) -> t.Optional[Path]:
    """The first link among ``path`` and its folders up to and including ``service_path``, if any."""
    for part in (path, *path.parents):
        if _is_link(part):
            return part
        if part == service_path:
            break
    return None


def remove_key_copies(service_path: Path) -> None:
    """Remove the agent key copies a host build leaves in a service folder; a copy reached through a symlink or reparse point is left alone, so its target is never overwritten."""
    for key_copy in key_copy_paths(service_path):
        link = _link_on_the_way(key_copy, service_path)
        if link is not None:
            logger.warning(
                f"Not removing the agent key copy at {key_copy}: {link} is, or may be, a symlink or reparse point."
            )
            continue
        delete_key_file(key_copy, logger)


def agent_release_version(service: "Service") -> t.Optional[str]:
    """The release tag in the service's agent_release, or None when it has none; an unusable one is logged."""
    repository = _repository(service.agent_release)
    if repository is None:
        return None
    if not isinstance(repository, dict):
        _warn_unusable_release(service, "repository", repository)
        return None
    version = repository.get("version")
    if version is None:
        return None
    if isinstance(version, str) and version:
        return version
    _warn_unusable_release(service, "repository.version", version)
    return None


def agent_environment(
    service: "Service", base: t.Mapping[str, str]
) -> t.Dict[str, str]:
    """The environment the agent runs with: base without the account password or an inherited AGENT_RELEASE_VERSION, then the service's env entries."""
    env = without_account_password(base)
    env.pop(AGENT_RELEASE_ENV_VAR, None)
    env.update(service.env_variables_as_environment())
    return env


def _warn_unusable_release(service: "Service", field: str, value: t.Any) -> None:
    """Log a stored agent_release field that cannot give a release tag."""
    logger.warning(
        f"Service {service.service_config_id}: agent_release.{field} "
        f"{repr(value)[:_MAX_LOGGED_RELEASE_VALUE_LEN]} ({type(value).__name__}) "
        f"is not a usable release tag; {AGENT_RELEASE_ENV_VAR} will not be set."
    )


@dataclass
class Deployment(LocalResource):
    """Deployment resource for a service."""

    status: DeploymentStatus
    nodes: DeployedNodes
    path: Path

    _file = DEPLOYMENT_JSON

    @staticmethod
    def new(path: Path) -> "Deployment":
        """
        Create a new deployment

        :param path: Path to service
        :return: Deployment object
        """
        deployment = Deployment(
            status=DeploymentStatus.CREATED,
            nodes=DeployedNodes(agent=[], tendermint=[]),
            path=path,
        )
        deployment.store()
        return deployment

    @classmethod
    def load(cls, path: Path) -> "Deployment":
        """Load a service"""
        return super().load(path)  # type: ignore

    def _previous_agent_run_log_path(self, generation: int) -> Path:
        """Get the path of the n-th newest retained run log (1 is the newest)."""
        # The newest keeps the historical name: Pearl's log export reads
        # `prev_log.txt` literally, so renaming it would drop the previous run
        # out of the exported bundle.
        if generation == 1:
            return self.path / "prev_log.txt"
        return self.path / f"prev_log_{generation}.txt"

    def _rotate_previous_agent_run_logs(self) -> None:
        """Age every retained run log by one generation, dropping the oldest."""
        self._previous_agent_run_log_path(AGENT_LOG_RETAINED_RUNS).unlink(
            missing_ok=True
        )
        for generation in range(AGENT_LOG_RETAINED_RUNS - 1, 0, -1):
            retained_path = self._previous_agent_run_log_path(generation)
            if retained_path.exists():
                retained_path.replace(self._previous_agent_run_log_path(generation + 1))

    def _enforce_retained_agent_run_log_cap(self) -> None:
        """Drop the oldest retained run logs until the rest fit the cap."""
        remaining_bytes = AGENT_LOG_RETENTION_MAX_BYTES
        cap_reached = False
        for generation in range(1, AGENT_LOG_RETAINED_RUNS + 1):
            retained_path = self._previous_agent_run_log_path(generation)
            if not retained_path.exists():
                continue
            retained_bytes = retained_path.stat().st_size
            # Trimming prefers the most recent runs, so once one run overflows the
            # cap it and every older one go -- rather than keeping an older run
            # that happens to fit in what is left.
            cap_reached = cap_reached or retained_bytes > remaining_bytes
            if cap_reached:
                retained_path.unlink()
                continue
            remaining_bytes -= retained_bytes

    @staticmethod
    def _copy_log_tail(source_path: Path, destination_path: Path) -> None:
        """Copy a run log, keeping at most the cap's worth of its tail, notice included."""
        source_bytes = source_path.stat().st_size
        if source_bytes <= AGENT_LOG_RETENTION_MAX_BYTES:
            shutil.copy(source_path, destination_path)
            return
        # Say that the file was truncated: a reader who cannot tell truncation
        # from absence is back to reasoning from missing evidence.
        notice = f"[truncated: the run wrote {source_bytes} bytes]\n".encode()
        kept_bytes = AGENT_LOG_RETENTION_MAX_BYTES - len(notice)
        with (
            source_path.open("rb") as source,
            destination_path.open("wb") as destination,
        ):
            destination.write(notice)
            source.seek(source_bytes - kept_bytes)
            shutil.copyfileobj(source, destination)

    def copy_previous_agent_run_logs(self) -> None:
        """Retain the finished agent run's log without discarding the earlier ones."""
        source_path = self.path / DEPLOYMENT_DIR / DEPLOYMENT_AGENT_DIR / "log.txt"
        # An empty log is not evidence, and rotating it in would age real
        # evidence out -- the failure this retention exists to prevent.
        if not source_path.exists() or source_path.stat().st_size == 0:
            return
        self._rotate_previous_agent_run_logs()
        self._copy_log_tail(source_path, self._previous_agent_run_log_path(1))
        self._enforce_retained_agent_run_log_cap()

    def _build_kubernetes(  # pragma: no cover
        self, keys_manager: KeysManager, force: bool = True
    ) -> None:
        """Build kubernetes deployment."""
        k8s_build = self.path / DEPLOYMENT_DIR / "abci_build_k8s"
        if k8s_build.exists() and force:
            shutil.rmtree(k8s_build)
        mkdirs(build_dir=k8s_build)

        service = Service.load(path=self.path)
        keys_file = self.path / DEFAULT_KEYS_FILE
        keys_file.write_text(
            json.dumps(
                [
                    keys_manager.get_decrypted(address)
                    for address in service.agent_addresses
                ],
                indent=4,
            ),
            encoding="utf-8",
        )
        builder = ServiceBuilder.from_dir(
            path=service.package_absolute_path,
            keys_file=keys_file,
            number_of_agents=len(service.agent_addresses),
        )
        unrecoverable_delete(keys_file)
        builder.deployment_type = KubernetesGenerator.deployment_type
        (
            KubernetesGenerator(
                service_builder=builder,
                build_dir=k8s_build.resolve(),
                use_tm_testnet_setup=True,
                image_author=builder.service.author,
            )
            .generate()
            .generate_config_tendermint()
            .write_config()
            .populate_private_keys()
        )
        print(f"Kubernetes deployment built on {k8s_build.resolve()}\n")

    def _build_docker(  # pragma: no cover
        self,
        keys_manager: KeysManager,
        force: bool = True,
        chain: t.Optional[str] = None,
    ) -> None:
        """Build docker deployment."""
        service = Service.load(path=self.path)
        # Remove network from cache if exists, this will raise an error
        # if the service is still running so we can do an early exit
        remove_service_network(
            service_name=service.helper.config.name,
            force=force,
        )

        build = self.path / DEPLOYMENT_DIR
        if build.exists() and not force:
            return
        if build.exists() and force:
            self.copy_previous_agent_run_logs()
            shutil.rmtree(build)
        mkdirs(build_dir=build)

        keys_file = self.path / DEFAULT_KEYS_FILE
        keys_file.write_text(
            json.dumps(
                [
                    keys_manager.get_decrypted(address)
                    for address in service.agent_addresses
                ],
                indent=4,
            ),
            encoding="utf-8",
        )
        try:
            builder = ServiceBuilder.from_dir(
                path=service.package_absolute_path,
                keys_file=keys_file,
                number_of_agents=len(service.agent_addresses),
            )
            unrecoverable_delete(keys_file)
            builder.deployment_type = DockerComposeGenerator.deployment_type
            builder.try_update_abci_connection_params()

            if not chain:
                chain = service.home_chain

            chain_config = service.chain_configs[chain]
            chain_data = chain_config.chain_data

            builder.try_update_runtime_params(
                multisig_address=chain_data.multisig,
                agent_instances=chain_data.instances,
                service_id=chain_data.token,
                consensus_threshold=None,
            )

            # build docker-compose deployment
            (
                DockerComposeGenerator(
                    service_builder=builder,
                    build_dir=build.resolve(),
                    use_tm_testnet_setup=True,
                    image_author=os.getenv(
                        "DOCKER_IMAGE_AUTHOR", builder.service.author
                    ),
                )
                .generate()
                .generate_config_tendermint()
                .write_config()
                .populate_private_keys()
            )
            print(f"Docker Compose deployment built on {build.resolve()} \n")

        except Exception as e:
            shutil.rmtree(build)
            raise e

        with (build / DOCKER_COMPOSE_YAML).open("r", encoding="utf-8") as stream:
            deployment = yaml_load(stream=stream)

        self.nodes = DeployedNodes(
            agent=[
                service for service in deployment["services"] if "_abci_" in service
            ],
            tendermint=[
                service for service in deployment["services"] if "_tm_" in service
            ],
        )

        _volumes = []
        for volume, mount in (
            service.helper.deployment_config().get("volumes", {}).items()
        ):
            (build / volume).mkdir(exist_ok=True)
            _volumes.append(f"./{volume}:{mount}:Z")

        for node in deployment["services"]:
            if "abci" in node:
                deployment["services"][node]["volumes"].extend(_volumes)
                new_mappings = []
                for mapping in deployment["services"][node]["volumes"]:
                    if mapping.startswith("./data"):
                        (self.path / "persistent_data").mkdir(
                            exist_ok=True, parents=True
                        )
                        mapping = mapping.replace("./data", "../persistent_data")

                    new_mappings.append(mapping)

                deployment["services"][node]["volumes"] = new_mappings

        with (build / DOCKER_COMPOSE_YAML).open("w", encoding="utf-8") as stream:
            yaml_dump(data=deployment, stream=stream)

        self.status = DeploymentStatus.BUILT
        self.store()

    def _clear_host_build(self, force: bool) -> bool:
        """Stop and remove an existing host build when `force` is set; whether a build should follow."""
        build = self.path / DEPLOYMENT_DIR
        if build.exists() and not force:
            return False

        if build.exists() and force:
            stop_host_deployment(build_dir=build)
            # sleep needed to ensure all processes closed/killed otherwise it will block directory removal on windows
            time.sleep(3)
            try:
                self.copy_previous_agent_run_logs()
            except OSError:
                logger.warning(
                    "Failed to retain the previous agent run log", exc_info=True
                )
            try:
                shutil.rmtree(build)
            except Exception:  # pylint: disable=broad-except
                logger.debug(
                    "Failed to remove build dir on first attempt, retrying...",
                    exc_info=True,
                )
                time.sleep(3)
                shutil.rmtree(build)
        return True

    def _build_host(  # pragma: no cover
        self,
        keys: t.List[t.Dict],
        chain: t.Optional[str] = None,
        with_tm: bool = True,
    ) -> None:
        """Build host deployment."""
        build = self.path / DEPLOYMENT_DIR
        service = Service.load(path=self.path)
        if service.helper.config.number_of_agents > 1:
            raise RuntimeError(
                "Host deployment currently only supports single agent deployments"
            )

        if not chain:
            chain = service.home_chain

        chain_config = service.chain_configs[chain]
        chain_data = chain_config.chain_data

        keys_file, built_key_file, agent_key_file = key_copy_paths(self.path)
        write_private_file(keys_file, json.dumps(keys, indent=4))
        try:
            builder = ServiceBuilder.from_dir(
                path=service.package_absolute_path,
                keys_file=keys_file,
                number_of_agents=len(service.agent_addresses),
            )
            builder.deployment_type = HostDeploymentGenerator.deployment_type
            builder.try_update_abci_connection_params()
            builder.try_update_runtime_params(
                multisig_address=chain_data.multisig,
                agent_instances=chain_data.instances,
                service_id=chain_data.token,
                consensus_threshold=None,
            )

            deployement_generator = HostDeploymentGenerator(
                service_builder=builder,
                build_dir=build.resolve(),
                use_tm_testnet_setup=True,
            )
            if with_tm:
                deployement_generator.generate_config_tendermint()

            deployement_generator.generate()
            deployement_generator.populate_private_keys()

            # Add keys securely
            secure_copy_private_key(src=built_key_file, dst=agent_key_file)

        except Exception as e:
            if build.exists():
                shutil.rmtree(build)
            raise e
        finally:
            delete_key_file(keys_file, logger)

        self.status = DeploymentStatus.BUILT
        self.store()

    def build(  # pylint: disable=too-many-arguments
        self,
        keys_manager: KeysManager,
        key_secret: str,
        use_docker: bool = False,
        use_kubernetes: bool = False,
        force: bool = True,
        chain: t.Optional[str] = None,
    ) -> None:
        """
        Build a deployment

        :param key_secret: Secret the host deployment's key copy is encrypted with, in place of the account password.
        :param use_docker: Use a Docker Compose deployment. If True, then no host deployment.
        :param use_kubernetes: Build Kubernetes deployment. If True, then no host deployment.
        :param force: Remove existing deployment and build a new one
        :param chain: Chain to set runtime parameters on the deployment (home_chain if not provided).
        :return: Deployment object
        """
        # TODO: Maybe remove usage of chain and use home_chain always?
        service = Service.load(path=self.path)
        check_env_names(service.env_variables)

        if use_docker or use_kubernetes:
            original_env = os.environ.copy()
            try:
                ssl_key_path, ssl_cert_path = create_ssl_certificate(
                    ssl_dir=service.path / PERSISTENT_DATA_DIR / "ssl"
                )
                service.update_env_variables_values(
                    {
                        "STORE_PATH": "/data",
                        "SSL_KEY_PATH": (
                            Path("/data") / "ssl" / ssl_key_path.name
                        ).as_posix(),
                        "SSL_CERT_PATH": (
                            Path("/data") / "ssl" / ssl_cert_path.name
                        ).as_posix(),
                    }
                )
                os.environ.pop(AGENT_RELEASE_ENV_VAR, None)
                service.consume_env_variables()
                if use_docker:
                    self._build_docker(
                        keys_manager=keys_manager, force=force, chain=chain
                    )
                if use_kubernetes:
                    self._build_kubernetes(keys_manager=keys_manager, force=force)
            finally:
                os.environ.clear()
                os.environ.update(original_env)
        else:
            ssl_key_path, ssl_cert_path = create_ssl_certificate(
                ssl_dir=service.path / DEPLOYMENT_DIR / "ssl"
            )
            service.update_env_variables_values(
                {
                    "SSL_KEY_PATH": str(ssl_key_path),
                    "SSL_CERT_PATH": str(ssl_cert_path),
                }
            )
            # Stopped here, not in the child, so the deployment manager's state stays in this process.
            if not self._clear_host_build(force=force):
                return
            self._build_host_in_child_process(
                env=agent_environment(service, os.environ),
                keys=[
                    keys_manager.get_encrypted_with(address, key_secret)
                    for address in service.agent_addresses
                ],
                chain=chain,
                with_tm=service.agent_release["is_aea"],
            )

    def _build_host_in_child_process(
        self,
        env: t.Dict[str, str],
        keys: t.List[t.Dict],
        chain: t.Optional[str],
        with_tm: bool,
    ) -> None:
        """Run `_build_host` in a child process with `env`, so this process's environment is left as is."""
        receiver, sender = multiprocessing.Pipe(duplex=False)
        process = multiprocessing.Process(
            target=self._run_host_build,
            args=(sender, env, keys, chain, with_tm),
        )
        process.start()
        sender.close()
        reported = False
        error: t.Optional[BaseException] = None
        child_traceback: t.Optional[str] = None
        try:
            error, child_traceback = receiver.recv()
            reported = True
        except EOFError:
            pass
        finally:
            receiver.close()
            process.join()
        if error is not None:
            logger.error(
                f"Host build of service {self.path.name} failed in the child process:\n{child_traceback}"
            )
            raise error
        # A child that reported success may still exit non-zero (aea + PyInstaller exit hooks on Linux), so the code counts only when nothing was reported.
        if not reported:
            message = f"Host build of service {self.path.name} exited with code {process.exitcode} without reporting a result."
            logger.error(message)
            raise RuntimeError(message)
        if process.exitcode != 0:
            logger.warning(
                f"Host build of service {self.path.name} reported success but exited with code {process.exitcode}."
            )
        self.status = Deployment.load(path=self.path).status

    def _run_host_build(  # pragma: no cover
        self,
        sender: Connection,
        env: t.Dict[str, str],
        keys: t.List[t.Dict],
        chain: t.Optional[str],
        with_tm: bool,
    ) -> None:
        """Child-process entry point of a host build; sends back `(error, traceback)`, both `None` on success, with an unpicklable error replaced by `RuntimeError("<type>: <message>")`."""
        error: t.Optional[BaseException] = None
        child_traceback: t.Optional[str] = None
        try:
            os.environ.clear()
            os.environ.update(env)
            self._build_host(keys=keys, chain=chain, with_tm=with_tm)
        except Exception as e:  # pylint: disable=broad-except
            error = e
            child_traceback = traceback.format_exc()
        try:
            pickle.loads(pickle.dumps(error))  # nosec
        except Exception:  # pylint: disable=broad-except
            error = RuntimeError(f"{type(error).__name__}: {error}")
        sender.send((error, child_traceback))
        sender.close()

    def start(
        self,
        key_secret: str,
        use_docker: bool = False,
        is_aea: bool = True,
    ) -> None:
        """Start the service"""
        if self.status != DeploymentStatus.BUILT:
            raise NotAllowed(
                f"The deployment is in {self.status}; It needs to be in {DeploymentStatus.BUILT} status"
            )

        self.status = DeploymentStatus.DEPLOYING
        self.store()

        try:
            if use_docker:
                run_deployment(
                    build_dir=self.path / DEPLOYMENT_DIR,
                    detach=True,
                    project_name=self.path.name,
                )
            else:
                run_host_deployment(
                    build_dir=self.path / DEPLOYMENT_DIR,
                    key_secret=key_secret,
                    is_aea=is_aea,
                )
        except Exception:
            self.status = DeploymentStatus.BUILT
            self.store()
            raise

        self.status = DeploymentStatus.DEPLOYED
        self.store()

    def stop(
        self,
        use_docker: bool = False,
        force: bool = False,
        is_aea: bool = True,
    ) -> None:
        """Stop the deployment."""
        if self.status != DeploymentStatus.DEPLOYED and not force:
            return

        self.status = DeploymentStatus.STOPPING
        self.store()

        try:
            if use_docker:
                stop_deployment(
                    build_dir=self.path / DEPLOYMENT_DIR,
                    project_name=self.path.name,
                )
            else:
                stop_host_deployment(
                    build_dir=self.path / DEPLOYMENT_DIR, is_aea=is_aea
                )
        except Exception:
            # Never leave the deployment persisted in the transient STOPPING
            # state. A stop that raises (e.g. "Service already in transition")
            # would otherwise wedge the service so it can be neither started nor
            # stopped from the UI. BUILT is the recoverable terminal state, and
            # mirrors the failure handling in start().
            self.status = DeploymentStatus.BUILT
            self.store()
            raise

        self.status = DeploymentStatus.BUILT
        self.store()

    def recover_stale_transition_status(self) -> bool:
        """Reset a status left transient by a crash, to be called at startup.

        A middleware process killed mid-transition (e.g. SIGKILL while the
        agent is being set up) can leave the persisted status in DEPLOYING or
        STOPPING. Such a service is wedged: it can be neither started nor
        stopped from the UI. At startup no deployment from this fresh process
        is running yet, so any transient status is stale and is reset to the
        recoverable BUILT state. Returns True if a reset was performed.
        """
        if self.status in (DeploymentStatus.DEPLOYING, DeploymentStatus.STOPPING):
            self.status = DeploymentStatus.BUILT
            self.store()
            return True
        return False

    def delete(self) -> None:
        """Delete the deployment."""
        if self.status == DeploymentStatus.DEPLOYED:
            raise ValueError(
                f"Cannot delete a deployment in {self.status} state. "
                "Stop the service first."
            )

        build = self.path / DEPLOYMENT_DIR
        if not build.exists():
            self.status = DeploymentStatus.DELETED
            self.store()
            return

        shutil.rmtree(build)
        self.status = DeploymentStatus.DELETED
        self.store()


@dataclass
class Service(LocalResource):
    """Service class."""

    name: str
    version: int
    service_config_id: str
    path: Path
    package_path: Path
    hash: str
    hash_history: t.Dict[int, str]
    agent_release: AgentRelease
    agent_addresses: t.List[str]
    home_chain: str
    chain_configs: ChainConfigs
    description: str
    env_variables: EnvVariables

    _helper: t.Optional[ServiceHelper] = None
    _deployment: t.Optional[Deployment] = None

    _file = CONFIG_JSON

    @property
    def json(self) -> t.Dict:
        """To dictionary object, as the HTTP API returns it."""
        obj = self._stored_json
        for chain_config in obj["chain_configs"].values():
            del chain_config["chain_data"]["initial_funding_due"]
        return obj

    @property
    def _stored_json(self) -> t.Dict:
        obj = super().json
        obj["service_public_id"] = self.service_public_id()
        return obj

    @staticmethod
    def determine_agent_id(service_name: str) -> int:
        """Determine the appropriate agent ID based on service name."""
        service_name_lower = service_name.lower()
        if "mech" in service_name_lower:
            return AGENT_TYPE_IDS["mech"]
        if "optimus" in service_name_lower:
            return AGENT_TYPE_IDS["optimus"]
        if "modius" in service_name_lower:
            return AGENT_TYPE_IDS["modius"]
        return AGENT_TYPE_IDS["trader"]

    @classmethod
    def load(cls, path: Path) -> "Service":
        """Load a service"""
        service: Service = super().load(path)  # type: ignore
        service.register_user_env_values()
        return service

    def register_user_env_values(self) -> None:
        """Hold every user-entered env value, so it is redacted from the output."""
        for name, attributes in self.env_variables.items():
            value = attributes.get("value")
            if (
                attributes.get("provision_type") == ServiceEnvProvisionType.USER
                and value is not None
            ):
                register_user_env_value(name, value)

    @property
    def helper(self) -> ServiceHelper:
        """Get service helper."""
        if self._helper is None:
            self._helper = ServiceHelper(path=self.package_absolute_path)
        return t.cast(ServiceHelper, self._helper)

    @property
    def deployment(self) -> Deployment:
        """Load deployment object for the service."""
        if not (self.path / DEPLOYMENT_JSON).exists():
            self._deployment = Deployment.new(path=self.path)
        try:
            self._deployment = Deployment.load(path=self.path)
        except JSONDecodeError:
            self._deployment = Deployment.new(path=self.path)
        return t.cast(Deployment, self._deployment)

    @property
    def package_absolute_path(self) -> Path:
        """Get the package_absolute_path."""
        self._ensure_package_exists()
        package_absolute_path = self.path / self.package_path
        return package_absolute_path

    def _ensure_package_exists(self) -> None:
        package_absolute_path = self.path / self.package_path
        if (
            not package_absolute_path.exists()
            or not (package_absolute_path / DEFAULT_SERVICE_CONFIG_FILE).exists()
        ):
            target_path = download_verified(hash_id=self.hash, target_dir=self.path)
            self.package_path = Path(target_path.name)
            self.store()

    @staticmethod
    def new(
        agent_addresses: t.List[str],
        service_template: ServiceTemplate,
        storage: Path,
        check_env: bool = True,
    ) -> "Service":
        """Create a new service; with `check_env`, `_env_check` runs on its package."""

        service_config_id = Service.get_new_service_config_id(storage)
        path = storage / service_config_id
        path.mkdir()
        try:
            service = Service._new_in(
                path=path,
                service_config_id=service_config_id,
                agent_addresses=agent_addresses,
                service_template=service_template,
                check_env=check_env,
            )
            service.register_user_env_values()
            service.store()
        except Exception:
            # deepcode ignore PT: target is storage/sc-<uuid4>
            shutil.rmtree(path, ignore_errors=True)
            raise
        return service

    @staticmethod
    def _new_in(  # pylint: disable=too-many-locals
        path: Path,
        service_config_id: str,
        agent_addresses: t.List[str],
        service_template: ServiceTemplate,
        check_env: bool = True,
    ) -> "Service":
        """Download the service package into `path` and build the service."""
        package_absolute_path = download_verified(
            hash_id=service_template["hash"],
            target_dir=path,
            check=_env_check(service_template) if check_env else None,
        )

        chain_configs = {}
        for chain_str, config in service_template["configurations"].items():
            chain = Chain(chain_str)
            ledger_config = LedgerConfig(
                rpc=get_default_rpc(Chain(chain_str)), chain=chain
            )
            ledger_config.rpc = config["rpc"]

            chain_data = OnChainData(
                instances=[],
                token=NON_EXISTENT_TOKEN,
                multisig=NON_EXISTENT_MULTISIG,
                user_params=OnChainUserParams.from_json(config),  # type: ignore
            )

            chain_configs[chain_str] = ChainConfig(
                ledger_config=ledger_config,
                chain_data=chain_data,
            )

        current_timestamp = int(time.time())
        return Service(
            version=SERVICE_CONFIG_VERSION,
            service_config_id=service_config_id,
            name=service_template["name"],
            description=service_template["description"],
            hash=service_template["hash"],
            agent_addresses=agent_addresses,
            home_chain=service_template["home_chain"],
            hash_history={current_timestamp: service_template["hash"]},
            chain_configs=chain_configs,
            path=package_absolute_path.parent,
            package_path=Path(package_absolute_path.name),
            env_variables=service_template["env_variables"],
            agent_release=service_template["agent_release"],
        )

    def service_public_id(self, include_version: bool = True) -> str:
        """Get the public id (based on the service hash)."""
        with (self.package_absolute_path / DEFAULT_SERVICE_CONFIG_FILE).open(
            "r", encoding="utf-8"
        ) as fp:
            service_yaml, *_ = yaml_load_all(fp)

        public_id = f"{service_yaml['author']}/{service_yaml['name']}"

        if include_version:
            public_id += f":{service_yaml['version']}"

        return public_id

    @staticmethod
    def get_service_public_id(
        hash: str, temp_dir: t.Optional[Path] = None, include_version: bool = True
    ) -> str:
        """
        Get the service public ID from IPFS based on the hash.

        :param hash: The IPFS hash of the service.
        :param dir: Optional directory path where the temporary download folder will be created.
                    If None, a system-default temporary directory will be used.
        :return: The public ID of the service in the format "author/name:version".
        """
        with tempfile.TemporaryDirectory(dir=temp_dir) as path:
            package_path = download_verified(hash_id=hash, target_dir=Path(path))

            with (package_path / DEFAULT_SERVICE_CONFIG_FILE).open(
                "r", encoding="utf-8"
            ) as fp:
                service_yaml, *_ = yaml_load_all(fp)

            public_id = f"{service_yaml['author']}/{service_yaml['name']}"

            if include_version:
                public_id += f":{service_yaml['version']}"

            return public_id

    @staticmethod
    def get_new_service_config_id(path: Path) -> str:
        """Get a new service config id that does not clash with any directory in path."""
        while True:
            service_config_id = f"{SERVICE_CONFIG_PREFIX}{uuid.uuid4()}"
            new_path = path.parent / service_config_id
            if not new_path.exists():
                return service_config_id

    def get_latest_healthcheck(self) -> t.Dict:
        """Return the latest stored healthcheck.json"""
        healthcheck_json_path = self.path / HEALTHCHECK_JSON

        if not healthcheck_json_path.exists():
            return {}

        try:
            with open(healthcheck_json_path, "r", encoding="utf-8") as file:
                healthcheck = json.load(file)

            if isinstance(healthcheck, dict) and healthcheck:
                # Rewritten only on a successful probe, so its age separates a
                # live round list from one frozen when the agent died.
                healthcheck["age_seconds"] = max(
                    0.0, time.time() - healthcheck_json_path.stat().st_mtime
                )
            return healthcheck
        except (IOError, json.JSONDecodeError) as e:
            return {"error": f"Error reading healthcheck.json: {e}"}

    def remove_latest_healthcheck(self) -> None:
        """Remove the latest healthcheck.json, if it exists"""
        healthcheck_json_path = self.path / HEALTHCHECK_JSON

        if healthcheck_json_path.exists():
            try:
                healthcheck_json_path.unlink()
            except Exception as e:  # pylint: disable=broad-except
                print(f"Exception deleting {healthcheck_json_path}: {e}")

    def _agent_store_path(self) -> Path:
        """Return the agent's persistent storage directory (its STORE_PATH)."""
        return Path(
            self.env_variables.get(
                AGENT_PERSISTENT_STORAGE_ENV_VAR, {"value": "."}
            ).get("value", ".")
        )

    def get_agent_performance(self) -> t.Dict:
        """Return the agent activity"""

        # Default values
        agent_performance: t.Dict[str, t.Any] = {
            "timestamp": None,
            "metrics": [],
            "last_activity": None,
            "last_chat_message": None,
        }

        agent_performance_json_path = (
            self._agent_store_path() / "agent_performance.json"
        )

        if agent_performance_json_path.exists():
            try:
                with open(agent_performance_json_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    agent_performance.update(data)
                else:
                    logger.warning(
                        f"Invalid agent_performance.json: root is {type(data).__name__}, content preview: {str(data)[:100]!r}."
                    )
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Cannot read file 'agent_performance.json': {e}")

        return dict(sorted(agent_performance.items()))

    def get_feed_page(
        self, before: t.Optional[int] = None, limit: int = FEED_PAGE_LIMIT_DEFAULT
    ) -> FeedPage:
        """Return up to `limit` feed entries with an id below `before`, oldest first.

        :param before: only return entries with a smaller id; None for the newest.
        :param limit: the maximum number of entries to return.
        :return: the entries, and whether an older entry exists.
        """
        entries: t.List[t.Dict[str, t.Any]] = []
        has_more = False
        try:
            with open(self._agent_store_path() / FEED_JSONL, "rb") as file:
                for line in iter_lines_backwards(file, FEED_READ_BLOCK_SIZE):
                    entry = self._parse_feed_line(line)
                    if entry is None or (before is not None and entry["id"] >= before):
                        continue
                    if len(entries) == limit:
                        has_more = True
                        break
                    entries.append(entry)
        except FileNotFoundError:
            # The agent has not written its first entry yet.
            pass

        entries.reverse()
        return {"entries": entries, "has_more": has_more}

    @staticmethod
    def _parse_feed_line(line: bytes) -> t.Optional[t.Dict[str, t.Any]]:
        """Parse a feed.jsonl line, or return None if it is not a feed entry."""
        try:
            entry = json.loads(line)
            # Reject what parses but cannot be sent: NaN, 1e400, a lone "\ud83d".
            json.dumps(entry, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            return None
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("id"), int)
            or isinstance(entry["id"], bool)
        ):
            return None
        return entry

    def _load_achievements_notifications(
        self,
    ) -> t.Tuple[AchievementsNotifications, t.Dict[str, t.Any]]:
        if not AchievementsNotifications.exists_at(self.path):
            AchievementsNotifications(
                path=self.path,
                notifications={},
            ).store()

        achievements_notifications: AchievementsNotifications = t.cast(
            AchievementsNotifications, AchievementsNotifications.load(self.path)
        )

        agent_performance_json_path = (
            self._agent_store_path() / "agent_performance.json"
        )

        agent_achievements: t.Dict[str, t.Any] = {}
        if agent_performance_json_path.exists():
            try:
                with open(agent_performance_json_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        data_achievements = data.get("achievements", {}) or {}
                        agent_achievements = data_achievements.get("items", {}) or {}
                    else:
                        logger.warning(
                            f"Invalid agent_performance.json: root is {type(data).__name__}, content preview: {str(data)[:100]!r}."
                        )
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Cannot read file 'agent_performance.json': {e}")

            save_changes = False
            for achievement_id in agent_achievements:
                if achievement_id not in achievements_notifications.notifications:
                    achievements_notifications.notifications[achievement_id] = (
                        AchievementNotification(
                            achievement_id=achievement_id,
                            acknowledged=False,
                            acknowledgement_timestamp=0,
                        )
                    )
                    save_changes = True

            if save_changes:
                achievements_notifications.store()

        return achievements_notifications, agent_achievements

    def get_achievements_notifications(
        self, include_acknowledged: bool
    ) -> t.List[t.Dict]:
        """Return the achievements notifications"""

        achievements_notifications, agent_achievements = (
            self._load_achievements_notifications()
        )

        output: t.Dict[str, t.Dict] = {}

        for (
            achievement_id,
            achievement_notification,
        ) in achievements_notifications.notifications.items():
            acknowledged = achievement_notification.acknowledged
            if not acknowledged or (acknowledged and include_acknowledged):
                if achievement_id in agent_achievements:
                    output[achievement_id] = achievement_notification.json
                    output[achievement_id].update(agent_achievements[achievement_id])
                else:
                    logger.warning(
                        f"Achievement {achievement_id} from notifications database is not present in agent achievements file (Corrupted file?)."
                    )

        return list(output.values())

    def acknowledge_achievement(self, achievement_id: str) -> None:
        """Acknowledge an achievement id"""

        achievements_notifications, _ = self._load_achievements_notifications()

        if achievement_id not in achievements_notifications.notifications:
            raise KeyError(
                f"Achievement {achievement_id} does not exist for service {self.service_config_id}."
            )

        achievement_notification = achievements_notifications.notifications[
            achievement_id
        ]

        if achievement_notification.acknowledged:
            raise ValueError(
                f"Achievement {achievement_id} was already acknowledged for service {self.service_config_id}."
            )

        achievement_notification.acknowledgement_timestamp = int(time.time())
        achievement_notification.acknowledged = True
        achievements_notifications.store()

    def update(
        self,
        service_template: ServiceTemplate,
        allow_different_service_public_id: bool = False,
        partial_update: bool = False,
        check_env: bool = True,
    ) -> None:
        """Update service; with `check_env`, `_env_check` runs on the package it ends on."""

        resulting_hash, resulting_release = resulting_package_source(
            self, service_template
        )
        check_package = _env_check(service_template) if check_env else None
        if check_package is not None and resulting_hash == self.hash:
            try:
                check_package(self.package_absolute_path)
                check_package = None
            except PackageServiceConfigError as e:
                logger.warning(
                    f"Stored package of {self.service_config_id} is unreadable ({e}); "
                    f"checking the fresh download of {resulting_hash}, which replaces it."
                )

        target_hash = service_template.get("hash")
        if target_hash:
            target_service_public_id = Service.get_service_public_id(
                target_hash, self.path
            )

            if not allow_different_service_public_id and (
                self.service_public_id() != target_service_public_id
            ):
                raise ValueError(
                    f"Trying to update a service with a different public id: {self.service_public_id()=} {self.hash=} {target_service_public_id=} {target_hash=}."
                )

        package_absolute_path = download_verified(
            hash_id=resulting_hash,
            target_dir=self.path,
            replaces=(
                (self.path / self.package_path) if self.package_path.name else None
            ),
            check=check_package,
        )
        self.package_path = Path(package_absolute_path.name)

        self.hash = resulting_hash

        # hash_history - Only update if latest inserted hash is different
        if self.hash_history[max(self.hash_history.keys())] != self.hash:
            current_timestamp = int(time.time())
            self.hash_history[current_timestamp] = self.hash

        self.home_chain = service_template.get("home_chain", self.home_chain)
        self.description = service_template.get("description", self.description)
        self.name = service_template.get("name", self.name)

        self.agent_release = resulting_release

        # env_variables
        if partial_update:
            for var, attrs in service_template.get("env_variables", {}).items():
                self.env_variables.setdefault(var, {}).update(attrs)
        else:
            self.env_variables = service_template["env_variables"]
        self.register_user_env_values()

        # chain_configs
        # TODO support remove chains for non-partial updates
        # TODO ensure all and only existing chains are passed for non-partial updates
        ledger_configs = ServiceHelper(path=self.package_absolute_path).ledger_configs()
        for chain, new_config in service_template.get("configurations", {}).items():
            if chain in self.chain_configs:
                # Existing chain: keep its on-chain data (instances, token, multisig).
                if new_config.get("rpc"):
                    self.chain_configs[chain].ledger_config.rpc = new_config["rpc"]

                if partial_update:
                    config = self.chain_configs[chain].chain_data.user_params.json
                    config.update(new_config)
                else:
                    config = new_config

                self.chain_configs[
                    chain
                ].chain_data.user_params = OnChainUserParams.from_json(
                    config  # type: ignore
                )
            else:
                # The template is providing a chain configuration that does
                # not currently exist in this service - copy all config as
                # when creating a new service.
                ledger_config = ledger_configs[chain]
                ledger_config.rpc = new_config["rpc"]

                chain_data = OnChainData(
                    instances=[],
                    token=NON_EXISTENT_TOKEN,
                    multisig=NON_EXISTENT_MULTISIG,
                    user_params=OnChainUserParams.from_json(new_config),  # type: ignore
                )

                self.chain_configs[chain] = ChainConfig(
                    ledger_config=ledger_config,
                    chain_data=chain_data,
                )

        self.store()

    def update_user_params_from_template(
        self, service_template: ServiceTemplate
    ) -> None:
        """Update user params from template."""
        for chain, config in service_template["configurations"].items():
            self.chain_configs[
                chain
            ].chain_data.user_params = OnChainUserParams.from_json(
                config  # type: ignore
            )

            self.chain_configs[chain].ledger_config.rpc = config["rpc"]

        self.store()

    def env_variables_as_environment(self) -> t.Dict[str, str]:
        """The service's env variables as process environment entries; only its release tag may set AGENT_RELEASE_VERSION."""
        environment = {
            env_var: str(attributes.get("value", ""))
            for env_var, attributes in self.env_variables.items()
        }
        version = agent_release_version(self)
        if version is None:
            environment.pop(AGENT_RELEASE_ENV_VAR, None)
        else:
            environment[AGENT_RELEASE_ENV_VAR] = version
        return environment

    def consume_env_variables(self) -> None:
        """Consume (apply) environment variables.

        Note that this method modifies os.environ. Consider if you need a backup of os.environ before using this method.
        """
        os.environ.update(self.env_variables_as_environment())

    def update_env_variables_values(
        self, env_var_to_value: t.Dict[str, t.Any], except_if_undefined: bool = False
    ) -> None:
        """
        Updates and stores the values of the env variables to override service.yaml on the deployment.

        This method does not apply the variables to the environment. Use consume_env_variables to apply the
        env variables.
        """

        updated = False
        for var, value in env_var_to_value.items():
            value_str = str(value)
            attributes = self.env_variables.get(var)
            if (
                attributes
                and self.env_variables[var]["provision_type"]
                == ServiceEnvProvisionType.COMPUTED
                and attributes["value"] != value_str
            ):
                attributes["value"] = value_str
                updated = True
            elif except_if_undefined:
                raise ValueError(
                    f"Trying to set value for an environment variable ({var}) not present on service configuration {self.service_config_id}."
                )

        if updated:
            self.store()

    def get_initial_funding_amounts(self) -> ChainAmounts:
        """Get funding amounts as a dict structure."""
        amounts = ChainAmounts()

        for chain_str, chain_config in self.chain_configs.items():
            fund_requirements = chain_config.chain_data.user_params.fund_requirements
            service_safe = chain_config.chain_data.multisig

            if service_safe is None or service_safe == ZERO_ADDRESS:
                service_safe = SERVICE_SAFE_PLACEHOLDER

            chain_amounts = amounts.setdefault(chain_str, {})
            for asset, req in fund_requirements.items():
                chain_amounts.setdefault(service_safe, {})[asset] = req.safe
                for agent_address in self.agent_addresses:
                    chain_amounts.setdefault(agent_address, {})[asset] = req.agent
                    if (
                        service_safe == SERVICE_SAFE_PLACEHOLDER
                        and asset == ZERO_ADDRESS
                    ):
                        chain_amounts[agent_address][
                            asset
                        ] *= 2  # double the agent requirement if service safe is not funded for native token, to ensure agents have enough for fees

        return amounts

    def set_wallet_to_fund(self, chain: str, wallet: str) -> None:
        """Set a new Agent Wallet, with its whole initial funding due."""
        chain_data = self.chain_configs[chain].chain_data
        chain_data.multisig = wallet
        chain_data.initial_funding_due = self.get_initial_funding_amounts()[chain]

    def settle_initial_funding(
        self, chain: str, sent: t.Dict[str, t.Dict[str, int]]
    ) -> None:
        """Drop what is due of the initial funding and was sent in full by one payment."""
        chain_data = self.chain_configs[chain].chain_data
        paid = {
            (address, asset.lower()): amount
            for address, assets in sent.items()
            for asset, amount in assets.items()
        }
        due: t.Dict[str, t.Dict[str, BigInt]] = {}
        for address, assets in (chain_data.initial_funding_due or {}).items():
            for asset, amount in assets.items():
                # A smaller payment changes nothing: a retry takes the balance off.
                if paid.get((address, asset.lower()), 0) < amount:
                    due.setdefault(address, {})[asset] = amount
        chain_data.initial_funding_due = due or None

    def get_balances(
        self,
        unify_wrapped_native_tokens: bool = True,
        only_chain: t.Optional[Chain] = None,
    ) -> ChainAmounts:
        """Get balances of the agent addresses and service safe.

        :param unify_wrapped_native_tokens: Whether to consider wrapped native tokens as native tokens.
        :param only_chain: The only chain to read, instead of all of them.
        """
        initial_funding_amounts = self.get_initial_funding_amounts()
        if only_chain is not None:
            initial_funding_amounts = ChainAmounts(
                {only_chain.value: initial_funding_amounts[only_chain.value]}
            )

        # Create ledger APIs using service's custom RPCs from chain_configs
        ledger_apis = {}
        for chain_str in initial_funding_amounts.keys():
            chain = Chain.from_string(chain_str)
            if chain_str in self.chain_configs:
                rpc = self.chain_configs[chain_str].ledger_config.rpc
                ledger_apis[chain_str] = make_chain_ledger_api(chain, rpc=rpc)
            else:
                # Fallback to default if chain_config doesn't exist (shouldn't happen)
                ledger_apis[chain_str] = get_default_ledger_api(chain)

        absolute_balances = ChainAmounts(
            {
                chain_str: {
                    address: {
                        asset: get_asset_balance(
                            ledger_api=ledger_apis[chain_str],
                            asset_address=asset,
                            address=address,
                            raise_on_invalid_address=False,
                        )
                        for asset in tokens
                    }
                    for address, tokens in addresses.items()
                }
                for chain_str, addresses in initial_funding_amounts.items()
            }
        )
        if unify_wrapped_native_tokens:
            for chain_str, addresses in absolute_balances.items():
                chain = Chain.from_string(chain_str)
                wrapped_asset = WRAPPED_NATIVE_ASSET[chain]
                for address, assets in addresses.items():
                    if ZERO_ADDRESS in assets or wrapped_asset in assets:
                        if ZERO_ADDRESS not in assets:
                            assets[ZERO_ADDRESS] = 0

                    if is_native_erc20_face(chain, wrapped_asset):
                        if wrapped_asset in assets:
                            assets[ZERO_ADDRESS] = max(
                                assets[ZERO_ADDRESS], assets.pop(wrapped_asset)
                            )
                    elif wrapped_asset in assets:
                        assets[ZERO_ADDRESS] += assets[wrapped_asset]
                        del assets[wrapped_asset]
                    else:
                        assets[ZERO_ADDRESS] += get_asset_balance(
                            ledger_api=ledger_apis[chain_str],
                            asset_address=wrapped_asset,
                            address=address,
                            raise_on_invalid_address=False,
                        )

        return absolute_balances

    def get_funding_requests(self) -> ChainAmounts:
        """Get funding amounts requested by the agent."""
        agent_response = {}
        funding_requests = ChainAmounts()

        if self.deployment.status != DeploymentStatus.DEPLOYED:
            return funding_requests

        try:
            resp = requests.get(AGENT_FUNDS_STATUS_URL, timeout=10)
            resp.raise_for_status()
            agent_response = resp.json()
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                f"[FUNDING MANAGER] Cannot read url {AGENT_FUNDS_STATUS_URL}: {e}"
            )

        for chain_str, addresses in agent_response.items():
            if chain_str not in self.chain_configs:
                logger.warning(
                    f"[FUNDING MANAGER] Service {self.service_config_id} requested funding"
                    f" for unknown chain '{chain_str}' — skipping."
                    f" Known chains: {list(self.chain_configs)}"
                )
                continue

            for address, assets in addresses.items():
                if (
                    address not in self.agent_addresses
                    and address != self.chain_configs[chain_str].chain_data.multisig
                ):
                    raise ValueError(
                        f"Service {self.service_config_id} asked funding for an unknown address {address} on chain {chain_str}."
                    )

                funding_requests.setdefault(chain_str, {})
                funding_requests[chain_str].setdefault(address, {})
                for asset, amounts in assets.items():
                    try:
                        funding_requests[chain_str][address][asset] = BigInt(
                            amounts["deficit"]
                        )
                    except (ValueError, TypeError):
                        logger.warning(
                            f"[FUNDING MANAGER] Invalid funding amount {amounts['deficit']} for asset {asset} on chain {chain_str} for address {address}. Setting to 0."
                        )
                        funding_requests[chain_str][address][asset] = 0

        return funding_requests
