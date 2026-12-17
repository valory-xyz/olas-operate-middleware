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

"""One limiter for every user-facing account password check."""

import asyncio
import functools
import math
import time
import typing as t
from enum import Enum

from operate.account.user import UserAccount


class PasswordState(str, Enum):
    """Whether password checks are open, slowed or locked."""

    OPEN = "open"
    SLOWED = "slowed"
    LOCKED = "locked"


class TooManyAttempts(Exception):
    """A password try refused, or answered, by the limiter."""

    def __init__(self, state: PasswordState, retry_after: t.Optional[int]) -> None:
        """Initialize the exception."""
        super().__init__(state, retry_after)
        self.state = state
        self.retry_after = retry_after


class PasswordLimiter:
    """Slows, then locks, repeated wrong passwords; held in memory only, so a restart clears it."""

    SLOW_AFTER: int = 5
    LOCK_AFTER: int = 20
    WAIT_SECONDS: int = 5

    def __init__(self, clock: t.Callable[[], float] = time.monotonic) -> None:
        """Initialize the limiter."""
        self._clock = clock
        self._lock = asyncio.Lock()
        self._failures = 0
        self._next_allowed_at = 0.0
        self._locked = False

    async def check(self, account: UserAccount, password: str) -> bool:
        """Whether ``password`` is the account's password.

        Checks run one at a time, so parallel tries cannot overshoot either
        limit. The hash runs off the event loop.

        :raises TooManyAttempts: before checking, while locked or inside a
            wait; after checking, when this wrong password starts a wait or
            the lock.
        """
        async with self._lock:
            self._raise_if_refused()
            valid = await asyncio.get_running_loop().run_in_executor(
                None, functools.partial(account.is_valid, password=password)
            )
            if valid:
                self.reset()
                return True
            self._failures += 1
            if self._failures >= self.LOCK_AFTER:
                self._locked = True
            elif self._failures >= self.SLOW_AFTER:
                self._next_allowed_at = self._clock() + self.WAIT_SECONDS
            self._raise_if_refused()
            return False

    def reset(self) -> None:
        """Clear the count, the wait and the lock."""
        self._failures = 0
        self._next_allowed_at = 0.0
        self._locked = False

    def status(self) -> t.Tuple[PasswordState, t.Optional[int]]:
        """The state, and the whole seconds until the next try is checked (``None`` unless slowed)."""
        if self._locked:
            return PasswordState.LOCKED, None
        remaining = self._next_allowed_at - self._clock()
        if remaining > 0:
            return PasswordState.SLOWED, math.ceil(remaining)
        return PasswordState.OPEN, None

    def _raise_if_refused(self) -> None:
        state, retry_after = self.status()
        if state is not PasswordState.OPEN:
            raise TooManyAttempts(state=state, retry_after=retry_after)
