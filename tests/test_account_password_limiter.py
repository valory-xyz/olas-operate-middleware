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

from tests.constants import CORRECT_PASSWORD, FakeClock, WRONG_PASSWORD


def _account() -> MagicMock:
    account = MagicMock()
    account.is_valid.side_effect = lambda password: password == CORRECT_PASSWORD
    return account


def _limiter() -> t.Tuple[PasswordLimiter, FakeClock]:
    clock = FakeClock()
    return PasswordLimiter(clock=clock), clock


async def _fail(
    limiter: PasswordLimiter, account: MagicMock
) -> t.Optional[TooManyAttempts]:
    """Send one wrong password; the refusal it got, if any."""
    try:
        assert await limiter.check(lambda: account, WRONG_PASSWORD) is False
        return None
    except TooManyAttempts as e:
        return e


async def _fail_after_each_wait(
    limiter: PasswordLimiter, clock: FakeClock, account: MagicMock, times: int
) -> None:
    for _ in range(times):
        clock.now += PasswordLimiter.WAIT_SECONDS
        await _fail(limiter, account)


def test_wrong_passwords_below_the_limit_are_answered_false() -> None:
    """Wrong passwords short of SLOW_AFTER are counted and answered False, with no wait."""
    limiter, _ = _limiter()
    account = _account()

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(lambda: account, WRONG_PASSWORD) is False
        assert limiter.status() == (PasswordState.OPEN, None)

    asyncio.run(_run())


def test_slow_after_failure_starts_the_wait() -> None:
    """The SLOW_AFTER-th wrong password is answered with a slowed refusal and a WAIT_SECONDS wait."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            await _fail(limiter, account)
        refusal = await _fail(limiter, account)
        assert refusal is not None
        wait = PasswordLimiter.WAIT_SECONDS
        assert (refusal.state, refusal.retry_after) == (PasswordState.SLOWED, wait)
        assert limiter.status() == (PasswordState.SLOWED, wait)
        clock.now += wait - 0.5
        assert limiter.status() == (PasswordState.SLOWED, 1)
        clock.now += 0.5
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
            await limiter.check(lambda: account, CORRECT_PASSWORD)
        assert refusal.value.state is PasswordState.SLOWED
        assert refusal.value.retry_after == PasswordLimiter.WAIT_SECONDS - 1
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
    """A correct password one failure short of the lock is accepted and clears the count."""
    limiter, clock = _limiter()
    account = _account()

    async def _run() -> None:
        await _fail_after_each_wait(
            limiter, clock, account, PasswordLimiter.LOCK_AFTER - 1
        )
        clock.now += PasswordLimiter.WAIT_SECONDS
        assert await limiter.check(lambda: account, CORRECT_PASSWORD) is True
        assert limiter.status() == (PasswordState.OPEN, None)
        # Count back to 0: SLOW_AFTER - 1 more wrong ones neither wait nor lock.
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(lambda: account, WRONG_PASSWORD) is False

    asyncio.run(_run())


def test_lock_after_failure_locks() -> None:
    """The LOCK_AFTER-th wrong password locks: refused with no retry time, even with the right password."""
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
            await limiter.check(lambda: account, CORRECT_PASSWORD)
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
        assert await limiter.check(lambda: account, CORRECT_PASSWORD) is True

    asyncio.run(_run())


def test_parallel_burst_cannot_overshoot() -> None:
    """A parallel burst counts exactly SLOW_AFTER; repeated bursts never count more than LOCK_AFTER."""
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
        return password == CORRECT_PASSWORD

    account = MagicMock()
    account.is_valid.side_effect = _slow_is_valid

    async def _other_route() -> str:
        while not hashing.is_set():
            await asyncio.sleep(0.001)
        return "served"

    async def _run() -> None:
        check = asyncio.ensure_future(limiter.check(lambda: account, CORRECT_PASSWORD))
        assert await asyncio.wait_for(_other_route(), timeout=2) == "served"
        assert not check.done()
        release.set()
        assert await check is True

    asyncio.run(_run())


def test_on_valid_runs_before_any_other_check() -> None:
    """Work run on a right password finishes before a check started meanwhile is answered."""
    limiter, _ = _limiter()
    account = _account()
    changing = threading.Event()
    release = threading.Event()
    order: t.List[str] = []

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)
        order.append("change")

    async def _run() -> None:
        change = asyncio.ensure_future(
            limiter.check(lambda: account, CORRECT_PASSWORD, on_valid=_change)
        )
        while not changing.is_set():
            await asyncio.sleep(0.001)
        other = asyncio.ensure_future(limiter.check(lambda: account, CORRECT_PASSWORD))
        await asyncio.sleep(0.01)
        assert not other.done()
        assert account.is_valid.call_count == 1
        release.set()
        assert await change is True
        assert await other is True
        order.append("other")

    asyncio.run(_run())
    assert order == ["change", "other"]


def test_on_valid_does_not_run_for_a_wrong_password() -> None:
    """A wrong password runs no work and is counted."""
    limiter, _ = _limiter()
    on_valid = MagicMock()

    async def _run() -> None:
        assert await limiter.check(_account, WRONG_PASSWORD, on_valid=on_valid) is False

    asyncio.run(_run())
    on_valid.assert_not_called()


def test_run_then_reset_clears_the_lock_only_on_success() -> None:
    """The work runs in the pool even while locked; the count is cleared only if it succeeds."""
    limiter, clock = _limiter()
    account = _account()

    def _fails() -> None:
        raise ValueError("wrong seed phrase")

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, account, PasswordLimiter.LOCK_AFTER)
        with pytest.raises(ValueError, match="wrong seed phrase"):
            await limiter.run_then_reset(_fails)
        assert limiter.status() == (PasswordState.LOCKED, None)
        await limiter.run_then_reset(lambda: None)
        assert limiter.status() == (PasswordState.OPEN, None)

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("state", "retry_after"),
    [
        (PasswordState.OPEN, None),
        (PasswordState.OPEN, 5),
        (PasswordState.SLOWED, None),
        (PasswordState.LOCKED, 5),
    ],
)
def test_refusal_rejects_impossible_states(
    state: PasswordState, retry_after: t.Optional[int]
) -> None:
    """A refusal is either slowed with a retry time or locked without one."""
    with pytest.raises(ValueError, match="Not a refusal"):
        TooManyAttempts(state=state, retry_after=retry_after)


def test_run_then_reset_runs_before_any_other_check() -> None:
    """A check started during the work waits for it, without checking the password meanwhile."""
    limiter, _ = _limiter()
    account = _account()
    changing = threading.Event()
    release = threading.Event()

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)

    async def _run() -> None:
        change = asyncio.ensure_future(limiter.run_then_reset(_change))
        while not changing.is_set():
            await asyncio.sleep(0.001)
        other = asyncio.ensure_future(limiter.check(lambda: account, CORRECT_PASSWORD))
        await asyncio.sleep(0.01)
        assert not other.done()
        assert account.is_valid.call_count == 0
        release.set()
        await change
        assert await other is True

    asyncio.run(_run())


def test_account_is_loaded_after_the_lock_is_taken() -> None:
    """A check queued behind a password change reads the account as the change left it."""
    limiter, _ = _limiter()
    before, after = _account(), _account()
    accounts = {"current": before}
    changing = threading.Event()
    release = threading.Event()

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)
        accounts["current"] = after

    async def _run() -> None:
        change = asyncio.ensure_future(
            limiter.check(lambda: before, CORRECT_PASSWORD, on_valid=_change)
        )
        while not changing.is_set():
            await asyncio.sleep(0.001)
        other = asyncio.ensure_future(
            limiter.check(lambda: accounts["current"], CORRECT_PASSWORD)
        )
        await asyncio.sleep(0.01)
        release.set()
        assert await change is True
        assert await other is True

    asyncio.run(_run())
    assert before.is_valid.call_count == 1
    assert after.is_valid.call_count == 1


def test_missing_account_is_a_wrong_password() -> None:
    """With no account to check against, the password is answered False."""
    limiter, _ = _limiter()

    async def _run() -> None:
        assert await limiter.check(lambda: None, CORRECT_PASSWORD) is False

    asyncio.run(_run())
