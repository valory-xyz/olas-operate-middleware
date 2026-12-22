#!/usr/bin/env python3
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
"""Source code to run and stop deployments created."""

import ctypes
import json
import multiprocessing
import os
import platform
import shutil  # nosec
import socket
import subprocess  # nosec
import sys  # nosec
import time
import typing as t
from abc import ABC, ABCMeta, abstractmethod
from contextlib import suppress
from enum import Enum
from io import TextIOWrapper
from pathlib import Path
from typing import Any, Dict, List, Type
from venv import main as venv_cli

import psutil
import requests
from aea.__version__ import __version__ as aea_version
from aea.helpers.logging import setup_logger
from autonomy.__version__ import __version__ as autonomy_version

from operate import _is_usable_ca_bundle_path, constants, get_runtime_ca_bundle_env
from operate.utils import pyinstaller_bundle_root, secure_copy_private_key
from operate.utils.pid_file import (
    PIDFileError,
    StalePIDFile,
    read_pid_file,
    read_raw_pid,
    remove_pid_file,
    write_pid_file,
)

from .agent_assets import AgentAssetManager, get_agent_code_path, get_agent_runner_path

# On Linux /proc/<pid>/cmdline is world-readable, so a key secret passed via
# argv is visible to every local user for the whole agent lifetime. Binaries
# advertising this flag read the key secret from the first line of stdin instead.
PASSWORD_STDIN_ARG = "--password-stdin"  # nosec B105

logger = setup_logger(name="operate.deployment_runner")


def no_window_creationflags() -> int:
    """Return the creation flags that keep a child from flashing a console on Windows."""
    return 0x08000000 if platform.system() == "Windows" else 0  # CREATE_NO_WINDOW


def inject_runtime_ca_bundle(env: Dict[str, str]) -> Dict[str, str]:
    """Ensure spawned processes inherit the runtime CA bundle settings."""
    bundle_env = get_runtime_ca_bundle_env()
    updated_env = dict(env)
    if not bundle_env:
        if platform.system() == "Windows":
            for key in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
                current_value = updated_env.get(key)
                if current_value is not None and not _is_usable_ca_bundle_path(
                    current_value
                ):
                    updated_env.pop(key, None)
        return updated_env

    for key, value in bundle_env.items():
        current_value = updated_env.get(key)
        if not _is_usable_ca_bundle_path(current_value):
            updated_env[key] = value
    return updated_env


def without_account_password(env: t.Mapping[str, str]) -> Dict[str, str]:
    """A copy of ``env`` without any variable that can carry the account password."""
    return {
        name: value
        for name, value in env.items()
        if name not in constants.ACCOUNT_PASSWORD_ENV_VARS
    }


def _agent_runner_help(binary: str, timeout: float) -> subprocess.CompletedProcess:
    """Run ``<binary> --help``, with stderr merged into stdout."""
    return subprocess.run(  # nosec
        [binary, "--help"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=without_account_password(os.environ),
        timeout=timeout,
        check=False,
        creationflags=no_window_creationflags(),
    )


class AgentRunnerProbeError(Exception):
    """The agent runner's --help probe could not complete; the start must not guess."""


class AgentRunnerCapabilities(t.TypedDict):
    """What a ``--help`` probe found, stored next to the runner binary."""

    sha256: str
    password_stdin: bool


def _stored_password_stdin(binary: Path, sha256: str) -> t.Optional[bool]:
    """The stored probe result for this exact binary, or None."""
    path = AgentAssetManager.capabilities_path(binary)
    try:
        stored = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning(
            f"Could not read the stored {PASSWORD_STDIN_ARG} probe result {path}: {e}"
        )
        return None
    if (
        isinstance(stored, dict)
        and stored.get("sha256") == sha256
        and isinstance(stored.get("password_stdin"), bool)
    ):
        return stored["password_stdin"]
    return None


def _store_password_stdin(binary: Path, sha256: str, password_stdin: bool) -> None:
    """Store a probe result; a failure only costs the next start a probe."""
    try:
        AgentAssetManager.capabilities_path(binary).write_text(
            json.dumps(
                AgentRunnerCapabilities(sha256=sha256, password_stdin=password_stdin)
            ),
            encoding="utf-8",
        )
    except OSError as e:
        logger.warning(
            f"Could not store the {PASSWORD_STDIN_ARG} probe result of {binary}: {e}"
        )


def is_github_rate_limited(exc: BaseException) -> bool:
    """Check whether an exception is a GitHub rate-limit response.

    Primary limits answer 403, secondary limits 429.
    """
    return isinstance(exc, requests.HTTPError) and getattr(
        exc.response, "status_code", None
    ) in (403, 429)


class AbstractDeploymentRunner(ABC):
    """Abstract deployment runner."""

    def __init__(self, work_directory: Path) -> None:
        """Init the deployment runner."""
        self._work_directory = work_directory

    @abstractmethod
    def start(self, key_secret: str) -> None:
        """Start the deployment."""

    @abstractmethod
    def stop(self) -> None:
        """Stop the deployment."""


def _kill_process(pid: int) -> None:
    """Kill process."""
    while True:
        if not psutil.pid_exists(pid=pid):
            return
        process = psutil.Process(pid=pid)
        if process.status() in (
            psutil.STATUS_DEAD,
            psutil.STATUS_ZOMBIE,
        ):
            return
        try:
            process.kill()
        except OSError:
            return
        except psutil.AccessDenied:
            return
        time.sleep(1)


def kill_process(pid: int) -> None:
    """Kill the process and all children first."""
    if not psutil.pid_exists(pid=pid):
        return
    current_process = psutil.Process(pid=pid)
    children = list(reversed(current_process.children(recursive=True)))
    for child in children:
        _kill_process(child.pid)
        _kill_process(child.pid)
    _kill_process(pid)
    _kill_process(pid)


def _is_alive(process: psutil.Process) -> bool:
    """Check whether a process is still running; a zombie has already exited."""
    try:
        return process.is_running() and process.status() not in (
            psutil.STATUS_DEAD,
            psutil.STATUS_ZOMBIE,
        )
    except psutil.Error:
        return False


class PortInUseError(RuntimeError):
    """A fixed port is held by a program the start cannot stop.

    The holder is either not a leftover deployment or a leftover that survived
    the kill. Retrying cannot help, since freeing the port needs the user to act.
    """


def is_port_in_use(port: int) -> bool:
    """Check whether a local process accepts connections on the given TCP port.

    Catches holders that listener lookup cannot see, such as another user's
    process on macOS. A loopback listener answers at once; Windows only lets a
    refused connect fail after retrying, hence the short timeout.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def get_port_listener_pids(port: int) -> t.Set[int]:
    """Return the PIDs of local processes listening on the given TCP port.

    ``net_connections`` needs root on macOS and raises ``AccessDenied`` for an
    unprivileged process. Asking each process for its own sockets works there
    for the user's own processes, which covers every process Pearl started.
    """

    def _listens(conn: Any) -> bool:
        return (
            conn.status == psutil.CONN_LISTEN
            and bool(conn.laddr)
            and conn.laddr.port == port
        )

    try:
        return {
            conn.pid
            for conn in psutil.net_connections(kind="inet")
            if conn.pid is not None and _listens(conn)
        }
    except (psutil.AccessDenied, OSError):
        pass

    pids = set()
    for process in psutil.process_iter():
        try:
            if any(_listens(conn) for conn in process.connections(kind="inet")):
                pids.add(process.pid)
        except (psutil.Error, OSError):
            continue
    return pids


class BaseDeploymentRunner(AbstractDeploymentRunner, metaclass=ABCMeta):
    """Base deployment with aea support."""

    TM_CONTROL_URL = constants.TM_CONTROL_URL
    SLEEP_BEFORE_TM_KILL = 2  # seconds
    START_TRIES = constants.DEPLOYMENT_START_TRIES_NUM
    # A pyinstaller one-file binary self-extracts on start; worst case is
    # ~45s for a 100MB Optimus binary on macOS with ARM chip
    PASSWORD_STDIN_PROBE_TIMEOUT = 60  # seconds
    logger = setup_logger(name="operate.base_deployment_runner")

    @staticmethod
    def _inject_runtime_ca_bundle(env: Dict[str, str]) -> Dict[str, str]:
        """Ensure spawned processes inherit the runtime CA bundle settings."""
        return inject_runtime_ca_bundle(env)

    @classmethod
    def _child_env(cls, env: Dict[str, str]) -> Dict[str, str]:
        """``env`` over this process's environment, without the account password, for an agent or tendermint process."""
        return cls._inject_runtime_ca_bundle(
            without_account_password({**os.environ, **env})
        )

    def __init__(
        self,
        work_directory: Path,
        is_aea: bool,
        password_stdin: t.Optional[bool] = None,
    ) -> None:
        """Initialize the deployment runner; ``password_stdin`` is what the agent release declares, if anything."""
        super().__init__(work_directory)
        self._is_aea = is_aea
        self._password_stdin = password_stdin
        self._agent_log_file: t.Optional[TextIOWrapper] = None
        self._tm_log_file: t.Optional[TextIOWrapper] = None

    def _open_run_log_file(self, name: str) -> TextIOWrapper:
        """Open a deployment log file for appending, rotating it once it reaches the bound."""
        log_path = self._get_operate_dir() / name
        if (
            log_path.exists()
            and log_path.stat().st_size >= constants.DEPLOYMENT_LOG_MAX_BYTES
        ):
            # On Windows the rename fails while anything still holds the file --
            # a leftover agent process, say. Exceeding the bound until the next
            # start beats refusing to start the deployment at all.
            try:
                log_path.replace(log_path.with_name(f"{log_path.name}.1"))
            except OSError as e:
                self.logger.warning(f"Could not rotate {log_path}: {e}")
        log_file = log_path.open("a+")
        # The file now spans runs, so mark where this one starts.
        log_file.write(
            f"---- run started at {time.strftime('%Y-%m-%d %H:%M:%S')} ----\n"
        )
        log_file.flush()
        return log_file

    def _open_agent_runner_log_file(self) -> TextIOWrapper:
        """Open agent_runner.log file."""
        return self._open_run_log_file(constants.AGENT_RUNNER_LOG)

    def _open_tendermint_log_file(self) -> TextIOWrapper:
        """Open tm.log file."""
        return self._open_run_log_file(constants.TENDERMINT_LOG)

    def _close_agent_log_file(self) -> None:
        """Close agent log file handle if open."""
        if self._agent_log_file is not None:
            with suppress(Exception):
                self._agent_log_file.close()
            self._agent_log_file = None

    def _close_tm_log_file(self) -> None:
        """Close tendermint log file handle if open."""
        if self._tm_log_file is not None:
            with suppress(Exception):
                self._tm_log_file.close()
            self._tm_log_file = None

    def _get_operate_dir(self) -> Path:
        """Get .operate dir."""
        return Path(self._work_directory).parent.parent.parent

    def _run_aea_command(self, *args: str, cwd: Path) -> Any:
        """Run aea command."""
        no_password_args = []
        for i, arg in enumerate(args):
            if i > 0 and args[i - 1] == "--password":
                no_password_args.append("******")
            elif arg.startswith("--password="):
                no_password_args.append("--password=******")
            else:
                no_password_args.append(arg)

        self.logger.info(
            f"Running aea command: {' '.join(no_password_args)} at {str(cwd)}"
        )
        p = multiprocessing.Process(
            target=self.__class__._call_aea_command,  # pylint: disable=protected-access
            args=(cwd, args, without_account_password(os.environ)),
        )
        p.start()
        p.join()
        if p.exitcode != 0:
            raise RuntimeError(
                f"aea command `{' '.join(no_password_args)}` execution failed with exit code: {p.exitcode}"
            )

    @staticmethod
    def _call_aea_command(
        cwd: str | Path, args: List[str], env: Dict[str, str]
    ) -> None:
        import os  # pylint: disable=redefined-outer-name,reimported,import-outside-toplevel

        os.environ.clear()
        os.environ.update(env)
        os.chdir(cwd)
        # pylint: disable-next=import-outside-toplevel
        from aea.cli.core import cli as call_aea

        call_aea(  # pylint: disable=unexpected-keyword-arg, no-value-for-parameter
            args, standalone_mode=False
        )
        # os._exit(0) is needed in case of run on linux with fork subprocess method
        # otherwise it performs all actions successfully but returns code 1 to the caller
        # it looks like aea+pyinstaller+multiprocess exit hooks issue on process stops
        os._exit(0)  # pylint: disable=protected-access

    def _run_cmd(self, args: t.List[str], cwd: t.Optional[Path] = None) -> None:
        """Run command in a subprocess."""
        self.logger.info(f"Running: {' '.join(args)}")
        self.logger.info(f"Working dir: {os.getcwd()}")
        result = subprocess.run(  # pylint: disable=subprocess-run-check # nosec
            args=args,
            cwd=cwd,
            env=without_account_password(os.environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Error running: {args} @ {cwd}\n{result.stderr.decode()}"
            )

    def _prepare_agent_env(self) -> Any:
        """Prepare agent env, add keys, run aea commands."""
        working_dir = self._work_directory
        env = json.loads((working_dir / "agent.json").read_text(encoding="utf-8"))

        # TODO: Dynamic port allocation, backport to service builder
        env["PYTHONUTF8"] = "1"
        for var in env:
            # Fix tendermint connection params
            if var.endswith("MODELS_PARAMS_ARGS_TENDERMINT_COM_URL"):
                env[var] = self.TM_CONTROL_URL

            if var.endswith("MODELS_PARAMS_ARGS_TENDERMINT_URL"):
                env[var] = "http://localhost:26657"

            if var.endswith("MODELS_PARAMS_ARGS_TENDERMINT_P2P_URL"):
                env[var] = "localhost:26656"

        (working_dir / "agent.json").write_text(
            json.dumps(env, indent=4),
            encoding="utf-8",
        )
        return env

    def _setup_agent(self, key_secret: str) -> None:
        """Setup agent with retries for network operations."""
        max_attempts = 10
        for attempt in range(1, max_attempts + 1):
            try:
                working_dir = self._work_directory
                _ = self._prepare_agent_env()  # env not used in this method

                # Add keys
                # Remove the existing key file if present (may be included in agent.zip)
                private_key_in_agent = (
                    working_dir
                    / constants.DEPLOYMENT_AGENT_DIR
                    / constants.KEY_COPY_FILE
                )

                agent_alias_name = constants.DEPLOYMENT_AGENT_DIR
                agent_dir_full_path = Path(working_dir) / agent_alias_name

                if not self._is_aea:  # pragma: no cover
                    # Clear agent directory for a clean start (matches AEA branch)
                    self._clear_agent_dir(agent_dir_full_path)
                    # copy key here
                    # Add keys securely
                    secure_copy_private_key(
                        src=working_dir / constants.KEY_COPY_FILE,
                        dst=private_key_in_agent,
                    )
                    # return cause dont need to perform all other actions in setup with aea commands
                    return

                self._run_aea_command(
                    "init",
                    "--reset",
                    "--author",
                    "valory",
                    "--remote",
                    "--ipfs",
                    "--ipfs-node",
                    "/dns/registry.autonolas.tech/tcp/443/https",
                    cwd=working_dir,
                )

                # download an unpack agent sources
                self.prepare_agent_sources(
                    working_dir=working_dir,
                    agent_dir_full_path=agent_dir_full_path,
                    private_key_in_agent=private_key_in_agent,
                )

                # Add keys securely
                secure_copy_private_key(
                    src=working_dir / constants.KEY_COPY_FILE,
                    dst=private_key_in_agent,
                )

                self._run_aea_command(
                    "-s",
                    "add-key",
                    "--password",
                    key_secret,
                    "ethereum",
                    cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
                )
                self._run_aea_command(
                    "-s",
                    "add-key",
                    "--password",
                    key_secret,
                    "ethereum",
                    "--connection",
                    cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
                )

                self._run_aea_command(
                    "-s",
                    "issue-certificates",
                    "--password",
                    key_secret,
                    cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
                )

                # Success - break out of retry loop
                self.logger.info(
                    f"Agent setup completed successfully on attempt {attempt}"
                )
                break

            except Exception as e:  # pylint: disable=broad-except
                self.logger.warning(
                    f"Agent setup attempt {attempt}/{max_attempts} failed: {e}"
                )
                # Retrying a rate limit only burns more quota.
                if is_github_rate_limited(e):
                    self.logger.error(
                        "GitHub API rate limit (HTTP %s); "
                        "aborting retries to preserve quota",
                        getattr(e.response, "status_code", None),  # type: ignore[attr-defined]
                    )
                    raise
                if attempt < max_attempts:
                    sleep_time = attempt * 5
                    self.logger.info(f"Retrying agent setup in {sleep_time} seconds...")
                    time.sleep(sleep_time)
                else:
                    self.logger.error(f"All {max_attempts} agent setup attempts failed")
                    raise

    def _clear_agent_dir(self, agent_dir_full_path: Path) -> None:
        """Clear the agent directory; a partial clear must be visible in the logs."""
        if not agent_dir_full_path.exists():
            return
        shutil.rmtree(agent_dir_full_path, ignore_errors=True)
        if agent_dir_full_path.exists():
            self.logger.warning(
                f"Agent directory {agent_dir_full_path} was not fully cleared; "
                "it may still hold files from a previous agent version"
            )

    def prepare_agent_sources(
        self, working_dir: Path, private_key_in_agent: Path, agent_dir_full_path: Path
    ) -> None:
        """Prepare agent sources by downloading and extracting agent zip.

        This method replaces the `aea fetch` command by downloading the agent
        code from GitHub as a zip file and extracting it to the agent directory.

        Args:
            working_dir: The working directory for the deployment
            private_key_in_agent: Path to the private key file in the agent directory
            agent_dir_full_path: Full path to the agent directory
        """
        # Download agent code zip and extract it. Replaces `aea fetch`
        service_dir = working_dir.parent
        self.logger.info("Checking and downloading agent zip!")
        agent_zip_path = Path(get_agent_code_path(service_dir))
        self.logger.info(f"Agentsource zip file is {agent_zip_path}")
        # Clear agent directory before extraction so each attempt starts clean.
        self._clear_agent_dir(agent_dir_full_path)
        AgentAssetManager.extract_agent_zip(agent_zip_path, agent_dir_full_path)

        # Ensure parent directory exists before trying to delete file
        if private_key_in_agent.parent.exists():
            private_key_in_agent.unlink(missing_ok=True)

        # Remove existing ethereum keys if present (tolerant to errors)
        try:
            self._run_aea_command(
                "-s",
                "remove-key",
                "ethereum",
                cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
            )
        except RuntimeError:
            self.logger.debug("Failed to remove ethereum key (may not exist)")

        try:
            self._run_aea_command(
                "-s",
                "remove-key",
                "ethereum",
                "--connection",
                cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
            )
        except RuntimeError:
            self.logger.debug(
                "Failed to remove ethereum connection key (may not exist)"
            )

    def start(self, key_secret: str) -> None:
        """Start the deployment with retries."""
        last_error: t.Optional[BaseException] = None
        for _ in range(self.START_TRIES):
            try:
                self._start(key_secret=key_secret)
                return
            except (PortInUseError, AgentRunnerProbeError):
                # Neither clears on a retry; a probe retry would repeat the cold --help launch.
                raise
            except Exception as e:  # pylint: disable=broad-except
                self.logger.exception(f"Error on starting deployment: {e}")
                last_error = e
                if is_github_rate_limited(e):
                    self.logger.error(
                        "GitHub API rate limit (HTTP %s); "
                        "aborting deployment start to preserve quota",
                        getattr(e.response, "status_code", None),  # type: ignore[attr-defined]
                    )
                    raise
        raise RuntimeError(
            f"Failed to start the deployment after {self.START_TRIES} attempts! Check logs"
        ) from last_error

    def _start(self, key_secret: str) -> None:
        """Start the deployment."""
        self.logger.info("Starting the deployment")
        # Reap leftovers first (prior run, or a failed earlier _start attempt):
        # a process still holding a fixed port would make binding fail with
        # OSError 10048. Done before setup so nothing survives into the bind.
        self._free_deployment_ports()
        self._setup_agent(key_secret=key_secret)
        if self._is_aea:
            self._start_tendermint()

        self._start_agent(key_secret=key_secret)
        self.logger.info("Deployment: Agent process started!")

    def stop(self) -> None:
        """Stop the deployment."""
        self._stop_agent()
        if self._is_aea:
            self._stop_tendermint()

    def _terminate_recorded_process(
        self,
        pid_file: Path,
        expected_process_names: List[str],
        label: str,
    ) -> None:
        """Terminate the process recorded in a PID file and remove the file.

        Validation can flag a live process as stale on a mere name mismatch;
        We kill the recorded PID on the stale path when it is still alive.
        """
        if not pid_file.exists():
            return
        # read_pid_file removes the file when stale, so capture the PID first.
        raw_pid = read_raw_pid(pid_file)
        # TOCTOU: raw_pid could be recycled by the OS between this read and the
        # kill below (both branches). The port-reap backstop in the caller covers
        # the practical case where the original process already died.
        try:
            pid = read_pid_file(
                pid_file,
                expected_process_names=expected_process_names,
                remove_stale=True,
            )
            kill_process(pid)
        except (FileNotFoundError, StalePIDFile):
            if raw_pid is not None and psutil.pid_exists(raw_pid):
                self.logger.warning(
                    f"{label} PID {raw_pid} flagged stale but alive; killing it"
                )
                kill_process(raw_pid)
        except PIDFileError as e:
            self.logger.error(f"Error reading {label} PID file {pid_file}: {e}")
            if raw_pid is not None and psutil.pid_exists(raw_pid):
                kill_process(raw_pid)
        finally:
            remove_pid_file(pid_file, force=True)

    @property
    def _tendermint_bin(self) -> t.Optional[str]:
        """Return the bundled tendermint binary path, if the runner uses one."""
        return None

    def _get_deployment_service_dir(self, process: psutil.Process) -> t.Optional[Path]:
        """Return the service dir a process provably runs a deployment for.

        The process must run from a service's deployment directory in this
        operate home, and its binary must be a tendermint binary or live in
        that service's directory (agent runner, venv interpreter). Tendermint
        is matched by file name, since a leftover may come from a bundle at
        another path (an AppImage mount, a moved or updated app).
        """
        services_dir = self._work_directory.parent.parent.resolve()
        try:
            cwd = Path(process.cwd()).resolve()
            binaries = [process.exe(), *process.cmdline()[:1]]
        except (psutil.Error, OSError):
            return None
        if not cwd.is_relative_to(services_dir):
            return None
        parts = cwd.relative_to(services_dir).parts
        if parts[1:2] != (constants.DEPLOYMENT_DIR,):
            return None
        service_dir = services_dir / parts[0]
        for binary in map(Path, filter(None, binaries)):
            if not binary.is_absolute():
                continue
            if (
                self._tendermint_bin is not None
                and binary.name == Path(self._tendermint_bin).name
            ) or binary.parent.resolve().is_relative_to(service_dir):
                return service_dir
        return None

    def _get_deployment_process_root(
        self, process: psutil.Process, service_dir: Path
    ) -> psutil.Process:
        """Return the topmost process of a deployment's process tree.

        A PyInstaller binary runs as a bootloader plus a child, and tendermint
        forks its server, so the port holder is rarely the whole deployment.
        """
        root = process
        while True:
            try:
                parent = root.parent()
            except psutil.Error:
                return root
            if (
                parent is None
                or parent.pid == os.getpid()
                or self._get_deployment_service_dir(parent) != service_dir
            ):
                return root
            root = parent

    def _free_port(self, port: int, starting: bool) -> None:
        """Stop leftover deployment processes listening on a fixed port.

        Backstop for PID-file tracking misses (PID reuse, unexpected process
        name, a child orphaned by a killed parent). On stop, only this
        service's processes are stopped. On start, any service's leftover is
        stopped, since only one deployment can own the fixed ports, and the
        start fails if the port stays taken. Processes that are not provably
        a deployment of this operate home are never touched.
        """
        own_service_dir = self._work_directory.parent.resolve()
        holders = []
        for pid in get_port_listener_pids(port) - {os.getpid()}:
            try:
                process = psutil.Process(pid)
                name = process.name()
            except psutil.Error:
                continue
            service_dir = self._get_deployment_service_dir(process)
            if service_dir is None or (not starting and service_dir != own_service_dir):
                holders.append(f"PID {pid} {name}")
                continue
            root = self._get_deployment_process_root(process, service_dir)
            self.logger.warning(
                f"Port {port} is held by leftover deployment process PID {pid} "
                f"({name}) of {service_dir.name}; stopping its process tree "
                f"from PID {root.pid}"
            )
            kill_process(root.pid)
            if _is_alive(process):
                self.logger.error(
                    f"Could not stop leftover deployment process PID {pid} "
                    f"({name}); it still holds port {port}"
                )
                if starting:
                    holders.append(
                        f"PID {pid} {name}, a leftover deployment that could not "
                        f"be stopped"
                    )

        if not starting:
            if holders:
                self.logger.warning(
                    f"Port {port} is held by {', '.join(holders)}, which is "
                    f"not this deployment; leaving it running"
                )
            return
        if is_port_in_use(port):
            holder = ", ".join(holders) or "a process this user cannot inspect"
            raise PortInUseError(
                f"Port {port} is in use by another program ({holder}), so the "
                f"deployment cannot start. Stop that program and try again."
            )

    def _free_deployment_ports(self) -> None:
        """Free this deployment's fixed local ports before it starts."""
        self._free_port(constants.AGENT_HTTP_PORT, starting=True)
        if self._is_aea:
            self._free_port(constants.TENDERMINT_COM_PORT, starting=True)

    def _stop_agent(self) -> None:
        """Stop agent process using safe PID file operations."""
        self._terminate_recorded_process(
            self._work_directory / constants.AGENT_PID_FILE,
            expected_process_names=constants.AGENT_PROCESS_NAMES,
            label="agent",
        )
        self._free_port(constants.AGENT_HTTP_PORT, starting=False)
        self._close_agent_log_file()

    def _get_tm_exit_url(self) -> str:
        return f"{self.TM_CONTROL_URL}/exit"

    def _stop_tendermint(self) -> None:
        """Stop tendermint process using safe PID file operations."""
        try:
            requests.get(self._get_tm_exit_url(), timeout=(1, 10))
            time.sleep(self.SLEEP_BEFORE_TM_KILL)
        except requests.ConnectionError:
            self.logger.debug(
                f"No Tendermint process listening on {self._get_tm_exit_url()} (already stopped)."
            )
        except Exception:  # pylint: disable=broad-except
            self.logger.exception("Exception on tendermint stop!")

        self._terminate_recorded_process(
            self._work_directory / "tendermint.pid",
            expected_process_names=["tendermint", "flask", "python"],
            label="tendermint",
        )
        self._free_port(constants.TENDERMINT_COM_PORT, starting=False)
        self._close_tm_log_file()

    @abstractmethod
    def _start_tendermint(self) -> None:
        """Start tendermint  process."""

    @abstractmethod
    def _start_agent(self, key_secret: str) -> None:
        """Start aea process."""

    @property
    @abstractmethod
    def _agent_runner_bin(self) -> str:
        """Return aea_bin path."""
        raise NotImplementedError  # pragma: no cover

    def _agent_runner_supports_password_stdin(self, binary: str) -> bool:
        """Whether the agent binary takes --password-stdin: as declared, else as stored for this binary, else by one --help probe.

        :raises AgentRunnerProbeError: when the probe times out or cannot launch.
        """
        if self._password_stdin is not None:
            return self._password_stdin
        binary_path = Path(binary)
        try:
            sha256: t.Optional[str] = AgentAssetManager.get_asset_sha256(binary_path)
        except OSError as e:
            self.logger.warning(
                f"Could not hash {binary}; the {PASSWORD_STDIN_ARG} probe result "
                f"is neither reused nor stored: {e}"
            )
            sha256 = None
        if sha256 is not None:
            stored = _stored_password_stdin(binary_path, sha256)
            if stored is not None:
                return stored
        try:
            result = _agent_runner_help(
                binary=binary, timeout=self.PASSWORD_STDIN_PROBE_TIMEOUT
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise AgentRunnerProbeError(
                f"Could not probe agent binary {binary} for {PASSWORD_STDIN_ARG} "
                f"support: {e!r}"
            ) from e
        supported = PASSWORD_STDIN_ARG in result.stdout.decode(errors="replace")
        # A crash that doesn't list the flag isn't stored, or argv would stick; a later start probes again.
        if sha256 is not None and (supported or result.returncode == 0):
            _store_password_stdin(binary_path, sha256, supported)
        if supported:
            self.logger.info(f"Agent binary supports {PASSWORD_STDIN_ARG}")
            return True
        if result.returncode != 0:
            # A crashing --help is not a determination of "unsupported"; make
            # the argv-password fallback visible and diagnosable.
            self.logger.warning(
                f"{PASSWORD_STDIN_ARG} probe exited with code "
                f"{result.returncode} (output: {result.stdout[:200]!r}); "
                f"falling back to the argv password"
            )
        else:
            self.logger.info(f"Agent binary does not support {PASSWORD_STDIN_ARG}")
        return False

    def _resolve_agent_start_args(self, key_secret: str) -> t.Tuple[List[str], bool]:
        """Return agent argv and whether the key secret goes on stdin, decided by branch so a secret equal to the flag cannot flip it."""
        binary = self._agent_runner_bin
        if self._is_aea:
            # aea's CLI only accepts the key secret as an argument
            return [binary, "-s", "run", "--password", key_secret], False
        if self._agent_runner_supports_password_stdin(binary=binary):
            return [binary, PASSWORD_STDIN_ARG], True
        # Legacy binaries without stdin support still need argv
        return [binary, "--password", key_secret], False

    def _write_key_secret_to_stdin(
        self, process: subprocess.Popen, key_secret: str
    ) -> None:
        """Deliver the key secret on the child's stdin and close it, since the agent reads to EOF."""
        if process.stdin is None:
            return
        try:
            process.stdin.write(f"{key_secret}\n".encode("utf-8"))
            process.stdin.flush()
        except OSError as e:  # includes BrokenPipeError, the expected case
            # The child died (or closed stdin) before reading the key secret;
            # treat it as a failed start so the caller's retry loop handles it.
            raise RuntimeError(
                f"Agent process did not accept the key secret on stdin "
                f"(exit code: {process.poll()}): {e}"
            ) from e
        finally:
            try:
                process.stdin.close()
            except OSError as e:
                self.logger.debug(f"Error closing agent stdin pipe: {e}")

    def _deliver_key_secret_or_kill(
        self, process: subprocess.Popen, key_secret: str
    ) -> None:
        """Write the key secret to the child's stdin; kill the child on failure, as no PID file records it yet."""
        try:
            self._write_key_secret_to_stdin(process=process, key_secret=key_secret)
        except Exception:
            with suppress(Exception):
                kill_process(process.pid)
            raise


class PyInstallerHostDeploymentRunner(BaseDeploymentRunner):
    """Deployment runner within pyinstaller env."""

    @property
    def _agent_runner_bin(self) -> str:
        """Return aea_bin path."""
        service_dir = self._work_directory.parent
        self.logger.info("Checking and downloading agent runner!")
        agent_runner_bin = get_agent_runner_path(service_dir=service_dir)
        self.logger.info(f"Got agent runner: {agent_runner_bin}")
        return str(agent_runner_bin)

    @property
    def _tendermint_bin(self) -> str:
        """Return tendermint path."""
        return str(Path(os.path.dirname(sys.executable)) / "tendermint_bin")  # type: ignore # pylint: disable=protected-access

    def _start_agent(self, key_secret: str) -> None:
        """Start agent process."""
        working_dir = self._work_directory
        env = json.loads((working_dir / "agent.json").read_text(encoding="utf-8"))
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf8"
        env = self._child_env(env)
        self.logger.info("Starting agent runner process")
        process = (  # pylint: disable=assignment-from-no-return
            self._start_agent_process(
                env=env, working_dir=working_dir, key_secret=key_secret
            )
        )

        self.logger.info(f"Started agent runner process with pid: {process.pid}")

        # Write PID file with validation and locking
        pid_file = working_dir / constants.AGENT_PID_FILE
        try:
            write_pid_file(
                pid_file,
                process.pid,
                expected_process_names=constants.AGENT_PROCESS_NAMES,
            )
        except PIDFileError as e:
            self.logger.error(f"Failed to write agent PID file {pid_file}: {e}")
            # Process started but PID file write failed - try to kill process
            try:
                kill_process(process.pid)
            except Exception:  # nosec # pylint: disable=broad-except
                pass  # Best-effort cleanup; don't mask original error
            raise

    def _start_agent_process(  # pragma: no cover
        self, env: Dict, working_dir: Path, key_secret: str
    ) -> subprocess.Popen:
        """Start agent process."""
        _ = env, working_dir, key_secret  # Unused parameters, required by interface
        raise NotImplementedError  # pylint: disable=inconsistent-return-statements

    def _start_tendermint(self) -> None:
        """Start tendermint process."""
        working_dir = self._work_directory
        env = json.loads((working_dir / "tendermint.json").read_text(encoding="utf-8"))
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf8"
        env = self._child_env(env)

        process = self._start_tendermint_process(env=env, working_dir=working_dir)

        # Write PID file with validation and locking
        pid_file = working_dir / "tendermint.pid"
        try:
            write_pid_file(
                pid_file,
                process.pid,
                expected_process_names=["tendermint", "flask", "python"],
            )
        except PIDFileError as e:
            self.logger.error(f"Failed to write tendermint PID file {pid_file}: {e}")
            # Process started but PID file write failed - try to kill process
            try:
                kill_process(process.pid)
            except Exception:  # nosec # pylint: disable=broad-except
                pass  # Best-effort cleanup; don't mask original error
            raise

    def _start_tendermint_process(
        self, env: Dict, working_dir: Path
    ) -> subprocess.Popen:
        raise NotImplementedError  # pragma: no cover  # pylint: disable=inconsistent-return-statements


class PyInstallerHostDeploymentRunnerMac(PyInstallerHostDeploymentRunner):
    """Mac deployment runner."""

    def _start_agent_process(
        self, env: Dict, working_dir: Path, key_secret: str
    ) -> subprocess.Popen:
        """Start agent process."""
        self._agent_log_file = self._open_agent_runner_log_file()
        args, key_secret_on_stdin = self._resolve_agent_start_args(
            key_secret=key_secret
        )
        process = subprocess.Popen(  # pylint: disable=consider-using-with,subprocess-popen-preexec-fn # nosec
            args=args,
            cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
            stdin=subprocess.PIPE if key_secret_on_stdin else None,
            stdout=self._agent_log_file,
            stderr=self._agent_log_file,
            env=env,
            preexec_fn=os.setpgrp,
        )
        if key_secret_on_stdin:
            self._deliver_key_secret_or_kill(process=process, key_secret=key_secret)
        return process

    def _start_tendermint_process(
        self, env: Dict, working_dir: Path
    ) -> subprocess.Popen:
        """Start tendermint process."""
        env = {
            **env,
        }
        env["PATH"] = os.path.dirname(sys.executable) + ":" + os.environ["PATH"]
        self._tm_log_file = self._open_tendermint_log_file()
        process = subprocess.Popen(  # pylint: disable=consider-using-with,subprocess-popen-preexec-fn # nosec
            args=[self._tendermint_bin],
            cwd=working_dir,
            stdout=self._tm_log_file,
            stderr=self._tm_log_file,
            env=env,
            preexec_fn=os.setpgrp,  # pylint: disable=subprocess-popen-preexec-fn # nosec
        )
        return process


class PyInstallerHostDeploymentRunnerLinux(PyInstallerHostDeploymentRunnerMac):
    """Linux deployment runner."""

    LINUX_MULTIPROCESSING_START_METHOD = "fork"

    def _setup_agent(self, key_secret: str) -> None:
        """Prepare agent using Linux-safe multiprocessing behavior."""
        try:
            multiprocessing.set_start_method(
                self.LINUX_MULTIPROCESSING_START_METHOD,
                force=True,
            )
        except RuntimeError as e:
            self.logger.warning(
                "Could not set multiprocessing start method to %s: %s",
                self.LINUX_MULTIPROCESSING_START_METHOD,
                e,
            )
        super()._setup_agent(key_secret=key_secret)


class PyInstallerHostDeploymentRunnerWindows(
    PyInstallerHostDeploymentRunner
):  # pragma: no cover
    """Windows deployment runner."""

    def __init__(
        self,
        work_directory: Path,
        is_aea: bool,
        password_stdin: t.Optional[bool] = None,
    ) -> None:
        """Init the runner."""
        super().__init__(work_directory, is_aea=is_aea, password_stdin=password_stdin)
        self._job = self.set_windows_object_job()

    @staticmethod
    def set_windows_object_job() -> Any:
        """Set windows job object to handle sub processes."""
        from ctypes import (  # type: ignore # pylint:disable=import-outside-toplevel,reimported
            wintypes,
        )

        kernel32 = ctypes.windll.kernel32  # type: ignore

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(
            ctypes.Structure
        ):  # pylint: disable=missing-class-docstring
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.POINTER(wintypes.ULONG)),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):  # pylint: disable=missing-class-docstring
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(
            ctypes.Structure
        ):  # pylint: disable=missing-class-docstring
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        # Создаем Job Object
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError()  # type: ignore

        # Настраиваем автоматическое завершение процессов при закрытии Job
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )

        if not kernel32.SetInformationJobObject(
            job,
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            kernel32.CloseHandle(job)
            raise ctypes.WinError()  # type: ignore

        return job

    def assign_to_job(self, pid: int) -> None:
        """Windows-only: привязывает процесс к Job Object."""
        ctypes.windll.kernel32.AssignProcessToJobObject(self._job, pid)  # type: ignore

    @property
    def _tendermint_bin(self) -> str:
        """Return tendermint path."""
        return str(Path(os.path.dirname(sys.executable)) / "tendermint_win.exe")  # type: ignore # pylint: disable=protected-access

    def _start_agent_process(
        self, env: Dict, working_dir: Path, key_secret: str
    ) -> subprocess.Popen:
        """Start agent process."""
        self._agent_log_file = self._open_agent_runner_log_file()
        args, key_secret_on_stdin = self._resolve_agent_start_args(
            key_secret=key_secret
        )
        process = subprocess.Popen(  # pylint: disable=consider-using-with # nosec
            args=args,
            cwd=working_dir / constants.DEPLOYMENT_AGENT_DIR,
            stdin=subprocess.PIPE if key_secret_on_stdin else None,
            stdout=self._agent_log_file,
            stderr=self._agent_log_file,
            env=env,
            creationflags=0x00000200,  # Detach process from the main process
        )
        self.assign_to_job(process._handle)  # type: ignore # pylint: disable=protected-access
        if key_secret_on_stdin:
            self._deliver_key_secret_or_kill(process=process, key_secret=key_secret)
        return process

    def _start_tendermint_process(
        self, env: Dict, working_dir: Path
    ) -> subprocess.Popen:
        """Start tendermint process."""
        env = {
            **env,
        }
        self._tm_log_file = self._open_tendermint_log_file()
        env["PATH"] = os.path.dirname(sys.executable) + ";" + os.environ["PATH"]

        process = subprocess.Popen(  # pylint: disable=consider-using-with # nosec
            args=[self._tendermint_bin],
            cwd=working_dir,
            stdout=self._tm_log_file,
            stderr=self._tm_log_file,
            env=env,
            creationflags=0x00000200,  # Detach process from the main process
        )
        self.assign_to_job(process._handle)  # type: ignore # pylint: disable=protected-access
        return process


class HostPythonHostDeploymentRunner(BaseDeploymentRunner):
    """Deployment runner for host installed python."""

    @property
    def _agent_runner_bin(self) -> str:
        """Return aea_bin path."""
        if self._is_aea:
            return str(self._venv_dir / "bin" / "aea")

        service_dir = self._work_directory.parent
        agent_runner_bin = get_agent_runner_path(service_dir=service_dir)
        return str(agent_runner_bin)

    def _start_agent(self, key_secret: str) -> None:
        """Start agent process."""
        working_dir = self._work_directory
        env = json.loads((working_dir / "agent.json").read_text(encoding="utf-8"))
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf8"
        env = self._child_env(env)
        self._agent_log_file = self._open_agent_runner_log_file()

        args, key_secret_on_stdin = self._resolve_agent_start_args(
            key_secret=key_secret
        )
        process = subprocess.Popen(  # pylint: disable=consider-using-with # nosec
            args=args,
            cwd=str(working_dir / constants.DEPLOYMENT_AGENT_DIR),
            env=env,
            stdin=subprocess.PIPE if key_secret_on_stdin else None,
            stdout=self._agent_log_file,
            stderr=self._agent_log_file,
            creationflags=(
                0x00000008 if platform.system() == "Windows" else 0
            ),  # Detach process from the main process
        )
        if key_secret_on_stdin:
            self._deliver_key_secret_or_kill(process=process, key_secret=key_secret)

        # Write PID file with validation and locking
        pid_file = working_dir / constants.AGENT_PID_FILE
        try:
            write_pid_file(
                pid_file,
                process.pid,
                expected_process_names=constants.AGENT_PROCESS_NAMES,
            )
        except PIDFileError as e:
            self.logger.error(f"Failed to write agent PID file {pid_file}: {e}")
            # Process started but PID file write failed - try to kill process
            try:
                kill_process(process.pid)
            except Exception:  # nosec # pylint: disable=broad-except
                pass  # Best-effort cleanup; don't mask original error
            raise

    def _start_tendermint(self) -> None:
        """Start tendermint process."""
        working_dir = self._work_directory
        env = json.loads((working_dir / "tendermint.json").read_text(encoding="utf-8"))
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf8"
        env = self._child_env(env)
        self._tm_log_file = self._open_tendermint_log_file()

        process = subprocess.Popen(  # pylint: disable=consider-using-with # nosec
            args=[
                str(self._venv_dir / "bin" / "flask"),
                "run",
                "--host",
                "localhost",
                "--port",
                str(constants.TENDERMINT_COM_PORT),
            ],
            cwd=working_dir,
            stdout=self._tm_log_file,
            stderr=self._tm_log_file,
            env=env,
            creationflags=(
                0x00000008 if platform.system() == "Windows" else 0
            ),  # Detach process from the main process
        )

        # Write PID file with validation and locking
        pid_file = working_dir / "tendermint.pid"
        try:
            write_pid_file(
                pid_file,
                process.pid,
                expected_process_names=["tendermint", "flask", "python"],
            )
        except PIDFileError as e:
            self.logger.error(f"Failed to write tendermint PID file {pid_file}: {e}")
            # Process started but PID file write failed - try to kill process
            try:
                kill_process(process.pid)
            except Exception:  # nosec # pylint: disable=broad-except
                pass  # Best-effort cleanup; don't mask original error
            raise

    @property
    def _venv_dir(self) -> Path:
        """Get venv dir for aea."""
        return self._work_directory / "venv"

    def _setup_venv(self) -> None:
        """Perform venv setup, install deps."""
        if not self._is_aea:
            return

        self._venv_dir.mkdir(exist_ok=True)
        venv_cli(args=[str(self._venv_dir)])
        pbin = str(self._venv_dir / "bin" / "python")
        # Install agent dependencies
        self._run_cmd(
            args=[
                pbin,
                "-m",
                "pip",
                "install",
                f"open-autonomy[all]=={autonomy_version}",
                f"open-aea-ledger-ethereum=={aea_version}",
                f"open-aea-ledger-cosmos=={aea_version}",
                # Install tendermint dependencies
                "flask",
                "requests",
                "multiaddr==0.0.9",  # TODO: remove when pinned on open-aea
            ],
        )

    def _setup_agent(self, key_secret: str) -> None:
        """Prepare agent."""
        # Set spawn method for cross-platform compatibility (required on Windows/macOS)
        try:
            multiprocessing.set_start_method("spawn")
        except RuntimeError as e:
            # If start method is already set (e.g., in test environment), log and continue
            self.logger.warning(f"Could not set multiprocessing start method: {e}")
        self._setup_venv()
        super()._setup_agent(key_secret=key_secret)
        if not self._is_aea:
            return

        # Install agent dependencies
        self._run_cmd(
            args=[
                self._agent_runner_bin,
                "-v",
                "debug",
                "install",
                "--timeout",
                "600",
            ],
            cwd=self._work_directory / constants.DEPLOYMENT_AGENT_DIR,
        )


class States(Enum):
    """Service deployment states."""

    NONE = 0
    STARTING = 1
    STARTED = 2
    STOPPING = 3
    STOPPED = 4
    ERROR = 5


class DeploymentManager:
    """Deployment manager to run and stop deployments."""

    def __init__(self) -> None:
        """Init the deployment manager."""
        self._deployment_runner_class = self._get_host_deployment_runner_class()
        self._is_stopping = False
        self.logger = setup_logger(name="operate.deployment_manager")
        self._states: Dict[Path, States] = {}

    def _get_deployment_runner(
        self, build_dir: Path, is_aea: bool, password_stdin: t.Optional[bool] = None
    ) -> BaseDeploymentRunner:
        """Get deploymnent runner instance."""
        return self._deployment_runner_class(
            build_dir, is_aea=is_aea, password_stdin=password_stdin
        )

    @staticmethod
    def _get_host_deployment_runner_class() -> Type[BaseDeploymentRunner]:
        """Return depoyment runner class according to running env."""

        if pyinstaller_bundle_root() is not None:
            # pyinstaller inside!
            if platform.system() == "Darwin":
                return PyInstallerHostDeploymentRunnerMac
            if platform.system() == "Windows":
                return PyInstallerHostDeploymentRunnerWindows
            if platform.system() == "Linux":
                return PyInstallerHostDeploymentRunnerLinux
            raise ValueError(f"Platform is not supported {platform.system()}")

        return HostPythonHostDeploymentRunner

    def stop(self) -> None:
        """Stop deploment manager."""
        self.logger.info("Stop deployment manager")
        self._is_stopping = True

    def get_state(self, build_dir: Path) -> States:
        """Get state of the deployment."""
        return self._states.get(build_dir) or States.NONE

    def check_ipfs_connection_works(self) -> None:
        """Check ipfs works and there is a good net connection."""
        self.logger.info("Doing network connection check by test call to ipfs server.")
        for i in range(3):
            try:
                requests.get(constants.IPFS_CHECK_URL, timeout=60)
                return
            except OSError:
                self.logger.exception(
                    "failed to connect to ipfs to test connection. OSError, critical!"
                )
                raise
            except Exception:  # pylint: disable=broad-except
                self.logger.exception(
                    "failed to connect to ipfs to test connection. do another try"
                )
                time.sleep(i * 5)
        self.logger.error(
            "failed to connect to ipfs to test connection. no attempts left. raise error"
        )
        raise RuntimeError(
            "Failed to perform test connection to ipfs to check network connection!"
        )

    def run_deployment(
        self,
        build_dir: Path,
        key_secret: str,
        is_aea: bool = True,
        password_stdin: t.Optional[bool] = None,
    ) -> None:
        """Run deployment."""
        if self._is_stopping:
            raise RuntimeError("deployment manager stopped")
        if self.get_state(build_dir=build_dir) in [States.STARTING, States.STOPPING]:
            raise ValueError("Service already in transition")

        # doing pre check for ipfs works fine, also network connection is ok.
        self.check_ipfs_connection_works()

        self.logger.info(f"Starting deployment {build_dir}...")
        self._states[build_dir] = States.STARTING
        try:
            deployment_runner = self._get_deployment_runner(
                build_dir=build_dir, is_aea=is_aea, password_stdin=password_stdin
            )
            deployment_runner.start(key_secret=key_secret)
            self.logger.info(f"Started deployment {build_dir}")
            self._states[build_dir] = States.STARTED
        except Exception as e:  # pylint: disable=broad-except
            self.logger.exception(
                f"Starting deployment failed {build_dir}. so try to stop"
            )
            self._states[build_dir] = States.ERROR
            self.stop_deployment(build_dir=build_dir, force=True)
            if isinstance(e, (PortInUseError, AgentRunnerProbeError)):
                raise

        if self._is_stopping:
            self.logger.warning(
                f"Deployment at {build_dir} started when it was  going to stop, so stop it"
            )
            self.stop_deployment(build_dir=build_dir, force=True)

    def stop_deployment(
        self, build_dir: Path, force: bool = False, is_aea: bool = True
    ) -> None:
        """Stop the deployment."""
        if (
            self.get_state(build_dir=build_dir) in [States.STARTING, States.STOPPING]
            and not force
        ):
            raise ValueError("Service already in transition")
        self.logger.info(f"Stopping deployment {build_dir}...")
        self._states[build_dir] = States.STOPPING
        deployment_runner = self._get_deployment_runner(
            build_dir=build_dir, is_aea=is_aea
        )
        try:
            deployment_runner.stop()
            self.logger.info(f"Stopped deployment {build_dir}...")
            self._states[build_dir] = States.STOPPED
        except Exception:
            self.logger.exception(f"Stopping deployment  failed {build_dir}...")
            self._states[build_dir] = States.ERROR
            raise


deployment_manager = DeploymentManager()


def run_host_deployment(
    build_dir: Path,
    key_secret: str,
    is_aea: bool = True,
    password_stdin: t.Optional[bool] = None,
) -> None:
    """Run host deployment."""
    deployment_manager.run_deployment(
        build_dir=build_dir,
        key_secret=key_secret,
        is_aea=is_aea,
        password_stdin=password_stdin,
    )


def stop_host_deployment(build_dir: Path, is_aea: bool = True) -> None:
    """Stop host deployment."""
    deployment_manager.stop_deployment(build_dir=build_dir, is_aea=is_aea)


def stop_deployment_manager() -> None:
    """Stop deployment manager."""
    deployment_manager.stop()
