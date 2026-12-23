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

"""Start the packaged check program as Pearl starts ``pearl_win``: the launch line on a stdin pipe that stays open."""

import json
import subprocess  # nosec B404
import sys

CHECKS = ("--check-stdin-handle", "--check-launches")
PROGRAM_TIMEOUT_SECONDS = 600
LAUNCH_LINE = json.dumps(
    {
        "token": "packaged-check-token",
        "allowed_origin": "http://localhost:3000",
    }  # nosec B105
)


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
    failed = [check for check in CHECKS if run_check(sys.argv[1], check) != 0]
    if failed:
        print(f"Failed checks: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
