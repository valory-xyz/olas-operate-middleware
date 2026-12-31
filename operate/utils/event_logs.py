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

logger = setup_logger(name="operate.utils.event_logs")

_MAX_BLOCKS = 100_000
# Smallest range worth going on with: a longer history would take days.
_MIN_BLOCKS = 500
_SUCCESSES_TO_GROW = 5
_ATTEMPTS = 5
_WAIT_SECONDS = 1


def event_logs(  # pylint: disable=too-many-arguments,too-many-locals
    eth: t.Any,
    contract: str,
    topics: t.Sequence[t.Optional[str]],
    first_block: int,
    last_block: int,
    skip_unreadable: bool = False,
) -> t.Iterator[t.Any]:
    """Logs of `contract`, newest first; `skip_unreadable` leaves out a few unreadable blocks."""
    min_size = 1 if skip_unreadable else _MIN_BLOCKS
    end, size = last_block, _MAX_BLOCKS
    successes = attempts = skipped = 0
    while end >= first_block:
        start = max(first_block, end - size + 1)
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
            logger.debug(f"No logs of {contract} in {start}-{end}: {type(e).__name__}")
            successes = 0
            if size > min_size:
                size = max(min_size, size // 2)
                continue
            attempts += 1
            if attempts < _ATTEMPTS:
                time.sleep(_WAIT_SECONDS)
                continue
            skipped += 1
            if not skip_unreadable or skipped == _ATTEMPTS:
                raise
            logger.warning(
                f"Left out {contract} logs in {start}-{end}: {type(e).__name__}"
            )
            logs = []
        else:
            successes += 1
            skipped = 0
            if successes == _SUCCESSES_TO_GROW:
                size, successes = min(_MAX_BLOCKS, size * 2), 0
        attempts = 0
        yield from reversed(logs)
        end = start - 1
