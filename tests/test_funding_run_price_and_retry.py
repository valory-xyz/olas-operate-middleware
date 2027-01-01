#!/usr/bin/env python3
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

"""Tests for the price limit and Retry of a funding run."""

import json
import time
import typing as t
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from web3.exceptions import Web3RPCError

from operate.bridge.providers.provider import (
    Provider,
    ProviderRequest,
    ProviderRequestStatus,
)
from operate.funding_run.manager import (
    ERROR_PRICE_ABOVE_SHOWN,
    FundingRunConflictError,
    FundingRunError,
    MESSAGE_AWAITING_CONFIRMATION,
    MESSAGE_PRICE_ABOVE_SHOWN,
    MESSAGE_QUOTE_FAILED,
    STEP_BRIDGE,
    STEP_NATIVE,
)
from operate.funding_run.models import (
    FundingRun,
    FundingRunStatus,
    FundingStepStatus,
)
from operate.ledger.profiles import OLAS
from operate.operate_types import Chain
from operate.serialization import BigInt

from tests.test_bridge_provider_signed_txs import (
    CRYPTO,
    FakeChain,
    chain_fixture,
)
from tests.test_funding_run_manager_unit import (  # noqa: F401
    BASE_USDC,
    EOA,
    Env,
    FakeBridge,
    FakeProvider,
    GAS,
    MODULE,
    NATIVE,
    POLYGON_OLAS,
    POLYGON_PUSD,
    POLYGON_USDC,
    _Crash,
    _all_succeed,
    _deposit_run,
    _logged,
    _no_rpc,
    _overfunded,
    _required,
)

__all__ = ["chain_fixture", "_no_rpc"]

SWAP_OLAS = f"swap:{POLYGON_OLAS}"
SWAP_PUSD = f"swap:{POLYGON_PUSD}"
DONE = ProviderRequestStatus.EXECUTION_DONE
NO_FAILED_WAIT = patch(f"{MODULE}.BALANCE_SYNC_SECONDS", -1)


def _expire_quotes(env: Env, run: FundingRun) -> FundingRun:
    """Make the next use of every quote ask for a new one."""
    run = env.reload(run)
    for request in run.source_requests + run.swap_requests:
        assert request.quote_data is not None
        request.quote_data.timestamp = 0
    run.store()
    return run


def _before_swaps(env: Env, **kwargs: t.Any) -> FundingRun:
    """A run whose source leg is sent and whose swap quotes have expired."""
    run = _overfunded(env, **{"extra": 0, **kwargs})
    _all_succeed(env)
    env.manager.tick()
    run = env.reload(run)
    assert run.swap_requests[0].execution_data is None
    return _expire_quotes(env, run)


def _stop(env: Env, run: FundingRun) -> t.Dict[str, t.Any]:
    """The price stop a run ends in."""
    run = env.tick_until(run, FundingRunStatus.FAILED)
    body = env.manager.run_json(run)
    assert body["error"]["error_code"] == ERROR_PRICE_ABOVE_SHOWN
    assert body["error"]["message"] == MESSAGE_PRICE_ABOVE_SHOWN
    return body["price_stop"]


def _stopped_at_first_swap(env: Env) -> t.Tuple[FundingRun, int]:
    """A run stopped before its OLAS swap, and how much that swap's price rose."""
    run = _before_swaps(env)
    rise = int(run.shown_buffer or 0) + 1
    env.bridge.rises[POLYGON_OLAS] = rise
    _stop(env, run)
    return env.reload(run), rise


class TestPriceLimit:
    """After the deposit arrived, every price must fit the amount shown."""

    @pytest.mark.parametrize("shares", [(1, 0), (2, 2)], ids=["one-swap", "two-swaps"])
    def test_rise_within_the_buffer_goes_on(
        self, tmp_path: Path, shares: t.Tuple[int, int]
    ) -> None:
        """Swaps share one buffer, and its last unit still counts."""
        env = Env(tmp_path)
        run = _before_swaps(env)
        buffer = int(run.shown_buffer or 0)
        assert buffer == run.buffer_amount
        for token, share in zip((POLYGON_OLAS, POLYGON_PUSD), shares):
            env.bridge.rises[token] = buffer // share if share else 0

        run = env.tick_until(run, FundingRunStatus.COMPLETED)

        assert env.bridge.executed == [POLYGON_OLAS, POLYGON_PUSD]
        assert sum(run.extra_costs.values()) <= buffer

    @pytest.mark.parametrize(
        ("olas", "pusd"), [(0.5, 0.6), (-39, 1)], ids=["both-rise", "one-falls"]
    )
    def test_extra_costs_together_above_the_buffer_stop_the_next_swap(
        self, tmp_path: Path, olas: float, pusd: float
    ) -> None:
        """The swap already done stays done, and a lower price adds no room."""
        env = Env(tmp_path)
        run = _before_swaps(env)
        buffer = int(run.shown_buffer or 0)
        env.bridge.rises = {
            POLYGON_OLAS: int(olas) if olas < 0 else int(buffer * olas),
            POLYGON_PUSD: buffer + 1 if pusd == 1 else int(buffer * pusd),
        }

        stop = _stop(env, run)

        run = env.reload(run)
        assert env.bridge.executed == [POLYGON_OLAS]
        assert run.step(SWAP_OLAS).status == FundingStepStatus.DONE
        assert t.cast(t.Dict[str, str], run.error)["step_id"] == SWAP_PUSD
        assert stop["new_amount"] == str(10 + env.bridge.rises[POLYGON_PUSD])

    def test_price_stop_says_what_is_needed(self, tmp_path: Path) -> None:
        """The stop names the coin, the address and the amounts of the stopped part."""
        env = Env(tmp_path)
        run, rise = _stopped_at_first_swap(env)
        stop = env.manager.run_json(run)["price_stop"]
        available = env.balances[(Chain.POLYGON, POLYGON_USDC)]

        quoted_at = stop.pop("next_refresh_at") - 180
        assert abs(quoted_at - time.time()) < 60
        assert stop == {
            "chain": "polygon",
            "token": POLYGON_USDC,
            "symbol": "USDC",
            "decimals": 6,
            "deposit_address": EOA,
            "new_amount": str(40 + rise),
            "available_amount": str(available),
            "missing_amount": str(max(0, 40 + rise - available)),
        }

    @pytest.mark.parametrize(("over", "stops"), [(0, False), (1, True)])
    def test_swap_paid_in_another_coin_counts_at_the_source_rate(
        self, tmp_path: Path, over: int, stops: bool
    ) -> None:
        """At two USDC per xDAI, half the buffer in xDAI is the whole buffer in USDC."""
        env = Env(tmp_path)
        gnosis_olas = OLAS[Chain.GNOSIS]
        kwargs: t.Dict = {
            "destination_chain": "gnosis",
            "amounts": {gnosis_olas: 10},
        }
        (probe,) = [
            r.params["to"]["amount"]
            for r in _deposit_run(Env(tmp_path / "probe"), **kwargs).source_requests
            if r.params["to"]["chain"] == "gnosis"
        ]
        env.bridge.rises[NATIVE] = probe
        run = _deposit_run(env, **kwargs)
        raw = _required(run) - int(run.buffer_amount or 0)
        run = _before_swaps(env, extra=raw - _required(run), **kwargs)
        env.balances[(Chain.GNOSIS, NATIVE)] = 10**30
        env.bridge.rises[gnosis_olas] = int(run.shown_buffer or 0) // 2 + over
        env.bridge.outcomes[gnosis_olas] = DONE

        if stops:
            assert _stop(env, run)["token"] == NATIVE
            assert env.bridge.executed == []
        else:
            env.tick_until(run, FundingRunStatus.COMPLETED)

    def test_overpaid_deposit_keeps_the_limit_shown(self, tmp_path: Path) -> None:
        """Money beyond the amount shown is not a yes to a higher price."""
        env = Env(tmp_path)
        run = _deposit_run(env)
        buffer = int(run.buffer_amount or 0)
        env.bridge.rises[POLYGON_USDC] = buffer + 1
        env.balances[(Chain.BASE, BASE_USDC)] = _required(run) + 10 * buffer
        _all_succeed(env)

        stop = _stop(env, run)

        env.sender.prepare_batch.assert_not_called()
        run = env.reload(run)
        assert stop["token"] == BASE_USDC
        assert run.step(STEP_BRIDGE).status == FundingStepStatus.FAILED
        assert int(stop["new_amount"]) == sum(
            int(run.start_prices[r.id]) for r in run.source_requests
        ) + (buffer + 1)
        assert stop["missing_amount"] == "0"
        assert int(stop["available_amount"]) == env.balances[
            (Chain.BASE, BASE_USDC)
        ] - int(run.usdc_gas_cap or 0)
        assert run.usdc_gas_cap

        env.manager.retry(run.id, stop["new_amount"])
        env.tick_until(run, FundingRunStatus.COMPLETED)
        env.sender.prepare_batch.assert_called_once()

    def test_rise_before_the_start_of_a_same_chain_run_stops_it(
        self, tmp_path: Path
    ) -> None:
        """No source leg contains the swap's new price, so it counts here."""
        env = Env(tmp_path)
        run = _deposit_run(
            env,
            source_chain="polygon",
            source_token=POLYGON_USDC,
            amounts={POLYGON_OLAS: 40},
        )
        buffer = int(run.buffer_amount or 0)
        env.bridge.rises[POLYGON_OLAS] = buffer + 1
        env.balances[(Chain.POLYGON, POLYGON_USDC)] = _required(run) + 10 * buffer
        _all_succeed(env)

        _stop(env, run)

        assert env.bridge.executed == []

    def test_rise_before_the_start_counts_once(self, tmp_path: Path) -> None:
        """The source leg that pays for the dearer swap already contains the rise."""
        env = Env(tmp_path)
        run = _deposit_run(env)
        buffer = int(run.buffer_amount or 0)
        env.bridge.rises[POLYGON_OLAS] = buffer
        env.balances[(Chain.BASE, BASE_USDC)] = _required(run) + 10 * buffer
        _all_succeed(env)

        env.tick_until(run, FundingRunStatus.COMPLETED)

    @pytest.mark.parametrize(("limit", "stops"), [(20, True), (21, False)])
    def test_converted_extra_cost_is_rounded_up(
        self, tmp_path: Path, limit: int, stops: bool
    ) -> None:
        """10 more xDAI at slightly over two USDC each cost 21 USDC, not 20."""
        env = Env(tmp_path)
        gnosis_olas = OLAS[Chain.GNOSIS]
        kwargs: t.Dict = {
            "destination_chain": "gnosis",
            "amounts": {gnosis_olas: 10},
        }
        probe = _deposit_run(Env(tmp_path / "probe"), **kwargs)
        (delivered,) = [
            r.params["to"]["amount"]
            for r in probe.source_requests
            if r.params["to"]["chain"] == "gnosis"
        ]
        env.bridge.rises[NATIVE] = delivered + 1
        run = _deposit_run(env, **kwargs)
        raw = _required(run) - int(run.buffer_amount or 0)
        run = _before_swaps(env, extra=raw - _required(run), **kwargs)
        run.shown_buffer = BigInt(limit)
        run.store()
        env.balances[(Chain.GNOSIS, NATIVE)] = 10**30
        env.bridge.rises[gnosis_olas] = 10
        env.bridge.outcomes[gnosis_olas] = DONE

        if stops:
            _stop(env, run)
        else:
            env.tick_until(run, FundingRunStatus.COMPLETED)

    @pytest.mark.parametrize("lacks", [0, 1])
    def test_native_swap_leaves_enough_for_gas(
        self, tmp_path: Path, lacks: int
    ) -> None:
        """Its price and its gas come from the same balance."""
        env = Env(tmp_path)
        run = _overfunded(
            env,
            extra=0,
            source_chain="polygon",
            source_token=NATIVE,
            amounts={POLYGON_OLAS: 40},
        )
        assert env.bridge.executed == []
        env.balances[(Chain.POLYGON, NATIVE)] = 40 + GAS - lacks

        with NO_FAILED_WAIT:
            if lacks:
                assert _stop(env, run)["missing_amount"] == "1"
                assert env.bridge.executed == []
            else:
                env.manager.tick()
                assert env.bridge.executed == [POLYGON_OLAS]

    @pytest.mark.parametrize(("waited", "stops"), [(120, False), (121, True)])
    def test_missing_coin_is_waited_for_two_minutes(
        self, tmp_path: Path, waited: int, stops: bool
    ) -> None:
        """Counted from the step that should have delivered it."""
        env = Env(tmp_path)
        run = _before_swaps(env)
        env.manager.tick()
        env.balances[(Chain.POLYGON, POLYGON_USDC)] = 0
        run = env.reload(run)
        finished = run.step(STEP_NATIVE).finished_at or 0
        assert finished
        assert env.bridge.executed == []

        with patch(f"{MODULE}._now", return_value=finished + waited):
            env.manager.tick()

        assert (env.reload(run).status == FundingRunStatus.FAILED) == stops

    def test_limit_survives_a_failed_final_quote(self, tmp_path: Path) -> None:
        """A quote that failed after the deposit arrived does not move the limit."""
        env = Env(tmp_path)
        run = _deposit_run(env)
        buffer = int(run.buffer_amount or 0)
        env.balances[(Chain.BASE, BASE_USDC)] = _required(run) + 10 * buffer
        env.bridge.fail_quote = True
        env.manager.tick()
        run = env.reload(run)
        assert run.status == FundingRunStatus.QUOTE_FAILED
        run.quoted_at = 0
        run.store()
        env.bridge.fail_quote = False
        env.bridge.rises[POLYGON_USDC] = 2 * buffer

        _stop(env, run)

        assert env.reload(run).shown_buffer == buffer

    def test_missing_coin_is_waited_for_and_then_asked_for(
        self, tmp_path: Path
    ) -> None:
        """A price within the limit still stops if the wallet lacks the coin."""
        env = Env(tmp_path)
        run = _before_swaps(env)
        params = run.source_requests[0].params
        arriving_from, arriving = params["from"], params["to"]
        assert arriving["token"] == POLYGON_USDC
        env.balances[(Chain.POLYGON, POLYGON_USDC)] = 15 - int(
            arriving_from.get("amount", arriving["amount"])
        )
        for _ in range(3):
            env.manager.tick()
        run = env.reload(run)
        assert run.status == FundingRunStatus.PROCESSING
        assert run.step(SWAP_OLAS).status == FundingStepStatus.PENDING

        with NO_FAILED_WAIT:
            stop = _stop(env, run)
        assert (stop["new_amount"], stop["available_amount"]) == ("40", "15")
        assert stop["missing_amount"] == "25"

        env.balances[(Chain.POLYGON, POLYGON_USDC)] += 35
        env.manager.tick()
        stop = env.manager.run_json(env.reload(run))["price_stop"]
        assert stop["available_amount"] == "50"
        assert stop["missing_amount"] == "0"

        env.manager.retry(run.id, "40")
        env.tick_until(run, FundingRunStatus.COMPLETED)

    def test_unreadable_balance_keeps_the_last_one(self, tmp_path: Path) -> None:
        """A failed lookup leaves a stopped run as it is."""
        env = Env(tmp_path)
        run, _ = _stopped_at_first_swap(env)
        env.wallet.get_balance.side_effect = ConnectionError("rpc down")

        env.manager.tick()

        assert env.reload(run).price_stop == run.price_stop
        assert _logged(env, "balance lookup failed")

    @pytest.mark.parametrize("action", ["retry", "refresh_quote"])
    def test_fresh_price_sends_nothing(self, tmp_path: Path, action: str) -> None:
        """Without an accepted amount the run only learns the new price."""
        env = Env(tmp_path)
        run, rise = _stopped_at_first_swap(env)
        env.bridge.rises[POLYGON_OLAS] = rise + 5

        run = getattr(env.manager, action)(run.id)
        env.manager.tick()

        assert env.reload(run).status == FundingRunStatus.FAILED
        assert env.bridge.executed == []
        body = env.manager.run_json(env.reload(run))
        assert body["price_stop"]["new_amount"] == str(40 + rise + 5)
        assert body["error"]["error_code"] == ERROR_PRICE_ABOVE_SHOWN
        assert run.step(SWAP_OLAS).status == FundingStepStatus.FAILED

    @pytest.mark.parametrize("accepted", [False, True])
    def test_failed_fresh_price_keeps_the_stop(
        self, tmp_path: Path, accepted: bool
    ) -> None:
        """Without a new quote nothing is sent, whatever was accepted."""
        env = Env(tmp_path)
        run, rise = _stopped_at_first_swap(env)
        run = _expire_quotes(env, run)
        env.bridge.no_quote_for = {POLYGON_OLAS}

        run = env.manager.retry(run.id, str(40 + rise) if accepted else None)

        assert run.status == FundingRunStatus.FAILED
        body = env.manager.run_json(run)
        assert body["price_stop"]["new_amount"] == str(40 + rise)
        assert body["error"]["message"] == MESSAGE_QUOTE_FAILED
        assert body["error"]["error_code"] == ERROR_PRICE_ABOVE_SHOWN
        assert env.bridge.executed == []

    def test_accepted_amount_is_sent(self, tmp_path: Path) -> None:
        """The run goes on at the accepted price."""
        env = Env(tmp_path)
        run, rise = _stopped_at_first_swap(env)
        env.balances[(Chain.POLYGON, POLYGON_USDC)] += rise

        run = env.manager.retry(run.id, str(40 + rise))

        assert run.status == FundingRunStatus.PROCESSING
        assert env.manager.run_json(run)["price_stop"] is None
        env.tick_until(run, FundingRunStatus.COMPLETED)

    def test_price_above_the_accepted_amount_stops_again(self, tmp_path: Path) -> None:
        """One unit more than accepted is not accepted."""
        env = Env(tmp_path)
        run, rise = _stopped_at_first_swap(env)
        env.balances[(Chain.POLYGON, POLYGON_USDC)] += 2 * rise
        run = env.manager.retry(run.id, str(40 + rise))
        _expire_quotes(env, run)
        env.bridge.rises[POLYGON_OLAS] = rise + 1

        stop = _stop(env, run)

        assert stop["new_amount"] == str(40 + rise + 1)
        assert env.bridge.executed == []

    def test_expired_price_is_renewed_before_it_is_accepted(
        self, tmp_path: Path
    ) -> None:
        """Accepting an old price does not accept the one that replaced it."""
        env = Env(tmp_path)
        run, rise = _stopped_at_first_swap(env)
        env.balances[(Chain.POLYGON, POLYGON_USDC)] += 2 * rise
        _expire_quotes(env, run)
        env.bridge.rises[POLYGON_OLAS] = rise + 1

        env.manager.retry(run.id, str(40 + rise))

        assert _stop(env, run)["new_amount"] == str(40 + rise + 1)
        assert env.bridge.executed == []

    @pytest.mark.parametrize(
        "accepted", ["0", "-1", "1.5", "", "abc", "٣", "1" * 79, 5, True, ["1"]]
    )
    def test_invalid_accepted_amount_is_refused(
        self, tmp_path: Path, accepted: t.Any
    ) -> None:
        """Only a positive whole number, as a string, is an amount."""
        env = Env(tmp_path)
        run, _ = _stopped_at_first_swap(env)

        with pytest.raises(FundingRunError):
            env.manager.retry(run.id, accepted)

        assert env.reload(run) == run
        assert env.bridge.executed == []

    def test_restart_keeps_the_price_stop(self, tmp_path: Path) -> None:
        """A new process shows the same stop and the same amounts."""
        env = Env(tmp_path)
        run, _ = _stopped_at_first_swap(env)
        before = env.manager.run_json(run)

        restarted = Env(tmp_path)
        restarted.balances.update(env.balances)
        restarted.manager.tick()

        active = restarted.manager.active_run()
        assert active is not None
        assert restarted.manager.run_json(active) == before

    def test_cancelled_price_stop_is_over(self, tmp_path: Path) -> None:
        """Nothing was sent for the stopped part, so the run can be cancelled."""
        env = Env(tmp_path)
        run, _ = _stopped_at_first_swap(env)

        run = env.manager.cancel(run.id)

        assert env.manager.run_json(run)["price_stop"] is None

    def test_cross_chain_usdc_leftover_leaves_in_the_one_transaction(
        self, tmp_path: Path
    ) -> None:
        """The surplus crosses as USDC and is there for the Safe step to move."""
        env = Env(tmp_path)
        run = _overfunded(env, extra=1_000)
        _all_succeed(env)

        run = env.tick_until(run, FundingRunStatus.COMPLETED)

        env.sender.prepare_batch.assert_called_once()
        assert env.manager.run_json(run)["quote"]["leftover_symbol"] == "USDC"
        assert env.balances[(Chain.POLYGON, POLYGON_USDC)] == (
            int(run.buffer_amount or 0) + 1_000
        )
        env.wallet.create_safe_and_transfer_excess.assert_called_once()

    def test_same_chain_usdc_leftover_stays_usdc(self, tmp_path: Path) -> None:
        """On the same chain the surplus is simply not swapped."""
        env = Env(tmp_path)
        run = _overfunded(
            env,
            extra=1_000,
            source_chain="polygon",
            source_token=POLYGON_USDC,
            amounts={POLYGON_OLAS: 40},
        )
        assert env.manager.run_json(run)["quote"]["leftover_symbol"] == "USDC"
        _all_succeed(env)

        env.tick_until(run, FundingRunStatus.COMPLETED)

        assert not any("amount" in p["from"] for p in env.bridge.quoted)
        assert env.balances[(Chain.POLYGON, POLYGON_USDC)] >= 1_000

    def test_surplus_shrinks_when_a_retry_costs_more(self, tmp_path: Path) -> None:
        """The swept leg never asks for more than what is there."""
        env = Env(tmp_path)
        run = _overfunded(env, extra=1_000)
        env.sender.prepare_batch.side_effect = RuntimeError("bundler down")
        env.manager.tick()
        env.sender.prepare_batch.side_effect = None
        env.bridge.rises[NATIVE] = 500

        env.manager.retry(run.id)
        env.manager.tick()

        run = env.reload(run)
        prices = [
            env.manager._price(r)  # pylint: disable=protected-access
            for r in run.source_requests
        ]
        assert run.source_requests[0].execution_data is not None
        assert sum(prices) + int(run.usdc_gas_cap or 0) == run.received_amount

    @pytest.mark.parametrize(("over", "stops"), [(0, False), (1, True)])
    def test_run_from_before_the_update_keeps_its_own_buffer(
        self, tmp_path: Path, over: int, stops: bool
    ) -> None:
        """Without stored prices, the old quote and the stored buffer are the limit."""
        env = Env(tmp_path)
        run = _before_swaps(env)
        data = json.loads(run.path.read_text())
        for name in (
            "shown_buffer",
            "start_prices",
            "extra_costs",
            "price_stop",
            "direct_amount",
        ):
            del data[name]
        run.path.write_text(json.dumps(data))
        env.bridge.rises[POLYGON_OLAS] = int(run.buffer_amount or 0) + over

        if stops:
            _stop(env, run)
        else:
            env.tick_until(run, FundingRunStatus.COMPLETED)

    def test_waiting_run_from_before_the_update_completes(self, tmp_path: Path) -> None:
        """The amount shown before the update is still enough."""
        env = Env(tmp_path)
        run = _overfunded(env, extra=0)
        data = json.loads(run.path.read_text())
        for name in ("shown_buffer", "start_prices", "extra_costs", "direct_amount"):
            del data[name]
        run.path.write_text(json.dumps(data))
        _all_succeed(env)

        env.tick_until(run, FundingRunStatus.COMPLETED)

    def test_price_that_cannot_be_built_is_not_sent(self, tmp_path: Path) -> None:
        """A quote whose transactions cannot be built has no price to compare."""
        env = Env(tmp_path)
        run = _before_swaps(env)
        data = json.loads(run.path.read_text())
        data["start_prices"] = {}
        data["shown_buffer"] = 39
        run.path.write_text(json.dumps(data))

        def _requirements(request: ProviderRequest) -> t.Dict:
            request.status = ProviderRequestStatus.QUOTE_FAILED
            return {"polygon": {EOA: {NATIVE: 0, POLYGON_USDC: 0}}}

        with patch.object(env.bridge.provider, "requirements", _requirements):
            run = env.tick_until(run, FundingRunStatus.FAILED)

        assert env.bridge.executed == []
        assert run.price_stop is None
        assert _logged(env, "has no start price")

        # Without the old price nobody can tell whether the new one fits.
        env.manager.retry(run.id)
        stop = _stop(env, run)
        assert env.bridge.executed == []
        env.manager.retry(run.id, stop["new_amount"])
        env.tick_until(run, FundingRunStatus.COMPLETED)


class ChainProvider(FakeProvider, Provider):
    """The fake quotes, sent through the real provider onto a fake chain."""

    execute = Provider.execute  # type: ignore[assignment]
    failure_state = Provider.failure_state  # type: ignore[assignment]
    get_txs = Provider.get_txs  # type: ignore[assignment]

    def __init__(self, bridge: FakeBridge, chain: FakeChain) -> None:
        """Sign with a real key."""
        FakeProvider.__init__(self, bridge)
        wallet_manager = MagicMock()
        wallet_manager.load.return_value.crypto = CRYPTO
        Provider.__init__(self, wallet_manager, "relay-provider", MagicMock())
        self.chain = chain
        self.approvals = False
        self.gives_up = True

    def _get_txs(
        self, provider_request: ProviderRequest, *args: t.Any, **kwargs: t.Any
    ) -> t.List[t.Tuple[str, t.Dict]]:
        (deposit,) = FakeProvider.get_txs(self, provider_request)
        tx = {
            **deposit[1],
            "to": CRYPTO.address,
            "data": "0x",
            "gas": 21_000,
            "maxFeePerGas": 1,
            "maxPriorityFeePerGas": 1,
            "chainId": 137,
        }
        approval = [("approve-0", {**tx, "value": 0})] if self.approvals else []
        return [*approval, (deposit[0], tx)]

    def status_json(self, provider_request: ProviderRequest) -> t.Dict:
        """Delivered once mined; otherwise still waiting for the deposit."""
        request = provider_request
        execution_data = request.execution_data
        assert execution_data is not None
        if request.status in (
            ProviderRequestStatus.EXECUTION_PENDING,
            ProviderRequestStatus.EXECUTION_UNKNOWN,
        ):
            mined = self.chain.receipts.get(t.cast(str, execution_data.from_tx_hash))
            if mined == 1:
                request.status = DONE
                self.bridge.settle(request)
            elif mined == 0 or self.gives_up:
                request.status = ProviderRequestStatus.EXECUTION_FAILED
            else:
                request.status = ProviderRequestStatus.EXECUTION_PENDING
        return {"tx_hash": execution_data.from_tx_hash}

    def _update_execution_status(self, provider_request: ProviderRequest) -> None:
        """Not used."""

    def _get_explorer_link(self, provider_request: ProviderRequest) -> t.Optional[str]:
        return None


def _chain_env(tmp_path: Path, chain: FakeChain) -> t.Tuple[Env, ChainProvider]:
    env = Env(tmp_path)
    provider = ChainProvider(env.bridge, chain)
    env.bridge.provider = provider
    env.bridge.execute_request = provider.execute  # type: ignore
    return env, provider


def _native_run(env: Env) -> FundingRun:
    """A run whose only step before the Safe is one bridge transaction."""
    return _overfunded(env, extra=0, source_token=NATIVE, amounts={NATIVE: 10**18})


def _lost(env: Env, chain: FakeChain) -> FundingRun:
    """A run that failed because its only transaction was not seen on the chain."""
    run = _native_run(env)
    chain.mines = [None]
    run = env.tick_until(run, FundingRunStatus.FAILED)
    assert len(chain.sent) == 1
    return run


def _hash_of(run: FundingRun) -> str:
    execution_data = run.source_requests[0].execution_data
    assert execution_data is not None
    return t.cast(str, execution_data.from_tx_hash)


class TestRetry:
    """A Retry never pays twice."""

    def test_transaction_mined_meanwhile_is_not_sent_again(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """The run goes on from a receipt that appeared after it failed."""
        env, _ = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        chain.mine(_hash_of(run))
        quoted = len(env.bridge.quoted)

        run = env.manager.retry(run.id)

        assert run.status == FundingRunStatus.PROCESSING
        assert run.step(STEP_BRIDGE).status == FundingStepStatus.DONE
        env.tick_until(run, FundingRunStatus.COMPLETED)
        assert len(chain.sent) == 1
        assert len(env.bridge.quoted) == quoted

    @pytest.mark.parametrize("gives_up", [True, False])
    def test_missing_transaction_is_sent_again_unchanged(
        self, tmp_path: Path, chain: FakeChain, gives_up: bool
    ) -> None:
        """Also when the bridge, asked for it, still waits for a deposit."""
        env, provider = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        provider.gives_up = gives_up
        quoted = len(env.bridge.quoted)

        run = env.manager.retry(run.id)
        env.tick_until(run, FundingRunStatus.COMPLETED)

        assert chain.sent == [chain.sent[0]] * 2
        assert len(env.bridge.quoted) == quoted

    @pytest.mark.parametrize("replaced", [False, True], ids=["reverted", "replaced"])
    def test_transaction_that_can_never_land_is_quoted_again(
        self, tmp_path: Path, chain: FakeChain, replaced: bool
    ) -> None:
        """After a revert, or once another transaction took its nonce."""
        env, provider = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        if replaced:
            provider.gives_up = False
            chain.nonce += 1
        else:
            chain.mine(_hash_of(run), status=0)
        quoted = len(env.bridge.quoted)

        run = env.manager.retry(run.id)
        assert len(env.bridge.quoted) == quoted + 1
        env.tick_until(run, FundingRunStatus.COMPLETED)

        assert len(set(chain.sent)) == 2

    def test_new_quote_of_a_retry_stays_within_the_limit(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """A Retry after a revert does not accept any price."""
        env, _ = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        chain.mine(_hash_of(run), status=0)
        env.bridge.rises[NATIVE] = int(run.shown_buffer or 0) + 1

        env.manager.retry(run.id)
        stop = _stop(env, run)

        assert stop["token"] == NATIVE
        assert len(chain.sent) == 1

    def test_unreadable_chain_sends_nothing(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """The run stays failed while the first transaction cannot be looked up."""
        env, _ = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        chain.read_error = ConnectionError("rpc down")
        quoted = len(env.bridge.quoted)

        run = env.manager.retry(run.id)
        env.manager.tick()

        assert run.status == FundingRunStatus.FAILED
        assert run.error == {
            "step_id": STEP_BRIDGE,
            "message": MESSAGE_AWAITING_CONFIRMATION,
        }
        assert len(chain.sent) == 1
        assert len(env.bridge.quoted) == quoted
        with pytest.raises(FundingRunConflictError):
            env.manager.cancel(run.id)

    def test_only_the_missing_one_of_two_transactions_is_sent(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """An approval that was mined is not repeated for its deposit."""
        env, provider = _chain_env(tmp_path, chain)
        provider.approvals = True
        run = _native_run(env)
        chain.mines = [1, None]
        run = env.tick_until(run, FundingRunStatus.FAILED)

        env.manager.retry(run.id)
        env.tick_until(run, FundingRunStatus.COMPLETED)

        approval, deposit, again = chain.sent
        assert deposit == again != approval

    def test_payment_that_was_never_signed_gets_a_new_quote(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """After the approval alone, the price is checked again."""
        env, provider = _chain_env(tmp_path, chain)
        provider.approvals = True
        run = _native_run(env)
        chain.send_errors = [None, Web3RPCError("insufficient funds for gas")]
        run = env.tick_until(run, FundingRunStatus.FAILED)
        env.bridge.rises[NATIVE] = int(run.shown_buffer or 0) + 1
        sent = len(chain.sent)

        env.manager.retry(run.id)
        _stop(env, run)

        assert len(chain.sent) == sent

    @pytest.mark.parametrize("swap", [False, True], ids=["source-leg", "swap"])
    def test_process_that_stops_before_sending_sends_the_stored_one(
        self, tmp_path: Path, chain: FakeChain, swap: bool
    ) -> None:
        """What was stored but never sent is what a Retry sends."""
        env, _ = _chain_env(tmp_path, chain)
        if swap:
            run = _overfunded(
                env,
                extra=0,
                source_chain="polygon",
                source_token=NATIVE,
                amounts={POLYGON_OLAS: 40},
            )
        else:
            run = _native_run(env)
        chain.send_errors = [t.cast(Exception, _Crash())]
        with pytest.raises(_Crash):
            env.manager.tick()
        (stored,) = chain.sent

        restarted, _ = _chain_env(tmp_path, chain)
        restarted.balances.update(env.balances)
        run = restarted.tick_until(run, FundingRunStatus.FAILED)
        assert chain.sent == [stored]

        restarted.manager.retry(run.id)
        restarted.tick_until(run, FundingRunStatus.COMPLETED)
        assert chain.sent == [stored, stored]
        assert restarted.bridge.quoted == []

    def test_only_the_failed_part_is_sent_again(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """A source part that was delivered is left alone."""
        env, _ = _chain_env(tmp_path, chain)
        with patch(f"{MODULE}.is_gas_abstracted", return_value=False):
            run = _overfunded(env, extra=0)
            chain.mines = [1, 0]
            run = env.tick_until(run, FundingRunStatus.FAILED)
            bridge_id = run.step(STEP_BRIDGE).request_ids
            assert t.cast(t.Dict[str, str], run.error)["step_id"] == STEP_NATIVE
            quoted = len(env.bridge.quoted)

            run = env.manager.retry(run.id)

            assert [p["to"]["token"] for p in env.bridge.quoted[quoted:]] == [NATIVE]
            assert run.step(STEP_BRIDGE).status == FundingStepStatus.DONE
            assert run.step(STEP_BRIDGE).request_ids == bridge_id
            env.manager.tick()
            assert len(chain.sent) == 3

    def test_cancel_after_a_resend_was_cut_short(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """Parts still waiting to be sent again do not keep the run alive."""
        env, _ = _chain_env(tmp_path, chain)
        with patch(f"{MODULE}.is_gas_abstracted", return_value=False):
            run = _overfunded(env, extra=0)
            chain.mines = [None, None]
            run = env.tick_until(run, FundingRunStatus.FAILED)
            env.manager.retry(run.id)
            chain.send_errors = [t.cast(Exception, _Crash())]
            with pytest.raises(_Crash):
                env.manager.tick()

            restarted, _ = _chain_env(tmp_path, chain)
            run = restarted.tick_until(run, FundingRunStatus.FAILED)

        assert restarted.manager.cancel(run.id).status == FundingRunStatus.CANCELLED

    def test_part_sent_before_an_error_is_not_sent_again(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """An error while sending one part fails the leg, not the part already out."""
        env, provider = _chain_env(tmp_path, chain)
        execute = provider.execute

        def _execute(request: ProviderRequest, on_signed: t.Any) -> None:
            if request.params["to"]["token"] == NATIVE:
                raise RuntimeError("no transactions")
            execute(request, on_signed)

        env.bridge.execute_request = _execute  # type: ignore[method-assign]
        with patch(f"{MODULE}.is_gas_abstracted", return_value=False):
            run = env.tick_until(_overfunded(env, extra=0), FundingRunStatus.FAILED)
            assert run.step(STEP_BRIDGE).status == FundingStepStatus.FAILED
            quoted = len(env.bridge.quoted)

            run = env.manager.retry(run.id)

        assert [p["to"]["token"] for p in env.bridge.quoted[quoted:]] == [NATIVE]
        assert run.step(STEP_BRIDGE).status == FundingStepStatus.DONE

    def test_one_refused_quote_sends_nothing(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """Both failed parts get a quote, or neither is sent; then Retry works again."""
        env, _ = _chain_env(tmp_path, chain)
        with patch(f"{MODULE}.is_gas_abstracted", return_value=False):
            run = _overfunded(env, extra=0)
            chain.mines = [0, 0]
            run = env.tick_until(run, FundingRunStatus.FAILED)
            requests = [r.id for r in run.source_requests]
            env.bridge.no_quote_for = {NATIVE}

            run = env.manager.retry(run.id)
            env.manager.tick()

            assert run.status == FundingRunStatus.FAILED
            assert t.cast(t.Dict, run.error)["message"] == MESSAGE_QUOTE_FAILED
            assert [r.id for r in env.reload(run).source_requests] == requests
            assert len(chain.sent) == 2
            assert _logged(env, "got no new quote")

            env.bridge.no_quote_for = set()
            env.manager.retry(run.id)
            env.manager.tick()
            assert len(chain.sent) == 4

    def test_user_op_is_recorded_only_for_the_parts_in_it(self, tmp_path: Path) -> None:
        """A part that was not batched stays unsent when the UserOp lands."""
        env = Env(tmp_path)
        run = _overfunded(env, extra=0)
        first, *others = run.source_requests

        env.manager._send_user_op(run, [first])  # pylint: disable=protected-access

        assert first.execution_data is not None
        assert all(r.execution_data is None for r in others)
        assert env.reload(run).sending_request_ids == []

    def test_old_run_with_a_hash_but_no_transaction_only_waits(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """A file from before the update loads, and nothing is sent in its place."""
        env, _ = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        data = json.loads(run.path.read_text())
        for name in ("shown_buffer", "start_prices", "extra_costs", "price_stop"):
            del data[name]
        execution_data = data["source_requests"][0]["execution_data"]
        del execution_data["signed_txs"], execution_data["tx_count"]
        run.path.write_text(json.dumps(data))
        quoted = len(env.bridge.quoted)

        run = env.manager.retry(run.id)
        env.manager.tick()

        assert run.status == FundingRunStatus.FAILED
        assert t.cast(t.Dict, run.error)["message"] == MESSAGE_AWAITING_CONFIRMATION
        assert len(chain.sent) == 1
        assert len(env.bridge.quoted) == quoted
        assert env.manager.cancel(run.id).status == FundingRunStatus.CANCELLED

    def test_unwritten_file_prevents_the_send(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """A transaction that did not reach the file is not sent."""
        env, provider = _chain_env(tmp_path, chain)
        run = _native_run(env)
        store = FundingRun.store

        def _store(stored: FundingRun) -> None:
            if stored.source_requests[0].execution_data is None:
                store(stored)

        with patch.object(FundingRun, "store", _store):
            env.manager.tick()

        assert not chain.sent
        assert env.reload(run).source_requests[0].execution_data is None
        assert "was not written" in str(t.cast(MagicMock, provider.logger).mock_calls)

    def test_raw_transaction_is_never_returned_or_logged(
        self, tmp_path: Path, chain: FakeChain
    ) -> None:
        """Only the run's file holds it."""
        env, provider = _chain_env(tmp_path, chain)
        run = _lost(env, chain)
        raw = chain.sent[0]

        assert raw in run.path.read_text()
        assert raw not in json.dumps(env.manager.run_json(run))
        assert raw not in repr(run)
        for logger in (env.logger, t.cast(MagicMock, provider.logger)):
            assert raw not in str(logger.mock_calls)
