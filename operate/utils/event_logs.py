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
# Failures in a row that a block range limit explains; after more, wait between requests.
_RANGE_FAILURES = 7
_WAIT_SECONDS = 1


def event_logs(  # pylint: disable=too-many-arguments
    eth: t.Any,
    contract: str,
    topics: t.Sequence[t.Optional[str]],
    first_block: int,
    last_block: int,
    skip_unreadable: bool = False,
) -> t.Iterator[t.Any]:
    """Logs of `contract`, newest first.

    RPCs word their range limits differently, so any failed request is repeated with half
    the blocks, and the range grows again after a success. A block that can't be read on
    its own raises the RPC's error, or is left out with `skip_unreadable`.
    """
    end, size, failures = last_block, _MAX_BLOCKS, 0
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
            size, failures = min(_MAX_BLOCKS, size * 2), 0
        except Exception as e:  # pylint: disable=broad-except
            failures += 1
            if size > 1:
                logger.debug(f"No logs of {size} blocks: {type(e).__name__}")
                size //= 2
                if failures > _RANGE_FAILURES:
                    time.sleep(_WAIT_SECONDS)
                continue
            if not skip_unreadable:
                raise
            logger.warning(f"No logs of block {end}: {type(e).__name__}")
            logs = []
        yield from reversed(logs)
        end = start - 1
