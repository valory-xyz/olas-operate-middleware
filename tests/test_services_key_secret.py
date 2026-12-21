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

"""Tests that agents open their keys with a per-start secret, never the account password."""

import asyncio
import json
import os
import platform
import stat
import typing as t
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from aea_ledger_ethereum.ethereum import EthereumCrypto
from autonomy.constants import DEFAULT_KEYS_FILE

from operate.cli import OperateApp
from operate.constants import DEPLOYMENT_DIR, OPERATE
from operate.operate_types import DeployedNodes, DeploymentStatus
from operate.redaction import redact
from operate.services.deployment_runner import (
    BaseDeploymentRunner,
    HostPythonHostDeploymentRunner,
    PASSWORD_STDIN_ARG,
    PyInstallerHostDeploymentRunnerMac,
    agent_runner_help,
)
from operate.services.manage import ServiceManager
from operate.services.prestart_check import run_prestart_check
from operate.services.service import (
    Deployment,
    HostDeploymentGenerator,
    SERVICE_CONFIG_PREFIX,
    key_copy_paths,
    remove_key_copies,
)

from tests.test_cli_unit import _make_mock_operate, _open_app

ACCOUNT_PASSWORD = "account-password-1"  # nosec B105
NEW_ACCOUNT_PASSWORD = "account-password-2"  # nosec B105
KEY_SECRET = "per-start-key-secret"  # nosec B105
KEY_COPY = "ethereum_private_key.txt"
# Written out here so a variable dropped from the shared list fails these tests.
ACCOUNT_PASSWORD_VARIABLES = (
    "OPERATE_USER_PASSWORD",
    "OPERATE_PASSWORD",
    "OLD_OPERATE_PASSWORD",
)


@pytest.fixture(name="operate")
def fixture_operate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OperateApp:
    """An app logged in with the password given through the environment."""
    monkeypatch.setenv("OPERATE_USER_PASSWORD", ACCOUNT_PASSWORD)
    operate = OperateApp(home=tmp_path / OPERATE)
    operate.create_user_account(password=ACCOUNT_PASSWORD)
    return operate


def _opens_with(keystore: str, password: str) -> bool:
    try:
        EthereumCrypto.decrypt(keystore, password=password)
        return True
    except ValueError:
        return False


def _write_key_copy(operate: OperateApp, work_dir: Path, key_secret: str) -> str:
    """Write the deployment key copy the host build writes, and return its address."""
    address = operate.keys_manager.create()
    key = operate.keys_manager.get_encrypted_with(address, key_secret)
    (work_dir / "agent").mkdir(parents=True, exist_ok=True)
    (work_dir / "agent.json").write_text("{}", encoding="utf-8")
    (work_dir / KEY_COPY).write_text(key["private_key"], encoding="utf-8")
    return address


class _Started:
    """What an agent process was started with."""

    def __init__(self) -> None:
        self.argv: t.List[str] = []
        self.env: t.Dict[str, str] = {}
        self.stdin = b""

    def popen(self, args: t.List[str], env: t.Dict[str, str], **_: t.Any) -> MagicMock:
        self.argv = list(args)
        self.env = dict(env)
        process = MagicMock()
        process.pid = 4242
        process.stdin.write.side_effect = self._read_stdin
        return process

    def _read_stdin(self, data: bytes) -> None:
        self.stdin += data


@pytest.mark.parametrize(
    ("is_aea", "help_text"),
    [
        (False, f"usage: runner [{PASSWORD_STDIN_ARG}]".encode()),
        (False, b"usage: runner [--password PASSWORD]"),
        (True, b""),
    ],
    ids=["stdin_binary", "argv_binary", "aea"],
)
def test_agent_never_receives_account_password(
    operate: OperateApp, tmp_path: Path, is_aea: bool, help_text: bytes
) -> None:
    """The account password is in no agent argv, stdin, environment or key file; the agent opens its key with the secret."""
    work_dir = tmp_path / "service" / DEPLOYMENT_DIR
    _write_key_copy(operate, work_dir, KEY_SECRET)
    runner = HostPythonHostDeploymentRunner(work_dir, is_aea=is_aea)
    started = _Started()
    aea_commands: t.List[t.Tuple[str, ...]] = []

    with (
        patch(
            "operate.services.deployment_runner.subprocess.Popen",
            side_effect=started.popen,
        ),
        patch(
            "operate.services.deployment_runner.agent_runner_help",
            return_value=MagicMock(returncode=0, stdout=help_text),
        ),
        patch(
            "operate.services.deployment_runner.get_agent_runner_path",
            return_value=Path("/fake/runner"),
        ),
        patch("operate.services.deployment_runner.write_pid_file"),
        patch.object(runner, "_open_agent_runner_log_file"),
        patch.object(runner, "_setup_venv"),
        patch.object(runner, "_run_cmd"),
        patch.object(runner, "prepare_agent_sources"),
        patch.object(
            runner,
            "_run_aea_command",
            side_effect=lambda *args, **_: aea_commands.append(args),
        ),
    ):
        runner._setup_agent(key_secret=KEY_SECRET)
        runner._start_agent(key_secret=KEY_SECRET)

    received = [
        *started.argv,
        started.stdin.decode(),
        *started.env.values(),
        *(arg for command in aea_commands for arg in command),
    ]
    assert all(ACCOUNT_PASSWORD not in value for value in received)
    assert "OPERATE_USER_PASSWORD" not in started.env
    for key_file in (work_dir / KEY_COPY, work_dir / "agent" / KEY_COPY):
        keystore = key_file.read_text(encoding="utf-8")
        assert _opens_with(keystore, KEY_SECRET)
        assert not _opens_with(keystore, ACCOUNT_PASSWORD)
    if is_aea:
        assert ["--password", KEY_SECRET] == started.argv[-2:]
        password_args = [
            command[command.index("--password") + 1]
            for command in aea_commands
            if "--password" in command
        ]
        assert password_args
        assert set(password_args) == {KEY_SECRET}
    elif PASSWORD_STDIN_ARG.encode() in help_text:
        assert started.stdin == f"{KEY_SECRET}\n".encode()
        assert KEY_SECRET not in started.argv
    else:
        assert started.argv[-2:] == ["--password", KEY_SECRET]


def test_key_secret_is_fresh_per_start(tmp_path: Path) -> None:
    """Each start builds and starts with a new 256-bit secret, never the account password."""
    manager = ServiceManager.__new__(ServiceManager)
    manager.keys_manager = MagicMock()
    manager.wallet_manager = MagicMock(password=ACCOUNT_PASSWORD)
    service = MagicMock()
    service.agent_release = {"is_aea": False}

    with patch.object(ServiceManager, "load", return_value=service):
        manager.deploy_service_locally(service_config_id="sc-1")
        manager.deploy_service_locally(service_config_id="sc-1")

    deployment = service.deployment
    built = [c.kwargs["key_secret"] for c in deployment.build.call_args_list]
    started = [c.kwargs["key_secret"] for c in deployment.start.call_args_list]
    assert built == started
    assert built[0] != built[1]
    assert all(c.kwargs["force"] for c in deployment.build.call_args_list)
    assert all(len(bytes.fromhex(secret)) >= 32 for secret in built)
    assert ACCOUNT_PASSWORD not in built


@pytest.mark.usefixtures("fresh_redaction_registry")
def test_key_secret_is_redacted_wherever_it_appears() -> None:
    """The per-start key secret is a held value from the moment it is made."""
    manager = ServiceManager.__new__(ServiceManager)
    manager.keys_manager = MagicMock()
    manager.wallet_manager = MagicMock(password=ACCOUNT_PASSWORD)
    service = MagicMock()
    service.agent_release = {"is_aea": False}

    with patch.object(ServiceManager, "load", return_value=service):
        manager.deploy_service_locally(service_config_id="sc-1")

    secret = service.deployment.start.call_args.kwargs["key_secret"]
    assert redact(f"started with {secret}") == "started with [REDACTED:key_secret]"


def test_key_copy_opens_only_with_its_own_secret(operate: OperateApp) -> None:
    """A copy made for one start does not open with another start's secret or the account password."""
    address = operate.keys_manager.create()
    first = operate.keys_manager.get_encrypted_with(address, "first-start")
    second = operate.keys_manager.get_encrypted_with(address, "second-start")

    assert first["address"] == second["address"] == address
    assert _opens_with(first["private_key"], "first-start")
    assert not _opens_with(first["private_key"], "second-start")
    assert not _opens_with(second["private_key"], ACCOUNT_PASSWORD)
    stored = operate.keys_manager.get(address).private_key
    assert _opens_with(stored, ACCOUNT_PASSWORD)


def test_password_change_keeps_running_agents_and_next_start_gets_new_secret(
    operate: OperateApp, tmp_path: Path
) -> None:
    """A password change leaves a running agent's key copy untouched, and the next start gets a new secret, not either password."""
    work_dir = tmp_path / "service" / DEPLOYMENT_DIR
    _write_key_copy(operate, work_dir, KEY_SECRET)
    key_copy = (work_dir / KEY_COPY).read_bytes()
    service = MagicMock()
    service.agent_release = {"is_aea": False}
    manager = operate.service_manager()

    with patch.object(ServiceManager, "load", return_value=service):
        manager.deploy_service_locally(service_config_id="sc-1")
        asyncio.run(operate.update_password(ACCOUNT_PASSWORD, NEW_ACCOUNT_PASSWORD))
        manager.deploy_service_locally(service_config_id="sc-1")

    assert (work_dir / KEY_COPY).read_bytes() == key_copy
    assert _opens_with(key_copy.decode(), KEY_SECRET)
    before, after = (
        c.kwargs["key_secret"] for c in service.deployment.start.call_args_list
    )
    assert before != after
    assert not {before, after} & {ACCOUNT_PASSWORD, NEW_ACCOUNT_PASSWORD}


def test_account_password_is_removed_from_the_environment(
    operate: OperateApp,
) -> None:
    """The password given through the environment logs in but is not left for child processes."""
    assert operate.password == ACCOUNT_PASSWORD
    assert "OPERATE_USER_PASSWORD" not in os.environ


@pytest.mark.parametrize(
    "runner_class",
    [HostPythonHostDeploymentRunner, PyInstallerHostDeploymentRunnerMac],
    ids=["host_python", "pyinstaller"],
)
def test_agent_and_tendermint_never_inherit_account_password_variables(
    operate: OperateApp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner_class: t.Type[BaseDeploymentRunner],
) -> None:
    """Neither account password variable reaches the agent's or tendermint's environment, even when set again after login."""
    work_dir = tmp_path / "service" / DEPLOYMENT_DIR
    _write_key_copy(operate, work_dir, KEY_SECRET)
    (work_dir / "tendermint.json").write_text("{}", encoding="utf-8")
    _set_account_password_variables(monkeypatch)
    runner = runner_class(work_dir, is_aea=False)
    envs: t.List[t.Dict[str, str]] = []

    def _popen(env: t.Dict[str, str], **_: t.Any) -> MagicMock:
        envs.append(dict(env))
        return MagicMock(pid=4242)

    with (
        patch("operate.services.deployment_runner.subprocess.Popen", _popen),
        patch(
            "operate.services.deployment_runner.agent_runner_help",
            return_value=MagicMock(returncode=0, stdout=b""),
        ),
        patch(
            "operate.services.deployment_runner.get_agent_runner_path",
            return_value=Path("/fake/runner"),
        ),
        patch("operate.services.deployment_runner.write_pid_file"),
        # The POSIX runner names os.setpgrp, which Windows lacks; Popen is mocked, so it never runs.
        patch("operate.services.deployment_runner.os.setpgrp", create=True),
        patch.object(runner, "_open_agent_runner_log_file"),
        patch.object(runner, "_open_tendermint_log_file"),
    ):
        runner._start_agent(key_secret=KEY_SECRET)
        runner._start_tendermint()

    assert len(envs) == 2
    for env in envs:
        _assert_no_account_password(env)


def _set_account_password_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ACCOUNT_PASSWORD_VARIABLES:
        monkeypatch.setenv(name, ACCOUNT_PASSWORD)


def _assert_no_account_password(env: t.Mapping[str, str]) -> None:
    assert not set(ACCOUNT_PASSWORD_VARIABLES) & env.keys()
    assert ACCOUNT_PASSWORD not in env.values()


def test_agent_setup_installs_and_aea_commands_never_inherit_account_password_variables(
    operate: OperateApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pip and agent dependency installs and every aea setup command run without the account password variables."""
    work_dir = tmp_path / "service" / DEPLOYMENT_DIR
    _write_key_copy(operate, work_dir, KEY_SECRET)
    _set_account_password_variables(monkeypatch)
    monkeypatch.setenv("KEPT_VAR", "1")
    runner = HostPythonHostDeploymentRunner(work_dir, is_aea=True)

    with (
        patch(
            "operate.services.deployment_runner.subprocess.run",
            return_value=MagicMock(returncode=0),
        ) as run,
        patch("operate.services.deployment_runner.multiprocessing") as mp,
        patch("operate.services.deployment_runner.venv_cli"),
        patch.object(runner, "prepare_agent_sources"),
    ):
        mp.Process.return_value.exitcode = 0
        runner._setup_agent(key_secret=KEY_SECRET)

    install_envs = [call.kwargs["env"] for call in run.call_args_list]
    aea_envs = [call.kwargs["args"][2] for call in mp.Process.call_args_list]
    assert len(install_envs) == 2  # pip install, <runner> install
    assert len(aea_envs) == 4  # init, add-key twice, issue-certificates
    for env in [*install_envs, *aea_envs]:
        _assert_no_account_password(env)
        assert env["KEPT_VAR"] == "1"


def test_aea_command_runs_with_the_environment_it_is_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The aea child replaces the environment it inherited with the one it is given before running the aea CLI."""
    _set_account_password_variables(monkeypatch)
    monkeypatch.chdir(tmp_path)
    seen: t.Dict[str, str] = {}

    def _aea_cli(*_: t.Any, **__: t.Any) -> None:
        seen.update(os.environ)

    with (
        patch.dict(os.environ),
        patch("aea.cli.core.cli", side_effect=_aea_cli),
        patch("os._exit") as exit_,
    ):
        BaseDeploymentRunner._call_aea_command(tmp_path, ["init"], {"KEPT_VAR": "1"})

    assert seen == {"KEPT_VAR": "1"}
    exit_.assert_called_once_with(0)


def test_agent_help_never_inherits_account_password_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The agent's --help probe runs without the account password variables."""
    _set_account_password_variables(monkeypatch)

    with patch(
        "operate.services.deployment_runner.subprocess.run",
        return_value=MagicMock(returncode=1),
    ) as run:
        agent_runner_help(str(tmp_path / "missing_runner"), timeout=1)

    _assert_no_account_password(run.call_args.kwargs["env"])


def test_prestart_check_never_inherits_account_password_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The prestart check runs without the account password variables."""
    _set_account_password_variables(monkeypatch)
    service = MagicMock(path=tmp_path, agent_release={"is_aea": False})
    service.env_variables_as_environment.return_value = {"SERVICE_VAR": "1"}

    with (
        patch(
            "operate.services.prestart_check.get_agent_runner_path",
            return_value="/fake/runner",
        ),
        patch(
            "operate.services.prestart_check.agent_runner_help",
            return_value=MagicMock(returncode=0, stdout=b"prestart-check"),
        ),
        patch(
            "operate.services.prestart_check.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=b"{}", stderr=b""),
        ) as run,
    ):
        run_prestart_check(service)

    env = run.call_args.kwargs["env"]
    _assert_no_account_password(env)
    assert env["SERVICE_VAR"] == "1"


def test_host_build_never_inherits_account_password_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The host build's child process gets no account password variable."""
    _set_account_password_variables(monkeypatch)
    deployment = Deployment.new(path=tmp_path)
    service = MagicMock(
        path=tmp_path, agent_release={"is_aea": False}, env_variables={}
    )
    service.agent_addresses = []
    service.env_variables_as_environment.return_value = {"SERVICE_VAR": "1"}

    with (
        patch("operate.services.service.Service.load", return_value=service),
        patch(
            "operate.services.service.create_ssl_certificate",
            return_value=(Path("/ssl/key.pem"), Path("/ssl/cert.pem")),
        ),
        patch.object(deployment, "_clear_host_build", return_value=True),
        patch.object(deployment, "_build_host_in_child_process") as build_in_child,
    ):
        deployment.build(keys_manager=MagicMock(), key_secret=KEY_SECRET)

    env = build_in_child.call_args.kwargs["env"]
    _assert_no_account_password(env)
    assert env["SERVICE_VAR"] == "1"


def _planted_key_copies(path: Path) -> t.Tuple[Path, Path, Path]:
    """Where builds have left key copies in a service folder, written out here so the sweep cannot move with them."""
    return (
        path / DEFAULT_KEYS_FILE,
        path / DEPLOYMENT_DIR / KEY_COPY,
        path / DEPLOYMENT_DIR / "agent" / KEY_COPY,
    )


def test_sweep_and_build_agree_on_key_copy_paths(tmp_path: Path) -> None:
    """The paths the build writes and the sweep removes are the ones builds have always used."""
    assert key_copy_paths(tmp_path) == _planted_key_copies(tmp_path)


def _service_folder(root: Path, status: t.Optional[DeploymentStatus]) -> Path:
    """A service folder holding every key copy, with a deployment at ``status`` (none if ``None``)."""
    path = root / f"{SERVICE_CONFIG_PREFIX}service"
    (path / DEPLOYMENT_DIR / "agent").mkdir(parents=True)
    for key_copy in _planted_key_copies(path):
        key_copy.write_text("keystore encrypted with the account password")
    if status is not None:
        Deployment(
            status=status, nodes=DeployedNodes(agent=[], tendermint=[]), path=path
        ).store()
    return path


def _key_copies(path: Path) -> t.List[Path]:
    return [p for p in _planted_key_copies(path) if p.exists()]


RUNNING = {
    DeploymentStatus.DEPLOYING,
    DeploymentStatus.DEPLOYED,
    DeploymentStatus.STOPPING,
}


def _sweep(services_dir: Path) -> MagicMock:
    """Run the startup sweep; the logger it used."""
    manager = ServiceManager.__new__(ServiceManager)
    manager.path = services_dir
    manager.logger = MagicMock()
    manager.remove_key_copies_of_stopped_services()
    return manager.logger


@pytest.mark.parametrize("status", list(DeploymentStatus))
def test_stale_key_copies_removed_at_startup(
    tmp_path: Path, status: DeploymentStatus
) -> None:
    """Key copies left by an older build are removed for every service not running."""
    path = _service_folder(tmp_path, status)

    _sweep(tmp_path)

    expected = 3 if status in RUNNING else 0
    assert len(_key_copies(path)) == expected


@pytest.mark.parametrize(
    "deployment_json", [None, "not json"], ids=["missing", "corrupt"]
)
def test_key_copies_removed_from_a_service_that_does_not_load(
    tmp_path: Path, deployment_json: t.Optional[str]
) -> None:
    """A service folder whose deployment does not load still has its key copies removed."""
    path = _service_folder(tmp_path, None)
    if deployment_json is not None:
        (path / "deployment.json").write_text(deployment_json, encoding="utf-8")

    logger = _sweep(tmp_path)

    assert not _key_copies(path)
    # Only a deployment file that exists but does not load is worth a warning.
    assert logger.warning.called is (deployment_json is not None)


def test_key_copy_that_cannot_be_removed_is_logged_with_its_cause(
    tmp_path: Path,
) -> None:
    """A key copy neither delete removes is logged with its path and the error."""
    path = _service_folder(tmp_path, None)

    with (
        patch("operate.utils.unrecoverable_delete"),
        patch(
            "operate.utils.os.remove",
            side_effect=PermissionError("locked"),
        ),
        patch("operate.services.service.logger") as logger,
    ):
        remove_key_copies(path)

    calls = logger.error.call_args_list
    # Per copy: the secure delete that left it, then the plain delete that failed with its cause.
    assert len(calls) == 6
    for key_copy, (left, failed) in zip(
        _planted_key_copies(path), zip(calls[::2], calls[1::2])
    ):
        assert str(key_copy) in left.args[0]
        assert "left it on disk" in left.args[0]
        assert str(key_copy) in failed.args[0]
        assert failed.kwargs["exc_info"]


def test_key_copy_the_secure_delete_fails_on_is_removed(tmp_path: Path) -> None:
    """When the secure delete fails, it is logged and the copy is still removed."""
    path = _service_folder(tmp_path, None)

    with (
        patch(
            "operate.utils.unrecoverable_delete",
            side_effect=ValueError("not a file"),
        ),
        patch("operate.services.service.logger") as logger,
    ):
        remove_key_copies(path)

    assert not _key_copies(path)
    assert logger.error.call_count == 3


SYMLINK_TARGET = b"a key file the sweep must not touch"


@pytest.mark.skipif(platform.system() == "Windows", reason="symlinks need privileges")
def test_sweep_skips_a_symlinked_service_folder(tmp_path: Path) -> None:
    """A service folder that is a symlink is skipped and each copy logged; the key copies it points at keep their bytes."""
    elsewhere = _service_folder(tmp_path / "elsewhere", None)
    for key_copy in _planted_key_copies(elsewhere):
        key_copy.write_bytes(SYMLINK_TARGET)
    services = tmp_path / "services"
    services.mkdir()
    linked = services / f"{SERVICE_CONFIG_PREFIX}linked"
    linked.symlink_to(elsewhere)

    with patch("operate.services.service.logger") as logger:
        _sweep(services)

    assert all(p.read_bytes() == SYMLINK_TARGET for p in _planted_key_copies(elsewhere))
    assert logger.warning.call_count == len(_planted_key_copies(elsewhere))
    assert all(str(linked) in c.args[0] for c in logger.warning.call_args_list)


@pytest.mark.skipif(platform.system() == "Windows", reason="symlinks need privileges")
@pytest.mark.parametrize("linked", [0, 1, 2], ids=["keys_json", "built", "agent"])
def test_symlinked_key_copy_is_left_and_its_target_kept(
    tmp_path: Path, linked: int
) -> None:
    """A key copy that is a symlink is not removed, its target keeps its bytes, and the others are removed."""
    path = _service_folder(tmp_path, None)
    target = tmp_path / "real_key_file"
    target.write_bytes(SYMLINK_TARGET)
    link = _planted_key_copies(path)[linked]
    link.unlink()
    link.symlink_to(target)

    with patch("operate.services.service.logger") as logger:
        remove_key_copies(path)

    assert target.read_bytes() == SYMLINK_TARGET
    assert link.is_symlink()
    assert _key_copies(path) == [link]
    logger.warning.assert_called_once()
    assert str(link) in logger.warning.call_args.args[0]


@pytest.mark.skipif(platform.system() == "Windows", reason="symlinks need privileges")
def test_key_copies_under_a_symlinked_build_folder_are_left(tmp_path: Path) -> None:
    """Key copies reached through a symlinked build folder are left with their bytes."""
    path = _service_folder(tmp_path, None)
    elsewhere = tmp_path / "elsewhere"
    (path / DEPLOYMENT_DIR).rename(elsewhere)
    (path / DEPLOYMENT_DIR).symlink_to(elsewhere)
    for key_copy in _planted_key_copies(path)[1:]:
        key_copy.write_bytes(SYMLINK_TARGET)

    with patch("operate.services.service.logger"):
        remove_key_copies(path)

    assert not (path / DEFAULT_KEYS_FILE).exists()
    assert (elsewhere / KEY_COPY).read_bytes() == SYMLINK_TARGET
    assert (elsewhere / "agent" / KEY_COPY).read_bytes() == SYMLINK_TARGET


@pytest.mark.parametrize("linked", [0, 1, 2], ids=["keys_json", "built", "agent"])
def test_key_copy_behind_a_junction_is_left_and_its_target_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: int
) -> None:
    """A key copy reached through a Windows reparse point, such as an NTFS junction, is left with its bytes; the others are removed."""
    path = _service_folder(tmp_path, None)
    junction = (path, path / DEPLOYMENT_DIR, path / DEPLOYMENT_DIR / "agent")[linked]
    for key_copy in _planted_key_copies(path):
        key_copy.write_bytes(SYMLINK_TARGET)
    lstat = Path.lstat

    def _lstat(self: Path) -> t.Any:
        status = lstat(self)
        if self != junction:
            return status
        # A directory whose attributes mark it as a reparse point, as Windows reports a junction.
        return SimpleNamespace(
            st_mode=status.st_mode,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
        )

    monkeypatch.setattr(Path, "lstat", _lstat)

    with patch("operate.services.service.logger") as logger:
        remove_key_copies(path)

    behind = [p for p in _planted_key_copies(path) if junction in (p, *p.parents)]
    assert all(p.read_bytes() == SYMLINK_TARGET for p in behind)
    assert set(_key_copies(path)) == set(behind)
    assert logger.warning.call_count == len(behind)
    assert all(str(junction) in c.args[0] for c in logger.warning.call_args_list)


def test_key_copies_under_a_folder_that_cannot_be_checked_are_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder whose link status cannot be read is treated as a link: the copies under it are left and the error logged."""
    path = _service_folder(tmp_path, None)
    build = path / DEPLOYMENT_DIR
    lstat = Path.lstat

    def _lstat(self: Path) -> t.Any:
        if self == build:
            raise PermissionError("denied")
        return lstat(self)

    monkeypatch.setattr(Path, "lstat", _lstat)

    with patch("operate.services.service.logger") as logger:
        remove_key_copies(path)

    assert _key_copies(path) == list(_planted_key_copies(path)[1:])
    # Per copy left: the failed check as an error, then the skip as a warning.
    assert logger.error.call_count == 2
    assert all(c.kwargs["exc_info"] for c in logger.error.call_args_list)
    assert all("may remain on disk" in c.args[0] for c in logger.error.call_args_list)
    assert logger.warning.call_count == 2


def test_missing_key_copies_are_not_reported(tmp_path: Path) -> None:
    """A service folder without key copies is swept without a warning or an error."""
    path = tmp_path / f"{SERVICE_CONFIG_PREFIX}service"
    path.mkdir()

    with patch("operate.services.service.logger") as logger:
        remove_key_copies(path)

    logger.warning.assert_not_called()
    logger.error.assert_not_called()


@pytest.mark.skipif(platform.system() == "Windows", reason="symlinks need privileges")
def test_key_copies_under_a_symlinked_operate_home_are_removed(
    tmp_path: Path,
) -> None:
    """A symlink above the service folder, such as a linked home, does not stop the sweep."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    path = _service_folder(tmp_path / "linked", None)

    with patch("operate.services.service.logger") as logger:
        remove_key_copies(path)

    assert not _key_copies(path)
    logger.warning.assert_not_called()


def test_startup_removes_key_copies_after_stopping_services() -> None:
    """The daemon sweeps key copies only after it has stopped the services left running."""
    operate = _make_mock_operate()
    service_manager = operate.service_manager.return_value
    service_manager.json = [{"service_config_id": "sc-1"}]
    service_manager.exists.return_value = True
    deployment = service_manager.load.return_value.deployment
    deployment.status = DeploymentStatus.DEPLOYED
    order = MagicMock()
    order.attach_mock(deployment.stop, "stop")
    order.attach_mock(service_manager.remove_key_copies_of_stopped_services, "sweep")

    stack, _, _, _ = _open_app(operate)
    with stack:
        pass

    names = [name for name, _, _ in order.mock_calls]
    assert "sweep" in names
    assert names.index("stop") < names.index("sweep")


def _host_build(tmp_path: Path, from_dir: t.Callable[..., t.Any]) -> Path:
    deployment = Deployment(
        status=DeploymentStatus.CREATED,
        nodes=DeployedNodes(agent=[], tendermint=[]),
        path=tmp_path,
    )
    service = MagicMock()
    service.helper.config.number_of_agents = 1
    service.agent_addresses = ["0x" + "a" * 40]
    with (
        patch("operate.services.service.Service.load", return_value=service),
        patch("operate.services.service.ServiceBuilder.from_dir", side_effect=from_dir),
        patch("operate.services.service.HostDeploymentGenerator"),
        patch("operate.services.service.secure_copy_private_key"),
    ):
        deployment._build_host(keys=[{"private_key": "keystore"}], chain="gnosis")
    return tmp_path / DEFAULT_KEYS_FILE


def test_host_build_removes_keys_file(tmp_path: Path) -> None:
    """After a host build no keys JSON is left in the service folder."""
    seen: t.List[t.Any] = []

    def _from_dir(keys_file: Path, **_: t.Any) -> MagicMock:
        seen.append(json.loads(keys_file.read_text(encoding="utf-8")))
        return MagicMock()

    keys_file = _host_build(tmp_path, _from_dir)

    assert seen == [[{"private_key": "keystore"}]]
    assert not keys_file.exists()


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX permission bits")
def test_host_build_keys_file_is_owner_only_while_it_exists(tmp_path: Path) -> None:
    """The keys JSON a host build reads is readable by its owner only, however permissive the umask."""
    modes: t.List[int] = []

    def _from_dir(keys_file: Path, **_: t.Any) -> MagicMock:
        modes.append(stat.S_IMODE(keys_file.stat().st_mode))
        return MagicMock()

    previous = os.umask(0)
    try:
        _host_build(tmp_path, _from_dir)
    finally:
        os.umask(previous)

    assert modes == [0o600]


def test_failed_host_build_removes_keys_file(tmp_path: Path) -> None:
    """A host build that fails leaves no keys JSON either."""

    def _from_dir(**_: t.Any) -> None:
        raise RuntimeError("bad package")

    with pytest.raises(RuntimeError, match="bad package"):
        _host_build(tmp_path, _from_dir)

    assert not (tmp_path / DEFAULT_KEYS_FILE).exists()


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX permission bits")
def test_build_key_copy_is_readable_only_by_owner(tmp_path: Path) -> None:
    """The key copy the host build writes is readable by its owner only."""
    generator = HostDeploymentGenerator.__new__(HostDeploymentGenerator)
    generator.build_dir = tmp_path
    generator.service_builder = MagicMock(
        keys=[{"private_key": "keystore", "ledger": "ethereum"}], multiledger=False
    )

    generator.populate_private_keys()

    mode = stat.S_IMODE((tmp_path / KEY_COPY).stat().st_mode)
    assert mode == 0o600


def test_build_writes_the_key_file_the_sweep_removes(tmp_path: Path) -> None:
    """The key file is written under the name the sweep removes, whatever ledger the key names."""
    generator = HostDeploymentGenerator.__new__(HostDeploymentGenerator)
    generator.build_dir = tmp_path
    generator.service_builder = MagicMock(
        keys=[{"private_key": "keystore", "ledger": "cosmos"}], multiledger=False
    )

    generator.populate_private_keys()

    assert [p.name for p in tmp_path.iterdir()] == [KEY_COPY]
