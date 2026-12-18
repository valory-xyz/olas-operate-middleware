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

"""One limiter for every HTTP route that checks the account password."""

import asyncio
import functools
import logging
import math
import time
import typing as t
from enum import Enum

from operate.account.user import UserAccount

_T = t.TypeVar("_T")

logger = logging.getLogger(__name__)


async def _in_pool(fn: t.Callable[[], _T]) -> _T:
    """Run ``fn`` in the default thread pool, so a hash never blocks the event loop."""
    return await asyncio.get_running_loop().run_in_executor(None, fn)


class PasswordState(str, Enum):
    """Whether password checks are open, slowed or locked."""

    OPEN = "open"
    SLOWED = "slowed"
    LOCKED = "locked"


class TooManyAttempts(Exception):
    """A password try refused, or answered, by the limiter."""

    def __init__(self, state: PasswordState, retry_after: t.Optional[int]) -> None:
        """Initialize the exception; a wait has a retry time, the lock has none."""
        slowed = (
            state is PasswordState.SLOWED
            and retry_after is not None
            and retry_after >= 1
        )
        locked = state is PasswordState.LOCKED and retry_after is None
        if not (slowed or locked):
            raise ValueError(
                f"Not a refusal: state={state.value}, retry_after={retry_after}."
            )
        super().__init__(state, retry_after)
        self.state = state
        self.retry_after = retry_after


class PasswordLimiter:
    """Slows, then locks, repeated wrong passwords; held in memory only, so a restart clears it."""

    SLOW_AFTER: int = 5
    LOCK_AFTER: int = 20
    WAIT_SECONDS: int = 5

    def __init__(
        self,
        load_account: t.Callable[[], t.Optional[UserAccount]],
        clock: t.Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize the limiter; ``load_account`` is called under its lock, so each check sees the account a change just stored."""
        self._load_account = load_account
        self._clock = clock
        self._lock = asyncio.Lock()
        self._failures = 0
        self._next_allowed_at = 0.0
        self._locked = False

    async def check(
        self,
        password: str,
        on_valid: t.Optional[t.Callable[[], None]] = None,
    ) -> bool:
        """Whether ``password`` is the account's; ``on_valid`` runs, after the count is cleared, before any other check can start."""
        async with self._lock:
            self._raise_if_refused()
            account = self._load_account()
            valid = account is not None and await _in_pool(
                functools.partial(account.is_valid, password=password)
            )
            if valid:
                self.reset()
                if on_valid is not None:
                    await _in_pool(on_valid)
                return True
            self._failures += 1
            if self._failures >= self.LOCK_AFTER:
                self._locked = True
                logger.warning(
                    "Password checks locked after %d wrong passwords; restart, reset "
                    "with the seed phrase or complete wallet recovery to clear.",
                    self._failures,
                )
            elif self._failures >= self.SLOW_AFTER:
                self._next_allowed_at = self._clock() + self.WAIT_SECONDS
                logger.info(
                    "Password checks slowed after %d wrong passwords; next try in %d seconds.",
                    self._failures,
                    self.WAIT_SECONDS,
                )
            self._raise_if_refused()
            return False

    async def run_exclusive_then_reset(self, change: t.Callable[[], None]) -> None:
        """Run ``change`` on the event loop once no check or change holds the lock, so no other request runs meanwhile, then clear the count."""
        async with self._lock:
            change()
            self.reset()

    async def run_then_reset(self, change: t.Callable[[], None]) -> None:
        """Run ``change`` before any other check can start, then clear the count."""
        async with self._lock:
            await _in_pool(change)
            self.reset()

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
