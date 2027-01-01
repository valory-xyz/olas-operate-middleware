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

"""Tests for operate.utils.event_logs."""

import typing as t
from unittest.mock import MagicMock, call, patch

import pytest

from operate.operate_types import Chain
from operate.utils.event_logs import event_logs

_HEAD = 9_000_000


class _FakeRpc:
    """An RPC with a log in each given block, which limits the block range of a request."""

    def __init__(self, blocks: t.Sequence[int], max_range: int = 100_000) -> None:
        self.blocks = blocks
        self.max_range = max_range
        self.failures: t.List[Exception] = []
        self.unreadable: t.Set[int] = set()
        self.requests: t.List[t.Tuple[int, int]] = []

    def get_logs(self, request: t.Dict[str, t.Any]) -> t.List[int]:
        """Logs in the order of an RPC, oldest first."""
        start, end = int(request["fromBlock"], 16), int(request["toBlock"], 16)
        self.requests.append((start, end))
        if self.failures:
            raise self.failures.pop()
        if end - start + 1 > self.max_range:
            raise ValueError("range too large")
        if any(start <= block <= end for block in self.unreadable):
            raise ValueError("no such block")
        return [block for block in sorted(self.blocks) if start <= block <= end]


def _search(rpc: _FakeRpc, last_block: int = _HEAD, **kwargs: t.Any) -> t.List[int]:
    return list(
        event_logs(rpc, Chain.POLYGON, "0xRegistry", [None], 0, last_block, **kwargs)
    )


@pytest.fixture(name="sleep", autouse=True)
def sleep_() -> t.Iterator[MagicMock]:
    """The waits between failing requests."""
    with patch("operate.utils.event_logs.time.sleep") as sleep:
        yield sleep


@pytest.mark.parametrize("max_range", [100_000, 10_000])
def test_every_block_is_covered_newest_first(max_range: int, sleep: MagicMock) -> None:
    """Whatever range the RPC allows, all logs are found, and no block range is skipped."""
    blocks = [0, 5, 6, 4_000_000, _HEAD]
    assert _search(_FakeRpc(blocks, max_range)) == sorted(blocks, reverse=True)
    sleep.assert_not_called()


def test_range_grows_again_after_an_outage(sleep: MagicMock) -> None:
    """Failures in a row don't leave the search with a small range."""
    rpc = _FakeRpc([3])
    rpc.failures = [ConnectionError("rpc down")] * 12

    assert _search(rpc) == [3]

    assert len(rpc.requests) < 200
    assert sleep.call_args_list == [call(1)] * 4


def test_range_grows_only_after_successes_in_a_row() -> None:
    """A failure starts the count of successes again."""
    rpc = _FakeRpc([], max_range=30_000)
    get_logs = rpc.get_logs

    def _fail_seventh(request: t.Dict[str, t.Any]) -> t.List[int]:
        if len(rpc.requests) == 6:
            rpc.failures = [ConnectionError("rpc down")]
        return get_logs(request)

    with patch.object(rpc, "get_logs", side_effect=_fail_seventh):
        _search(rpc, 1_000_000)

    sizes = [end - start + 1 for start, end in rpc.requests]
    # The last request of 25_000 fails after four that work.
    assert sizes[:7] == [100_000, 50_000, *[25_000] * 5]
    assert sizes[7:13] == [*[12_500] * 5, 25_000]


def test_few_requests_fail_with_a_limited_range() -> None:
    """The search settles at a range the RPC allows."""
    rpc = _FakeRpc([], max_range=10_000)
    _search(rpc)
    failed = [end - start + 1 > rpc.max_range for start, end in rpc.requests]
    assert sum(failed) < len(failed) / 4


@pytest.mark.parametrize(("max_range", "left_out"), [(0, None), (10, None), (0, [])])
def test_search_that_cannot_be_finished_reports_the_error_of_the_rpc(
    max_range: int, left_out: t.Optional[t.List[int]]
) -> None:
    """An RPC that gives no logs, or only of a few blocks, isn't asked forever."""
    rpc = _FakeRpc([3], max_range=max_range)
    with pytest.raises(
        RuntimeError, match="on polygon stopped at blocks .*range too large"
    ):
        _search(rpc, left_out=left_out)
    assert len(rpc.requests) < 50


def test_unreadable_block_is_left_out_if_asked_for() -> None:
    """One block that can't be read doesn't hide the others."""
    rpc = _FakeRpc([1, 500, 900])
    rpc.unreadable = {500}

    with pytest.raises(RuntimeError, match="no such block"):
        _search(rpc, 1000)
    left_out: t.List[int] = []
    with patch("operate.utils.event_logs.logger") as logger:
        assert _search(rpc, 1000, left_out=left_out) == [900, 1]
    assert left_out == [500]
    assert "no such block" in logger.warning.call_args.args[0]


def test_each_unreadable_block_gets_its_own_attempts() -> None:
    """Blocks left out here and there don't add up to a failure."""
    rpc = _FakeRpc([1, 900])
    rpc.unreadable = {100, 200, 300, 400, 500, 600, 700}

    assert _search(rpc, 1000, left_out=[]) == [900, 1]
    for block in rpc.unreadable:
        assert rpc.requests.count((block, block)) >= 5


@pytest.mark.parametrize(("in_a_row", "found"), [(4, [900, 1]), (5, None)])
def test_search_stops_at_the_fifth_unreadable_block_in_a_row(
    in_a_row: int, found: t.Optional[t.List[int]]
) -> None:
    """An RPC without old blocks isn't asked for each of them."""
    rpc = _FakeRpc([1, 900])
    rpc.unreadable = set(range(500, 500 + in_a_row))

    if found is None:
        with pytest.raises(RuntimeError, match="stopped at blocks 500-500"):
            _search(rpc, 1000, left_out=[])
    else:
        assert _search(rpc, 1000, left_out=[]) == found


def test_long_search_logs_its_progress() -> None:
    """A search of many requests says how far it is."""
    with patch("operate.utils.event_logs.logger") as logger:
        _search(_FakeRpc([]), 1_000_000)
        logger.info.assert_not_called()

        rpc = _FakeRpc([], max_range=10_000)
        _search(rpc)

    assert logger.info.call_count == len(rpc.requests) // 100 > 5
    start, _ = rpc.requests[99]
    logger.info.assert_any_call(
        f"Searching 0xRegistry logs on polygon: {start}, down to 0"
    )
