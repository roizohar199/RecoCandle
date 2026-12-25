"""Frozen local market snapshots. No model or desktop in these tests."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from aht.astra_quality import quality_breakout
from aht.contracts import Tick, paper_contract
from aht.history import CandleHistory
from aht.market import Market
from aht.opportunity_scan import OpportunityScanner

START = datetime(2026, 12, 14, 12, tzinfo=UTC)
NOW = START + timedelta(minutes=11)


def snapshot(side="BUY"):
    market = Market(paper_contract("NQ", "2027-03"))
    for second, price in [(0, 100), (300, 100.25), (600, 99.5), (615, 100),
                          (630, 99), (645, 101), (660, 101)]:
        last = price if side == "BUY" else 200 - price
        market.apply(Tick(timestamp=START + timedelta(seconds=second), last=last,
                          bid=last - .25, ask=last + .25, volume=1))
    chart = CandleHistory().chart(market, ("15s", "5m"), 32)
    scanner = OpportunityScanner()
    assert scanner.update(market, NOW)
    event = scanner.pending(market, NOW)
    assert (event.frame, event.side, event.level) == ("15s", side, 100)
    return chart, market.tick.model_dump(mode="json"), event


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("ticks", [0, 1, 16, 17])
def test_executable_side_inside_one_to_sixteen_ticks(side, ticks):
    charts, quote, event = snapshot(side)
    # The best quote can have changed since the last trade.
    quote.update(book_at=(NOW + timedelta(milliseconds=30)).isoformat())
    if side == "BUY":
        quote.update(bid=99.75, ask=100 + ticks * .25)
    else:
        quote.update(bid=100 - ticks * .25, ask=100.25)
    expected = event if 1 <= ticks <= 16 else None
    assert quality_breakout(charts, quote, event) is expected


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_only_closed_bars_confirm_direction(side):
    charts, quote, event = snapshot(side)
    assert quality_breakout(charts, quote, event) is event
    for frame in ("15s", "5m"):
        charts.frames[frame][-1].update(open=100, high=100, low=100, close=100)
    assert quality_breakout(charts, quote, event) is event
    for frame in ("15s", "5m"):
        charts.frames[frame].pop()
    assert quality_breakout(charts, quote, event) is event


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("frame", ["15s", "5m"])
@pytest.mark.parametrize("condition", ["gap", "flat", "partial", "opposing", "invalid", "missing"])
def test_no_inference_over_gaps_or_wrong_direction(side, frame, condition):
    charts, quote, event = snapshot(side)
    bars = charts.frames[frame]
    if condition == "gap":
        del bars[-3]
    elif condition == "partial":
        charts = replace(charts, coverage_started_at=bars[-3]["time"] + .1)
    elif condition == "missing":
        del bars[-2]["open"]
    elif condition == "invalid":
        bars[-3]["high"] = float("nan")
    else:
        close = 100 if condition == "flat" else 98 if side == "BUY" else 102
        bars[-2].update(open=close, high=close, low=close, close=close)
    assert quality_breakout(charts, quote, event) is None


@pytest.mark.parametrize("change", [
    {"setup": "sweep"}, {"frame": "1m"}, {"bar_time": int(NOW.timestamp()) - 30},
    {"side": "SELL"}, {"side": "WAIT"}, {"level": 100.25},
    {"detected_at": (NOW - timedelta(seconds=1)).isoformat()}, {"detected_at": "bad"},
])
def test_exact_pending_breakout_required(change):
    charts, quote, event = snapshot()
    assert quality_breakout(charts, quote, None) is None
    assert quality_breakout(charts, quote, replace(event, **change)) is None


@pytest.mark.parametrize("change", [
    {"last": 100}, {"last": float("inf")}, {"last": 100.3}, {"ask": None}, {"bid": 102},
    {"bid": True}, {"absorption_setup": {}}, {"timestamp": "2026-12-14T12:11:00"},
    {"timestamp": (NOW + timedelta(seconds=8)).isoformat()},
    {"book_at": (NOW + timedelta(seconds=5)).isoformat()},
])
def test_price_book_and_timestamp_validation(change):
    charts, quote, event = snapshot()
    assert quality_breakout(charts, quote | change, event) is None


@pytest.mark.parametrize("label", ["MNQ 2027-03", "NQX", "", "NQ 2027-10"])
def test_nq_only(label):
    charts, quote, event = snapshot()
    assert quality_breakout(replace(charts, label=label), quote, event) is None
