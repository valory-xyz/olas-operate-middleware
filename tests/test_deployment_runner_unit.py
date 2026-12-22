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

"""Unit tests for operate/services/deployment_runner.py – no subprocess required."""

import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from operate.services.deployment_runner import (
    AbstractDeploymentRunner,
    DeploymentManager,
    HostPythonHostDeploymentRunner,
    PortInUseError,
    PyInstallerHostDeploymentRunnerLinux,
    PyInstallerHostDeploymentRunnerMac,
    PyInstallerHostDeploymentRunnerWindows,
    States,
    is_github_rate_limited,
    run_host_deployment,
    stop_deployment_manager,
    stop_host_deployment,
)

# ---------------------------------------------------------------------------
# States enum
# ---------------------------------------------------------------------------


class TestStates:
    """Tests for the States deployment enum (lines 833-841)."""

    def test_none_value(self) -> None:
        """Test NONE has value 0."""
        assert States.NONE.value == 0

    def test_starting_value(self) -> None:
        """Test STARTING has value 1."""
        assert States.STARTING.value == 1

    def test_started_value(self) -> None:
        """Test STARTED has value 2."""
        assert States.STARTED.value == 2

    def test_stopping_value(self) -> None:
        """Test STOPPING has value 3."""
        assert States.STOPPING.value == 3

    def test_stopped_value(self) -> None:
        """Test STOPPED has value 4."""
        assert States.STOPPED.value == 4

    def test_error_value(self) -> None:
        """Test ERROR has value 5."""
        assert States.ERROR.value == 5

    def test_from_int(self) -> None:
        """Test States can be constructed from its integer value."""
        assert States(0) == States.NONE
        assert States(5) == States.ERROR


# ---------------------------------------------------------------------------
# AbstractDeploymentRunner
# ---------------------------------------------------------------------------


class TestAbstractDeploymentRunner:
    """Tests for AbstractDeploymentRunner.__init__ (line 63)."""

    def test_init_stores_work_directory(self, tmp_path: Path) -> None:
        """Test that __init__ stores the work directory."""

        class _Concrete(AbstractDeploymentRunner):
            def start(self, key_secret: str) -> None:
                pass

            def stop(self) -> None:
                pass

        runner = _Concrete(tmp_path)
        assert runner._work_directory == tmp_path


# ---------------------------------------------------------------------------
# DeploymentManager
# ---------------------------------------------------------------------------


def _make_manager() -> DeploymentManager:
    """Create a fresh DeploymentManager with an empty state."""
    manager = DeploymentManager()
    # Reset state to avoid module-level singleton pollution
    manager._states = {}
    manager._is_stopping = False
    return manager


class TestPyInstallerHostDeploymentRunnerLinux:
    """Tests for Linux-specific PyInstaller deployment runner behavior."""

    def test_setup_agent_forces_fork_start_method(self, tmp_path: Path) -> None:
        """Force fork start method before delegating to parent setup."""
        runner = PyInstallerHostDeploymentRunnerLinux(tmp_path, is_aea=True)

        with (
            patch(
                "operate.services.deployment_runner.multiprocessing.set_start_method"
            ) as mock_set_start_method,
            patch.object(
                PyInstallerHostDeploymentRunnerMac,
                "_setup_agent",
            ) as mock_parent_setup,
        ):
            runner._setup_agent(key_secret="pass")  # nosec B106

        mock_set_start_method.assert_called_once_with("fork", force=True)
        mock_parent_setup.assert_called_once_with(key_secret="pass")  # nosec B106

    def test_setup_agent_logs_warning_when_start_method_already_set(
        self, tmp_path: Path
    ) -> None:
        """Log and continue when fork start method cannot be set."""
        runner = PyInstallerHostDeploymentRunnerLinux(tmp_path, is_aea=True)

        with (
            patch(
                "operate.services.deployment_runner.multiprocessing.set_start_method",
                side_effect=RuntimeError("already set"),
            ),
            patch.object(
                PyInstallerHostDeploymentRunnerMac,
                "_setup_agent",
            ) as mock_parent_setup,
            patch.object(
                runner.logger,
                "warning",
            ) as mock_warning,
        ):
            runner._setup_agent(key_secret="pass")  # nosec B106

        mock_warning.assert_called_once()
        warning_args = mock_warning.call_args.args
        assert warning_args[0] == "Could not set multiprocessing start method to %s: %s"
        assert warning_args[1] == "fork"
        assert isinstance(warning_args[2], RuntimeError)
        assert str(warning_args[2]) == "already set"
        mock_parent_setup.assert_called_once_with(key_secret="pass")  # nosec B106


class TestDeploymentManagerGetHostClass:
    """Tests for DeploymentManager._get_host_deployment_runner_class (lines 860-874)."""

    def test_returns_python_runner_when_not_frozen(self) -> None:
        """Test that HostPythonHostDeploymentRunner is returned when not frozen."""
        import sys

        # Ensure sys.frozen is absent (non-PyInstaller environment)
        frozen_was_set = hasattr(sys, "frozen")
        if frozen_was_set:
            del sys.frozen  # type: ignore[attr-defined]
        try:
            cls = DeploymentManager._get_host_deployment_runner_class()
        finally:
            if frozen_was_set:
                sys.frozen = True  # type: ignore[attr-defined]
        assert cls is HostPythonHostDeploymentRunner

    def test_returns_mac_runner_for_darwin_when_frozen(self) -> None:
        """Test that PyInstallerHostDeploymentRunnerMac is returned on macOS+frozen."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="Darwin"),
        ):
            cls = DeploymentManager._get_host_deployment_runner_class()
        assert cls is PyInstallerHostDeploymentRunnerMac

    def test_returns_windows_runner_for_windows_when_frozen(self) -> None:
        """Test that PyInstallerHostDeploymentRunnerWindows is returned on Windows+frozen."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="Windows"),
        ):
            cls = DeploymentManager._get_host_deployment_runner_class()
        assert cls is PyInstallerHostDeploymentRunnerWindows

    def test_returns_linux_runner_for_linux_when_frozen(self) -> None:
        """Test that PyInstallerHostDeploymentRunnerLinux is returned on Linux+frozen."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="Linux"),
        ):
            cls = DeploymentManager._get_host_deployment_runner_class()
        assert cls is PyInstallerHostDeploymentRunnerLinux

    def test_raises_for_unknown_platform_when_frozen(self) -> None:
        """Test that ValueError is raised for an unknown platform when frozen."""
        with (
            patch("sys.frozen", True, create=True),
            patch("sys._MEIPASS", "/path", create=True),
            patch("platform.system", return_value="FreeBSD"),
        ):
            with pytest.raises(ValueError, match="Platform is not supported"):
                DeploymentManager._get_host_deployment_runner_class()


class TestDeploymentManagerStop:
    """Tests for DeploymentManager.stop (lines 876-879)."""

    def test_stop_sets_is_stopping(self) -> None:
        """Test that stop() sets _is_stopping to True."""
        manager = _make_manager()
        assert manager._is_stopping is False
        manager.stop()
        assert manager._is_stopping is True


class TestDeploymentManagerGetState:
    """Tests for DeploymentManager.get_state (lines 881-883)."""

    def test_returns_none_state_for_unknown_build_dir(self, tmp_path: Path) -> None:
        """Test that get_state returns States.NONE for an unknown build dir."""
        manager = _make_manager()
        result = manager.get_state(tmp_path)
        assert result == States.NONE

    def test_returns_correct_state_for_known_build_dir(self, tmp_path: Path) -> None:
        """Test that get_state returns the stored state."""
        manager = _make_manager()
        manager._states[tmp_path] = States.STARTED
        assert manager.get_state(tmp_path) == States.STARTED


class TestDeploymentManagerCheckIpfsConnection:
    """Tests for DeploymentManager.check_ipfs_connection_works (lines 885-907)."""

    def test_succeeds_on_first_attempt(self) -> None:
        """Test that check_ipfs_connection_works returns when requests.get succeeds."""
        manager = _make_manager()
        with patch("operate.services.deployment_runner.requests.get") as mock_get:
            manager.check_ipfs_connection_works()
        mock_get.assert_called_once()

    def test_retries_on_generic_exception_then_raises(self) -> None:
        """Test that non-OSError exceptions trigger retries, then raise RuntimeError."""
        manager = _make_manager()
        with (
            patch(
                "operate.services.deployment_runner.requests.get",
                side_effect=Exception("connection failed"),
            ),
            patch("operate.services.deployment_runner.time.sleep"),
        ):
            with pytest.raises(RuntimeError, match="Failed to perform test connection"):
                manager.check_ipfs_connection_works()

    def test_raises_os_error_immediately(self) -> None:
        """Test that OSError is re-raised immediately without further retries."""
        manager = _make_manager()
        with patch(
            "operate.services.deployment_runner.requests.get",
            side_effect=OSError("network unreachable"),
        ):
            with pytest.raises(OSError, match="network unreachable"):
                manager.check_ipfs_connection_works()


class TestDeploymentManagerRunDeployment:
    """Tests for DeploymentManager.run_deployment (lines 909-941)."""

    def test_raises_when_manager_is_stopping(self, tmp_path: Path) -> None:
        """Test RuntimeError when the manager is already stopping."""
        manager = _make_manager()
        manager._is_stopping = True
        with pytest.raises(RuntimeError, match="deployment manager stopped"):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

    def test_raises_when_service_already_starting(self, tmp_path: Path) -> None:
        """Test ValueError when the service is already in STARTING state."""
        manager = _make_manager()
        manager._states[tmp_path] = States.STARTING
        with pytest.raises(ValueError, match="Service already in transition"):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

    def test_raises_when_service_already_stopping(self, tmp_path: Path) -> None:
        """Test ValueError when the service is already in STOPPING state."""
        manager = _make_manager()
        manager._states[tmp_path] = States.STOPPING
        with pytest.raises(ValueError, match="Service already in transition"):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

    def test_successful_run_sets_started_state(self, tmp_path: Path) -> None:
        """Test that a successful run sets state to STARTED."""
        manager = _make_manager()
        mock_runner = MagicMock()
        with (
            patch.object(manager, "_get_deployment_runner", return_value=mock_runner),
            patch.object(manager, "check_ipfs_connection_works"),
        ):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

        assert manager._states[tmp_path] == States.STARTED
        mock_runner.start.assert_called_once_with(key_secret="pass")  # nosec B106

    def test_exception_sets_error_state_and_stops(self, tmp_path: Path) -> None:
        """Test that an exception during start sets ERROR state and calls stop."""
        manager = _make_manager()
        mock_runner = MagicMock()
        mock_runner.start.side_effect = RuntimeError("start failed")
        with (
            patch.object(manager, "_get_deployment_runner", return_value=mock_runner),
            patch.object(manager, "check_ipfs_connection_works"),
            patch.object(manager, "stop_deployment") as mock_stop,
        ):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

        assert manager._states[tmp_path] == States.ERROR
        mock_stop.assert_called_once_with(build_dir=tmp_path, force=True)

    def test_port_conflict_is_raised_after_cleanup(self, tmp_path: Path) -> None:
        """A port conflict reaches the caller once the failed start is cleaned up."""
        manager = _make_manager()
        mock_runner = MagicMock()
        mock_runner.start.side_effect = PortInUseError("Port 1 is in use.")
        with (
            patch.object(manager, "_get_deployment_runner", return_value=mock_runner),
            patch.object(manager, "check_ipfs_connection_works"),
            patch.object(manager, "stop_deployment") as mock_stop,
            pytest.raises(PortInUseError, match="Port 1 is in use."),
        ):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

        mock_stop.assert_called_once_with(build_dir=tmp_path, force=True)

    def test_stops_if_is_stopping_set_during_run(self, tmp_path: Path) -> None:
        """Test that a warning is logged and deployment is stopped if is_stopping is set."""
        manager = _make_manager()
        mock_runner = MagicMock()

        def set_stopping(*_args: t.Any, **_kwargs: t.Any) -> None:
            manager._is_stopping = True

        mock_runner.start.side_effect = set_stopping
        with (
            patch.object(manager, "_get_deployment_runner", return_value=mock_runner),
            patch.object(manager, "check_ipfs_connection_works"),
            patch.object(manager, "stop_deployment") as mock_stop,
        ):
            manager.run_deployment(build_dir=tmp_path, key_secret="pass")  # nosec B106

        mock_stop.assert_called_with(build_dir=tmp_path, force=True)


class TestDeploymentManagerStopDeployment:
    """Tests for DeploymentManager.stop_deployment (lines 943-964)."""

    def test_raises_when_service_in_transition_without_force(
        self, tmp_path: Path
    ) -> None:
        """Test ValueError when service is in transition and force is False."""
        manager = _make_manager()
        manager._states[tmp_path] = States.STARTING
        with pytest.raises(ValueError, match="Service already in transition"):
            manager.stop_deployment(build_dir=tmp_path)

    def test_force_overrides_transition_check(self, tmp_path: Path) -> None:
        """Test that force=True allows stopping even when in transition."""
        manager = _make_manager()
        manager._states[tmp_path] = States.STARTING
        mock_runner = MagicMock()
        with patch.object(manager, "_get_deployment_runner", return_value=mock_runner):
            manager.stop_deployment(build_dir=tmp_path, force=True)
        assert manager._states[tmp_path] == States.STOPPED

    def test_successful_stop_sets_stopped_state(self, tmp_path: Path) -> None:
        """Test that a successful stop sets state to STOPPED."""
        manager = _make_manager()
        mock_runner = MagicMock()
        with patch.object(manager, "_get_deployment_runner", return_value=mock_runner):
            manager.stop_deployment(build_dir=tmp_path)
        assert manager._states[tmp_path] == States.STOPPED

    def test_exception_during_stop_sets_error_and_reraises(
        self, tmp_path: Path
    ) -> None:
        """Test that exception during stop sets ERROR state and re-raises."""
        manager = _make_manager()
        mock_runner = MagicMock()
        mock_runner.stop.side_effect = RuntimeError("stop failed")
        with patch.object(manager, "_get_deployment_runner", return_value=mock_runner):
            with pytest.raises(RuntimeError, match="stop failed"):
                manager.stop_deployment(build_dir=tmp_path)
        assert manager._states[tmp_path] == States.ERROR


# ---------------------------------------------------------------------------
# Module-level convenience functions
# ---------------------------------------------------------------------------


class TestModuleLevelFunctions:
    """Tests for run_host_deployment, stop_host_deployment, stop_deployment_manager."""

    def test_run_host_deployment_delegates_to_manager(self, tmp_path: Path) -> None:
        """Test run_host_deployment calls deployment_manager.run_deployment."""
        import operate.services.deployment_runner as dr

        with patch.object(dr.deployment_manager, "run_deployment") as mock_run:
            run_host_deployment(
                build_dir=tmp_path, key_secret="pass", password_stdin=True  # nosec B106
            )
        mock_run.assert_called_once_with(
            build_dir=tmp_path,
            key_secret="pass",  # nosec B106
            is_aea=True,
            password_stdin=True,
        )

    def test_stop_host_deployment_delegates_to_manager(self, tmp_path: Path) -> None:
        """Test stop_host_deployment calls deployment_manager.stop_deployment."""
        import operate.services.deployment_runner as dr

        with patch.object(dr.deployment_manager, "stop_deployment") as mock_stop:
            stop_host_deployment(build_dir=tmp_path)
        mock_stop.assert_called_once_with(build_dir=tmp_path, is_aea=True)

    def test_stop_deployment_manager_calls_manager_stop(self) -> None:
        """Test stop_deployment_manager calls deployment_manager.stop()."""
        import operate.services.deployment_runner as dr

        with patch.object(dr.deployment_manager, "stop") as mock_stop:
            stop_deployment_manager()
        mock_stop.assert_called_once()


# ---------------------------------------------------------------------------
# 403-aware early exit in _setup_agent
# ---------------------------------------------------------------------------


class TestSetupAgent403EarlyExit:
    """Tests for 403 early exit in BaseDeploymentRunner._setup_agent."""

    def test_403_aborts_without_sleep(self, tmp_path: Path) -> None:
        """HTTP 403 propagates through get_agent_code_path and aborts the retry loop."""
        import requests as req

        runner = PyInstallerHostDeploymentRunnerMac(tmp_path, is_aea=True)

        mock_403_response = MagicMock()
        mock_403_response.status_code = 403
        http_error = req.HTTPError("403 rate limited", response=mock_403_response)

        with (
            patch.object(
                runner,
                "_prepare_agent_env",
                return_value={},
            ),
            # Mock get_agent_code_path (not prepare_agent_sources) so the
            # test exercises the real exception-handling chain.
            patch(
                "operate.services.deployment_runner.get_agent_code_path",
                side_effect=http_error,
            ),
            patch("operate.services.deployment_runner.time.sleep") as mock_sleep,
        ):
            with pytest.raises(req.HTTPError):
                runner._setup_agent(key_secret="pass")  # nosec B106

        mock_sleep.assert_not_called()

    def test_403_with_valid_cache_completes_setup(self, tmp_path: Path) -> None:
        """HTTP 403 with a valid cached zip + sidecar completes agent setup."""
        import json

        import requests as req

        from operate.services.agent_assets import AgentAssetManager

        # Build a minimal service dir with config.json, agent_cache, and cached zip
        service_dir = tmp_path / "service"
        build_dir = service_dir / "build"
        build_dir.mkdir(parents=True)
        (build_dir / "agent.json").write_text("{}", encoding="utf-8")
        (build_dir / "ethereum_private_key.txt").write_text("dummy", encoding="utf-8")

        config = {
            "agent_release": {
                "is_aea": True,
                "repository": {
                    "owner": "valory-xyz",
                    "name": "trader",
                    "version": "v0.40.7",
                },
            }
        }
        (service_dir / "config.json").write_text(json.dumps(config))

        agent_cache = service_dir / "agent_cache"
        agent_cache.mkdir()
        zip_path = agent_cache / "agent.zip"
        zip_path.write_bytes(b"valid cached zip")
        real_hash = AgentAssetManager.get_local_file_sha256(zip_path)
        (agent_cache / "agent.zip.sha256").write_text(
            json.dumps({"release": "v0.40.7", "sha256": real_hash}), encoding="utf-8"
        )

        mock_403_response = MagicMock()
        mock_403_response.status_code = 403
        http_error = req.HTTPError("403 rate limited", response=mock_403_response)

        runner = PyInstallerHostDeploymentRunnerMac(build_dir, is_aea=True)

        with (
            patch.object(runner, "_prepare_agent_env", return_value={}),
            patch.object(
                AgentAssetManager, "update_agent_release_asset", side_effect=http_error
            ),
            patch.object(AgentAssetManager, "extract_agent_zip"),
            patch.object(runner, "_run_aea_command"),
            patch("operate.services.deployment_runner.secure_copy_private_key"),
            patch("operate.services.deployment_runner.time.sleep") as mock_sleep,
        ):
            runner._setup_agent(key_secret="pass")  # nosec B106

        mock_sleep.assert_not_called()


class TestClearAgentDir:
    """Tests for BaseDeploymentRunner._clear_agent_dir."""

    def _runner(self, tmp_path: Path) -> PyInstallerHostDeploymentRunnerMac:
        return PyInstallerHostDeploymentRunnerMac(tmp_path, is_aea=True)

    def test_missing_dir_is_a_noop(self, tmp_path: Path) -> None:
        """A directory that does not exist needs no removal."""
        runner = self._runner(tmp_path)
        with patch("operate.services.deployment_runner.shutil.rmtree") as mock_rmtree:
            runner._clear_agent_dir(tmp_path / "absent")
        mock_rmtree.assert_not_called()

    def test_existing_dir_is_removed(self, tmp_path: Path) -> None:
        """An existing directory is removed and nothing is logged."""
        runner = self._runner(tmp_path)
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "stale.txt").write_text("stale", encoding="utf-8")

        with patch.object(runner, "logger") as mock_logger:
            runner._clear_agent_dir(agent_dir)

        assert not agent_dir.exists()
        mock_logger.warning.assert_not_called()

    def test_partial_clear_is_logged(self, tmp_path: Path) -> None:
        """A directory that survives removal must produce a warning."""
        runner = self._runner(tmp_path)
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()

        with (
            patch("operate.services.deployment_runner.shutil.rmtree") as mock_rmtree,
            patch.object(runner, "logger") as mock_logger,
        ):
            runner._clear_agent_dir(agent_dir)

        mock_rmtree.assert_called_once()
        mock_logger.warning.assert_called_once()
        assert "not fully cleared" in mock_logger.warning.call_args[0][0]


class TestStart403Awareness:
    """Tests for 403 handling in BaseDeploymentRunner.start."""

    def test_403_aborts_start_without_further_tries(self, tmp_path: Path) -> None:
        """A rate-limited start must not spend the remaining START_TRIES."""
        import requests as req

        runner = PyInstallerHostDeploymentRunnerMac(tmp_path, is_aea=True)
        response = MagicMock()
        response.status_code = 403
        http_error = req.HTTPError("403 rate limited", response=response)

        with patch.object(runner, "_start", side_effect=http_error) as mock_start:
            with pytest.raises(req.HTTPError):
                runner.start(key_secret="pass")  # nosec B106

        assert mock_start.call_count == 1

    def test_other_errors_still_retry_and_chain_the_cause(self, tmp_path: Path) -> None:
        """Non-403 failures exhaust the retries and keep the last error as cause."""
        runner = PyInstallerHostDeploymentRunnerMac(tmp_path, is_aea=True)
        boom = ValueError("boom")

        with patch.object(runner, "_start", side_effect=boom) as mock_start:
            with pytest.raises(RuntimeError) as exc_info:
                runner.start(key_secret="pass")  # nosec B106

        assert mock_start.call_count == runner.START_TRIES
        assert exc_info.value.__cause__ is boom


class TestIsGithubRateLimited:
    """Tests for the shared 403 predicate."""

    def test_detects_403_http_error(self) -> None:
        """An HTTPError carrying a 403 response is a rate limit."""
        import requests as req

        response = MagicMock()
        response.status_code = 403
        assert is_github_rate_limited(req.HTTPError("nope", response=response))

    def test_detects_429_secondary_limit(self) -> None:
        """Secondary rate limits answer 429, which also counts."""
        import requests as req

        response = MagicMock()
        response.status_code = 429
        assert is_github_rate_limited(req.HTTPError("slow down", response=response))

    def test_rejects_other_status_and_types(self) -> None:
        """Other statuses and unrelated exceptions are not rate limits."""
        import requests as req

        response = MagicMock()
        response.status_code = 500
        assert not is_github_rate_limited(req.HTTPError("nope", response=response))
        assert not is_github_rate_limited(req.HTTPError("no response", response=None))
        assert not is_github_rate_limited(ValueError("unrelated"))
