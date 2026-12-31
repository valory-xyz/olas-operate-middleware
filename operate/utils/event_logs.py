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

"""Search of a contract's event logs through RPCs with different limits."""

import time
import typing as t

from aea.helpers.logging import setup_logger

from operate.operate_types import Chain

logger = setup_logger(name="operate.utils.event_logs")

_MAX_BLOCKS = 100_000
# With a smaller range, searching a whole chain takes too many requests.
_MIN_BLOCKS = 500
_SUCCESSES_TO_GROW = 5
_ATTEMPTS = 5
_MAX_UNREADABLE_IN_A_ROW = 5
_REQUESTS_PER_PROGRESS_LOG = 100
_WAIT_SECONDS = 1


def event_logs(  # pylint: disable=too-many-arguments,too-many-locals
    eth: t.Any,
    chain: Chain,
    contract: str,
    topics: t.Sequence[t.Optional[str]],
    first_block: int,
    last_block: int,
    left_out: t.Optional[t.List[int]] = None,
) -> t.Iterator[t.Any]:
    """Logs of `contract`, newest first.

    An unreadable block ends the search. With a list as `left_out`, it is added to
    the list and left out instead, unless too many come in a row.
    """
    searched = f"{contract} logs on {chain.value}"
    min_size = _MIN_BLOCKS if left_out is None else 1
    end, size = last_block, _MAX_BLOCKS
    successes = attempts = skipped = requests = 0
    while end >= first_block:
        start = max(first_block, end - size + 1)
        requests += 1
        if requests % _REQUESTS_PER_PROGRESS_LOG == 0:
            logger.info(f"Searching {searched}: {start}, down to {first_block}")
        try:
            logs = eth.get_logs(
                {
                    "address": contract,
                    "topics": list(topics),
                    "fromBlock": hex(start),
                    "toBlock": hex(end),
                }
            )
        except Exception as e:  # pylint: disable=broad-except
            # RPCs word their range limits differently, so any failure halves the range.
            logger.debug(f"No {searched} in {start}-{end}: {type(e).__name__}")
            successes = 0
            if size > min_size:
                size = max(min_size, size // 2)
                continue
            attempts += 1
            if attempts < _ATTEMPTS:
                time.sleep(_WAIT_SECONDS)
                continue
            skipped += 1
            if left_out is None or skipped == _MAX_UNREADABLE_IN_A_ROW:
                raise RuntimeError(
                    f"Search of {searched} stopped at blocks {start}-{end}: {e}"
                ) from e
            logger.warning(f"Left out {searched} in {start}-{end}: {type(e).__name__}")
            left_out.append(start)
            logs = []
        else:
            successes += 1
            skipped = 0
            if successes == _SUCCESSES_TO_GROW:
                size, successes = min(_MAX_BLOCKS, size * 2), 0
        attempts = 0
        yield from reversed(logs)
        end = start - 1
