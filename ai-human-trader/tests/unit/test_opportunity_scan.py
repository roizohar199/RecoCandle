"""Local review hints only. These tests do not instantiate a desk, model or broker."""
from datetime import UTC, datetime, timedelta

import pytest

from aht.contracts import TIMEFRAMES, BookQuote, Tick, paper_contract
from aht.market import Market
from aht.opportunity_scan import OpportunityScanner

START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def moment(seconds):
    return START + timedelta(seconds=seconds)


def trade(market, seconds, price):
    now = moment(seconds)
    market.apply(Tick(timestamp=now, last=price, bid=price-.25, ask=price+.25, volume=1))
    return now


def prints(*prices):
    market = Market(paper_contract("NQ", "2027-03"))
    for index, price in enumerate(prices):
        trade(market, index * 15, price)
    return market


def history(frame, n=4):
    return [{"time": int(START.timestamp()) - i * TIMEFRAMES[frame],
             "open": 99.5, "close": 99.75, "high": 100, "low": 99}
            for i in range(n, 0, -1)]


@pytest.mark.parametrize(("price", "side"), [(101, "BUY"), (98, "SELL")])
def test_15s_breakout_needs_close_and_wakes_once(price, side):
    scan = OpportunityScanner()
    m = prints(99.5, 100, 99, price)
    assert not scan.update(m, moment(45))
    assert scan.update(m, trade(m, 60, price))
    event = scan.pending(m, moment(60))
    assert (event.frame, event.side, event.setup) == ("15s", side, "breakout")
    assert event.bar_time == int(moment(45).timestamp())
    assert not scan.update(m, trade(m, 61, price))
    assert scan.pending(m, moment(61)) == event
    scan.consume(event)
    assert scan.pending(m, moment(61)) is None
    assert not scan.update(m, trade(m, 62, price))


def test_close_below_previous_low_alone_does_not_trigger_a_short_review():
    # The standalone rule under study is not part of this scanner.
    scan = OpportunityScanner()
    m = prints(98, 100, 101, 100, 100)
    assert not scan.update(m, moment(60))
    assert scan.pending(m, moment(60)) is None


def test_gap_and_partial_first_candle_are_not_confirmation():
    m = prints(99.5, 100, 99, 101)
    assert not OpportunityScanner().update(m, trade(m, 75, 101))
    m = Market(paper_contract("NQ", "2027-03"))
    for t, p in ((2, 99.5), (15, 100), (30, 99), (45, 101), (60, 101)):
        trade(m, t, p)
    assert not OpportunityScanner().update(m, moment(60))


def test_deadline_never_slides_even_with_fresh_trades_and_quote_refreshes():
    scan = OpportunityScanner()
    m = prints(99.5, 100, 99, 101, 101)
    assert scan.update(m, moment(60))
    first = scan.pending(m, moment(60))
    for t in range(61, 68):
        assert not scan.update(m, trade(m, t, 101))
        assert scan.pending(m, moment(t)) == first
    assert not scan.update(m, trade(m, 68, 101))
    assert scan.pending(m, moment(68)) is None


def test_pending_rechecks_trade_and_book_and_discards_invalidated_hints():
    scan = OpportunityScanner()
    m = prints(99.5, 100, 99, 101, 101)
    assert scan.update(m, moment(60))
    m.apply_quote(BookQuote(timestamp=moment(60.2), quote_only=True, bid=103, ask=104.25))
    assert scan.pending(m, moment(60.2)) is None
    assert not scan.update(m, trade(m, 61, 101))
    assert scan.pending(m, moment(61)) is None
    scan = OpportunityScanner()
    assert scan.update(m, moment(61))
    assert scan.pending(m, trade(m, 62, 99.75)) is None


def test_expired_last_stale_side_and_future_ticks_cannot_trigger_calls():
    scan = OpportunityScanner()
    m = prints(99.5, 100, 99, 101, 101)
    assert not scan.update(m, moment(59.9))
    m.apply_quote(BookQuote(timestamp=moment(63), quote_only=True, bid=101, ask=101.25))
    assert not scan.update(m, moment(64.1))
    trade(m, 65, 101)
    m.apply_quote(BookQuote(timestamp=moment(65.1), quote_only=True, bid=101, ask=101.25, ask_at=moment(62)))
    assert not scan.update(m, moment(66.1))
    assert scan.update(m, trade(m, 67, 101))
    assert scan.pending(m, moment(71.1)) is None


def test_bounded_future_lead_allows_local_scan_without_refreshing_old_sides():
    m = prints(99.5, 100, 99, 101, 101)
    scan = OpportunityScanner(max_future_lead=0.5)
    assert not scan.update(m, moment(59.4))
    assert scan.update(m, moment(59.65))
    m.apply_quote(BookQuote(timestamp=moment(61), quote_only=True, bid=101, ask=101.25, ask_at=moment(57.2)))
    assert scan.pending(m, moment(61.4)) is None


@pytest.mark.parametrize(("breach","side"), [(98, "BUY"), (101, "SELL")])
def test_failed_break_hints_only_after_close_inside_prior_range(breach, side):
    m = prints(99, 100, 99.5, breach)
    scan = OpportunityScanner()
    assert not scan.update(m, trade(m, 57, 99.5))
    assert scan.update(m, trade(m, 60, 99.5))
    event = scan.pending(m, moment(60))
    assert (event.setup, event.side, event.frame) == ("sweep", side, "15s")


@pytest.mark.parametrize("frame", ["1m", "5m", "15m"])
@pytest.mark.parametrize(("price","side"), [(101, "BUY"), (98, "SELL")])
def test_closed_history_enables_fresh_break_without_simulating_trades(frame, price, side):
    m = prints(99.5)
    scan = OpportunityScanner()
    frames = {frame: history(frame), "15s": history("15s")}
    assert not scan.update(m, moment(0), frames=frames)
    assert scan.update(m, trade(m, 1, price))
    event = scan.pending(m, moment(1))
    assert (event.setup, event.frame, event.side) == ("breakout", frame, side)
    assert m.volume == m.sequence == 2
    assert len(m.bars[frame]) == len(m.bars["15s"]) == 1


def test_never_use_partial_history_or_forecast_an_unclosed_15s_candle():
    scan = OpportunityScanner()
    m = prints(101)
    frames = {"15s": history("15s"), "1m": history("1m")[:-1],
              "15m": [dict(b, time=b["time"] + 3600) for b in history("15m")]}
    assert not scan.update(m, moment(0), frames=frames)


def test_coalesce_simultaneous_timeframes_and_recheck_forming_break():
    scan = OpportunityScanner()
    m = prints(101)
    frames = {frame: history(frame) for frame in ("1m", "5m", "15m")}
    assert scan.update(m, moment(0), frames=frames)
    event = scan.pending(m, moment(.2))
    assert event.side == "BUY"
    scan.consume(event)
    assert not scan.update(m, trade(m, 1, 101))
    assert scan.pending(m, moment(1)) is None
    assert scan.update(m, trade(m, 2, 98))
    scan.consume(event)  # a delayed caller must not clear a different opportunity
    assert scan.pending(m, moment(2)).side == "SELL"


@pytest.mark.parametrize("use_cutoff", [False, True])
def test_model_completion_never_consumes_events_after_the_review_snapshot(use_cutoff):
    scan = OpportunityScanner()
    m = prints(101)
    frames = {"1m": history("1m"),
              "5m": [dict(b, high=101) for b in history("5m")],
              "15m": [dict(b, high=102) for b in history("15m")]}
    assert scan.update(m, moment(0), frames=frames)
    event = scan.pending(m, moment(0))
    assert event.frame == "1m"
    assert scan.update(m, trade(m, 1, 102))
    assert scan.update(m, trade(m, 2, 103))
    scan.consume(event, cutoff_at=moment(1.5) if use_cutoff else None)
    remaining = scan.pending(m, moment(2))
    assert remaining.frame == ("15m" if use_cutoff else "5m")
    scan.consume(remaining, cutoff_at=moment(2))
    assert scan.pending(m, moment(2)) is None


@pytest.mark.parametrize("frame", ["1m", "5m", "15m"])
def test_rollover_recognizes_an_unseen_confirmation_without_repeating_a_seen_one(frame):
    m = prints(101)
    earlier = OpportunityScanner()
    assert earlier.update(m, moment(0), frames={frame: history(frame)})
    earlier.consume(earlier.pending(m, moment(0)))
    t = trade(m, TIMEFRAMES[frame], 101)
    assert not earlier.update(m, t)
    late = OpportunityScanner()
    assert late.update(m, t, frames={frame: history(frame)})
    event = late.pending(m, t)
    assert (event.frame, event.bar_time) == (frame, int(START.timestamp()))
