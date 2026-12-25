import pytest

from aht.contracts import Candle
from aht.setup_breakouts import higher_timeframe_breakouts, short_reversal_confirmed
from aht.vision import ChartInput


def candle(time, high, low, close):
    return {"time": time, "high": high, "low": low, "close": close}


def reversal_bar(opened, close, low):
    return Candle(time=opened, open=101, high=102, low=low, close=close, volume=2, vwap=101)


@pytest.mark.parametrize(("close", "expected"), [(99, True), (99.75, True), (99.875, False), (100, False)])
def test_short_reversal_requires_a_full_tick_below_previous_low(close, expected):
    bars = [reversal_bar(30, 101, 100), reversal_bar(45, close, 99)]
    # A later forming or now-completed candle must never alter the answer at time 60.
    bars.extend([reversal_bar(60, 101, 97), reversal_bar(75, 96, 95)])
    assert short_reversal_confirmed(bars, 60, 0.25, 30) is expected
    assert short_reversal_confirmed(bars, 74.999, 0.25, 30) is expected


def test_short_reversal_never_uses_a_forming_close_or_falls_back_to_older_bars():
    bars = [reversal_bar(15, 101, 100), reversal_bar(30, 101, 100), reversal_bar(45, 99, 99)]
    assert not short_reversal_confirmed(bars, 59.999, 0.25, 15)
    assert short_reversal_confirmed(bars, 60, 0.25, 15)
    assert not short_reversal_confirmed(bars, 75, 0.25, 15)
    assert not short_reversal_confirmed([bars[0], bars[2]], 60, 0.25, 15)
    assert not short_reversal_confirmed([bars[1], bars[1], bars[2]], 60, 0.25, 15)
    assert not short_reversal_confirmed([bars[2], bars[1]], 60, 0.25, 15)


@pytest.mark.parametrize(("snapshot", "tick_size", "coverage"), [
    (60, 0.25, 30.001), (60, 0.25, None), (60, 0.25, float("nan")), (float("inf"), 0.25, 0),
    (60, float("nan"), 0), (60, float("inf"), 0), (60, 0, 0), (60, -0.25, 0),
])
def test_short_reversal_requires_known_coverage_and_valid_parameters(snapshot, tick_size, coverage):
    bars = [reversal_bar(30, 101, 100), reversal_bar(45, 99, 99)]
    assert not short_reversal_confirmed(bars, snapshot, tick_size, coverage)


def test_short_reversal_rejects_malformed_closed_candle():
    bars = [reversal_bar(30, 101, 100), reversal_bar(45, 99, 100)]
    assert not short_reversal_confirmed(bars, 60, 0.25, 0)


@pytest.mark.parametrize("timeframe,interval", [("5m", 300), ("15m", 900)])
@pytest.mark.parametrize("price,side", [(102.25, "BUY"), (97.75, "SELL")])
def test_breakout_requires_one_tick_beyond_two_completed_candles(timeframe, interval, price, side):
    candles = [candle(0, 102, 99, 100), candle(interval, 101, 98, 100)]
    current_time = 2 * interval
    active = ChartInput({timeframe: [*candles, candle(current_time, 104, 96, price)]}, "NQ", {})
    insufficient = ChartInput({timeframe: active.frames[timeframe][1:]}, "NQ", {})

    assert higher_timeframe_breakouts(active) == {(timeframe, current_time, side)}
    assert higher_timeframe_breakouts(insufficient) == set()


@pytest.mark.parametrize("price", [98, 98.25, 100, 101.75, 102])
def test_crossed_wicks_and_boundary_touches_do_not_trigger(price):
    charts = ChartInput({"5m": [candle(0, 102, 98, 100), candle(300, 101, 99, 100),
                                candle(600, 103, 97, price)]}, "NQ", {})

    assert higher_timeframe_breakouts(charts) == set()


def test_only_the_last_four_completed_candles_set_the_range_for_each_timeframe():
    candles_5m = [candle(0, 110, 95, 100)]
    for start in range(300, 1500, 300):
        candles_5m.append(candle(start, 102, 98, 100))
    candles_5m.append(candle(1500, 102.25, 100, 102.25))
    candles_15m = [candle(-900, 102, 98, 100), candle(0, 102, 98, 100), candle(900, 102.25, 98, 102.25)]
    charts = ChartInput({"5m": candles_5m, "15m": candles_15m}, "NQ", {})

    assert higher_timeframe_breakouts(charts) == {("5m", 1500, "BUY"), ("15m", 900, "BUY")}
