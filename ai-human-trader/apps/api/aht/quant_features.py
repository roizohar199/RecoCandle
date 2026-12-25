"""Closed-bar NQ predictors, matching the offline Quant Stream.features definitions.

This is a pure reader. The normal live quote and execution checks are still required.
"""

from collections.abc import Iterable
from datetime import datetime, time, timedelta
from math import fsum, isfinite, sqrt

import numpy as np

from .contracts import CHICAGO, Candle, trading_day
from .history import CandleHistory
from .market import Market

FEATURES = (
    "atr", "rv", "expansion", "efficiency", "body", "wick_ratio", "break_strength", "rel_volume",
)


def _closed(source: Iterable[Candle], cutoff: int, width: int, count: int,
            coverage: float) -> list[Candle]:
    end = cutoff // width * width
    start = max(coverage, end - width * count)
    bars = [bar for bar in source if start <= bar.time < end]
    if not bars or bars[-1].time != end - width:
        return []
    previous = -1
    for bar in bars:
        if (bar.time <= previous or bar.time % width or bar.volume <= 0
                or not all(isfinite(v) and 0 < v <= 10_000_000 and v % .25 == 0
                           for v in (bar.low, bar.high, bar.open, bar.close))
                or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
            return []
        previous = bar.time
    return bars


def compute(market: Market, at: datetime, side: str, *,
            history: CandleHistory | None = None,
            context: dict[str, float | str | None] | None = None) -> dict[str, float] | None:
    """Use only completed same-session candles, never substitute minute data for 15s bars."""
    coverage = market.coverage_started_at
    if (side not in ("LONG", "SHORT") or market.contract.instrument != "NQ"
            or market.contract.tick_size != .25 or at.utcoffset() is None
            or coverage is None or coverage.utcoffset() is None):
        return None
    day = trading_day(at)
    if day.weekday() >= 5 or at.astimezone(CHICAGO).hour == 16:
        return None
    cutoff = int(at.timestamp())
    session = datetime.combine(day - timedelta(days=1), time(17), CHICAGO).timestamp()
    # Exclude the initial partial live candle. CandleHistory.chart can supply a
    # validated NT replacement for it and an earlier closed 1m history.
    live = max(session, coverage.timestamp())
    short = _closed(market.bars["15s"], cutoff, 15, 5, live)
    if len(short) < 4:
        return None
    if history is not None and history.status()["minutes"]:
        data = history.chart(market, ("1m",), 32).frames["1m"]
        minutes = _closed((Candle.model_validate(b) for b in data), cutoff, 60, 30, session)
    else:
        minutes = _closed(market.bars["1m"], cutoff, 60, 30, live)
    if len(minutes) < 15:
        return None

    closes = np.array([b.close for b in minutes])
    highs = np.array([b.high for b in minutes])
    lows = np.array([b.low for b in minutes])
    tr = np.maximum(highs[1:], closes[:-1]) - np.minimum(lows[1:], closes[:-1])
    atr = float(tr[-14:].mean())
    path = np.diff(closes[-11:])
    length = float(np.abs(path).sum())
    if atr <= 0 or length <= 0:
        return None
    last = minutes[-1]
    body = last.close - last.open
    prior = short[-4:-1]
    strength = (short[-1].close - max(b.high for b in prior) if side == "LONG"
                else min(b.low for b in prior) - short[-1].close)
    values = (
        atr, float(np.diff(np.log(closes)).std()), float(tr[-1] / atr),
        float(abs(path.sum()) / length), body,
        (last.high - last.low - abs(body)) / max(.25, abs(body)),
        strength, float(last.volume / np.mean([b.volume for b in minutes[-15:-1]])),
    )
    if not all(isfinite(v) for v in values):
        return None
    if context is not None:
        returns = np.diff(np.log(closes))
        ratio = float(returns[-5:].std() / returns.std()) if returns.std() else None
        context["vol_ratio"] = ratio
        context["volatility"] = ("unknown" if ratio is None else "high" if ratio >= 1.3
                                 else "low" if ratio < .7 else "normal")
        context["regime"] = _regime(market, at, session, short, minutes, atr, values[2], values[3], context)
    return dict(zip(FEATURES, values, strict=True))


def _regime(market: Market, at: datetime, session: float, short: list[Candle], minutes: list[Candle],
            atr: float, expansion: float, efficiency: float, context: dict[str, float | str | None]) -> str:
    """Use closed bars for trend and momentum. Require a causal, complete profile for VWAP."""
    move = short[-1].close - short[-2].close
    context["move_15s"] = move
    if expansion > 1.5 and abs(move) > .5 * atr:
        return "expanding"
    if efficiency >= .55:
        return "trend"
    tick, coverage = market.tick, market.coverage_started_at
    if (tick and coverage and tick.timestamp < at and market.day == trading_day(at)
            and coverage.timestamp() <= session and market.volume and market.profile):
        vwap = market.notional / market.volume
        variance = fsum((level * .25 - vwap) ** 2 * n for level, n in market.profile.items()) / market.volume
        if variance > 0:
            z = (tick.last - vwap) / sqrt(variance)
            context["vwap_z"] = z
            if abs(z) > 1 and (minutes[-1].close - minutes[-2].close) * z < 0:
                return "mean_reverting"
    return "choppy" if efficiency < .18 else "range"
