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

"""A PyInstaller ``--onedir`` program that reads the launch line, detaches stdin and checks children start; without a check flag it exits at once, as a stand-in binary."""

import multiprocessing
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import traceback
import typing as t
from pathlib import Path

# Not imported from operate.operate_http.launch, so the check also runs against code from before the fix.
STD_INPUT_HANDLE = -10
CHILD_TIMEOUT_SECONDS = 120
STAND_IN_KEY_SECRET = "stand-in-key-secret"  # nosec B105


def _kernel32() -> t.Any:
    import ctypes  # pylint: disable=import-outside-toplevel

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    kernel32.SetStdHandle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
    return kernel32


def _std_input_handle() -> t.Optional[int]:
    return _kernel32().GetStdHandle(STD_INPUT_HANDLE)


def _wait_for_exit(name: str, process: subprocess.Popen) -> None:
    try:
        code = process.wait(timeout=CHILD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        raise RuntimeError(
            f"{name} did not finish within {CHILD_TIMEOUT_SECONDS} s"
        ) from None
    if code != 0:
        raise RuntimeError(f"{name} started but exited with code {code}")


def check_stdin_handle(_stale_handle: t.Optional[int], work_dir: Path) -> None:
    """The standard input handle is fd 0's, and a child with no ``stdin`` set, as a library would start one, starts."""
    import msvcrt  # type: ignore[import] # pylint: disable=import-outside-toplevel,import-error

    handle = _std_input_handle()
    fd_0_handle = msvcrt.get_osfhandle(0)  # type: ignore[attr-defined]
    if handle != fd_0_handle:
        raise AssertionError(
            f"Standard input handle {handle} is not fd 0's handle {fd_0_handle}"
        )
    with open(work_dir / "child.log", "w", encoding="utf-8") as log_file:
        child = subprocess.Popen(  # pylint: disable=consider-using-with # nosec B603
            [sys.executable], stdout=log_file, stderr=log_file
        )
    _wait_for_exit("Child with no stdin set", child)


def _tendermint_init(build_dir: str) -> None:
    """Run ``tendermint init`` through the host deployment generator, as the host build child process does."""
    from operate.services.service import (  # pylint: disable=import-outside-toplevel
        HostDeploymentGenerator,
    )

    generator = HostDeploymentGenerator.__new__(HostDeploymentGenerator)
    generator.build_dir = Path(build_dir)
    generator.generate_config_tendermint()


def check_launches(stale_handle: t.Optional[int], work_dir: Path) -> None:
    """Tendermint, the agent and ``tendermint init`` start through the middleware's code with the closed stdin handle put back, so only their own stdin is proven."""
    import ctypes  # pylint: disable=import-outside-toplevel

    from operate.services.deployment_runner import (  # pylint: disable=import-outside-toplevel
        PyInstallerHostDeploymentRunnerWindows,
    )

    if not _kernel32().SetStdHandle(STD_INPUT_HANDLE, stale_handle):
        raise ctypes.WinError()  # type: ignore[attr-defined]
    if _std_input_handle() != stale_handle:
        raise AssertionError("The closed standard input handle was not put back")

    program = Path(sys.executable)
    for stand_in in ("tendermint_win.exe", "tendermint.exe"):
        shutil.copy(program, program.parent / stand_in)

    class StandInAgentRunner(PyInstallerHostDeploymentRunnerWindows):
        """The Windows runner with this program as the agent runner."""

        @property
        def _agent_runner_bin(self) -> str:
            return str(program)

    deployment_dir = work_dir / "operate" / "services" / "sc-check" / "deployment"
    (deployment_dir / "agent").mkdir(parents=True)
    runner = StandInAgentRunner(deployment_dir, is_aea=True)
    env = runner._child_env({})  # pylint: disable=protected-access

    tendermint = runner._start_tendermint_process(  # pylint: disable=protected-access
        env=env, working_dir=deployment_dir
    )
    _wait_for_exit("Tendermint", tendermint)
    print("Tendermint started")

    agent = runner._start_agent_process(  # pylint: disable=protected-access
        env=env, working_dir=deployment_dir, key_secret=STAND_IN_KEY_SECRET
    )
    _wait_for_exit("Agent", agent)
    print("Agent started")

    build_dir = work_dir / "build"
    build_dir.mkdir()
    host_build = multiprocessing.Process(
        target=_tendermint_init, args=(str(build_dir),)
    )
    host_build.start()
    host_build.join(CHILD_TIMEOUT_SECONDS)
    if host_build.is_alive():
        host_build.terminate()
        raise RuntimeError(
            f"tendermint init in the host build child did not finish within {CHILD_TIMEOUT_SECONDS} s"
        )
    if host_build.exitcode != 0:
        raise RuntimeError(
            f"tendermint init in the host build child failed (exit code {host_build.exitcode})"
        )
    print("tendermint init started")


CHECKS: t.Dict[str, t.Callable[[t.Optional[int], Path], None]] = {
    "--check-stdin-handle": check_stdin_handle,
    "--check-launches": check_launches,
}


def main() -> int:
    """Run the check named on the command line, or exit at once as a stand-in."""
    multiprocessing.freeze_support()
    check = CHECKS.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if check is None:
        return 0

    from operate.operate_http.launch import (  # pylint: disable=import-outside-toplevel
        detach_stdin,
        read_launch_config,
    )

    stale_handle = _std_input_handle()
    read_launch_config(sys.stdin)
    detach_stdin()
    try:
        check(stale_handle, Path(tempfile.mkdtemp()))
    except Exception:  # pylint: disable=broad-except
        traceback.print_exc(file=sys.stdout)
        print(f"FAIL {sys.argv[1]}")
        return 1
    print(f"PASS {sys.argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
