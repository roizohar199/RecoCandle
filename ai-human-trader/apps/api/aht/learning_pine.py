"""Render one allowlisted NQ setup as an independent TradingView chart study.

The chart tests every closed bar. Platform fills and session VWAP approximate
the underlying trades. Results are deliberately separate from promotion data.
"""

from typing import Any

from . import learning_ideas
from .contracts import TIMEFRAMES

_PATTERNS = {
    "breakout": ("close > priorHigh", "close < priorLow"),
    "sweep": ("low < priorLow and close > priorLow", "high > priorHigh and close < priorHigh"),
    "engulfing": (
        "open <= close[1] and close[1] < open[1] and open[1] <= close",
        "open >= close[1] and close[1] > open[1] and open[1] >= close",
    ),
    "vwap_cross": (
        "close[1] <= sessionVWAP[1] and close > sessionVWAP",
        "close[1] >= sessionVWAP[1] and close < sessionVWAP",
    ),
}
_ACTIVITY = {
    "any": "true",
    "range": "(high - low) >= 1.5 * math.max(syminfo.mintick, ta.median(high[1] - low[1], 3))",
    "volume": "volume >= 1.5 * ta.median(volume[1], 3) and volume > 0 and volume[1] > 0 and volume[2] > 0 and volume[3] > 0",
}
_SESSION = {
    "any": "true",
    "open": "minuteNY >= 570 and minuteNY < 630",
    "cash": "minuteNY >= 570 and minuteNY < 960",
}


def generate(idea: dict[str, Any]) -> str:
    """Return Pine v6 source for the rule's native timeframe. Never embed user prose."""
    key = learning_ideas.idea_id(idea)
    if idea.get("id", key) != key:
        raise ValueError("Rule identifier does not match the supplied predicates")
    rule = learning_ideas._rule(idea)
    if rule.breadth != "any":
        raise ValueError("Synchronized historical equity breadth is unavailable for this chart study")
    seconds = TIMEFRAMES[rule.timeframe]
    long = rule.side == "BUY"
    pattern = _PATTERNS[rule.pattern][0 if long else 1]
    direction = "strategy.long" if long else "strategy.short"
    trend = "bool trendOK = true"
    if rule.trend != "any":
        # Higher-timeframe closes come from the final native bar exactly on the UTC boundary.
        # A gap inside either larger candle breaks the contiguous two-candle eligibility check.
        length = TIMEFRAMES[rule.trend]
        bars = length // seconds
        relation = ">" if long else "<"
        trend = f"""int trendMs = {length * 1000}
var int trendEnd = na
var bool aligned = false
if barstate.isconfirmed and time_close % trendMs == 0
    trendEnd := time_close
    aligned := time_close - time[{2 * bars - 1}] == 2 * trendMs and close {relation} close[{bars}]
bool trendOK = aligned and trendEnd == time_close - time_close % trendMs"""
    return f"""//@version=6
strategy("NQ {rule.side} {rule.timeframe} {rule.pattern} {key}", overlay=true, currency=currency.USD, initial_capital=1000000, pyramiding=0, default_qty_type=strategy.fixed, default_qty_value=1, commission_type=strategy.commission.cash_per_contract, commission_value=1.55, slippage=1, use_bar_magnifier=true, margin_long=0, margin_short=0, process_orders_on_close=false)
// Independent chart backtest. Signals on completed bars, fills on the next available tick.
// VWAP uses chart HLC3 instead of historical trade-by-trade prices.
// The three-minute exit rounds up to a chart bar close, including on five-minute charts.
if barstate.isfirst and (not chart.is_standard or syminfo.root != "NQ" or timeframe.in_seconds() != {seconds})
    runtime.error("Use standard CME_MINI:NQ1! candles on the {rule.timeframe} interval")
bool covered = time_close - time[3] == {seconds * 4000}
int minuteNY = hour(time_close, "America/New_York") * 60 + minute(time_close, "America/New_York")
float priorHigh = ta.highest(high[1], 3)
float priorLow = ta.lowest(low[1], 3)
float sessionVWAP = ta.vwap(hlc3)
bool patternOK = {pattern}
bool activityOK = {_ACTIVITY[rule.activity]}
bool sessionOK = {_SESSION[rule.session]}
{trend}
if barstate.isconfirmed
    if strategy.position_size != 0
        if time_close - strategy.opentrades.entry_time(0) >= 180000
            strategy.close("NQ", immediately=true, disable_alert=true)
    else if covered and sessionOK and patternOK and activityOK and trendOK
        strategy.entry("NQ", {direction}, qty=1, disable_alert=true)
        strategy.exit("Bracket", from_entry="NQ", profit=30, loss=30, disable_alert=true)
"""

