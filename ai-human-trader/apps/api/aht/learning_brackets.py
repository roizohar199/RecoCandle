"""One-NQ comparison of pre-entry relative brackets. No broker or desktop dependency.

Offsets are frozen at decision time. Both virtual brackets anchor to the same
later fill. Neither leg is moved after the fill, and there is no timed exit.
"""
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any

from . import exit_shadow, learning_rules
from .contracts import BookQuote, Tick
from .learning_replay import _Exit

Record = dict[str, Any]
_TICK = 0.25
_MAX_GAP = timedelta(seconds=4)


def _price(value: Any) -> bool:
    return type(value) in (int, float) and _TICK < value <= 10_000_000 and value % _TICK == 0


def plan(anchors: Record, side: str, bid: float, ask: float, expiry: str, at: datetime) -> Record | None:
    """Construct offsets solely from completed bars and the observable quote at the decision."""
    if (side not in ("BUY", "SELL") or not _price(bid) or not _price(ask) or bid > ask
            or at.utcoffset() is None or not isinstance(anchors, dict)
            or anchors.get("expiry") != expiry
            or anchors.get("cutoff_s") != int(at.timestamp()) // 15 * 15):
        return None
    reference = ask + _TICK if side == "BUY" else bid - _TICK
    try:
        candidate = exit_shadow.plan(anchors, side, reference)["tight"]
    except (TypeError, ValueError, OverflowError):
        return None
    # Avoid the 30-tick fallback when the pivot or the extremes are unknown.
    if (candidate["target_basis"] != "structure" or candidate["stop_basis"] != "structure"
            or candidate["planned_risk_usd"] > 250):
        return None
    stop, target = candidate["stop_price"], candidate["target_price"]
    if not (stop < bid <= ask < target if side == "BUY" else target < bid <= ask < stop):
        return None
    return {**candidate, "instrument": "NQ", "expiry": expiry, "quantity": 1, "side": side,
            "cutoff_s": anchors["cutoff_s"], "entry_reference": reference}


class Pair:
    """Track a fixed 30/30 and the frozen ticket independently through identical quotes."""

    def __init__(self, at: datetime, side: str, plan: Record):
        if (at.utcoffset() is None or side not in ("BUY", "SELL") or plan.get("side") != side
                or plan.get("instrument") != "NQ" or plan.get("quantity") != 1
                or plan.get("cutoff_s") != int(at.timestamp()) // 15 * 15
                or not _price(plan.get("entry_reference"))
                or any(type(plan.get(k)) is not int or not 1 <= plan[k] <= 48
                       for k in ("stop_ticks", "target_ticks"))):
            raise ValueError("Invalid frozen bracket")
        self._decision = self._last = at.astimezone(UTC)
        self._sign = 1 if side == "BUY" else -1
        self._plan = dict(plan)
        self._fixed: _Exit | None = None
        self._dynamic: _Exit | None = None
        self._entry: Record = {}
        self._result: Record | None = None

    def _bracket(self, sl: int, tp: int) -> _Exit:
        price = self._entry["entry_price"]
        return _Exit({"target_ticks": tp, "stop_ticks": sl,
                      "target_price": price + self._sign * _TICK * tp,
                      "stop_price": price - self._sign * _TICK * sl})

    def _finish(self, stamp: datetime, error: str | None = None) -> Record:
        if self._result is not None:
            return self._result
        fixed = self._fixed.result if self._fixed else None
        dynamic = self._dynamic.result if self._dynamic else None
        result: Record = {"side": self._plan["side"], "plan": self._plan, **self._entry, "fee_usd": 3.10,
                          "closed_at": stamp.isoformat(), "fixed": fixed, "dynamic": dynamic, "reason": error,
                          "status": "invalid", "exit_kind": None, "dynamic_exit_kind": None,
                          "net_usd": None, "dynamic_net_usd": None, "changed": False}
        if error is None and fixed and dynamic:
            result.update(status="closed", net_usd=fixed["net_usd"], dynamic_net_usd=dynamic["net_usd"],
                          exit_kind=fixed["exit_kind"], dynamic_exit_kind=dynamic["exit_kind"],
                          changed=fixed["net_usd"] != dynamic["net_usd"])
        self._result = result
        return result

    def interrupt(self, reason: str) -> Record:
        return self._finish(self._last, reason)

    def update(self, tick: Tick | BookQuote) -> Record | None:
        if self._result is not None:
            return self._result
        stamp = tick.timestamp.astimezone(UTC)
        if self._fixed is None and stamp <= self._decision:
            return None
        if stamp < self._last:
            return self._finish(self._last, "out_of_order")
        if self._fixed is None:
            if stamp - self._decision > _MAX_GAP:
                return self._finish(stamp, "entry_timeout")
            self._last = stamp
            if tick.bid is None or tick.ask is None:
                return None
            if not _price(tick.bid) or not _price(tick.ask) or tick.bid > tick.ask:
                return self._finish(stamp, "invalid_quote")
            fill = tick.ask + _TICK if self._sign == 1 else tick.bid - _TICK
            if fill <= 48 * _TICK:
                return self._finish(stamp, "invalid_fill")
            self._entry = {"entry_at": stamp.isoformat(), "entry_price": fill,
                           "entry_bid": tick.bid, "entry_ask": tick.ask}
            self._fixed = self._bracket(30, 30)
            self._dynamic = self._bracket(self._plan["stop_ticks"], self._plan["target_ticks"])
        if stamp - self._last > _MAX_GAP:
            return self._finish(stamp, "feed_gap")
        self._last = stamp
        quote = tick.bid if self._sign == 1 else tick.ask
        if quote is None or not _price(quote):
            return self._finish(stamp, "invalid_exit_quote")
        assert self._dynamic is not None
        for leg in (self._fixed, self._dynamic):
            leg.check(stamp, quote, self._entry["entry_price"], self._sign, timed_out=False)
        if self._fixed.result and self._dynamic.result:
            return self._finish(stamp)
        return None


def evaluate(rows: list[Record], *, through_day: str) -> Record:
    """Screen, confirm and monitor on separate NY days. No same-day use of a result."""
    # Keep every eligible frozen ticket in the denominator, including days when
    # every pair was interrupted. Restart records need not have a closing time.
    expected: dict[str, set[str]] = {}
    invalid: set[tuple[str, str]] = set()
    interrupted: set[tuple[str, str]] = set()
    # Reuse the original journal's identity, duplicate and time checks. The tight
    # column name is only an in-memory adapter to its paired money calculations.
    paired = []
    for row in rows:
        day, key = row.get("day"), row.get("decision_id")
        if not isinstance(day, str) or day > through_day or not isinstance(key, str):
            continue
        if row.get("eligible") is True:
            expected.setdefault(day, set()).add(key)
        if row.get("status") != "closed" or learning_rules._number(row.get("dynamic_net_usd")) is None:
            if row.get("eligible") is True:
                invalid.add((day, key))
                if row.get("reason") in ("feed_gap", "feed_timeout", "restart", "shutdown", "entry_timeout"):
                    interrupted.add((day, key))
            continue
        paired.append({**row, "tight_net_usd": row["dynamic_net_usd"]})
    signals, excluded = learning_rules._read(paired, through_day)
    excluded.update(invalid=len(invalid), interruptions=len(interrupted))
    by_day = {day: list(group) for day, group in groupby(signals, key=lambda s: s.day)}

    def report(sample: learning_rules._Window, missing: int) -> Record:
        return {**sample.report(), "missing": missing, "coverage_ok": missing * 10 <= sample.sample}

    total = learning_rules._Window()
    window = learning_rules._Window()
    total_missing = window_missing = 0
    stage = "gathering"
    events = []
    version = 1
    for day in sorted(expected):
        group = by_day.get(day, [])
        outcomes = [learning_rules._Outcome(s.key, s.net, s.tight, True, False)
                    for s in sorted(group, key=lambda r: (r.closed, r.key))
                    if s.tight is not None and (day, s.key) not in invalid]
        missing = len(expected[day]) - len(outcomes)
        total_missing += missing
        window_missing += missing
        total.add_day(outcomes)
        window.add_day(outcomes)
        covered = window_missing * 10 <= window.sample
        # Once in use, an outage can prevent the monitor from ever filling its
        # normal sample. Revoke at the first daily close with poor coverage.
        if not window.ready() and not (stage == "active" and not covered):
            continue
        if stage == "active":
            if not covered or not window.improves():
                stage = "rolled_back"
                version += 1
        elif not covered or not window.robust():
            stage = "gathering"
        elif stage == "validating":
            stage = "active"
            version += 1
        else:
            stage = "validating"
        events.append({"day": day, "status": stage, "version": version, "evidence": report(window, window_missing)})
        window = learning_rules._Window()
        window_missing = 0
    return {**report(total, total_missing), "active": stage == "active", "status": stage, "version": version,
            "pairs": total.sample, "dynamic_net_usd": total.alt.net / 100,
            "through_day": through_day, "window": report(window, window_missing), "events": events, "excluded": excluded}

