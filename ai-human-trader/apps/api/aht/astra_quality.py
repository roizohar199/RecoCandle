"""Qualify a pending scanner hint for review against the same chart seen by Mini."""

import re
from datetime import datetime
from typing import Any

from .contracts import TIMEFRAMES
from .opportunity_scan import PENDING_SECONDS, Opportunity
from .setup_breakouts import NQ_TICK_SIZE, SHORT_LOOKBACK_BARS
from .vision import ChartInput


def _price(value: Any) -> bool:
    return type(value) in (float, int) and 0 < value <= 10_000_000 and value % NQ_TICK_SIZE == 0


def _closed(charts: ChartInput, frame: str, at: float, count: int) -> list[dict[str, Any]]:
    """Read only the contiguous, fully covered suffix ending at this quote's boundary."""
    width = TIMEFRAMES[frame]
    end = int(at) // width * width
    bars = charts.frames.get(frame)
    if not isinstance(bars, list):
        return []
    closed: list[dict[str, Any]] = []
    for bar in reversed(bars):
        if not isinstance(bar, dict) or type(bar.get("time")) is not int:
            return []
        if not closed and bar["time"] == end:
            continue
        if (bar["time"] != end - (len(closed) + 1) * width
                or charts.coverage_started_at is not None and not 0 <= charts.coverage_started_at <= bar["time"]):
            return []
        opening, high, low, close = (bar[k] for k in ("open", "high", "low", "close"))
        if (not all(_price(v) for v in (opening, high, low, close))
                or not low <= min(opening, close) <= max(opening, close) <= high):
            return []
        closed.append(bar)
        if len(closed) == count:
            return closed[::-1]
    return []


def _epoch(value: str) -> float:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("A scanner timestamp must be timezone-aware")
    return stamp.timestamp()


def quality_breakout(charts: ChartInput, quote_data: dict[str, Any],
                     opportunity: Opportunity | None) -> Opportunity | None:
    """An NQ breakout worth a second opinion. Never create a new signal here."""
    if (opportunity is None or opportunity.setup != "breakout" or opportunity.frame != "15s"
            or opportunity.side not in ("BUY", "SELL") or not _price(opportunity.level)
            or type(opportunity.bar_time) is not int or not isinstance(charts.label, str)
            or not re.fullmatch(r"NQ(?: 20[0-9]{2}-(?:03|06|09|12))?", charts.label)
            or not isinstance(charts.frames, dict) or "absorption_setup" in quote_data):
        return None
    try:
        at = _epoch(quote_data["timestamp"])
        detected = _epoch(opportunity.detected_at)
        book = _epoch(quote_data.get("book_at", quote_data["timestamp"]))
        if not 0 <= book - at <= 4 or not -4 <= at - detected < PENDING_SECONDS:
            return None
        fast = _closed(charts, "15s", at, SHORT_LOOKBACK_BARS + 1)
        slow = _closed(charts, "5m", at, 2)
        last, bid, ask = (quote_data[field] for field in ("last", "bid", "ask"))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    if (not fast or not slow or fast[-1]["time"] != opportunity.bar_time
            or detected < opportunity.bar_time + TIMEFRAMES["15s"]):
        return None
    if not all(_price(v) for v in (last, bid, ask)) or bid > ask:
        return None
    buy = opportunity.side == "BUY"
    sign = 1 if buy else -1
    level = max(b["high"] for b in fast[:-1]) if buy else min(b["low"] for b in fast[:-1])
    if (level == opportunity.level and sign * (slow[-1]["close"] - slow[-2]["close"]) > 0
            and sign * (fast[-1]["close"] - level) >= NQ_TICK_SIZE
            and sign * (last - level) >= NQ_TICK_SIZE
            and NQ_TICK_SIZE <= sign * ((ask if buy else bid) - level) <= 16 * NQ_TICK_SIZE):
        return opportunity
    return None
