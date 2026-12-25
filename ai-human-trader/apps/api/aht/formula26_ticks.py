"""One-touch NQ 2.6 reversal evidence. Only trades build peaks and the 1s reference."""

from collections import deque
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from typing import Any, NamedTuple

from .setup_breakouts import NQ_TICK_SIZE as TICK

DYNAMIC_DISTANCE = 10.0
_TOUCH = 0.5
_MOVE = 2 * TICK
_QUIET = 0.25
_AGE = 8
_BAR = 15
_FRESH = 4


def _number(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _price(value: Any) -> bool:
    return _number(value) and value > 0 and value % TICK == 0


def _fall(level: float, high: float, prior: float, price: float) -> bool:
    return TICK <= level - price <= DYNAMIC_DISTANCE and price <= min(high, prior) - _MOVE


def proof_valid(proof: dict[str, Any], level: float, end: int, at: float, last: float,
                bid: float | None) -> bool:
    """Check the original snapshot for replay. A live order also requires TickWindow.valid."""
    if not isinstance(proof, dict) or not all(_number(v) for v in (end, at)):
        return False
    if not all(_price(v) for v in (level, last, bid)):
        return False
    prices = ("rise_from", "initial_high", "peak", "peak_bid", "prior_last", "prior_bid",
              "level", "trigger_last", "trigger_bid", "snapshot_bid")
    times = ("rise_from_at", "initial_high_at", "peak_at", "prior_at", "trigger_at", "confirmed_at")
    if not all(_price(proof.get(k)) for k in prices) or not all(_number(proof.get(k)) for k in times):
        return False
    high, peak, peak_bid = proof["initial_high"], proof["peak"], proof["peak_bid"]
    touch, top = proof["initial_high_at"], proof["peak_at"]
    trade_bid = proof["trigger_bid"]
    return bool(
        end % _BAR == 0 and end <= at <= end + _AGE
        and (level, end, at, last, bid) == (proof["level"], proof["confirmed_at"], proof["trigger_at"],
                                         proof["trigger_last"], proof["snapshot_bid"])
        and end - 2 * _BAR <= proof["rise_from_at"] < touch < end
        and high - proof["rise_from"] >= _MOVE
        and level - _TOUCH <= high <= peak <= level + _TOUCH
        and ((top == touch and peak == high) or end <= top) and top + _QUIET <= at
        and at - _FRESH <= proof["prior_at"] <= at - 1
        and _fall(level, peak, proof["prior_last"], last)
        and _fall(level, peak_bid, proof["prior_bid"], trade_bid)
        and bid is not None and _fall(level, peak_bid, proof["prior_bid"], bid)
        and proof.get("quiet_ms") == round((at - top) * 1000, 3)
        and proof.get("prior_rise_ticks") == (high - proof["rise_from"]) / TICK
        and proof.get("drop_last_ticks") == (peak - last) / TICK
        and proof.get("drop_bid_ticks") == (peak_bid - trade_bid) / TICK
        and proof.get("decline_last_ticks") == (proof["prior_last"] - last) / TICK
        and proof.get("decline_bid_ticks") == (proof["prior_bid"] - trade_bid) / TICK
    )


class _Trade(NamedTuple):
    at: float
    last: float
    bid: float | None


@dataclass(slots=True)
class _Bar:
    start: int
    peak: _Trade
    low: _Trade
    prior_low: _Trade | None = None
    before_peak: _Trade | None = None

    def update(self, trade: _Trade, previous: _Trade) -> None:
        # Prints with the same timestamp cannot prove the order of a rise.
        if trade.at > previous.at:
            self.prior_low = self.low
        if trade.last >= self.peak.last:
            self.peak, self.before_peak = trade, self.prior_low
        if trade.last < self.low.last:
            self.low = trade


class TickWindow:
    """Incremental summaries of two closed bars and the current bar, plus at most 4s of trades."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._bars: deque[_Bar] = deque(maxlen=3)
        self._recent: deque[_Trade] = deque(maxlen=65536)
        self._issued: deque[dict[str, Any]] = deque(maxlen=32)
        self._since: float | None = None

    def _clear(self) -> None:
        self._bars.clear()
        self._recent.clear()
        self._issued.clear()
        self._since = None

    def reset(self) -> None:
        with self._lock:
            self._clear()

    def append(self, at: float, last: float, bid: float | None) -> None:
        """Append a trade, never a book-only event. Missing Bid cannot serve as evidence."""
        with self._lock:
            if not _number(at) or not _price(last) or (self._recent and at < self._recent[-1].at):
                self._clear()
                return
            if self._since is None:
                self._since = at
            trade = _Trade(at, last, bid if _price(bid) else None)
            start = int(at) // _BAR * _BAR
            if self._bars and self._bars[-1].start == start:
                self._bars[-1].update(trade, self._recent[-1])
            else:
                self._bars.append(_Bar(start, trade, trade))
                self._issued.clear()
            while self._recent and self._recent[0].at < at - _FRESH:
                self._recent.popleft()
            self._recent.append(trade)

    def ready(self, at: float) -> bool:
        with self._lock:
            return (_number(at) and self._since is not None and self._since <= at - 2 * _BAR
                    and 0 <= at - self._recent[-1].at <= _FRESH)

    def _reference(self, at: float) -> _Trade | None:
        # Last observed trade at or before t-1, no interpolation or skipping a missing Bid.
        return next((t for t in reversed(self._recent) if at - _FRESH <= t.at <= at - 1), None)

    def trigger(self, level: float, end: int, at: float, last: float,
                bid: float | None) -> dict[str, Any] | None:
        """trigger_bid is the Bid on the actual print; snapshot_bid may be a newer quote."""
        with self._lock:
            if (not _price(level) or not _number(end) or not _number(at) or not end <= at <= end + _AGE
                    or not _price(last) or not _price(bid) or self._since is None or self._since > end - 2 * _BAR
                    or [b.start for b in self._bars] != [end - 2 * _BAR, end - _BAR, end]):
                return None
            trade = self._recent[-1]
            if trade.at != at or trade.last != last or trade.bid is None:
                return None
            first, second, live = self._bars
            touch, low = first.peak, first.before_peak
            if second.peak.last >= touch.last:
                touch, low = second.peak, first.low
                if second.before_peak and second.before_peak.last < low.last:
                    low = second.before_peak
            peak = live.peak if live.peak.last >= touch.last else touch
            if low is None or peak.bid is None or touch.bid is None or abs(touch.last - level) > _TOUCH:
                return None
            ref = self._reference(at)
            if ref is None or ref.bid is None:
                return None
            proof = dict(level=level, confirmed_at=end, trigger_at=at, trigger_last=last,
                         trigger_bid=trade.bid, snapshot_bid=bid, initial_high=touch.last,
                         initial_high_at=touch.at, rise_from=low.last, rise_from_at=low.at,
                         prior_rise_ticks=(touch.last - low.last) / TICK, peak=peak.last, peak_bid=peak.bid,
                         peak_at=peak.at, quiet_ms=round((at - peak.at) * 1000, 3),
                         drop_last_ticks=(peak.last - last) / TICK, drop_bid_ticks=(peak.bid - trade.bid) / TICK,
                         prior_at=ref.at, prior_last=ref.last, prior_bid=ref.bid,
                         decline_last_ticks=(ref.last - last) / TICK, decline_bid_ticks=(ref.bid - trade.bid) / TICK)
            if not proof_valid(proof, level, end, at, last, bid):
                return None
            self._issued.append(proof.copy())
            return proof

    def valid(self, proof: dict[str, Any], level: float, end: int, at: float,
              last: float, bid: float | None) -> bool:
        """Recheck the same trigger against the latest trade and live book before sending."""
        with self._lock:
            if (proof not in self._issued or proof["level"] != level or proof["confirmed_at"] != end
                    or not _number(at) or not proof["trigger_at"] <= at <= end + _AGE
                    or not _price(last) or bid is None or not _price(bid)):
                return False
            trade, top = self._recent[-1], self._bars[-1].peak
            if trade.last != last or trade.at > at or top.last > proof["peak"]:
                return False
            if top.last == proof["peak"] and top.at + _QUIET > at:
                return False
            ref = self._reference(at)
            return bool(ref and ref.at < trade.at and ref.bid is not None
                        and _fall(level, proof["peak"], ref.last, last)
                        and _fall(level, proof["peak_bid"], ref.bid, bid))
