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

"""Tests for the account password limiter."""

import asyncio
import threading
import typing as t
from unittest.mock import MagicMock

import pytest

from operate.account.password_limiter import (
    PasswordLimiter,
    PasswordState,
    TooManyAttempts,
)

CORRECT = "correct-password"  # nosec B105
WRONG = "wrong-password"  # nosec B105


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _account() -> MagicMock:
    account = MagicMock()
    account.is_valid.side_effect = lambda password: password == CORRECT
    return account


def _limiter() -> t.Tuple[PasswordLimiter, _Clock]:
    clock = _Clock()
    return PasswordLimiter(clock=clock), clock


async def _fail(
    limiter: PasswordLimiter, account: MagicMock
) -> t.Optional[TooManyAttempts]:
    """Send one wrong password; the refusal it got, if any."""
    try:
        assert await limiter.check(account, WRONG) is False
        return None
    except TooManyAttempts as e:
        return e


async def _fail_after_each_wait(
    limiter: PasswordLimiter, clock: _Clock, account: MagicMock, times: int
) -> None:
    for _ in range(times):
        clock.now += PasswordLimiter.WAIT_SECONDS
        await _fail(limiter, account)


def test_wrong_passwords_below_the_limit_are_answered_false() -> None:
    """The first four wrong passwords are counted and answered False, with no wait."""
    limiter, _ = _limiter()
    account = _account()

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(account, WRONG) is False
        assert limiter.status() == (PasswordState.OPEN, None)

    asyncio.run(_run())


def test_fifth_failure_starts_the_wait() -> None:
    """The fifth wrong password is answered with a slowed refusal and a 5 s wait."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            await _fail(limiter, account)
        refusal = await _fail(limiter, account)
        assert refusal is not None
        assert (refusal.state, refusal.retry_after) == (PasswordState.SLOWED, 5)
        assert limiter.status() == (PasswordState.SLOWED, 5)
        clock.now += 2.5
        assert limiter.status() == (PasswordState.SLOWED, 3)
        clock.now += 2.5
        assert limiter.status() == (PasswordState.OPEN, None)

    asyncio.run(_run())


def test_try_during_wait_is_refused_and_not_counted() -> None:
    """A try inside the wait is refused without computing the hash, and does not add to the count."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER):
            await _fail(limiter, account)
        hashes = account.is_valid.call_count

        clock.now += 1
        with pytest.raises(TooManyAttempts) as refusal:
            await limiter.check(account, CORRECT)
        assert refusal.value.state is PasswordState.SLOWED
        assert refusal.value.retry_after == 4
        assert account.is_valid.call_count == hashes

        # Had the refused try counted, these would reach LOCK_AFTER and lock.
        await _fail_after_each_wait(
            limiter,
            clock,
            account,
            PasswordLimiter.LOCK_AFTER - PasswordLimiter.SLOW_AFTER - 1,
        )
        assert limiter.status()[0] is PasswordState.SLOWED
        await _fail_after_each_wait(limiter, clock, account, 1)
        assert limiter.status() == (PasswordState.LOCKED, None)

    asyncio.run(_run())


def test_correct_password_resets_count() -> None:
    """A correct password after 19 failures is accepted and clears the count."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        await _fail_after_each_wait(
            limiter, clock, account, PasswordLimiter.LOCK_AFTER - 1
        )
        clock.now += PasswordLimiter.WAIT_SECONDS
        assert await limiter.check(account, CORRECT) is True
        assert limiter.status() == (PasswordState.OPEN, None)
        # Count back to 0: four more wrong ones neither wait nor lock.
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(account, WRONG) is False

    asyncio.run(_run())


def test_twentieth_failure_locks() -> None:
    """The twentieth wrong password locks: refused with no retry time, even with the right password."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        await _fail_after_each_wait(
            limiter, clock, account, PasswordLimiter.LOCK_AFTER - 1
        )
        clock.now += PasswordLimiter.WAIT_SECONDS
        refusal = await _fail(limiter, account)
        assert refusal is not None
        assert (refusal.state, refusal.retry_after) == (PasswordState.LOCKED, None)

        clock.now += 3600
        hashes = account.is_valid.call_count
        with pytest.raises(TooManyAttempts) as locked:
            await limiter.check(account, CORRECT)
        assert locked.value.state is PasswordState.LOCKED
        assert account.is_valid.call_count == hashes

    asyncio.run(_run())


def test_reset_clears_the_lock() -> None:
    """Reset lifts the lock and clears the count."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, account, PasswordLimiter.LOCK_AFTER)
        assert limiter.status()[0] is PasswordState.LOCKED
        limiter.reset()
        assert limiter.status() == (PasswordState.OPEN, None)
        assert await limiter.check(account, CORRECT) is True

    asyncio.run(_run())


def test_parallel_burst_cannot_overshoot() -> None:
    """30 parallel wrong tries count exactly 5; repeated bursts never count more than 20."""
    limiter, clock = _limiter()
    account = _account()

    async def _burst() -> None:
        await asyncio.gather(*(_fail(limiter, account) for _ in range(30)))

    async def _run() -> None:
        await _burst()
        assert account.is_valid.call_count == PasswordLimiter.SLOW_AFTER
        assert limiter.status()[0] is PasswordState.SLOWED

        for _ in range(PasswordLimiter.LOCK_AFTER * 2):
            clock.now += PasswordLimiter.WAIT_SECONDS
            await _burst()
        assert account.is_valid.call_count == PasswordLimiter.LOCK_AFTER
        assert limiter.status() == (PasswordState.LOCKED, None)

    asyncio.run(_run())


def test_password_check_runs_in_executor() -> None:
    """While a hash is being computed, other coroutines on the event loop keep running."""
    limiter, _ = _limiter()
    hashing = threading.Event()
    release = threading.Event()

    def _slow_is_valid(password: str) -> bool:
        hashing.set()
        release.wait(timeout=5)
        return password == CORRECT

    account = MagicMock()
    account.is_valid.side_effect = _slow_is_valid

    async def _other_route() -> str:
        while not hashing.is_set():
            await asyncio.sleep(0.001)
        return "served"

    async def _run() -> None:
        check = asyncio.ensure_future(limiter.check(account, CORRECT))
        assert await asyncio.wait_for(_other_route(), timeout=2) == "served"
        assert not check.done()
        release.set()
        assert await check is True

    asyncio.run(_run())
