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

"""Constants for tests."""

import os
import typing as t
from pathlib import Path

from aea.helpers.logging import setup_logger
from starlette.testclient import TestClient

from operate.operate_http.launch import LaunchConfig
from operate.operate_types import Chain

LOGGER = setup_logger(name="operate-test")

ROOT_PATH = Path(__file__).resolve().parent
OPERATE_TEST = ".operate_test"
RUNNING_IN_CI = (
    os.getenv("GITHUB_ACTIONS", "").lower() == "true"
    or os.getenv("CI", "").lower() == "true"
)

RELAY_RATE_LIMITED_ERROR_CODE = "RATE_LIMITED"

CHAINS_TO_TEST = [Chain.GNOSIS, Chain.OPTIMISM]

TEST_LAUNCH_CONFIG = LaunchConfig(
    token="test-launch-token", allowed_origin="http://localhost:3000"  # nosec B106
)
LAUNCH_HEADERS = {
    "Authorization": f"Bearer {TEST_LAUNCH_CONFIG['token']}",
    "Content-Type": "application/json",
}

# The account password and a wrong one, for tests of password checks.
CORRECT_PASSWORD = "correct-password"  # nosec B105
WRONG_PASSWORD = "wrong-password"  # nosec B105


class FakeClock:
    """A monotonic clock that moves only when a test sets ``now``."""

    def __init__(self) -> None:
        """Start at an arbitrary time."""
        self.now = 1000.0

    def __call__(self) -> float:
        """The current time."""
        return self.now


def launch_client(app: t.Any, **kwargs: t.Any) -> TestClient:
    """A client that sends the launch token, with JSON as its default Content-Type."""
    return TestClient(app, headers=LAUNCH_HEADERS, **kwargs)
