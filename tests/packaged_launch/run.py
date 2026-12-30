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

"""Build the check program the way Pearl builds ``pearl_win``, then start it as Pearl does: the launch line on a stdin pipe that stays open."""

import json
import subprocess  # nosec B404
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PROGRAM_NAME = "packaged_launch_check"
# Pearl's flags for pearl_win, from olas-operate-app's Makefile; keep them in step with it.
PEARL_WIN_PYINSTALLER_FLAGS = (
    "--collect-data", "eth_account",
    "--collect-all", "aea",
    "--collect-all", "coincurve",
    "--collect-all", "autonomy",
    "--collect-all", "operate",
    "--collect-all", "aea_ledger_ethereum",
    "--collect-all", "aea_ledger_cosmos",
    "--hidden-import", "aea_ledger_ethereum",
    "--hidden-import", "aea_ledger_cosmos",
)  # fmt: skip
CHECKS = ("--check-stdin-handle", "--check-launches")
PROGRAM_TIMEOUT_SECONDS = 600
LAUNCH_LINE = json.dumps(
    {
        "token": "packaged-check-token",
        "allowed_origin": "http://localhost:3000",
    }  # nosec B105
)


def build_program() -> str:
    """Build ``program.py`` with PyInstaller ``--onedir`` and return the built program's path."""
    subprocess.run(  # nosec B603
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--specpath",
            str(REPO_ROOT / "build"),
            *PEARL_WIN_PYINSTALLER_FLAGS,
            str(Path(__file__).with_name("program.py")),
            "--onedir",
            "--name",
            PROGRAM_NAME,
        ],
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    return str(REPO_ROOT / "dist" / PROGRAM_NAME / f"{PROGRAM_NAME}.exe")


def run_check(program: str, check: str) -> int:
    """Run one check and return the program's exit code."""
    with subprocess.Popen(  # nosec B603
        [program, check], stdin=subprocess.PIPE, text=True
    ) as process:
        assert process.stdin is not None  # nosec B101
        process.stdin.write(f"{LAUNCH_LINE}\n")
        process.stdin.flush()
        try:
            return process.wait(timeout=PROGRAM_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            print(f"{check} did not finish within {PROGRAM_TIMEOUT_SECONDS} s")
            return 1


def main() -> int:
    """Run every check, each in a fresh program, since each fix would hide the other's failure."""
    program = build_program()
    failed = [check for check in CHECKS if run_check(program, check) != 0]
    if failed:
        print(f"Failed checks: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
