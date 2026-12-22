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

"""Unit tests for deployment_runner.py – part 2, targeting uncovered lines."""

import json
import os
import socket
import subprocess  # nosec B404
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, PropertyMock, patch

import psutil
import pytest

from operate import constants
from operate.redaction import redact
from operate.services.agent_assets import AgentAssetManager
from operate.services.deployment_runner import (
    AgentRunnerProbeError,
    BaseDeploymentRunner,
    DeploymentManager,
    HostPythonHostDeploymentRunner,
    PASSWORD_STDIN_ARG,
    PortInUseError,
    PyInstallerHostDeploymentRunnerLinux,
    PyInstallerHostDeploymentRunnerMac,
    PyInstallerHostDeploymentRunnerWindows,
    _is_alive,
    _kill_process,
    get_port_listener_pids,
    is_port_in_use,
    kill_process,
)
from operate.utils.pid_file import PIDFileError, StalePIDFile

# ---------------------------------------------------------------------------
# Concrete subclass for testing BaseDeploymentRunner abstract methods
# ---------------------------------------------------------------------------


class ConcreteDeploymentRunner(BaseDeploymentRunner):
    """Concrete subclass of BaseDeploymentRunner for testing."""

    @property
    def _agent_runner_bin(self) -> str:
        """Return a fake agent runner binary path."""
        return "/fake/agent_runner"

    def _start_tendermint(self) -> None:
        """No-op tendermint start."""

    def _start_agent(self, key_secret: str) -> None:
        """No-op agent start."""


def _free_tcp_port() -> int:
    """Return a local TCP port nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(autouse=True)
def _unused_fixed_ports() -> Any:
    """Point the fixed deployment ports at unused ports.

    Start and stop free those ports, so tests must never find a real
    deployment (or anything else) listening on 8716 or 8080.
    """
    with (
        patch.object(constants, "AGENT_HTTP_PORT", _free_tcp_port()),
        patch.object(constants, "TENDERMINT_COM_PORT", _free_tcp_port()),
    ):
        yield


# ---------------------------------------------------------------------------
# _kill_process tests
# ---------------------------------------------------------------------------


class TestKillProcessHelper:
    """Tests for the module-level _kill_process function."""

    def test_pid_does_not_exist_returns_early(self) -> None:
        """When pid_exists returns False, _kill_process returns immediately."""
        with patch(
            "operate.services.deployment_runner.psutil.pid_exists", return_value=False
        ):
            _kill_process(99999)  # Should not raise

    def test_pid_exists_but_status_dead(self) -> None:
        """When process status is DEAD, _kill_process returns without killing."""
        mock_proc = MagicMock()
        mock_proc.status.return_value = psutil.STATUS_DEAD
        with (
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                return_value=mock_proc,
            ),
        ):
            _kill_process(12345)
        mock_proc.kill.assert_not_called()

    def test_pid_exists_but_status_zombie(self) -> None:
        """When process status is ZOMBIE, _kill_process returns without killing."""
        mock_proc = MagicMock()
        mock_proc.status.return_value = psutil.STATUS_ZOMBIE
        with (
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                return_value=mock_proc,
            ),
        ):
            _kill_process(12345)
        mock_proc.kill.assert_not_called()

    def test_kill_raises_oserror_returns(self) -> None:
        """When process.kill() raises OSError, _kill_process returns."""
        mock_proc = MagicMock()
        mock_proc.status.return_value = psutil.STATUS_RUNNING
        mock_proc.kill.side_effect = OSError("operation not permitted")
        with (
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                return_value=mock_proc,
            ),
        ):
            _kill_process(12345)  # Should not raise
        mock_proc.kill.assert_called_once()

    def test_kill_raises_access_denied_returns(self) -> None:
        """When process.kill() raises AccessDenied, _kill_process returns."""
        mock_proc = MagicMock()
        mock_proc.status.return_value = psutil.STATUS_RUNNING
        mock_proc.kill.side_effect = psutil.AccessDenied(pid=12345)
        with (
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                return_value=mock_proc,
            ),
        ):
            _kill_process(12345)  # Should not raise
        mock_proc.kill.assert_called_once()

    def test_kill_succeeds_then_pid_disappears(self) -> None:
        """When kill() succeeds, loop continues until pid no longer exists."""
        mock_proc = MagicMock()
        mock_proc.status.return_value = psutil.STATUS_RUNNING
        # First call: pid exists; second call: pid gone
        pid_exists_side_effects = [True, False]

        with (
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                side_effect=pid_exists_side_effects,
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                return_value=mock_proc,
            ),
            patch("operate.services.deployment_runner.time.sleep"),
        ):
            _kill_process(12345)
        mock_proc.kill.assert_called_once()


# ---------------------------------------------------------------------------
# kill_process tests
# ---------------------------------------------------------------------------


class TestKillProcess:
    """Tests for the module-level kill_process function."""

    def test_pid_does_not_exist_returns_early(self) -> None:
        """When pid_exists returns False, kill_process returns immediately."""
        with patch(
            "operate.services.deployment_runner.psutil.pid_exists", return_value=False
        ) as mock_exists:
            kill_process(99999)
        mock_exists.assert_called_once_with(pid=99999)

    def test_kills_children_then_parent(self) -> None:
        """kill_process kills children first, then the parent."""
        child1 = MagicMock()
        child1.pid = 11111
        child2 = MagicMock()
        child2.pid = 22222
        parent_proc = MagicMock()
        parent_proc.children.return_value = [child1, child2]

        with (
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                return_value=parent_proc,
            ),
            patch("operate.services.deployment_runner._kill_process") as mock_kill,
        ):
            kill_process(99999)

        # Children killed first (reversed), then parent – each killed twice
        calls = [c.args[0] for c in mock_kill.call_args_list]
        # reversed([child1, child2]) → [child2, child1]
        assert calls == [22222, 22222, 11111, 11111, 99999, 99999]


# ---------------------------------------------------------------------------
# BaseDeploymentRunner.__init__ and log file helpers
# ---------------------------------------------------------------------------


class TestBaseDeploymentRunnerInit:
    """Tests for BaseDeploymentRunner.__init__."""

    def test_init_stores_work_directory_and_is_aea(self, tmp_path: Path) -> None:
        """__init__ stores work_directory and is_aea correctly."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        assert runner._work_directory == tmp_path
        assert runner._is_aea is True

    def test_init_stores_is_aea_false(self, tmp_path: Path) -> None:
        """__init__ works with is_aea=False."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        assert runner._is_aea is False


class TestOpenLogFiles:
    """Tests for _open_agent_runner_log_file and _open_tendermint_log_file."""

    def test_open_agent_runner_log_file(self, tmp_path: Path) -> None:
        """_open_agent_runner_log_file opens a file in the operate dir."""
        # work_directory = tmp_path/svc/hash/build → operate dir = tmp_path
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)
        fh = runner._open_agent_runner_log_file()
        assert fh is not None
        fh.close()
        assert (tmp_path / "agent_runner.log").exists()

    def test_open_tendermint_log_file(self, tmp_path: Path) -> None:
        """_open_tendermint_log_file opens a file in the operate dir."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)
        fh = runner._open_tendermint_log_file()
        assert fh is not None
        fh.close()
        assert (tmp_path / "tm.log").exists()

    def test_second_run_keeps_the_first_run_in_the_file(self, tmp_path: Path) -> None:
        """A restart must not erase the run that preceded it.

        `"w+"` truncated on every start, so the forced restarts in OPE-1941 left
        `agent_runner.log` covering only the run after the failure.
        """
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)

        first = runner._open_agent_runner_log_file()
        first.write("first run output\n")
        first.close()
        second = runner._open_agent_runner_log_file()
        second.close()

        contents = (tmp_path / "agent_runner.log").read_text(encoding="utf-8")
        assert "first run output" in contents
        assert contents.count("---- run started at ") == 2

    def test_file_over_the_bound_is_rotated_before_reopening(
        self, tmp_path: Path
    ) -> None:
        """Appending is bounded: at the limit the file rotates once."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)
        log_path = tmp_path / "agent_runner.log"

        with patch.object(constants, "DEPLOYMENT_LOG_MAX_BYTES", 8):
            first = runner._open_agent_runner_log_file()
            first.write("well past the bound\n")
            first.close()
            second = runner._open_agent_runner_log_file()
            second.close()

        assert "well past the bound" in (tmp_path / "agent_runner.log.1").read_text(
            encoding="utf-8"
        )
        assert "well past the bound" not in log_path.read_text(encoding="utf-8")

    def test_file_exactly_at_the_bound_is_rotated(self, tmp_path: Path) -> None:
        """The bound is inclusive: a file of exactly the limit rotates."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)
        log_path = tmp_path / "agent_runner.log"
        log_path.write_bytes(b"12345678")

        with patch.object(constants, "DEPLOYMENT_LOG_MAX_BYTES", 8):
            runner._open_agent_runner_log_file().close()

        assert (tmp_path / "agent_runner.log.1").read_bytes() == b"12345678"
        assert "12345678" not in log_path.read_text(encoding="utf-8")

    def test_a_failed_rotation_still_opens_the_log(self, tmp_path: Path) -> None:
        """A rotation the OS refuses must not stop the deployment starting."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)
        log_path = tmp_path / "agent_runner.log"
        log_path.write_text("held open by something else\n", encoding="utf-8")

        with (
            patch.object(constants, "DEPLOYMENT_LOG_MAX_BYTES", 8),
            patch.object(Path, "replace", side_effect=OSError("in use")),
            patch.object(runner, "logger") as mock_logger,
        ):
            log_file = runner._open_agent_runner_log_file()

        log_file.close()
        assert "held open by something else" in log_path.read_text(encoding="utf-8")
        mock_logger.warning.assert_called_once()
        assert "in use" in mock_logger.warning.call_args[0][0]


class TestGetOperateDir:
    """Tests for _get_operate_dir (line 140-142)."""

    def test_get_operate_dir_returns_correct_path(self, tmp_path: Path) -> None:
        """_get_operate_dir returns parent.parent.parent of work_directory."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = ConcreteDeploymentRunner(build_dir, is_aea=True)
        assert runner._get_operate_dir() == tmp_path


# ---------------------------------------------------------------------------
# _run_aea_command tests
# ---------------------------------------------------------------------------


class TestRunAeaCommand:
    """Tests for _run_aea_command."""

    def test_success_with_exitcode_zero(self, tmp_path: Path) -> None:
        """When process exitcode is 0, no exception is raised."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_proc = MagicMock()
        mock_proc.exitcode = 0

        with patch(
            "operate.services.deployment_runner.multiprocessing.Process",
            return_value=mock_proc,
        ):
            runner._run_aea_command("init", "--reset", cwd=tmp_path)

        mock_proc.start.assert_called_once()
        mock_proc.join.assert_called_once()

    def test_raises_runtime_error_on_nonzero_exitcode(self, tmp_path: Path) -> None:
        """When process exitcode is non-zero, RuntimeError is raised."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_proc = MagicMock()
        mock_proc.exitcode = 1

        with (
            patch(
                "operate.services.deployment_runner.multiprocessing.Process",
                return_value=mock_proc,
            ),
            pytest.raises(RuntimeError, match="execution failed with exit code"),
        ):
            runner._run_aea_command("init", cwd=tmp_path)

    def test_password_arg_is_masked_in_log(self, tmp_path: Path) -> None:
        """Password value following --password is masked in log output."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_proc = MagicMock()
        mock_proc.exitcode = 0
        logged_messages: List[str] = []

        def capture_info(msg: str, *args: Any, **kwargs: Any) -> None:
            logged_messages.append(msg)

        runner.logger = MagicMock()
        runner.logger.info.side_effect = capture_info

        with patch(
            "operate.services.deployment_runner.multiprocessing.Process",
            return_value=mock_proc,
        ):
            runner._run_aea_command(
                "add-key", "--password", "super_secret", "ethereum", cwd=tmp_path
            )

        combined = " ".join(logged_messages)
        assert "super_secret" not in combined
        assert "******" in combined

    def test_password_equals_arg_is_masked_in_log(self, tmp_path: Path) -> None:
        """Password in --password=<value> form is masked in log output."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_proc = MagicMock()
        mock_proc.exitcode = 0
        logged_messages: List[str] = []

        def capture_info(msg: str, *args: Any, **kwargs: Any) -> None:
            logged_messages.append(msg)

        runner.logger = MagicMock()
        runner.logger.info.side_effect = capture_info

        with patch(
            "operate.services.deployment_runner.multiprocessing.Process",
            return_value=mock_proc,
        ):
            runner._run_aea_command("--password=super_secret", cwd=tmp_path)

        combined = " ".join(logged_messages)
        assert "super_secret" not in combined
        assert "--password=******" in combined


# ---------------------------------------------------------------------------
# _run_cmd tests
# ---------------------------------------------------------------------------


class TestRunCmd:
    """Tests for _run_cmd."""

    def test_success_with_returncode_zero(self, tmp_path: Path) -> None:
        """When subprocess returncode is 0, no exception is raised."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_result = MagicMock()
        mock_result.returncode = 0

        with patch(
            "operate.services.deployment_runner.subprocess.run",
            return_value=mock_result,
        ):
            runner._run_cmd(args=["echo", "hello"])

    def test_raises_runtime_error_on_nonzero_returncode(self, tmp_path: Path) -> None:
        """When subprocess returncode is non-zero, RuntimeError is raised."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stderr = b"some error"

        with (
            patch(
                "operate.services.deployment_runner.subprocess.run",
                return_value=mock_result,
            ),
            pytest.raises(RuntimeError, match="Error running"),
        ):
            runner._run_cmd(args=["false"])


# ---------------------------------------------------------------------------
# _prepare_agent_env tests
# ---------------------------------------------------------------------------


class TestPrepareAgentEnv:
    """Tests for _prepare_agent_env."""

    def _make_agent_json(self, work_dir: Path, env: Dict[str, str]) -> None:
        """Write an agent.json file in work_dir."""
        (work_dir / "agent.json").write_text(json.dumps(env), encoding="utf-8")

    def test_basic_env_read_and_pythonutf8_added(self, tmp_path: Path) -> None:
        """_prepare_agent_env reads agent.json and adds PYTHONUTF8=1."""
        self._make_agent_json(tmp_path, {"SOME_VAR": "hello"})
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        result = runner._prepare_agent_env()
        assert result["PYTHONUTF8"] == "1"
        assert result["SOME_VAR"] == "hello"

    def test_tm_control_url_replaced_for_matching_var(self, tmp_path: Path) -> None:
        """TM_CONTROL_URL vars ending in TENDERMINT_COM_URL get replaced."""
        env = {
            "AEA_AGENT": "my_agent",
            "PREFIX_MODELS_PARAMS_ARGS_TENDERMINT_COM_URL": "http://old:9999",
            "PREFIX_MODELS_PARAMS_ARGS_TENDERMINT_URL": "http://old:9998",
            "PREFIX_MODELS_PARAMS_ARGS_TENDERMINT_P2P_URL": "old:9997",
        }
        self._make_agent_json(tmp_path, env)
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        result = runner._prepare_agent_env()

        assert (
            result["PREFIX_MODELS_PARAMS_ARGS_TENDERMINT_COM_URL"]
            == runner.TM_CONTROL_URL
        )
        assert (
            result["PREFIX_MODELS_PARAMS_ARGS_TENDERMINT_URL"]
            == "http://localhost:26657"
        )
        assert (
            result["PREFIX_MODELS_PARAMS_ARGS_TENDERMINT_P2P_URL"] == "localhost:26656"
        )

    def test_agent_json_updated_after_call(self, tmp_path: Path) -> None:
        """agent.json on disk is rewritten with the new env."""
        self._make_agent_json(tmp_path, {"AEA_AGENT": "some/agent:0.1.0:bafybei"})
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner._prepare_agent_env()
        written = json.loads((tmp_path / "agent.json").read_text(encoding="utf-8"))
        assert written["PYTHONUTF8"] == "1"


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _create_test_service_config(service_dir: Path, version: str = "v0.31.3") -> None:
    """Create a minimal service config.json."""
    config = {
        "agent_release": {
            "is_aea": True,
            "repository": {
                "owner": "valory-xyz",
                "name": "trader",
                "version": version,
            },
        },
    }
    (service_dir / "config.json").write_text(json.dumps(config))


# ---------------------------------------------------------------------------
# _setup_agent tests
# ---------------------------------------------------------------------------


class TestSetupAgent:
    """Tests for _setup_agent."""

    def _make_basic_work_dir(self, tmp_path: Path) -> Path:
        """Create a minimal work dir with agent.json and ethereum key."""
        agent_env = {"AEA_AGENT": "valory/test_agent:0.1.0:bafybei"}
        (tmp_path / "agent.json").write_text(json.dumps(agent_env), encoding="utf-8")
        (tmp_path / "ethereum_private_key.txt").write_text(
            "0xdeadbeef", encoding="utf-8"
        )
        # Create service_dir with config.json
        service_dir = tmp_path.parent
        service_dir.mkdir(parents=True, exist_ok=True)
        _create_test_service_config(service_dir)
        return tmp_path

    def test_success_on_first_attempt(self, tmp_path: Path) -> None:
        """_setup_agent completes without error when commands succeed."""
        work_dir = self._make_basic_work_dir(tmp_path)
        runner = ConcreteDeploymentRunner(work_dir, is_aea=True)

        with (
            patch.object(runner, "_run_aea_command"),
            patch("operate.services.deployment_runner.secure_copy_private_key"),
            patch.object(AgentAssetManager, "get_agent_code_path") as mock_get_path,
            patch.object(AgentAssetManager, "extract_agent_zip") as _,
        ):
            mock_get_path.return_value = str(tmp_path / "dummy.zip")
            runner._setup_agent(key_secret="testpass")  # nosec B106

    def test_failure_all_attempts_raises_last_exception(self, tmp_path: Path) -> None:
        """_setup_agent raises the last exception after all attempts fail."""
        work_dir = self._make_basic_work_dir(tmp_path)
        runner = ConcreteDeploymentRunner(work_dir, is_aea=True)
        runner.START_TRIES = 1  # type: ignore[assignment]

        with (
            patch.object(
                runner, "_run_aea_command", side_effect=RuntimeError("cmd failed")
            ),
            patch("operate.services.deployment_runner.time.sleep"),
            patch.object(AgentAssetManager, "get_agent_code_path") as mock_get_path,
            patch.object(AgentAssetManager, "extract_agent_zip") as _,
        ):
            mock_get_path.return_value = str(tmp_path / "dummy.zip")
            with pytest.raises(RuntimeError, match="cmd failed"):
                runner._setup_agent(key_secret="testpass")  # nosec B106

    def test_retry_then_succeed(self, tmp_path: Path) -> None:
        """_setup_agent retries and succeeds after initial failures."""
        work_dir = self._make_basic_work_dir(tmp_path)
        runner = ConcreteDeploymentRunner(work_dir, is_aea=True)
        call_count = 0

        def maybe_fail(*args: Any, **kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise RuntimeError("transient failure")

        with (
            patch.object(
                runner, "_run_aea_command", side_effect=maybe_fail
            ) as mock_run,
            patch("operate.services.deployment_runner.secure_copy_private_key"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch.object(AgentAssetManager, "get_agent_code_path") as mock_get_path,
            patch.object(AgentAssetManager, "extract_agent_zip") as _,
        ):
            mock_get_path.return_value = str(tmp_path / "dummy.zip")
            runner._setup_agent(key_secret="testpass")  # nosec B106

        # 1 call on attempt 1 (fails), 1 call on attempt 2 (fails),
        # 5 calls on attempt 3 (succeeds) → 7 total
        # Note: With new zip download mechanism, there's an extra call for checking/downloading agent zip
        # So total is 8 instead of 7
        assert mock_run.call_count == 8

    def test_agent_dir_cleanup_on_retry(self, tmp_path: Path) -> None:
        """Existing agent dir is removed before each attempt."""
        work_dir = self._make_basic_work_dir(tmp_path)
        agent_dir = work_dir / "agent"
        agent_dir.mkdir()
        runner = ConcreteDeploymentRunner(work_dir, is_aea=True)
        call_count = 0

        def succeed_on_second(*args: Any, **kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise RuntimeError("fail once")

        with (
            patch.object(runner, "_run_aea_command", side_effect=succeed_on_second),
            patch("operate.services.deployment_runner.secure_copy_private_key"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch("operate.services.deployment_runner.shutil.rmtree") as mock_rmtree,
            patch.object(AgentAssetManager, "get_agent_code_path") as mock_get_path,
            patch.object(AgentAssetManager, "extract_agent_zip") as _,
        ):
            mock_get_path.return_value = str(tmp_path / "dummy.zip")
            runner._setup_agent(key_secret="testpass")  # nosec B106

        # rmtree called at least once because agent dir existed
        mock_rmtree.assert_called()


# ---------------------------------------------------------------------------
# start / _start tests
# ---------------------------------------------------------------------------


class TestStart:
    """Tests for start and _start."""

    def test_start_succeeds_first_try(self, tmp_path: Path) -> None:
        """start() calls _start and returns on first success."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with patch.object(runner, "_start") as mock_start:
            runner.start(key_secret="testpass")  # nosec B106
        mock_start.assert_called_once_with(key_secret="testpass")  # nosec B106

    def test_start_raises_after_all_attempts_fail(self, tmp_path: Path) -> None:
        """start() raises RuntimeError after START_TRIES failures."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch.object(runner, "_start", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="Failed to start"),
        ):
            runner.start(key_secret="testpass")  # nosec B106

    def test_start_does_not_retry_port_in_use(self, tmp_path: Path) -> None:
        """start() raises a port conflict at once instead of retrying it."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        error = PortInUseError("Port 8080 is in use by another program")
        with (
            patch.object(runner, "_start", side_effect=error) as mock_start,
            pytest.raises(PortInUseError) as raised,
        ):
            runner.start(key_secret="testpass")  # nosec B106
        assert raised.value is error
        mock_start.assert_called_once()

    def test_internal_start_calls_tendermint_when_is_aea(self, tmp_path: Path) -> None:
        """_start calls _start_tendermint when is_aea=True."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch.object(runner, "_setup_agent"),
            patch.object(runner, "_start_tendermint") as mock_tm,
            patch.object(runner, "_start_agent"),
        ):
            runner._start(key_secret="testpass")  # nosec B106
        mock_tm.assert_called_once()

    def test_internal_start_skips_tendermint_when_not_is_aea(
        self, tmp_path: Path
    ) -> None:
        """_start skips _start_tendermint when is_aea=False."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with (
            patch.object(runner, "_setup_agent"),
            patch.object(runner, "_free_deployment_ports"),
            patch.object(runner, "_start_tendermint") as mock_tm,
            patch.object(runner, "_start_agent"),
        ):
            runner._start(key_secret="testpass")  # nosec B106
        mock_tm.assert_not_called()

    def test_internal_start_frees_ports_before_launch(self, tmp_path: Path) -> None:
        """_start reaps leftover port holders before starting tendermint/agent.

        This is the pre-flight that breaks the agent-not-starting deadlock: a
        leftover process holding the fixed port would otherwise make the new
        agent fail to bind (OSError 10048).
        """
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch.object(runner, "_setup_agent"),
            patch.object(runner, "_free_deployment_ports") as mock_free,
            patch.object(runner, "_start_tendermint"),
            patch.object(runner, "_start_agent"),
        ):
            runner._start(key_secret="testpass")  # nosec B106
        mock_free.assert_called_once()

    def test_free_deployment_ports_reaps_both_ports_for_aea(
        self, tmp_path: Path
    ) -> None:
        """_free_deployment_ports frees the agent and tendermint ports for aea."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with patch.object(runner, "_free_port") as mock_free:
            runner._free_deployment_ports()
        assert {call.args[0] for call in mock_free.call_args_list} == {
            constants.AGENT_HTTP_PORT,
            constants.TENDERMINT_COM_PORT,
        }
        assert all(call.kwargs["starting"] for call in mock_free.call_args_list)

    def test_free_deployment_ports_skips_tendermint_when_not_aea(
        self, tmp_path: Path
    ) -> None:
        """_free_deployment_ports only frees the agent port when not aea."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch.object(runner, "_free_port") as mock_free:
            runner._free_deployment_ports()
        assert {call.args[0] for call in mock_free.call_args_list} == {
            constants.AGENT_HTTP_PORT
        }


def _spawn_listener(cwd: Path, port: int) -> subprocess.Popen:
    """Start a leftover-style process listening on a local port."""
    code = (
        "import socket, time\n"
        "s = socket.socket()\n"
        f"s.bind(('127.0.0.1', {port}))\n"
        "s.listen()\n"
        "print('ready', flush=True)\n"
        "time.sleep(600)\n"
    )
    process = subprocess.Popen(  # nosec B603
        [sys.executable, "-c", code], cwd=cwd, stdout=subprocess.PIPE
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == b"ready"
    return process


def _make_deployment_dir(services_dir: Path, service: str) -> Path:
    """Create <services>/<service>/deployment and return it."""
    deployment = services_dir / service / constants.DEPLOYMENT_DIR
    deployment.mkdir(parents=True)
    return deployment


class TestLeftoverPortHolder:
    """Regression for a leftover tendermint_bin holding the Tendermint port.

    A tendermint_bin orphaned from another service kept the port, every later
    deployment started against it, and the cleanup that should have freed it
    failed on macOS, where system-wide connection enumeration needs root.
    """

    def test_start_stops_other_services_leftover_on_macos(self, tmp_path: Path) -> None:
        """A leftover from another service is stopped before the start."""
        services_dir = tmp_path / "services"
        leftover_dir = _make_deployment_dir(services_dir, "sc-other")
        runner = ConcreteDeploymentRunner(
            _make_deployment_dir(services_dir, "sc-this"), is_aea=True
        )
        tm_port, agent_port = _free_tcp_port(), _free_tcp_port()
        leftover = _spawn_listener(leftover_dir, tm_port)
        try:
            (pid,) = get_port_listener_pids(tm_port)
            bundled_bin = psutil.Process(pid).exe()
            with (
                patch.object(constants, "TENDERMINT_COM_PORT", tm_port),
                patch.object(constants, "AGENT_HTTP_PORT", agent_port),
                patch.object(
                    ConcreteDeploymentRunner,
                    "_tendermint_bin",
                    new_callable=PropertyMock,
                    return_value=bundled_bin,
                ),
                # What an unprivileged macOS process gets
                patch(
                    "operate.services.deployment_runner.psutil.net_connections",
                    side_effect=psutil.AccessDenied(),
                ),
            ):
                runner._free_deployment_ports()
            assert not psutil.pid_exists(pid) or psutil.Process(pid).status() in (
                psutil.STATUS_DEAD,
                psutil.STATUS_ZOMBIE,
            )
            assert not is_port_in_use(tm_port)
        finally:
            kill_process(leftover.pid)
            leftover.wait(timeout=10)

    def test_start_fails_and_spares_unrelated_program(self, tmp_path: Path) -> None:
        """A program outside the services dir is left running and fails the start."""
        runner = ConcreteDeploymentRunner(
            _make_deployment_dir(tmp_path / "services", "sc-this"), is_aea=True
        )
        port = _free_tcp_port()
        program = _spawn_listener(tmp_path, port)
        try:
            with pytest.raises(PortInUseError, match=f"Port {port} is in use"):
                runner._free_port(port, starting=True)
            assert program.poll() is None
        finally:
            kill_process(program.pid)
            program.wait(timeout=10)

    def test_stop_kills_own_services_leftover(self, tmp_path: Path) -> None:
        """Stopping a service stops its own leftover holding the port."""
        own_dir = _make_deployment_dir(tmp_path / "services", "sc-this")
        runner = ConcreteDeploymentRunner(own_dir, is_aea=True)
        port = _free_tcp_port()
        leftover = _spawn_listener(own_dir, port)
        try:
            (pid,) = get_port_listener_pids(port)
            with patch.object(
                ConcreteDeploymentRunner,
                "_tendermint_bin",
                new_callable=PropertyMock,
                return_value=psutil.Process(pid).exe(),
            ):
                runner._free_port(port, starting=False)
            leftover.wait(timeout=10)
            assert not is_port_in_use(port)
        finally:
            kill_process(leftover.pid)
            leftover.wait(timeout=10)

    def test_failed_kill_names_the_process_on_start(self, tmp_path: Path) -> None:
        """A leftover that survives the kill is named in the start failure."""
        own_dir = _make_deployment_dir(tmp_path / "services", "sc-this")
        runner = ConcreteDeploymentRunner(own_dir, is_aea=True)
        runner.logger = MagicMock()
        port = _free_tcp_port()
        leftover = _spawn_listener(own_dir, port)
        try:
            (pid,) = get_port_listener_pids(port)
            with (
                patch.object(
                    ConcreteDeploymentRunner,
                    "_tendermint_bin",
                    new_callable=PropertyMock,
                    return_value=psutil.Process(pid).exe(),
                ),
                patch(
                    "operate.services.deployment_runner.psutil.Process.kill",
                    side_effect=psutil.AccessDenied(),
                ),
                pytest.raises(
                    PortInUseError,
                    match=f"PID {pid} .*a leftover deployment that could not be stopped",
                ),
            ):
                runner._free_port(port, starting=True)
            assert str(pid) in runner.logger.error.call_args.args[0]
        finally:
            kill_process(leftover.pid)
            leftover.wait(timeout=10)

    def test_failed_kill_on_stop_is_logged_as_a_failure(self, tmp_path: Path) -> None:
        """A surviving leftover on stop is an error, not someone else's process."""
        own_dir = _make_deployment_dir(tmp_path / "services", "sc-this")
        runner = ConcreteDeploymentRunner(own_dir, is_aea=True)
        runner.logger = MagicMock()
        port = _free_tcp_port()
        leftover = _spawn_listener(own_dir, port)
        try:
            (pid,) = get_port_listener_pids(port)
            with (
                patch.object(
                    ConcreteDeploymentRunner,
                    "_tendermint_bin",
                    new_callable=PropertyMock,
                    return_value=psutil.Process(pid).exe(),
                ),
                patch(
                    "operate.services.deployment_runner.psutil.Process.kill",
                    side_effect=psutil.AccessDenied(),
                ),
            ):
                runner._free_port(port, starting=False)
            assert str(pid) in runner.logger.error.call_args.args[0]
            assert not any(
                "not this deployment" in call.args[0]
                for call in runner.logger.warning.call_args_list
            )
        finally:
            kill_process(leftover.pid)
            leftover.wait(timeout=10)

    def test_stop_spares_other_services_process(self, tmp_path: Path) -> None:
        """Stopping a service leaves another service's deployment running."""
        services_dir = tmp_path / "services"
        other_dir = _make_deployment_dir(services_dir, "sc-other")
        runner = ConcreteDeploymentRunner(
            _make_deployment_dir(services_dir, "sc-this"), is_aea=True
        )
        runner.logger = MagicMock()
        port = _free_tcp_port()
        other = _spawn_listener(other_dir, port)
        try:
            (pid,) = get_port_listener_pids(port)
            with patch.object(
                ConcreteDeploymentRunner,
                "_tendermint_bin",
                new_callable=PropertyMock,
                return_value=psutil.Process(pid).exe(),
            ):
                runner._free_port(port, starting=False)
            assert other.poll() is None
            runner.logger.warning.assert_called_once()
        finally:
            kill_process(other.pid)
            other.wait(timeout=10)


class TestPortHelpers:
    """Tests for is_port_in_use and get_port_listener_pids."""

    def test_is_alive_treats_a_vanished_process_as_gone(self) -> None:
        """A process that disappears during the check is not alive."""
        process = MagicMock()
        process.is_running.return_value = True
        process.status.side_effect = psutil.NoSuchProcess(1)
        assert _is_alive(process) is False

    def test_is_alive_treats_a_zombie_as_gone(self) -> None:
        """A killed child its parent has not reaped no longer runs."""
        process = MagicMock()
        process.is_running.return_value = True
        process.status.return_value = psutil.STATUS_ZOMBIE
        assert _is_alive(process) is False

    @staticmethod
    def _conn(port: int, pid: Any, status: str = psutil.CONN_LISTEN) -> Any:
        return SimpleNamespace(
            laddr=SimpleNamespace(ip="127.0.0.1", port=port),
            status=status,
            pid=pid,
        )

    def test_is_port_in_use(self) -> None:
        """A listening port is in use; a closed one is not."""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            assert is_port_in_use(sock.getsockname()[1])
        assert not is_port_in_use(_free_tcp_port())

    def test_listener_pids_from_system_wide_enumeration(self) -> None:
        """Only listening sockets on the port with a known PID are returned."""
        conns = [
            self._conn(8716, 1),
            self._conn(8716, None),
            self._conn(9999, 2),
            self._conn(8716, 3, status=psutil.CONN_ESTABLISHED),
        ]
        with patch(
            "operate.services.deployment_runner.psutil.net_connections",
            return_value=conns,
        ):
            assert get_port_listener_pids(8716) == {1}

    @pytest.mark.parametrize("exc", [psutil.AccessDenied(), OSError("eperm")])
    def test_listener_pids_fall_back_to_per_process_lookup(
        self, exc: Exception
    ) -> None:
        """Without system-wide access, each process reports its own sockets."""
        listener, denied = MagicMock(pid=10), MagicMock(pid=11)
        listener.connections.return_value = [self._conn(8716, None)]
        denied.connections.side_effect = psutil.AccessDenied()
        with (
            patch(
                "operate.services.deployment_runner.psutil.net_connections",
                side_effect=exc,
            ),
            patch(
                "operate.services.deployment_runner.psutil.process_iter",
                return_value=[listener, denied],
            ),
        ):
            assert get_port_listener_pids(8716) == {10}


class TestFreePort:
    """Tests for the deployment-process checks behind _free_port."""

    @staticmethod
    def _process(
        cwd: Any, exe: str = "", cmdline: Any = None, parent: Any = None
    ) -> MagicMock:
        process = MagicMock()
        if isinstance(cwd, Exception):
            process.cwd.side_effect = cwd
        else:
            process.cwd.return_value = str(cwd)
        process.exe.return_value = exe
        process.cmdline.return_value = cmdline or []
        process.parent.return_value = parent
        return process

    @pytest.fixture
    def runner(self, tmp_path: Path) -> ConcreteDeploymentRunner:
        """Runner for <tmp>/services/sc-this/deployment."""
        return ConcreteDeploymentRunner(
            _make_deployment_dir(tmp_path / "services", "sc-this"), is_aea=True
        )

    def test_service_dir_of_agent_runner_in_service(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """An agent runner binary inside its own service dir is recognised."""
        service_dir = (tmp_path / "services" / "sc-this").resolve()
        process = self._process(
            cwd=service_dir / "deployment" / "agent",
            exe=str(service_dir / "agent_runner"),
        )
        assert runner._get_deployment_service_dir(process) == service_dir

    def test_service_dir_of_venv_interpreter_by_argv(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """A venv interpreter is recognised by argv[0]; relative paths are skipped."""
        service_dir = (tmp_path / "services" / "sc-this").resolve()
        process = self._process(
            cwd=service_dir / "deployment",
            exe="python3",
            cmdline=[str(service_dir / "deployment" / "venv" / "bin" / "python")],
        )
        assert runner._get_deployment_service_dir(process) == service_dir

    @pytest.mark.parametrize(
        "cwd_parts", [(), ("sc-this",), ("sc-this", "persistent_data")]
    )
    def test_service_dir_requires_a_deployment_cwd(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path, cwd_parts: Any
    ) -> None:
        """Processes outside a service's deployment dir are not deployments."""
        services_dir = (tmp_path / "services").resolve()
        process = self._process(
            cwd=services_dir.joinpath(*cwd_parts),
            exe=str(services_dir / "sc-this" / "agent_runner"),
        )
        assert runner._get_deployment_service_dir(process) is None

    def test_service_dir_rejects_cwd_outside_services(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """A process outside the services dir is not a deployment."""
        process = self._process(cwd=tmp_path, exe=sys.executable)
        assert runner._get_deployment_service_dir(process) is None

    def test_service_dir_rejects_foreign_binary(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """A foreign binary run from a deployment dir is not a deployment."""
        process = self._process(
            cwd=(tmp_path / "services" / "sc-this" / "deployment").resolve(),
            exe=str(tmp_path / "elsewhere" / "python3"),
        )
        with patch.object(
            ConcreteDeploymentRunner,
            "_tendermint_bin",
            new_callable=PropertyMock,
            return_value=str(tmp_path / "bundle" / "tendermint_bin"),
        ):
            assert runner._get_deployment_service_dir(process) is None

    def test_service_dir_of_tendermint_from_another_bundle(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """A tendermint leftover from an older bundle path is recognised."""
        services_dir = (tmp_path / "services").resolve()
        process = self._process(
            cwd=services_dir / "sc-other" / "deployment",
            exe=str(tmp_path / ".mount_PearlOld" / "resources" / "tendermint_bin"),
        )
        with patch.object(
            ConcreteDeploymentRunner,
            "_tendermint_bin",
            new_callable=PropertyMock,
            return_value=str(
                tmp_path / ".mount_PearlNew" / "resources" / "tendermint_bin"
            ),
        ):
            assert (
                runner._get_deployment_service_dir(process) == services_dir / "sc-other"
            )

    def test_service_dir_when_process_is_unreadable(
        self, runner: ConcreteDeploymentRunner
    ) -> None:
        """A process that cannot be inspected is never claimed."""
        process = self._process(cwd=psutil.AccessDenied())
        assert runner._get_deployment_service_dir(process) is None

    def test_process_root_walks_up_the_same_service(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """The root is the topmost ancestor of the same service's deployment."""
        service_dir = tmp_path / "services" / "sc-this"
        foreign = MagicMock(pid=1)
        bootloader = MagicMock(pid=2)
        bootloader.parent.return_value = foreign
        server = MagicMock(pid=3)
        server.parent.return_value = bootloader
        with patch.object(
            runner,
            "_get_deployment_service_dir",
            side_effect=lambda p: service_dir if p is bootloader else None,
        ):
            assert (
                runner._get_deployment_process_root(server, service_dir) is bootloader
            )

    def test_process_root_stops_at_missing_parent_or_self(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """No parent, an unreadable parent, or the middleware itself ends the walk."""
        service_dir = tmp_path / "services" / "sc-this"
        orphan = MagicMock(pid=3)
        orphan.parent.return_value = None
        gone = MagicMock(pid=4)
        gone.parent.side_effect = psutil.NoSuchProcess(4)
        child = MagicMock(pid=5)
        child.parent.return_value = MagicMock(pid=os.getpid())
        for process in (orphan, gone, child):
            assert runner._get_deployment_process_root(process, service_dir) is process

    def test_free_port_on_start_passes_when_port_is_free(
        self, runner: ConcreteDeploymentRunner
    ) -> None:
        """With no listener and nothing answering, the start goes ahead."""
        with (
            patch(
                "operate.services.deployment_runner.get_port_listener_pids",
                return_value=set(),
            ),
            patch(
                "operate.services.deployment_runner.is_port_in_use",
                return_value=False,
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
        ):
            runner._free_port(8080, starting=True)
        mock_kill.assert_not_called()

    def test_free_port_kills_leftover_tree_and_skips_vanished(
        self, runner: ConcreteDeploymentRunner, tmp_path: Path
    ) -> None:
        """A leftover's tree is killed; a holder that already exited is skipped."""
        service_dir = tmp_path / "services" / "sc-other"
        leftover = MagicMock(pid=20)
        leftover.name.return_value = "tendermint_bin"
        vanished = MagicMock(pid=21)
        vanished.name.side_effect = psutil.NoSuchProcess(21)
        with (
            patch(
                "operate.services.deployment_runner.is_port_in_use",
                return_value=False,
            ),
            patch(
                "operate.services.deployment_runner.get_port_listener_pids",
                return_value={20, 21},
            ),
            patch(
                "operate.services.deployment_runner.psutil.Process",
                side_effect=lambda pid: leftover if pid == 20 else vanished,
            ),
            patch.object(
                runner, "_get_deployment_service_dir", return_value=service_dir
            ),
            patch.object(
                runner,
                "_get_deployment_process_root",
                return_value=MagicMock(pid=19),
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
        ):
            runner._free_port(8080, starting=True)
        mock_kill.assert_called_once_with(19)

    def test_free_port_fails_start_on_uninspectable_holder(
        self, runner: ConcreteDeploymentRunner
    ) -> None:
        """A holder this user cannot see still fails the start."""
        with (
            patch(
                "operate.services.deployment_runner.is_port_in_use",
                return_value=True,
            ),
            patch(
                "operate.services.deployment_runner.get_port_listener_pids",
                return_value=set(),
            ),
            pytest.raises(PortInUseError, match="cannot inspect"),
        ):
            runner._free_port(8080, starting=True)

    def test_free_port_on_stop_ignores_uninspectable_holder(
        self, runner: ConcreteDeploymentRunner
    ) -> None:
        """Stopping never probes the port or fails, even when it stays taken."""
        runner.logger = MagicMock()
        with (
            patch("operate.services.deployment_runner.is_port_in_use") as mock_probe,
            patch(
                "operate.services.deployment_runner.get_port_listener_pids",
                return_value=set(),
            ),
        ):
            runner._free_port(8080, starting=False)
        mock_probe.assert_not_called()
        runner.logger.warning.assert_not_called()


# ---------------------------------------------------------------------------
# stop tests
# ---------------------------------------------------------------------------


class TestStop:
    """Tests for stop."""

    def test_stop_calls_stop_tendermint_when_is_aea(self, tmp_path: Path) -> None:
        """stop() calls _stop_tendermint when is_aea=True."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch.object(runner, "_stop_agent"),
            patch.object(runner, "_stop_tendermint") as mock_tm,
        ):
            runner.stop()
        mock_tm.assert_called_once()

    def test_stop_skips_tendermint_when_not_is_aea(self, tmp_path: Path) -> None:
        """stop() does not call _stop_tendermint when is_aea=False."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with (
            patch.object(runner, "_stop_agent"),
            patch.object(runner, "_stop_tendermint") as mock_tm,
        ):
            runner.stop()
        mock_tm.assert_not_called()


# ---------------------------------------------------------------------------
# _close_agent_log_file / _close_tm_log_file tests
# ---------------------------------------------------------------------------


class TestCloseLogFiles:
    """Tests for _close_agent_log_file and _close_tm_log_file."""

    def test_close_agent_log_file_noop_when_none(self, tmp_path: Path) -> None:
        """_close_agent_log_file does nothing when handle is None."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        assert runner._agent_log_file is None
        runner._close_agent_log_file()  # Should not raise
        assert runner._agent_log_file is None

    def test_close_agent_log_file_closes_and_clears(self, tmp_path: Path) -> None:
        """_close_agent_log_file closes the file handle and sets attribute to None."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_fh = MagicMock()
        runner._agent_log_file = mock_fh
        runner._close_agent_log_file()
        mock_fh.close.assert_called_once()
        assert runner._agent_log_file is None

    def test_close_tm_log_file_noop_when_none(self, tmp_path: Path) -> None:
        """_close_tm_log_file does nothing when handle is None."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        assert runner._tm_log_file is None
        runner._close_tm_log_file()  # Should not raise
        assert runner._tm_log_file is None

    def test_close_tm_log_file_closes_and_clears(self, tmp_path: Path) -> None:
        """_close_tm_log_file closes the file handle and sets attribute to None."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        mock_fh = MagicMock()
        runner._tm_log_file = mock_fh
        runner._close_tm_log_file()
        mock_fh.close.assert_called_once()
        assert runner._tm_log_file is None


# ---------------------------------------------------------------------------
# _stop_agent tests
# ---------------------------------------------------------------------------


class TestStopAgent:
    """Tests for _stop_agent."""

    def test_returns_early_if_pid_file_does_not_exist(self, tmp_path: Path) -> None:
        """_stop_agent returns without action when pid file is absent."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with patch("operate.services.deployment_runner.read_pid_file") as mock_read:
            runner._stop_agent()
        mock_read.assert_not_called()

    def test_kills_process_when_pid_file_exists(self, tmp_path: Path) -> None:
        """_stop_agent reads pid and calls kill_process."""
        pid_file = tmp_path / "agent.pid"
        pid_file.write_text("12345", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)

        with (
            patch(
                "operate.services.deployment_runner.read_pid_file", return_value=12345
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_agent()

        mock_kill.assert_called_once_with(12345)

    def test_file_not_found_with_dead_pid_skips_kill_and_cleans_up(
        self, tmp_path: Path
    ) -> None:
        """_stop_agent skips the kill but removes the file when the PID is gone."""
        pid_file = tmp_path / "agent.pid"
        pid_file.write_text("12345", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)

        with (
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=FileNotFoundError("not found"),
            ),
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=False,
            ),
            patch.object(ConcreteDeploymentRunner, "_free_port"),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file") as mock_remove,
        ):
            runner._stop_agent()

        mock_kill.assert_not_called()
        mock_remove.assert_called_once_with(pid_file, force=True)

    def test_stale_pid_with_dead_process_skips_kill(self, tmp_path: Path) -> None:
        """_stop_agent does not kill when the stale PID's process is dead."""
        pid_file = tmp_path / "agent.pid"
        pid_file.write_text("12345", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)

        with (
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=StalePIDFile("stale"),
            ),
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=False,
            ),
            patch.object(ConcreteDeploymentRunner, "_free_port"),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_agent()

        mock_kill.assert_not_called()

    def test_stale_pid_with_live_process_is_killed(self, tmp_path: Path) -> None:
        """_stop_agent still kills a live process flagged stale (e.g. name mismatch).

        Regression for the agent-not-starting deadlock: a live agent whose
        process name did not match the expected list was previously abandoned,
        leaving it holding the fixed port and blocking the next start.
        """
        pid_file = tmp_path / "agent.pid"
        pid_file.write_text("12345", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with (
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=StalePIDFile("name mismatch"),
            ),
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch.object(ConcreteDeploymentRunner, "_free_port"),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_agent()

        mock_kill.assert_called_once_with(12345)
        runner.logger.warning.assert_called()

    def test_stop_agent_reaps_fixed_port(self, tmp_path: Path) -> None:
        """_stop_agent reaps the fixed agent HTTP port as a backstop."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with patch.object(runner, "_free_port") as mock_free:
            runner._stop_agent()
        mock_free.assert_called_once_with(constants.AGENT_HTTP_PORT, starting=False)

    def test_pid_file_error_logged_and_file_removed(self, tmp_path: Path) -> None:
        """_stop_agent logs error and calls remove_pid_file when PIDFileError raised."""
        pid_file = tmp_path / "agent.pid"
        pid_file.write_text("12345", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with (
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=PIDFileError("bad pid"),
            ),
            patch("operate.services.deployment_runner.remove_pid_file") as mock_remove,
        ):
            runner._stop_agent()

        runner.logger.error.assert_called()
        mock_remove.assert_called_once_with(pid_file, force=True)

    def test_pid_file_error_with_live_process_is_killed(self, tmp_path: Path) -> None:
        """_stop_agent kills the recorded PID on PIDFileError when it is alive."""
        pid_file = tmp_path / "agent.pid"
        pid_file.write_text("12345", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with (
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=PIDFileError("bad pid"),
            ),
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch.object(ConcreteDeploymentRunner, "_free_port"),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_agent()

        mock_kill.assert_called_once_with(12345)


# ---------------------------------------------------------------------------
# _get_tm_exit_url test
# ---------------------------------------------------------------------------


class TestGetTmExitUrl:
    """Tests for _get_tm_exit_url (line 366-367)."""

    def test_returns_correct_url(self, tmp_path: Path) -> None:
        """_get_tm_exit_url returns TM_CONTROL_URL + /exit."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        url = runner._get_tm_exit_url()
        assert url == f"{runner.TM_CONTROL_URL}/exit"


# ---------------------------------------------------------------------------
# _stop_tendermint tests
# ---------------------------------------------------------------------------


class TestStopTendermint:
    """Tests for _stop_tendermint."""

    def test_requests_get_succeeds_and_no_pid_file(self, tmp_path: Path) -> None:
        """_stop_tendermint calls requests.get and returns if no pid file."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch("operate.services.deployment_runner.requests.get") as mock_get,
            patch("operate.services.deployment_runner.time.sleep"),
        ):
            runner._stop_tendermint()
        mock_get.assert_called_once()

    def test_connection_error_logged(self, tmp_path: Path) -> None:
        """_stop_tendermint logs debug when ConnectionError raised (already stopped)."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with patch(
            "operate.services.deployment_runner.requests.get",
            side_effect=__import__("requests").ConnectionError("no conn"),
        ):
            runner._stop_tendermint()

        runner.logger.debug.assert_called()

    def test_generic_exception_logged(self, tmp_path: Path) -> None:
        """_stop_tendermint logs exception for non-ConnectionError exceptions."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with patch(
            "operate.services.deployment_runner.requests.get",
            side_effect=RuntimeError("generic error"),
        ):
            runner._stop_tendermint()

        runner.logger.exception.assert_called()

    def test_pid_file_exists_kills_process(self, tmp_path: Path) -> None:
        """_stop_tendermint reads pid file and kills process."""
        pid_file = tmp_path / "tendermint.pid"
        pid_file.write_text("55555", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)

        with (
            patch("operate.services.deployment_runner.requests.get"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch(
                "operate.services.deployment_runner.read_pid_file", return_value=55555
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_tendermint()

        mock_kill.assert_called_once_with(55555)

    def test_stale_pid_with_live_process_is_killed(self, tmp_path: Path) -> None:
        """_stop_tendermint still kills a live process flagged stale."""
        pid_file = tmp_path / "tendermint.pid"
        pid_file.write_text("55555", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with (
            patch("operate.services.deployment_runner.requests.get"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=StalePIDFile("stale"),
            ),
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=True,
            ),
            patch.object(ConcreteDeploymentRunner, "_free_port"),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_tendermint()

        mock_kill.assert_called_once_with(55555)

    def test_pid_file_error_logs_and_removes(self, tmp_path: Path) -> None:
        """_stop_tendermint logs error and removes file on PIDFileError."""
        pid_file = tmp_path / "tendermint.pid"
        pid_file.write_text("55555", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with (
            patch("operate.services.deployment_runner.requests.get"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=PIDFileError("bad"),
            ),
            patch("operate.services.deployment_runner.remove_pid_file") as mock_remove,
        ):
            runner._stop_tendermint()

        runner.logger.error.assert_called()
        mock_remove.assert_called_once_with(pid_file, force=True)

    def test_file_not_found_with_dead_pid_skips_kill(self, tmp_path: Path) -> None:
        """_stop_tendermint skips the kill when the file is gone and PID is dead."""
        pid_file = tmp_path / "tendermint.pid"
        pid_file.write_text("55555", encoding="utf-8")
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)

        with (
            patch("operate.services.deployment_runner.requests.get"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch(
                "operate.services.deployment_runner.read_pid_file",
                side_effect=FileNotFoundError("gone"),
            ),
            patch(
                "operate.services.deployment_runner.psutil.pid_exists",
                return_value=False,
            ),
            patch.object(ConcreteDeploymentRunner, "_free_port"),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            patch("operate.services.deployment_runner.remove_pid_file"),
        ):
            runner._stop_tendermint()

        mock_kill.assert_not_called()

    def test_stop_tendermint_reaps_fixed_port(self, tmp_path: Path) -> None:
        """_stop_tendermint reaps the fixed tendermint control port as a backstop."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch("operate.services.deployment_runner.requests.get"),
            patch("operate.services.deployment_runner.time.sleep"),
            patch.object(runner, "_free_port") as mock_free,
        ):
            runner._stop_tendermint()
        mock_free.assert_called_once_with(constants.TENDERMINT_COM_PORT, starting=False)


# ---------------------------------------------------------------------------
# _resolve_agent_start_args tests
# ---------------------------------------------------------------------------


class TestResolveAgentStartArgs:
    """Tests for _resolve_agent_start_args."""

    def test_is_aea_true_includes_run_args(self, tmp_path: Path) -> None:
        """The aea path keeps '-s run --password' argv and never probes."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=True)
        with patch.object(
            runner, "_agent_runner_supports_password_stdin"
        ) as mock_probe:
            args, use_stdin = runner._resolve_agent_start_args(
                key_secret="pw"  # nosec B106
            )
        mock_probe.assert_not_called()
        assert args == ["/fake/agent_runner", "-s", "run", "--password", "pw"]
        assert use_stdin is False

    def test_is_aea_false_legacy_binary_keeps_argv(self, tmp_path: Path) -> None:
        """A legacy binary without stdin support keeps the argv password."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch.object(
            runner, "_agent_runner_supports_password_stdin", return_value=False
        ) as mock_probe:
            args, use_stdin = runner._resolve_agent_start_args(
                key_secret="pw"  # nosec B106
            )
        mock_probe.assert_called_once_with(binary="/fake/agent_runner")
        assert args == ["/fake/agent_runner", "--password", "pw"]
        assert use_stdin is False

    def test_is_aea_false_with_stdin_support_omits_key_secret(
        self, tmp_path: Path
    ) -> None:
        """A stdin-capable binary gets --password-stdin and no key secret on argv."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch.object(
            runner, "_agent_runner_supports_password_stdin", return_value=True
        ):
            args, use_stdin = runner._resolve_agent_start_args(
                key_secret="pw"  # nosec B106
            )
        assert args == ["/fake/agent_runner", PASSWORD_STDIN_ARG]
        assert use_stdin is True
        assert "pw" not in args  # nosec B105

    def test_key_secret_equal_to_flag_does_not_flip_mode(self, tmp_path: Path) -> None:
        """A key secret equal to the flag string never enables stdin mode."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch.object(
            runner, "_agent_runner_supports_password_stdin", return_value=False
        ):
            args, use_stdin = runner._resolve_agent_start_args(
                key_secret=PASSWORD_STDIN_ARG  # nosec B106
            )
        assert args == ["/fake/agent_runner", "--password", PASSWORD_STDIN_ARG]
        assert use_stdin is False


# ---------------------------------------------------------------------------
# _agent_runner_supports_password_stdin tests
# ---------------------------------------------------------------------------


class TestPasswordStdinProbe:
    """Tests for _agent_runner_supports_password_stdin."""

    def test_supported_when_help_mentions_flag(self, tmp_path: Path) -> None:
        """Probe returns True when --help output advertises --password-stdin."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        completed = subprocess.CompletedProcess(
            args=["/fake/agent_runner", "--help"],
            returncode=0,
            stdout=f"Usage: agent [OPTIONS]\n  {PASSWORD_STDIN_ARG}  read pw\n".encode(),
        )
        with patch(
            "operate.services.deployment_runner.subprocess.run",
            return_value=completed,
        ) as mock_run:
            assert (
                runner._agent_runner_supports_password_stdin(
                    binary="/fake/agent_runner"
                )
                is True
            )
        assert mock_run.call_args.args[0] == ["/fake/agent_runner", "--help"]
        # A dropped timeout would hang every agent start on a hung binary, and
        # an inherited stdin handle breaks the probe on console-less Windows.
        assert (
            mock_run.call_args.kwargs["timeout"]
            == BaseDeploymentRunner.PASSWORD_STDIN_PROBE_TIMEOUT
        )
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL

    def test_supported_despite_non_utf8_bytes_in_help(self, tmp_path: Path) -> None:
        """Non-UTF-8 bytes in --help output do not break flag detection."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        completed = subprocess.CompletedProcess(
            args=["/fake/agent_runner", "--help"],
            returncode=0,
            stdout=b"\xff\xfe garbage \xff " + PASSWORD_STDIN_ARG.encode() + b"\n",
        )
        with patch(
            "operate.services.deployment_runner.subprocess.run",
            return_value=completed,
        ):
            assert (
                runner._agent_runner_supports_password_stdin(
                    binary="/fake/agent_runner"
                )
                is True
            )

    def test_unsupported_when_help_lacks_flag(self, tmp_path: Path) -> None:
        """Probe returns False when --help output has no --password-stdin."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        completed = subprocess.CompletedProcess(
            args=["/fake/agent_runner", "--help"],
            returncode=0,
            stdout=b"Usage: agent [OPTIONS]\n  --password TEXT\n",
        )
        with patch(
            "operate.services.deployment_runner.subprocess.run",
            return_value=completed,
        ):
            assert (
                runner._agent_runner_supports_password_stdin(
                    binary="/fake/agent_runner"
                )
                is False
            )

    def test_crashing_binary_logs_warning_and_falls_back(self, tmp_path: Path) -> None:
        """A --help that crashes is logged at WARNING, distinct from 'unsupported'."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        completed = subprocess.CompletedProcess(
            args=["/fake/agent_runner", "--help"],
            returncode=127,
            stdout=b"error while loading shared libraries",
        )
        with (
            patch(
                "operate.services.deployment_runner.subprocess.run",
                return_value=completed,
            ),
            patch.object(runner.logger, "warning") as mock_warning,
        ):
            assert (
                runner._agent_runner_supports_password_stdin(
                    binary="/fake/agent_runner"
                )
                is False
            )
        crash_warnings = [
            call for call in mock_warning.call_args_list if "127" in call.args[0]
        ]
        assert len(crash_warnings) == 1

    @pytest.mark.parametrize(
        "side_effect",
        [
            OSError("no such file"),
            subprocess.TimeoutExpired(cmd="agent --help", timeout=15),
        ],
        ids=["oserror", "timeout"],
    )
    def test_probe_failure_raises(self, tmp_path: Path, side_effect: Exception) -> None:
        """A probe that cannot launch or times out raises; the start must not guess argv."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch(
            "operate.services.deployment_runner.subprocess.run",
            side_effect=side_effect,
        ):
            with pytest.raises(AgentRunnerProbeError):
                runner._agent_runner_supports_password_stdin(
                    binary="/fake/agent_runner"
                )

    @pytest.mark.usefixtures("fresh_redaction_registry")
    def test_probe_failure_keeps_its_error(self, tmp_path: Path) -> None:
        """The error text does not follow `password:`, so redaction keeps it readable."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch(
            "operate.services.deployment_runner.subprocess.run",
            side_effect=OSError("no such file"),
        ):
            with pytest.raises(AgentRunnerProbeError) as error:
                runner._agent_runner_supports_password_stdin(
                    binary="/fake/agent_runner"
                )
        message = str(error.value)
        assert "no such file" in message
        assert redact(message) == message


# ---------------------------------------------------------------------------
# password_stdin declared by the release, and the stored probe result
# ---------------------------------------------------------------------------


class _Popen:
    """Records what the agent process was started with."""

    def __init__(self) -> None:
        self.argv: List[str] = []
        self.stdin = b""

    def __call__(self, args: List[str], **_: Any) -> MagicMock:
        self.argv = list(args)
        process = MagicMock(pid=4242)
        process.stdin.write.side_effect = self._write
        return process

    def _write(self, data: bytes) -> None:
        self.stdin += data


class TestDeclaredAndStoredPasswordStdin:
    """The start of a non-AEA runner without a cold --help launch where it can."""

    KEY_SECRET = "a1b2c3d4" * 8  # nosec B105

    @staticmethod
    def _binary(tmp_path: Path, sha256: str = "sha256:v1") -> Path:
        binary = tmp_path / "agent_runner"
        binary.write_bytes(b"binary")
        (tmp_path / "agent_runner.sha256").write_text(
            json.dumps({"release": "v1", "sha256": sha256})
        )
        return binary

    @staticmethod
    def _help(stdin_supported: bool = True) -> subprocess.CompletedProcess:
        flag = f"  {PASSWORD_STDIN_ARG}\n" if stdin_supported else ""
        return subprocess.CompletedProcess(
            args=["agent_runner", "--help"],
            returncode=0,
            stdout=f"Usage: agent [OPTIONS]\n{flag}".encode(),
        )

    def _start(
        self,
        tmp_path: Path,
        binary: Path,
        password_stdin: Optional[bool] = None,
        help_result: Any = None,
        popen: Optional[_Popen] = None,
    ) -> Tuple[_Popen, MagicMock]:
        """Start the agent process of a fresh runner, as after a Pearl restart."""
        work_dir = tmp_path / "service" / "deployment"
        (work_dir / "agent").mkdir(parents=True, exist_ok=True)
        (work_dir / "agent.json").write_text("{}", encoding="utf-8")
        runner = HostPythonHostDeploymentRunner(
            work_dir, is_aea=False, password_stdin=password_stdin
        )
        popen = popen or _Popen()
        with (
            patch(
                "operate.services.deployment_runner.get_agent_runner_path",
                return_value=binary,
            ),
            patch(
                "operate.services.deployment_runner.subprocess.run",
                side_effect=[help_result if help_result is not None else self._help()],
            ) as run,
            patch("operate.services.deployment_runner.subprocess.Popen", popen),
            patch("operate.services.deployment_runner.write_pid_file"),
            patch.object(runner, "_open_agent_runner_log_file"),
        ):
            runner._start_agent(key_secret=self.KEY_SECRET)
        return popen, run

    def test_start_password_stdin_declared_launches_no_help(
        self, tmp_path: Path
    ) -> None:
        """Declared true: --password-stdin, the secret on stdin, no --help launch."""
        popen, run = self._start(tmp_path, self._binary(tmp_path), password_stdin=True)
        run.assert_not_called()
        assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        assert popen.stdin == f"{self.KEY_SECRET}\n".encode()
        assert self.KEY_SECRET not in popen.argv

    def test_start_password_stdin_false_uses_argv_without_probe(
        self, tmp_path: Path
    ) -> None:
        """Declared false: argv password, as for a runner known to lack stdin, no --help."""
        popen, run = self._start(tmp_path, self._binary(tmp_path), password_stdin=False)
        run.assert_not_called()
        assert popen.argv[1:] == ["--password", self.KEY_SECRET]

    @pytest.mark.parametrize(
        "error",
        [
            subprocess.TimeoutExpired(cmd="agent_runner --help", timeout=60),
            OSError("exec format error"),
        ],
        ids=["timeout", "oserror"],
    )
    def test_start_probe_timeout_never_uses_argv(
        self, tmp_path: Path, error: Exception
    ) -> None:
        """Field missing and the probe fails: the start raises, no process, nothing stored."""
        binary = self._binary(tmp_path)
        popen = _Popen()
        with pytest.raises(AgentRunnerProbeError):
            self._start(tmp_path, binary, help_result=error, popen=popen)
        assert popen.argv == []
        assert not AgentAssetManager.capabilities_path(binary).exists()

    @pytest.mark.parametrize("stdin_supported", [True, False])
    def test_start_probe_result_stored_and_reused(
        self, tmp_path: Path, stdin_supported: bool
    ) -> None:
        """Field missing: one probe, stored with the sha256; the next start launches no --help."""
        binary = self._binary(tmp_path)
        _, run = self._start(tmp_path, binary, help_result=self._help(stdin_supported))
        assert run.call_count == 1
        stored = json.loads(AgentAssetManager.capabilities_path(binary).read_text())
        assert stored == {"sha256": "sha256:v1", "password_stdin": stdin_supported}

        popen, run = self._start(tmp_path, binary, help_result=RuntimeError("probed"))
        run.assert_not_called()
        if stdin_supported:
            assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        else:
            assert popen.argv[1:] == ["--password", self.KEY_SECRET]

    def test_start_stale_stored_probe_ignored(self, tmp_path: Path) -> None:
        """A stored result for another sha256 (an earlier runner) is ignored and replaced."""
        binary = self._binary(tmp_path, "sha256:v2")
        AgentAssetManager.capabilities_path(binary).write_text(
            json.dumps({"sha256": "sha256:v1", "password_stdin": False})  # nosec B105
        )
        popen, run = self._start(tmp_path, binary, help_result=self._help(True))
        assert run.call_count == 1
        assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        stored = json.loads(AgentAssetManager.capabilities_path(binary).read_text())
        assert stored == {"sha256": "sha256:v2", "password_stdin": True}  # nosec B105

    @pytest.mark.parametrize(
        "content",
        ["not json", "[]", '{"sha256": "sha256:v1", "password_stdin": "yes"}'],
    )
    def test_unusable_stored_probe_is_probed_again(
        self, tmp_path: Path, content: str
    ) -> None:
        """A stored file that is not the contract's is ignored."""
        binary = self._binary(tmp_path)
        AgentAssetManager.capabilities_path(binary).write_text(content)
        _, run = self._start(tmp_path, binary)
        assert run.call_count == 1

    def test_unreadable_stored_probe_is_logged(self, tmp_path: Path) -> None:
        """A corrupt stored file is logged, so a probe on every start is visible."""
        binary = self._binary(tmp_path)
        AgentAssetManager.capabilities_path(binary).write_text("not json")
        with patch("operate.services.deployment_runner.logger.warning") as warning:
            self._start(tmp_path, binary)
        assert any(
            "Could not read the stored" in call.args[0]
            for call in warning.call_args_list
        )

    def test_missing_stored_probe_is_not_logged(self, tmp_path: Path) -> None:
        """The first start of a runner has nothing stored, which is not a problem."""
        binary = self._binary(tmp_path)
        with patch("operate.services.deployment_runner.logger.warning") as warning:
            self._start(tmp_path, binary)
        warning.assert_not_called()

    def test_unhashable_runner_is_logged(self, tmp_path: Path) -> None:
        """A runner that can't be hashed is logged, so a probe on every start is visible."""
        binary = self._binary(tmp_path)
        with (
            patch.object(
                AgentAssetManager, "get_asset_sha256", side_effect=OSError("locked")
            ),
            patch.object(BaseDeploymentRunner.logger, "warning") as warning,
        ):
            popen, _ = self._start(tmp_path, binary)
        assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        assert "Could not hash" in warning.call_args.args[0]
        assert not AgentAssetManager.capabilities_path(binary).exists()

    def test_windows_runner_takes_the_declared_value(self, tmp_path: Path) -> None:
        """The Windows runner passes `password_stdin` on, so it launches no --help."""
        with patch.object(
            PyInstallerHostDeploymentRunnerWindows, "set_windows_object_job"
        ):
            runner = PyInstallerHostDeploymentRunnerWindows(
                tmp_path, is_aea=False, password_stdin=True
            )
        with patch("operate.services.deployment_runner.subprocess.run") as run:
            assert runner._agent_runner_supports_password_stdin(binary="runner.exe")
        run.assert_not_called()

    def test_start_probe_store_write_failure_does_not_fail_start(
        self, tmp_path: Path
    ) -> None:
        """A store that can't be written is logged; the start goes on with the probed value."""
        binary = self._binary(tmp_path)
        AgentAssetManager.capabilities_path(binary).mkdir()  # unwritable as a file
        with patch("operate.services.deployment_runner.logger.warning") as warning:
            popen, _ = self._start(tmp_path, binary)
        assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        assert "Could not store" in warning.call_args.args[0]

    @pytest.mark.parametrize("declared", [True, False])
    def test_declared_value_wins_over_a_stored_probe(
        self, tmp_path: Path, declared: bool
    ) -> None:
        """What the release declares decides, whatever an earlier probe stored."""
        binary = self._binary(tmp_path)
        AgentAssetManager.capabilities_path(binary).write_text(
            json.dumps({"sha256": "sha256:v1", "password_stdin": not declared})
        )
        popen, run = self._start(tmp_path, binary, password_stdin=declared)
        run.assert_not_called()
        if declared:
            assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        else:
            assert popen.argv[1:] == ["--password", self.KEY_SECRET]

    def test_help_listing_the_flag_is_stored_despite_its_exit_code(
        self, tmp_path: Path
    ) -> None:
        """A --help that lists the flag but exits non-zero is stored as supported."""
        binary = self._binary(tmp_path)
        listed = subprocess.CompletedProcess(
            args=[], returncode=2, stdout=f"  {PASSWORD_STDIN_ARG}\n".encode()
        )
        popen, _ = self._start(tmp_path, binary, help_result=listed)
        assert popen.argv[1:] == [PASSWORD_STDIN_ARG]
        stored = json.loads(AgentAssetManager.capabilities_path(binary).read_text())
        assert stored == {"sha256": "sha256:v1", "password_stdin": True}  # nosec B105

    def test_probe_failure_is_not_retried(self, tmp_path: Path) -> None:
        """The start fails at once with the probe's error, not after more cold launches."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        with patch.object(
            runner, "_start", side_effect=AgentRunnerProbeError("timed out")
        ) as start:
            with pytest.raises(AgentRunnerProbeError):
                runner.start(key_secret=self.KEY_SECRET)
        start.assert_called_once()

    def test_crashing_help_is_not_stored(self, tmp_path: Path) -> None:
        """A --help that crashes says nothing lasting about the binary."""
        binary = self._binary(tmp_path)
        crashed = subprocess.CompletedProcess(args=[], returncode=1, stdout=b"crash")
        popen, _ = self._start(tmp_path, binary, help_result=crashed)
        assert popen.argv[1:] == ["--password", self.KEY_SECRET]
        assert not AgentAssetManager.capabilities_path(binary).exists()

    def test_deployment_manager_passes_the_declared_value(self, tmp_path: Path) -> None:
        """The runner a deployment starts with gets the release's password_stdin."""
        manager = DeploymentManager()
        with (
            patch.object(manager, "check_ipfs_connection_works"),
            patch.object(manager, "_deployment_runner_class") as runner_class,
        ):
            manager.run_deployment(
                build_dir=tmp_path,
                key_secret=self.KEY_SECRET,
                is_aea=False,
                password_stdin=True,
            )
        runner_class.assert_called_once_with(
            tmp_path, is_aea=False, password_stdin=True
        )


# ---------------------------------------------------------------------------
# _write_key_secret_to_stdin tests
# ---------------------------------------------------------------------------


class TestWriteKeySecretToStdin:
    """Tests for _write_key_secret_to_stdin."""

    def test_writes_key_secret_line_and_closes_pipe(self, tmp_path: Path) -> None:
        """The key secret plus a newline is written as bytes, then the pipe is closed."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        runner._write_key_secret_to_stdin(
            process=process, key_secret="key-secret"
        )  # nosec B106
        process.stdin.write.assert_called_once_with(b"key-secret\n")
        process.stdin.flush.assert_called_once()
        process.stdin.close.assert_called_once()

    def test_noop_when_stdin_not_piped(self, tmp_path: Path) -> None:
        """Nothing happens when the process has no stdin pipe."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        process.stdin = None
        runner._write_key_secret_to_stdin(
            process=process, key_secret="key-secret"
        )  # nosec B106

    def test_broken_pipe_raises_start_failure_and_closes_pipe(
        self, tmp_path: Path
    ) -> None:
        """A child dying before reading raises RuntimeError; pipe still closed."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        process.stdin.write.side_effect = BrokenPipeError("child exited")
        process.poll.return_value = 1
        with pytest.raises(RuntimeError, match="did not accept the key secret"):
            runner._write_key_secret_to_stdin(
                process=process, key_secret="key-secret"  # nosec B106
            )
        process.stdin.close.assert_called_once()

    def test_close_error_is_logged_not_raised(self, tmp_path: Path) -> None:
        """An error while closing the pipe is logged at DEBUG, not propagated."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        process.stdin.close.side_effect = OSError("close failed")
        with patch.object(runner.logger, "debug") as mock_debug:
            runner._write_key_secret_to_stdin(
                process=process, key_secret="key-secret"  # nosec B106
            )
        process.stdin.write.assert_called_once_with(b"key-secret\n")
        mock_debug.assert_called_once()

    def test_embedded_newline_key_secret_delivered_verbatim(
        self, tmp_path: Path
    ) -> None:
        """An embedded newline reaches the pipe untouched, followed by one newline, and the pipe is closed."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        runner._write_key_secret_to_stdin(
            process=process, key_secret="line1\nline2"  # nosec B106
        )
        process.stdin.write.assert_called_once_with(b"line1\nline2\n")
        process.stdin.close.assert_called_once()


# ---------------------------------------------------------------------------
# _deliver_key_secret_or_kill tests
# ---------------------------------------------------------------------------


class TestDeliverKeySecretOrKill:
    """Tests for _deliver_key_secret_or_kill."""

    def test_success_delegates_to_writer(self, tmp_path: Path) -> None:
        """The happy path just writes; nothing is killed."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        with (
            patch.object(runner, "_write_key_secret_to_stdin") as mock_write,
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
        ):
            runner._deliver_key_secret_or_kill(
                process=process, key_secret="key-secret"  # nosec B106
            )
        mock_write.assert_called_once_with(
            process=process, key_secret="key-secret"
        )  # nosec B106
        mock_kill.assert_not_called()

    def test_delivery_failure_kills_child_and_reraises(self, tmp_path: Path) -> None:
        """A failed write reaps the unrecorded child before propagating."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        process.pid = 4242
        with (
            patch.object(
                runner,
                "_write_key_secret_to_stdin",
                side_effect=RuntimeError("delivery failed"),
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            pytest.raises(RuntimeError, match="delivery failed"),
        ):
            runner._deliver_key_secret_or_kill(
                process=process, key_secret="key-secret"  # nosec B106
            )
        mock_kill.assert_called_once_with(4242)

    def test_kill_failure_does_not_mask_delivery_error(self, tmp_path: Path) -> None:
        """A failing kill is suppressed; the original error still propagates."""
        runner = ConcreteDeploymentRunner(tmp_path, is_aea=False)
        process = MagicMock()
        process.pid = 4242
        with (
            patch.object(
                runner,
                "_write_key_secret_to_stdin",
                side_effect=RuntimeError("delivery failed"),
            ),
            patch(
                "operate.services.deployment_runner.kill_process",
                side_effect=OSError("kill failed"),
            ),
            pytest.raises(RuntimeError, match="delivery failed"),
        ):
            runner._deliver_key_secret_or_kill(
                process=process, key_secret="key-secret"  # nosec B106
            )


# ---------------------------------------------------------------------------
# PyInstallerHostDeploymentRunner._agent_runner_bin / _tendermint_bin
# ---------------------------------------------------------------------------


class TestPyInstallerBinProperties:
    """Tests for PyInstallerHostDeploymentRunner properties."""

    def test_agent_runner_bin_calls_get_agent_runner_path(self, tmp_path: Path) -> None:
        """_agent_runner_bin uses get_agent_runner_path with service dir."""
        build_dir = tmp_path / "service" / "build"
        build_dir.mkdir(parents=True)
        runner = PyInstallerHostDeploymentRunnerMac(build_dir, is_aea=True)
        with patch(
            "operate.services.deployment_runner.get_agent_runner_path",
            return_value=Path("/fake/path/agent_runner"),
        ) as mock_path:
            result = runner._agent_runner_bin

        mock_path.assert_called_once_with(service_dir=tmp_path / "service")
        assert result == str(Path("/fake/path/agent_runner"))

    def test_tendermint_bin_ends_with_tendermint_bin(self, tmp_path: Path) -> None:
        """_tendermint_bin ends with 'tendermint_bin'."""
        runner = PyInstallerHostDeploymentRunnerMac(tmp_path, is_aea=True)
        result = runner._tendermint_bin
        assert result.endswith("tendermint_bin")


# ---------------------------------------------------------------------------
# PyInstallerHostDeploymentRunner._start_agent tests
# ---------------------------------------------------------------------------


class TestPyInstallerStartAgent:
    """Tests for PyInstallerHostDeploymentRunner._start_agent."""

    def _make_work_dir(self, tmp_path: Path) -> Path:
        """Create work dir with agent.json."""
        env = {"SOME_VAR": "value"}
        (tmp_path / "agent.json").write_text(json.dumps(env), encoding="utf-8")
        return tmp_path

    def test_start_agent_writes_pid_file_on_success(self, tmp_path: Path) -> None:
        """_start_agent writes PID file when process starts successfully."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 42

        with (
            patch.object(runner, "_start_agent_process", return_value=mock_process),
            patch("operate.services.deployment_runner.write_pid_file") as mock_write,
        ):
            runner._start_agent(key_secret="pw")  # nosec B106

        mock_write.assert_called_once()

    def test_start_agent_propagates_runtime_ca_bundle(self, tmp_path: Path) -> None:
        """_start_agent passes the resolved CA bundle to spawned agent processes."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 42

        with (
            patch.object(
                runner, "_start_agent_process", return_value=mock_process
            ) as mock_start,
            patch("operate.services.deployment_runner.write_pid_file"),
            patch.dict(os.environ, {}, clear=True),
            patch(
                "operate.services.deployment_runner.get_runtime_ca_bundle_env",
                return_value={
                    "REQUESTS_CA_BUNDLE": "/tmp/cacert.pem",  # nosec B108
                    "SSL_CERT_FILE": "/tmp/cacert.pem",  # nosec B108
                },
            ),
        ):
            runner._start_agent(key_secret="pw")  # nosec B106

        env = mock_start.call_args.kwargs["env"]
        assert env["REQUESTS_CA_BUNDLE"] == "/tmp/cacert.pem"  # nosec B108
        assert env["SSL_CERT_FILE"] == "/tmp/cacert.pem"  # nosec B108


class TestInjectRuntimeCABundle:
    """Tests for BaseDeploymentRunner._inject_runtime_ca_bundle."""

    def _make_work_dir(self, tmp_path: Path) -> Path:
        """Create work dir with agent.json."""
        env = {"SOME_VAR": "value"}
        (tmp_path / "agent.json").write_text(json.dumps(env), encoding="utf-8")
        return tmp_path

    def test_windows_without_runtime_bundle_removes_unusable_ca_paths(self) -> None:
        """When no runtime bundle is resolved, Windows drops unusable CA path env vars."""
        env = {
            "REQUESTS_CA_BUNDLE": "/tmp/_MEI123/cacert.pem",  # nosec B108
            "SSL_CERT_FILE": "/tmp/_MEI123/cacert.pem",  # nosec B108
            "UNCHANGED": "value",
        }

        with (
            patch(
                "operate.services.deployment_runner.get_runtime_ca_bundle_env",
                return_value={},
            ),
            patch(
                "operate.services.deployment_runner.platform.system",
                return_value="Windows",
            ),
            patch(
                "operate.services.deployment_runner._is_usable_ca_bundle_path",
                return_value=False,
            ),
        ):
            updated = BaseDeploymentRunner._inject_runtime_ca_bundle(env)

        assert "REQUESTS_CA_BUNDLE" not in updated
        assert "SSL_CERT_FILE" not in updated
        assert updated["UNCHANGED"] == "value"

    def test_windows_without_runtime_bundle_keeps_usable_ca_paths(self) -> None:
        """When no runtime bundle is resolved, Windows keeps usable CA path env vars."""
        env = {
            "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
            "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        }

        with (
            patch(
                "operate.services.deployment_runner.get_runtime_ca_bundle_env",
                return_value={},
            ),
            patch(
                "operate.services.deployment_runner.platform.system",
                return_value="Windows",
            ),
            patch(
                "operate.services.deployment_runner._is_usable_ca_bundle_path",
                return_value=True,
            ),
        ):
            updated = BaseDeploymentRunner._inject_runtime_ca_bundle(env)

        assert updated["REQUESTS_CA_BUNDLE"] == "/etc/ssl/certs/ca-certificates.crt"
        assert updated["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"

    def test_start_agent_kills_process_on_pid_file_error(self, tmp_path: Path) -> None:
        """_start_agent kills process and re-raises on PIDFileError."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 42

        with (
            patch.object(runner, "_start_agent_process", return_value=mock_process),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            pytest.raises(PIDFileError),
        ):
            runner._start_agent(key_secret="pw")  # nosec B106

        mock_kill.assert_called_once_with(42)

    def test_start_agent_kill_exception_swallowed_pid_error_propagates(
        self, tmp_path: Path
    ) -> None:
        """_start_agent swallows kill exception; original PIDFileError propagates."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 42

        with (
            patch.object(runner, "_start_agent_process", return_value=mock_process),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch(
                "operate.services.deployment_runner.kill_process",
                side_effect=OSError("kill failed"),
            ),
            pytest.raises(PIDFileError),
        ):
            runner._start_agent(key_secret="pw")  # nosec B106


# ---------------------------------------------------------------------------
# PyInstallerHostDeploymentRunner._start_tendermint tests
# ---------------------------------------------------------------------------


class TestPyInstallerStartTendermint:
    """Tests for PyInstallerHostDeploymentRunner._start_tendermint."""

    def _make_work_dir(self, tmp_path: Path) -> Path:
        """Create work dir with tendermint.json."""
        env = {"SOME_TM_VAR": "value"}
        (tmp_path / "tendermint.json").write_text(json.dumps(env), encoding="utf-8")
        return tmp_path

    def test_start_tendermint_writes_pid_file_on_success(self, tmp_path: Path) -> None:
        """_start_tendermint writes PID file when process starts successfully."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 99

        with (
            patch.object(
                runner, "_start_tendermint_process", return_value=mock_process
            ),
            patch("operate.services.deployment_runner.write_pid_file") as mock_write,
        ):
            runner._start_tendermint()

        mock_write.assert_called_once()

    def test_start_tendermint_kills_process_on_pid_file_error(
        self, tmp_path: Path
    ) -> None:
        """_start_tendermint kills process and re-raises on PIDFileError."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 99

        with (
            patch.object(
                runner, "_start_tendermint_process", return_value=mock_process
            ),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            pytest.raises(PIDFileError),
        ):
            runner._start_tendermint()

        mock_kill.assert_called_once_with(99)

    def test_start_tendermint_kill_exception_swallowed_pid_error_propagates(
        self, tmp_path: Path
    ) -> None:
        """_start_tendermint swallows kill exception; original PIDFileError propagates."""
        work_dir = self._make_work_dir(tmp_path)
        runner = PyInstallerHostDeploymentRunnerMac(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 99

        with (
            patch.object(
                runner, "_start_tendermint_process", return_value=mock_process
            ),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch(
                "operate.services.deployment_runner.kill_process",
                side_effect=OSError("kill failed"),
            ),
            pytest.raises(PIDFileError),
        ):
            runner._start_tendermint()


# ---------------------------------------------------------------------------
# PyInstallerHostDeploymentRunnerMac._start_agent_process / _start_tendermint_process
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="PyInstallerHostDeploymentRunnerMac uses os.setpgrp which is Unix-only",
)
class TestPyInstallerMacStartProcessMethods:
    """Tests for Mac-specific process start methods."""

    def test_start_agent_process_returns_popen(self, tmp_path: Path) -> None:
        """_start_agent_process returns a subprocess.Popen object."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        (build_dir / "agent").mkdir()
        runner = PyInstallerHostDeploymentRunnerMac(build_dir, is_aea=True)

        mock_popen = MagicMock(spec=subprocess.Popen)
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_agent_runner_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_popen,
            ) as mock_popen_cls,
            patch.object(
                runner,
                "_resolve_agent_start_args",
                return_value=(
                    ["/fake/runner", "--password", "pw"],
                    False,
                ),  # nosec B106
            ),
        ):
            result = runner._start_agent_process(
                env={"VAR": "val"},
                working_dir=build_dir,
                key_secret="pw",  # nosec B106
            )

        assert result is mock_popen
        mock_popen_cls.assert_called_once()
        assert mock_popen_cls.call_args.kwargs["stdin"] is None

    def test_start_agent_process_pipes_password_via_stdin(self, tmp_path: Path) -> None:
        """With a stdin-capable binary the password goes down a stdin pipe."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        (build_dir / "agent").mkdir()
        runner = PyInstallerHostDeploymentRunnerMac(build_dir, is_aea=False)

        mock_popen = MagicMock(spec=subprocess.Popen)
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_agent_runner_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_popen,
            ) as mock_popen_cls,
            patch.object(
                runner,
                "_resolve_agent_start_args",
                return_value=(["/fake/runner", PASSWORD_STDIN_ARG], True),
            ),
            patch.object(runner, "_write_key_secret_to_stdin") as mock_write,
        ):
            result = runner._start_agent_process(
                env={"VAR": "val"},
                working_dir=build_dir,
                key_secret="pw",  # nosec B106
            )

        assert result is mock_popen
        assert mock_popen_cls.call_args.kwargs["stdin"] is subprocess.PIPE
        assert "pw" not in mock_popen_cls.call_args.kwargs["args"]  # nosec B105
        mock_write.assert_called_once_with(
            process=mock_popen, key_secret="pw"
        )  # nosec B106

    def test_start_tendermint_process_returns_popen(self, tmp_path: Path) -> None:
        """_start_tendermint_process returns a subprocess.Popen object."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        runner = PyInstallerHostDeploymentRunnerMac(build_dir, is_aea=True)

        mock_popen = MagicMock(spec=subprocess.Popen)
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_tendermint_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_popen,
            ) as mock_popen_cls,
            patch.object(
                type(runner),
                "_tendermint_bin",
                new_callable=PropertyMock,
                return_value="/fake/tm",
            ),
        ):
            result = runner._start_tendermint_process(
                env={"VAR": "val"}, working_dir=build_dir
            )

        assert result is mock_popen
        mock_popen_cls.assert_called_once()


# ---------------------------------------------------------------------------
# PyInstallerHostDeploymentRunnerLinux
# ---------------------------------------------------------------------------


class TestPyInstallerLinux:
    """Tests for PyInstallerHostDeploymentRunnerLinux (inherits from Mac)."""

    def test_linux_runner_is_mac_subclass(self) -> None:
        """Test that Linux runner is a subclass of Mac runner."""
        assert issubclass(
            PyInstallerHostDeploymentRunnerLinux, PyInstallerHostDeploymentRunnerMac
        )

    def test_linux_runner_can_be_instantiated(self, tmp_path: Path) -> None:
        """Test that Linux runner can be instantiated."""
        runner = PyInstallerHostDeploymentRunnerLinux(tmp_path, is_aea=False)
        assert runner._is_aea is False


# ---------------------------------------------------------------------------
# HostPythonHostDeploymentRunner._agent_runner_bin
# ---------------------------------------------------------------------------


class TestHostPythonAgentRunnerBin:
    """Tests for HostPythonHostDeploymentRunner._agent_runner_bin."""

    def test_is_aea_true_returns_venv_aea_path(self, tmp_path: Path) -> None:
        """When is_aea=True, _agent_runner_bin returns venv/bin/aea path."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=True)
        result = runner._agent_runner_bin
        assert result == str(tmp_path / "venv" / "bin" / "aea")

    def test_is_aea_false_uses_get_agent_runner_path(self, tmp_path: Path) -> None:
        """When is_aea=False, _agent_runner_bin uses get_agent_runner_path."""
        build_dir = tmp_path / "service" / "build"
        build_dir.mkdir(parents=True)
        runner = HostPythonHostDeploymentRunner(build_dir, is_aea=False)

        with patch(
            "operate.services.deployment_runner.get_agent_runner_path",
            return_value=Path("/fake/agent_runner"),
        ) as mock_path:
            result = runner._agent_runner_bin

        mock_path.assert_called_once_with(service_dir=tmp_path / "service")
        assert result == str(Path("/fake/agent_runner"))


# ---------------------------------------------------------------------------
# HostPythonHostDeploymentRunner._start_agent tests
# ---------------------------------------------------------------------------


class TestHostPythonStartAgent:
    """Tests for HostPythonHostDeploymentRunner._start_agent."""

    def _make_work_dir(self, tmp_path: Path) -> Path:
        """Create work dir with agent.json."""
        env = {"SOME_VAR": "value"}
        (tmp_path / "agent.json").write_text(json.dumps(env), encoding="utf-8")
        (tmp_path / "agent").mkdir()
        return tmp_path

    def test_start_agent_writes_pid_file_on_success(self, tmp_path: Path) -> None:
        """_start_agent writes PID file when process starts successfully."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        work_dir = self._make_work_dir(build_dir)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=False)

        mock_process = MagicMock()
        mock_process.pid = 77
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_agent_runner_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ),
            patch.object(
                runner,
                "_resolve_agent_start_args",
                return_value=(
                    ["/fake/runner", "--password", "pw"],
                    False,
                ),  # nosec B106
            ),
            patch("operate.services.deployment_runner.write_pid_file") as mock_write,
        ):
            runner._start_agent(key_secret="pw")  # nosec B106

        mock_write.assert_called_once()

    @pytest.mark.parametrize(
        ("start_args", "use_stdin", "expected_stdin"),
        [
            (["/fake/runner", PASSWORD_STDIN_ARG], True, subprocess.PIPE),
            (["/fake/runner", "--password", "pw"], False, None),  # nosec B106
        ],
        ids=["stdin_capable", "legacy_argv"],
    )
    def test_start_agent_password_delivery(
        self,
        tmp_path: Path,
        start_args: List[str],
        use_stdin: bool,
        expected_stdin: Any,
    ) -> None:
        """Password is piped via stdin when supported, otherwise kept on argv."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        work_dir = self._make_work_dir(build_dir)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=False)

        mock_process = MagicMock()
        mock_process.pid = 77
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_agent_runner_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ) as mock_popen_cls,
            patch.object(
                runner,
                "_resolve_agent_start_args",
                return_value=(start_args, use_stdin),
            ),
            patch.object(runner, "_write_key_secret_to_stdin") as mock_stdin_write,
            patch("operate.services.deployment_runner.write_pid_file"),
        ):
            runner._start_agent(key_secret="pw")  # nosec B106

        assert mock_popen_cls.call_args.kwargs["stdin"] is expected_stdin
        if use_stdin:
            assert "pw" not in mock_popen_cls.call_args.kwargs["args"]  # nosec B105
            mock_stdin_write.assert_called_once_with(
                process=mock_process, key_secret="pw"  # nosec B106
            )
        else:
            mock_stdin_write.assert_not_called()

    def test_start_agent_kills_process_on_pid_file_error(self, tmp_path: Path) -> None:
        """_start_agent kills process and re-raises on PIDFileError."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        work_dir = self._make_work_dir(build_dir)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=False)

        mock_process = MagicMock()
        mock_process.pid = 77
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_agent_runner_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ),
            patch.object(
                runner,
                "_resolve_agent_start_args",
                return_value=(
                    ["/fake/runner", "--password", "pw"],
                    False,
                ),  # nosec B106
            ),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            pytest.raises(PIDFileError),
        ):
            runner._start_agent(key_secret="pw")  # nosec B106

        mock_kill.assert_called_once_with(77)

    def test_start_agent_kill_exception_swallowed_pid_error_propagates(
        self, tmp_path: Path
    ) -> None:
        """_start_agent swallows kill exception; original PIDFileError propagates."""
        build_dir = tmp_path / "svc" / "hash" / "build"
        build_dir.mkdir(parents=True)
        work_dir = self._make_work_dir(build_dir)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=False)

        mock_process = MagicMock()
        mock_process.pid = 77
        mock_log_file = MagicMock()

        with (
            patch.object(
                runner, "_open_agent_runner_log_file", return_value=mock_log_file
            ),
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ),
            patch.object(
                runner,
                "_resolve_agent_start_args",
                return_value=(
                    ["/fake/runner", "--password", "pw"],
                    False,
                ),  # nosec B106
            ),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch(
                "operate.services.deployment_runner.kill_process",
                side_effect=OSError("kill failed"),
            ),
            pytest.raises(PIDFileError),
        ):
            runner._start_agent(key_secret="pw")  # nosec B106


# ---------------------------------------------------------------------------
# HostPythonHostDeploymentRunner._start_tendermint tests
# ---------------------------------------------------------------------------


class TestHostPythonStartTendermint:
    """Tests for HostPythonHostDeploymentRunner._start_tendermint."""

    def _make_work_dir(self, tmp_path: Path) -> Path:
        """Create work dir with tendermint.json."""
        env = {"SOME_TM_VAR": "value"}
        (tmp_path / "tendermint.json").write_text(json.dumps(env), encoding="utf-8")
        return tmp_path

    def test_start_tendermint_writes_pid_file_on_success(self, tmp_path: Path) -> None:
        """_start_tendermint writes PID file when process starts successfully."""
        work_dir = self._make_work_dir(tmp_path)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 88

        with (
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ),
            patch("operate.services.deployment_runner.write_pid_file") as mock_write,
        ):
            runner._start_tendermint()

        mock_write.assert_called_once()

    def test_start_tendermint_kills_process_on_pid_file_error(
        self, tmp_path: Path
    ) -> None:
        """_start_tendermint kills process and re-raises on PIDFileError."""
        work_dir = self._make_work_dir(tmp_path)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 88

        with (
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch("operate.services.deployment_runner.kill_process") as mock_kill,
            pytest.raises(PIDFileError),
        ):
            runner._start_tendermint()

        mock_kill.assert_called_once_with(88)

    def test_start_tendermint_kill_exception_swallowed_pid_error_propagates(
        self, tmp_path: Path
    ) -> None:
        """_start_tendermint swallows kill exception; original PIDFileError propagates."""
        work_dir = self._make_work_dir(tmp_path)
        runner = HostPythonHostDeploymentRunner(work_dir, is_aea=True)

        mock_process = MagicMock()
        mock_process.pid = 88

        with (
            patch(
                "operate.services.deployment_runner.subprocess.Popen",
                return_value=mock_process,
            ),
            patch(
                "operate.services.deployment_runner.write_pid_file",
                side_effect=PIDFileError("write failed"),
            ),
            patch(
                "operate.services.deployment_runner.kill_process",
                side_effect=OSError("kill failed"),
            ),
            pytest.raises(PIDFileError),
        ):
            runner._start_tendermint()


# ---------------------------------------------------------------------------
# HostPythonHostDeploymentRunner._venv_dir
# ---------------------------------------------------------------------------


class TestHostPythonVenvDir:
    """Tests for HostPythonHostDeploymentRunner._venv_dir (line 780-783)."""

    def test_venv_dir_is_work_directory_venv(self, tmp_path: Path) -> None:
        """_venv_dir returns work_directory / 'venv'."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=True)
        assert runner._venv_dir == tmp_path / "venv"


# ---------------------------------------------------------------------------
# HostPythonHostDeploymentRunner._setup_venv tests
# ---------------------------------------------------------------------------


class TestHostPythonSetupVenv:
    """Tests for HostPythonHostDeploymentRunner._setup_venv."""

    def test_setup_venv_returns_early_when_not_is_aea(self, tmp_path: Path) -> None:
        """_setup_venv returns early when is_aea=False."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=False)
        with (
            patch("operate.services.deployment_runner.venv_cli") as mock_venv,
            patch.object(runner, "_run_cmd") as mock_cmd,
        ):
            runner._setup_venv()
        mock_venv.assert_not_called()
        mock_cmd.assert_not_called()

    def test_setup_venv_calls_venv_cli_and_run_cmd_when_is_aea(
        self, tmp_path: Path
    ) -> None:
        """_setup_venv calls venv_cli and _run_cmd when is_aea=True."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch("operate.services.deployment_runner.venv_cli") as mock_venv,
            patch.object(runner, "_run_cmd") as mock_cmd,
        ):
            runner._setup_venv()

        mock_venv.assert_called_once()
        mock_cmd.assert_called_once()


# ---------------------------------------------------------------------------
# HostPythonHostDeploymentRunner._setup_agent tests
# ---------------------------------------------------------------------------


class TestHostPythonSetupAgent:
    """Tests for HostPythonHostDeploymentRunner._setup_agent."""

    def test_setup_agent_not_aea_returns_after_super(self, tmp_path: Path) -> None:
        """_setup_agent returns early after super() call when is_aea=False."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=False)
        with (
            patch(
                "operate.services.deployment_runner.multiprocessing.set_start_method"
            ),
            patch.object(runner, "_setup_venv"),
            patch(
                "operate.services.deployment_runner.BaseDeploymentRunner._setup_agent"
            ),
            patch.object(runner, "_run_cmd") as mock_cmd,
        ):
            runner._setup_agent(key_secret="pw")  # nosec B106

        mock_cmd.assert_not_called()

    def test_setup_agent_is_aea_calls_run_cmd(self, tmp_path: Path) -> None:
        """_setup_agent calls _run_cmd for pip install when is_aea=True."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=True)
        with (
            patch(
                "operate.services.deployment_runner.multiprocessing.set_start_method"
            ),
            patch.object(runner, "_setup_venv"),
            patch(
                "operate.services.deployment_runner.BaseDeploymentRunner._setup_agent"
            ),
            patch.object(runner, "_run_cmd") as mock_cmd,
        ):
            runner._setup_agent(key_secret="pw")  # nosec B106

        mock_cmd.assert_called_once()


class TestSetupAgentRuntimeErrorHandling:
    """Tests for RuntimeError handling in _setup_agent."""

    def test_setup_agent_handles_runtime_error_on_remove_key(
        self, tmp_path: Path
    ) -> None:
        """Test that RuntimeError on remove-key is caught and logged as debug."""
        work_dir = tmp_path / "svc" / "hash" / "build"
        work_dir.mkdir(parents=True)
        (work_dir / "agent.json").write_text(
            json.dumps({"AEA_AGENT": "test"}), encoding="utf-8"
        )
        (work_dir / "ethereum_private_key.txt").write_text(
            "0xdeadbeef", encoding="utf-8"
        )
        service_dir = work_dir.parent
        service_dir.mkdir(parents=True, exist_ok=True)
        _create_test_service_config(service_dir)

        runner = ConcreteDeploymentRunner(work_dir, is_aea=True)
        runner.logger = MagicMock()

        # First _run_aea_command call (init) succeeds
        # Second _run_aea_command call (remove-key) raises RuntimeError
        call_count = 0

        def mock_run_aea_command(*args: Any, **kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:  # remove-key call
                raise RuntimeError("Failed to remove ethereum key (may not exist)")
            return None

        with (
            patch.object(runner, "_run_aea_command", side_effect=mock_run_aea_command),
            patch("operate.services.deployment_runner.secure_copy_private_key"),
            patch.object(AgentAssetManager, "get_agent_code_path") as mock_get_path,
            patch.object(AgentAssetManager, "extract_agent_zip"),
        ):
            mock_get_path.return_value = str(tmp_path / "dummy.zip")
            runner._setup_agent(key_secret="testpass")  # nosec B106

        # Should log debug (not warning) — key removal failure is low-severity
        runner.logger.debug.assert_any_call(
            "Failed to remove ethereum key (may not exist)"
        )

    def test_setup_agent_handles_runtime_error_on_remove_connection_key(
        self, tmp_path: Path
    ) -> None:
        """Test that RuntimeError on remove-key --connection is caught and logged as debug."""
        work_dir = tmp_path / "svc" / "hash" / "build"
        work_dir.mkdir(parents=True)
        (work_dir / "agent.json").write_text(
            json.dumps({"AEA_AGENT": "test"}), encoding="utf-8"
        )
        (work_dir / "ethereum_private_key.txt").write_text(
            "0xdeadbeef", encoding="utf-8"
        )
        service_dir = work_dir.parent
        service_dir.mkdir(parents=True, exist_ok=True)
        _create_test_service_config(service_dir)

        runner = ConcreteDeploymentRunner(work_dir, is_aea=True)
        runner.logger = MagicMock()

        # First _run_aea_command call (init) succeeds
        # Second _run_aea_command call (remove-key) succeeds
        # Third _run_aea_command call (remove-key --connection) raises RuntimeError
        call_count = 0

        def mock_run_aea_command(*args: Any, **kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 3:  # remove-key --connection call
                raise RuntimeError(
                    "Failed to remove ethereum connection key (may not exist)"
                )
            return None

        with (
            patch.object(runner, "_run_aea_command", side_effect=mock_run_aea_command),
            patch("operate.services.deployment_runner.secure_copy_private_key"),
            patch.object(AgentAssetManager, "get_agent_code_path") as mock_get_path,
            patch.object(AgentAssetManager, "extract_agent_zip"),
        ):
            mock_get_path.return_value = str(tmp_path / "dummy.zip")
            runner._setup_agent(key_secret="testpass")  # nosec B106

        # Should log debug (not warning) — key removal failure is low-severity
        runner.logger.debug.assert_any_call(
            "Failed to remove ethereum connection key (may not exist)"
        )


class TestHostPythonSetupAgentRuntimeErrorHandling:
    """Tests for RuntimeError handling in HostPythonHostDeploymentRunner._setup_agent."""

    def test_setup_agent_handles_runtime_error_on_set_start_method(
        self, tmp_path: Path
    ) -> None:
        """Test that RuntimeError on multiprocessing.set_start_method is caught and logged as warning."""
        runner = HostPythonHostDeploymentRunner(tmp_path, is_aea=True)
        runner.logger = MagicMock()

        with (
            patch(
                "operate.services.deployment_runner.multiprocessing.set_start_method",
                side_effect=RuntimeError("start method already set"),
            ),
            patch.object(runner, "_setup_venv"),
            patch(
                "operate.services.deployment_runner.BaseDeploymentRunner._setup_agent"
            ),
            patch.object(runner, "_run_cmd"),
        ):
            runner._setup_agent(key_secret="pw")  # nosec B106

        # Should log warning
        runner.logger.warning.assert_called_once()
        assert (
            "Could not set multiprocessing start method"
            in runner.logger.warning.call_args[0][0]
        )


# ---------------------------------------------------------------------------
# DeploymentManager._get_host_deployment_runner_class frozen paths
# ---------------------------------------------------------------------------


class TestDeploymentManagerFrozenPaths:
    """Tests for DeploymentManager._get_host_deployment_runner_class frozen paths (line 858)."""

    def test_frozen_darwin_returns_mac_runner(self) -> None:
        """Test frozen + Darwin returns PyInstallerHostDeploymentRunnerMac."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="Darwin"),
        ):
            cls = DeploymentManager._get_host_deployment_runner_class()
        assert cls is PyInstallerHostDeploymentRunnerMac

    def test_frozen_linux_returns_linux_runner(self) -> None:
        """Test frozen + Linux returns PyInstallerHostDeploymentRunnerLinux."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="Linux"),
        ):
            cls = DeploymentManager._get_host_deployment_runner_class()
        assert cls is PyInstallerHostDeploymentRunnerLinux

    def test_frozen_unsupported_platform_raises_value_error(self) -> None:
        """Test frozen + unsupported platform raises ValueError."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="FreeBSD"),
            pytest.raises(ValueError, match="Platform is not supported"),
        ):
            DeploymentManager._get_host_deployment_runner_class()

    def test_not_frozen_returns_python_runner(self) -> None:
        """Not frozen → HostPythonHostDeploymentRunner."""
        frozen_was_set = hasattr(sys, "frozen")
        saved = getattr(sys, "frozen", None)
        if frozen_was_set:
            del sys.frozen  # type: ignore[attr-defined]
        try:
            cls = DeploymentManager._get_host_deployment_runner_class()
        finally:
            if frozen_was_set and saved is not None:
                sys.frozen = saved  # type: ignore[attr-defined]
        assert cls is HostPythonHostDeploymentRunner


# ---------------------------------------------------------------------------
# DeploymentManager._get_deployment_runner
# ---------------------------------------------------------------------------


class TestDeploymentManagerGetDeploymentRunner:
    """Tests for DeploymentManager._get_deployment_runner (line 854-858)."""

    def test_returns_instance_of_runner_class(self, tmp_path: Path) -> None:
        """_get_deployment_runner returns an instance of the runner class."""
        manager = DeploymentManager()
        manager._deployment_runner_class = ConcreteDeploymentRunner  # type: ignore[assignment]
        runner = manager._get_deployment_runner(build_dir=tmp_path, is_aea=True)
        assert isinstance(runner, ConcreteDeploymentRunner)
        assert runner._work_directory == tmp_path
        assert runner._is_aea is True
