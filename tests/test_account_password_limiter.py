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
import logging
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


def _limiter(
    account: t.Optional[MagicMock] = None,
) -> t.Tuple[PasswordLimiter, FakeClock]:
    clock = FakeClock()
    return PasswordLimiter(load_account=lambda: account, clock=clock), clock


async def _fail(limiter: PasswordLimiter) -> t.Optional[TooManyAttempts]:
    """Send one wrong password; the refusal it got, if any."""
    try:
        assert await limiter.check(WRONG_PASSWORD) is False
        return None
    except TooManyAttempts as e:
        return e


async def _fail_after_each_wait(
    limiter: PasswordLimiter, clock: FakeClock, times: int
) -> None:
    for _ in range(times):
        clock.now += PasswordLimiter.WAIT_SECONDS
        await _fail(limiter)


def test_wrong_passwords_below_the_limit_are_answered_false() -> None:
    """Wrong passwords short of SLOW_AFTER are counted and answered False, with no wait."""
    account = _account()
    limiter, _ = _limiter(account)

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(WRONG_PASSWORD) is False
        assert limiter.status() == (PasswordState.OPEN, None)

    asyncio.run(_run())


def test_slow_after_failure_starts_the_wait() -> None:
    """The SLOW_AFTER-th wrong password is answered with a slowed refusal and a WAIT_SECONDS wait."""
    account = _account()
    limiter, clock = _limiter(account)

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            await _fail(limiter)
        refusal = await _fail(limiter)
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
    account = _account()
    limiter, clock = _limiter(account)

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER):
            await _fail(limiter)
        hashes = account.is_valid.call_count

        clock.now += 1
        with pytest.raises(TooManyAttempts) as refusal:
            await limiter.check(CORRECT_PASSWORD)
        assert refusal.value.state is PasswordState.SLOWED
        assert refusal.value.retry_after == PasswordLimiter.WAIT_SECONDS - 1
        assert account.is_valid.call_count == hashes

        # Had the refused try counted, these would reach LOCK_AFTER and lock.
        await _fail_after_each_wait(
            limiter,
            clock,
            PasswordLimiter.LOCK_AFTER - PasswordLimiter.SLOW_AFTER - 1,
        )
        assert limiter.status()[0] is PasswordState.SLOWED
        await _fail_after_each_wait(limiter, clock, 1)
        assert limiter.status() == (PasswordState.LOCKED, None)

    asyncio.run(_run())


def test_correct_password_resets_count() -> None:
    """A correct password one failure short of the lock is accepted and clears the count."""
    account = _account()
    limiter, clock = _limiter(account)

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER - 1)
        clock.now += PasswordLimiter.WAIT_SECONDS
        assert await limiter.check(CORRECT_PASSWORD) is True
        assert limiter.status() == (PasswordState.OPEN, None)
        # Count back to 0: SLOW_AFTER - 1 more wrong ones neither wait nor lock.
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(WRONG_PASSWORD) is False

    asyncio.run(_run())


def test_lock_after_failure_locks() -> None:
    """The LOCK_AFTER-th wrong password locks: refused with no retry time, even with the right password."""
    account = _account()
    limiter, clock = _limiter(account)

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER - 1)
        clock.now += PasswordLimiter.WAIT_SECONDS
        refusal = await _fail(limiter)
        assert refusal is not None
        assert (refusal.state, refusal.retry_after) == (PasswordState.LOCKED, None)

        clock.now += 3600
        hashes = account.is_valid.call_count
        with pytest.raises(TooManyAttempts) as locked:
            await limiter.check(CORRECT_PASSWORD)
        assert locked.value.state is PasswordState.LOCKED
        assert account.is_valid.call_count == hashes

    asyncio.run(_run())


def test_wait_and_lock_are_logged_without_the_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Starting a wait and locking are logged with the count, never the password."""
    limiter, clock = _limiter(_account())

    with caplog.at_level(logging.INFO, logger="operate.account.password_limiter"):
        asyncio.run(_fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER))

    slowed = [r for r in caplog.records if r.levelno == logging.INFO]
    locked = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(slowed) == PasswordLimiter.LOCK_AFTER - PasswordLimiter.SLOW_AFTER
    assert f"after {PasswordLimiter.SLOW_AFTER} wrong" in slowed[0].getMessage()
    assert len(locked) == 1
    assert f"after {PasswordLimiter.LOCK_AFTER} wrong" in locked[0].getMessage()
    assert all(WRONG_PASSWORD not in r.getMessage() for r in caplog.records)


def test_reset_clears_the_lock() -> None:
    """Reset lifts the lock and clears the count."""
    account = _account()
    limiter, clock = _limiter(account)

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER)
        assert limiter.status()[0] is PasswordState.LOCKED
        limiter.reset()
        assert limiter.status() == (PasswordState.OPEN, None)
        assert await limiter.check(CORRECT_PASSWORD) is True

    asyncio.run(_run())


def test_parallel_burst_cannot_overshoot() -> None:
    """A parallel burst counts exactly SLOW_AFTER; repeated bursts never count more than LOCK_AFTER."""
    account = _account()
    limiter, clock = _limiter(account)

    async def _burst() -> None:
        await asyncio.gather(*(_fail(limiter) for _ in range(30)))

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
    hashing = threading.Event()
    release = threading.Event()

    def _slow_is_valid(password: str) -> bool:
        hashing.set()
        release.wait(timeout=5)
        return password == CORRECT_PASSWORD

    account = MagicMock()
    account.is_valid.side_effect = _slow_is_valid
    limiter, _ = _limiter(account)

    async def _other_route() -> str:
        while not hashing.is_set():
            await asyncio.sleep(0.001)
        return "served"

    async def _run() -> None:
        check = asyncio.ensure_future(limiter.check(CORRECT_PASSWORD))
        assert await asyncio.wait_for(_other_route(), timeout=2) == "served"
        assert not check.done()
        release.set()
        assert await check is True

    asyncio.run(_run())


def test_on_valid_runs_before_any_other_check() -> None:
    """Work run on a right password finishes before a check started meanwhile is answered."""
    account = _account()
    limiter, _ = _limiter(account)
    changing = threading.Event()
    release = threading.Event()
    order: t.List[str] = []

    def _is_valid(password: str) -> bool:
        if account.is_valid.call_count == 2:
            order.append("other")
        return password == CORRECT_PASSWORD

    account.is_valid.side_effect = _is_valid

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)
        order.append("change")

    async def _run() -> None:
        change = asyncio.ensure_future(
            limiter.check(CORRECT_PASSWORD, on_valid=_change)
        )
        while not changing.is_set():
            await asyncio.sleep(0.001)
        other = asyncio.ensure_future(limiter.check(CORRECT_PASSWORD))
        await asyncio.sleep(0.01)
        assert not other.done()
        assert account.is_valid.call_count == 1
        release.set()
        assert await change is True
        assert await other is True

    asyncio.run(_run())
    assert order == ["change", "other"]


def test_on_valid_does_not_run_for_a_wrong_password() -> None:
    """A wrong password runs no work and is counted."""
    limiter, _ = _limiter(_account())
    on_valid = MagicMock()

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            assert await limiter.check(WRONG_PASSWORD, on_valid=on_valid) is False
        with pytest.raises(TooManyAttempts):
            await limiter.check(WRONG_PASSWORD, on_valid=on_valid)

    asyncio.run(_run())
    on_valid.assert_not_called()


def test_count_is_cleared_before_on_valid_runs() -> None:
    """A right password whose work then fails still clears the count, and releases the lock."""
    limiter, _ = _limiter(_account())

    def _fails() -> None:
        raise ValueError("change failed")

    async def _run() -> None:
        for _ in range(PasswordLimiter.SLOW_AFTER - 1):
            await limiter.check(WRONG_PASSWORD)
        with pytest.raises(ValueError, match="change failed"):
            await limiter.check(CORRECT_PASSWORD, on_valid=_fails)
        assert limiter.status() == (PasswordState.OPEN, None)
        # Had the count stood, this wrong password would start the wait.
        assert await asyncio.wait_for(limiter.check(WRONG_PASSWORD), 2) is False

    asyncio.run(_run())


def test_run_then_reset_clears_the_lock_only_on_success() -> None:
    """The work runs even while locked; the count is cleared only if it succeeds."""
    account = _account()
    limiter, clock = _limiter(account)

    def _fails() -> None:
        raise ValueError("wrong seed phrase")

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER)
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
        (PasswordState.SLOWED, 0),
        (PasswordState.SLOWED, -1),
        (PasswordState.LOCKED, 5),
    ],
)
def test_refusal_rejects_impossible_states(
    state: PasswordState, retry_after: t.Optional[int]
) -> None:
    """A refusal is either slowed with a retry time or locked without one."""
    with pytest.raises(ValueError, match="Not a refusal"):
        TooManyAttempts(state=state, retry_after=retry_after)


@pytest.mark.parametrize(
    ("state", "retry_after"),
    [(PasswordState.SLOWED, 1), (PasswordState.LOCKED, None)],
)
def test_refusal_accepts_a_wait_of_one_second_and_the_lock(
    state: PasswordState, retry_after: t.Optional[int]
) -> None:
    """The shortest wait a refusal can carry is one second."""
    refusal = TooManyAttempts(state=state, retry_after=retry_after)
    assert (refusal.state, refusal.retry_after) == (state, retry_after)


def test_run_then_reset_runs_before_any_other_check() -> None:
    """A check started during the work waits for it, without checking the password meanwhile."""
    account = _account()
    limiter, _ = _limiter(account)
    changing = threading.Event()
    release = threading.Event()

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)

    async def _run() -> None:
        change = asyncio.ensure_future(limiter.run_then_reset(_change))
        while not changing.is_set():
            await asyncio.sleep(0.001)
        other = asyncio.ensure_future(limiter.check(CORRECT_PASSWORD))
        await asyncio.sleep(0.01)
        assert not other.done()
        assert account.is_valid.call_count == 0
        release.set()
        await change
        assert await other is True

    asyncio.run(_run())


def test_account_is_loaded_after_the_lock_is_taken() -> None:
    """A check queued behind a password change reads the account as the change left it."""
    before, after = _account(), _account()
    accounts = {"current": before}
    limiter = PasswordLimiter(load_account=lambda: accounts["current"])
    changing = threading.Event()
    release = threading.Event()

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)
        accounts["current"] = after

    async def _run() -> None:
        change = asyncio.ensure_future(
            limiter.check(CORRECT_PASSWORD, on_valid=_change)
        )
        while not changing.is_set():
            await asyncio.sleep(0.001)
        other = asyncio.ensure_future(limiter.check(CORRECT_PASSWORD))
        await asyncio.sleep(0.01)
        release.set()
        assert await change is True
        assert await other is True

    asyncio.run(_run())
    assert before.is_valid.call_count == 1
    assert after.is_valid.call_count == 1


def test_missing_account_is_a_wrong_password() -> None:
    """With no account to check against, the password is answered False."""
    limiter, _ = _limiter(None)

    async def _run() -> None:
        assert await limiter.check(CORRECT_PASSWORD) is False

    asyncio.run(_run())


def test_run_exclusive_then_reset_waits_for_a_change_then_clears_the_lock() -> None:
    """Work run exclusively waits for a change under way, and clears the lock once it succeeds."""
    account = _account()
    limiter, clock = _limiter(account)
    changing = threading.Event()
    release = threading.Event()
    order: t.List[str] = []

    def _change() -> None:
        changing.set()
        release.wait(timeout=5)
        order.append("change")

    async def _run() -> None:
        change = asyncio.ensure_future(
            limiter.check(CORRECT_PASSWORD, on_valid=_change)
        )
        while not changing.is_set():
            await asyncio.sleep(0.001)
        exclusive = asyncio.ensure_future(
            limiter.run_exclusive_then_reset(lambda: order.append("exclusive"))
        )
        await asyncio.sleep(0.01)
        assert not exclusive.done()
        release.set()
        await change
        await exclusive

        await _fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER)
        await limiter.run_exclusive_then_reset(lambda: None)
        assert limiter.status() == (PasswordState.OPEN, None)

    asyncio.run(_run())
    assert order == ["change", "exclusive"]


def test_run_exclusive_then_reset_keeps_the_lock_when_the_work_fails() -> None:
    """A failed change leaves the lock and the count as they were."""
    account = _account()
    limiter, clock = _limiter(account)

    def _fails() -> None:
        raise ValueError("recovery not complete")

    async def _run() -> None:
        await _fail_after_each_wait(limiter, clock, PasswordLimiter.LOCK_AFTER)
        with pytest.raises(ValueError, match="recovery not complete"):
            await limiter.run_exclusive_then_reset(_fails)
        assert limiter.status() == (PasswordState.LOCKED, None)

    asyncio.run(_run())
