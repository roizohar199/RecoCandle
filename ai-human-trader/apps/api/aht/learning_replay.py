"""Causal one-NQ simulation for directional decisions, including declined signals.

The caller supplies ticks from one dated contract and resets on bridge discontinuity.
Each decision has independent outcomes, not a position in an executable portfolio.
"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from . import exit_shadow
from .contracts import BookQuote, Tick

METHOD = (
    "הדמיית חוזה NQ אחד לכל איתות. כניסה בציטוט הראשון אחרי ההחלטה, "
    "קנייה ב־Ask ומכירה ב־Bid. יציאה בצד הנגדי. טיק לרעה בכניסה, בסטופ וביציאה "
    "אחרי 180 שניות. יעד במחיר היעד. עמלה של $3.10 לסיבוב. פער מעל 4 שניות פוסל מדידה פתוחה."
)
_TICK = 0.25
_POINT_USD = 20
ROUND_TURN_FEE_USD = 3.10
_HOLD = timedelta(seconds=180)
_MAX_GAP = timedelta(seconds=4)
_FOLLOW = timedelta(seconds=30)


@dataclass
class _Exit:
    levels: dict[str, Any]
    mfe_ticks: int = 0
    mae_ticks: int = 0
    result: dict[str, Any] | None = None

    def check(self, at: datetime, quote: float, entry: float, sign: int, timed_out: bool) -> None:
        if self.result is not None:
            return
        # Excursions mark the executable side, before hypothetical exit slippage.
        move = int(sign * (quote - entry) / _TICK)
        self.mfe_ticks = max(self.mfe_ticks, move)
        self.mae_ticks = max(self.mae_ticks, -move)
        if move <= -self.levels["stop_ticks"]:
            price, kind = quote - sign * _TICK, "SL"
        elif move >= self.levels["target_ticks"]:
            price, kind = self.levels["target_price"], "TP"
        elif timed_out:
            price, kind = quote - sign * _TICK, "time_exit"
        else:
            return
        gross = sign * (price - entry) * _POINT_USD
        self.result = {
            **self.levels, "exit_kind": kind, "exit_price": price, "exit_quote": quote,
            "closed_at": at.isoformat(), "mfe_ticks": self.mfe_ticks, "mae_ticks": self.mae_ticks,
            "gross_usd": gross, "net_usd": round(gross - ROUND_TURN_FEE_USD, 2),
        }


class FollowThrough:
    """Mark a hypothetical continuation for 30s from the fixed simulated exit price.

    Values are signed in the original direction, with nonnegative MFE/MAE magnitudes.
    Use the last executable quote at or before the deadline once coverage is known.
    This diagnostic never changes the closed trade or issues a fictitious second exit.
    """

    def __init__(self, side: str, exit_price: float, closed_at: datetime):
        if side not in ("BUY", "SELL") or closed_at.utcoffset() is None or exit_price <= 0 or exit_price % _TICK:
            raise ValueError("Expected an NQ exit and an aware timestamp")
        self._sign = 1 if side == "BUY" else -1
        self._price = exit_price
        self._last = self._start = closed_at.astimezone(UTC)
        self._end = self._start + _FOLLOW
        self._move = self._mfe = self._mae = 0
        self.result: dict[str, Any] | None = None

    def _invalid(self, reason: str, at: datetime) -> dict[str, Any]:
        self.result = {
            "status": "invalid", "reason": reason, "closed_at": at.isoformat(),
            "markout_ticks": None, "mfe_ticks": None, "mae_ticks": None,
        }
        return self.result

    def update(self, tick: Tick | BookQuote) -> dict[str, Any] | None:
        if self.result is not None:
            return self.result
        at = tick.timestamp.astimezone(UTC)
        if at < self._last:
            return self._invalid("out_of_order", self._last)
        if at == self._start:
            return None
        if at - self._last > _MAX_GAP:
            return self._invalid("feed_gap", at)
        if at <= self._end:
            quote = tick.bid if self._sign == 1 else tick.ask
            if quote is None or quote % _TICK:
                return self._invalid("invalid_exit_quote", at)
            self._last = at
            self._move = int(self._sign * (quote - self._price) / _TICK)
            self._mfe = max(self._mfe, self._move)
            self._mae = max(self._mae, -self._move)
        if at >= self._end:
            self.result = {
                "status": "closed", "closed_at": self._end.isoformat(), "quote_at": self._last.isoformat(),
                "markout_ticks": self._move, "mfe_ticks": self._mfe, "mae_ticks": self._mae,
            }
        return self.result


class Replay:
    """Use one immutable decision snapshot and the first subsequent executable quote."""

    def __init__(self, side: str, decided_at: datetime, anchors: dict[str, Any] | None):
        if side not in ("BUY", "SELL") or decided_at.utcoffset() is None:
            raise ValueError("Expected a directional decision with an aware timestamp")
        self._side = side
        self._sign = 1 if side == "BUY" else -1
        self._decision = decided_at.astimezone(UTC)
        self._anchors = deepcopy(anchors)
        self._last = self._decision
        self._entry_at: datetime | None = None
        self._entry: dict[str, Any] = {}
        self._fixed: _Exit | None = None
        self._tight: _Exit | None = None
        self._tight_reason: str | None = None
        self._result: dict[str, Any] | None = None
        self.follow: FollowThrough | None = None

    def _open(self, at: datetime, bid: float, ask: float) -> None:
        price = (ask if self._sign == 1 else bid) + self._sign * _TICK
        self._entry_at = at
        self._entry = {"entry_at": at.isoformat(), "entry_price": price, "entry_bid": bid, "entry_ask": ask}
        self._fixed = _Exit({
            "stop_ticks": 30, "target_ticks": 30,
            "stop_price": price - 30 * _TICK * self._sign,
            "target_price": price + 30 * _TICK * self._sign,
        })
        if self._anchors is None:
            self._tight_reason = "missing_anchors"
            return
        try:
            levels = exit_shadow.plan(self._anchors, self._side, price)
        except ValueError:
            self._tight_reason = "invalid_anchors"
            return
        if self._anchors["cutoff_s"] > self._decision.timestamp():
            self._tight_reason = "future_anchors"
            return
        self._tight = _Exit(levels["tight"])

    def _finish(self, at: datetime, error: str | None = None) -> dict[str, Any]:
        fixed = self._fixed.result if self._fixed else None
        tight = self._tight.result if self._tight else None
        if fixed is None:
            self._result = {
                "status": "invalid", "reason": error, **self._entry, "closed_at": at.isoformat(),
                "net_usd": None, "tight_net_usd": None, "exit_kind": None,
            }
        else:
            # A later gap in only the alternative cannot erase a settled baseline.
            self._result = {
                "status": "closed", **self._entry, "fee_usd": ROUND_TURN_FEE_USD,
                "closed_at": at.isoformat() if tight else fixed["closed_at"],
                "fixed": fixed, "tight": tight, "exit_kind": fixed["exit_kind"],
                "net_usd": fixed["net_usd"], "tight_net_usd": tight["net_usd"] if tight else None,
                "tight_reason": error or self._tight_reason,
                "mfe_ticks": fixed["mfe_ticks"], "mae_ticks": fixed["mae_ticks"],
            }
        return self._result

    def interrupt(self, reason: str) -> dict[str, Any]:
        """Retain a settled baseline when a gap only interrupted the alternative."""
        return self._result or self._finish(self._last, reason)

    def update(self, tick: Tick | BookQuote) -> dict[str, Any] | None:
        """Advance any post-exit study while the other bracket is still open.

        After a closed result, read follow.result. If pending, pass the next ticks
        to follow.update directly. Never delay closing the trade for this study.
        """
        if self._result is not None:
            return self._result
        if self.follow is not None and self.follow.result is None:
            self.follow.update(tick)
        at = tick.timestamp.astimezone(UTC)
        if self._entry_at is None and at <= self._decision:
            return None
        if at < self._last:
            return self._finish(self._last, "out_of_order")
        if self._entry_at is None:
            if at - self._decision > _MAX_GAP:
                return self._finish(at, "entry_timeout")
            self._last = at
            if tick.bid is None or tick.ask is None:
                return None
            if tick.bid % _TICK or tick.ask % _TICK or tick.bid <= _TICK:
                return self._finish(at, "invalid_quote")
            self._open(at, tick.bid, tick.ask)
        if at - self._last > _MAX_GAP:
            return self._finish(at, "feed_gap")
        self._last = at
        quote = tick.bid if self._sign == 1 else tick.ask
        if quote is None or quote % _TICK or quote <= _TICK:
            return self._finish(at, "invalid_exit_quote")
        # Check even on the entry tick. A wide spread may immediately cross a stop.
        assert self._fixed is not None and self._entry_at is not None
        expired = at - self._entry_at >= _HOLD
        self._fixed.check(at, quote, self._entry["entry_price"], self._sign, expired)
        if self._fixed.result is not None and self.follow is None:
            self.follow = FollowThrough(self._side, self._fixed.result["exit_price"], at)
        if self._tight:
            self._tight.check(at, quote, self._entry["entry_price"], self._sign, expired)
        if self._fixed.result is None or (self._tight and self._tight.result is None):
            return None
        return self._finish(at)
