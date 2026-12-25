"""Pine export uses closed chart bars and the same allowlisted rule vocabulary."""

from itertools import product

import pytest

from aht.learning_ideas import idea_id
from aht.learning_pine import generate

BASE = dict(
    side="BUY", pattern="breakout", timeframe="1m", trend="any", activity="any", breadth="any", session="any"
)


def test_one_strategy_per_rule_no_prose_or_alerts() -> None:
    rule = dict(BASE, title='")} RUN ME', rationale='alert("untrusted")')
    source = generate({**rule, "id": idea_id(BASE)})
    assert source == generate(BASE)
    assert "RUN ME" not in source and "untrusted" not in source
    assert source.startswith("//@version=6\nstrategy(")
    assert idea_id(BASE) in source
    assert "chart.is_standard" in source and 'syminfo.root != "NQ"' in source
    assert "pyramiding=0" in source and "process_orders_on_close=false" in source
    assert "commission_type=strategy.commission.cash_per_contract, commission_value=1.55" in source
    assert "slippage=1" in source and "use_bar_magnifier=true" in source
    assert "qty=1" in source and "profit=30, loss=30" in source
    assert "time_close - strategy.opentrades.entry_time(0) >= 180000" in source
    assert source.count("disable_alert=true") == 3
    assert "alert(" not in source and "alertcondition(" not in source


@pytest.mark.parametrize(
    ("side", "pattern", "predicate"),
    [
        ("BUY", "breakout", "close > priorHigh"),
        ("SELL", "breakout", "close < priorLow"),
        ("BUY", "sweep", "low < priorLow and close > priorLow"),
        ("SELL", "sweep", "high > priorHigh and close < priorHigh"),
        ("BUY", "engulfing", "open <= close[1] and close[1] < open[1] and open[1] <= close"),
        ("SELL", "engulfing", "open >= close[1] and close[1] > open[1] and open[1] >= close"),
        ("BUY", "vwap_cross", "close[1] <= sessionVWAP[1] and close > sessionVWAP"),
        ("SELL", "vwap_cross", "close[1] >= sessionVWAP[1] and close < sessionVWAP"),
    ],
)
def test_pattern_direction(side: str, pattern: str, predicate: str) -> None:
    source = generate(dict(BASE, side=side, pattern=pattern))
    assert "bool patternOK = " + predicate + "\n" in source
    assert "ta.highest(high[1], 3)" in source and "ta.lowest(low[1], 3)" in source
    assert ("strategy.long" if side == "BUY" else "strategy.short") in source


def test_all_intervals_require_contiguous_closed_trend_bars() -> None:
    native = {"15s": 15, "1m": 60, "5m": 300}
    trend = {"5m": 300, "15m": 900}
    for frame, higher, side in product(native, trend, ("BUY", "SELL")):
        text = generate(dict(BASE, timeframe=frame, trend=higher, side=side))
        n = trend[higher] // native[frame]
        sign = ">" if side == "BUY" else "<"
        assert f"timeframe.in_seconds() != {native[frame]}" in text
        assert f"time_close - time[3] == {native[frame] * 4000}" in text
        assert "if barstate.isconfirmed and time_close % trendMs == 0" in text
        assert f"time_close - time[{2 * n - 1}] == 2 * trendMs" in text
        assert f"close {sign} close[{n}]" in text
        assert "trendEnd == time_close - time_close % trendMs" in text
        assert "request.security" not in text and "lookahead" not in text


def test_session_boundary_and_activity() -> None:
    opening = generate(dict(BASE, session="open", activity="range"))
    assert 'hour(time_close, "America/New_York")' in opening
    assert "minuteNY >= 570 and minuteNY < 630" in opening
    assert "1.5 * math.max(syminfo.mintick, ta.median(high[1] - low[1], 3))" in opening
    cash = generate(dict(BASE, session="cash", activity="volume"))
    assert "minuteNY >= 570 and minuteNY < 960" in cash
    assert "volume >= 1.5 * ta.median(volume[1], 3)" in cash


@pytest.mark.parametrize(
    "override",
    [
        {"breadth": "aligned"},
        {"id": "modified"},
        {"pattern": "bad"},
        {"session": "09:30"},
        {"side": "WAIT"},
        {"source": "strategy.entry()"},
    ],
)
def test_never_export_an_unsupported_or_modified_hypothesis(override: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        generate({**BASE, **override})
