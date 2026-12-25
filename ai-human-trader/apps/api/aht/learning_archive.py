"""Read-only historical NQ tape for paper setup screening.

The ten frozen December-contract archives have different overnight coverage.
Use only 09:30–16:00 New York trades, including for cumulative VWAP. No stock
quotes or model decisions are inferred. Both directions use a one-second
decision lag and the same fixed bracket as learning_replay.Replay.
"""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from numpy.typing import NDArray

from . import learning_ideas
from .contracts import TIMEFRAMES

Record = dict[str, Any]
Vector = NDArray[np.int64]
NY = ZoneInfo("America/New_York")
SOURCES = (Path(__file__).resolve().parents[3]
           / "research/nq-mnq-bot-edge/2026-12-12/annual-extra/native-check/sources")
# Pin dates to a known expiry and format. Never ingest arbitrary new NPZ exports.
FILES = {
    **{f"2026-10-{n}": "fresh_ticks" for n in (16, 19, 20)},
    **{f"2026-11-{n}": "native_rth" for n in (16, 17, 18, 19, 23, 24)},
    "2026-11-30": "fresh_ticks",
}
SECOND = 10_000_000  # Unix 100 ns ticks
SESSION = 390 * 60


def _iso(stamp: int) -> str:
    seconds, fraction = divmod(int(stamp), SECOND)
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=fraction // 10).isoformat()


def _bars(stamp: Vector, last: Vector, size: Vector, start: int, interval: int,
          snapshots: Vector) -> list[list[Record]]:
    """Half-open buckets. No quote at the close can affect the closing bar."""
    edges = np.arange(start, start + SESSION + 1, interval, dtype=np.int64)
    positions = stamp.searchsorted(edges * SECOND)
    present = np.diff(positions) > 0
    opens = edges[:-1][present]
    first = positions[:-1][present]
    final = positions[1:][present] - 1
    highs = np.maximum.reduceat(last, first)
    lows = np.minimum.reduceat(last, first)
    volume = np.add.reduceat(size, first)
    notional = np.add.reduceat(last * size, first)
    vwap = notional.cumsum() / volume.cumsum() / 4
    candles = [{"time": int(t), "open": int(last[first[i]]) / 4, "close": int(last[final[i]]) / 4,
                "high": int(highs[i]) / 4, "low": int(lows[i]) / 4,
                "volume": int(volume[i]), "vwap": float(vwap[i])} for i, t in enumerate(opens)]
    ends = opens.searchsorted(snapshots - interval, side="right")
    return [candles[max(0, int(i) - 4):i] for i in ends]


def _invalid(reason: str, at: int) -> Record:
    return dict(status="invalid", reason=reason, closed_at=_iso(at), exit_kind=None, net_usd=None)


def _exits(stamp: Vector, bid: Vector, ask: Vector, decisions: Vector, gaps: Vector,
           sign: int) -> list[Record]:
    """Search short price slices, preserving tick order even at a shared timestamp."""
    result: list[Record] = []
    pay, receive = (ask, bid) if sign == 1 else (bid, ask)
    entries = stamp.searchsorted(decisions, side="right")
    for decision, i in zip(decisions, entries, strict=True):
        if i == len(stamp):
            result.append(_invalid("end_of_data", int(decision)))
            continue
        if stamp[i] - decision > 4 * SECOND:
            result.append(_invalid("entry_timeout", int(stamp[i])))
            continue
        # A gap predating the decision does not invalidate a timely first tick.
        next_gap = gaps.searchsorted(i, side="right")
        stop = int(gaps[next_gap]) if next_gap < len(gaps) else len(stamp)
        expiry = int(stamp.searchsorted(stamp[i] + 180 * SECOND))
        entry = int(pay[i]) + sign
        moves = (receive[i:min(stop, expiry + 1)] - entry) * sign
        hits = np.abs(moves) >= 30
        index = int(hits.argmax())
        if not hits[index]:
            if expiry >= stop:
                reason = "feed_gap" if stop < len(stamp) else "end_of_data"
                result.append(_invalid(reason, int(stamp[min(stop, len(stamp) - 1)])))
                continue
            index = expiry - i
        move = int(moves[index])
        kind = "TP" if move >= 30 else "SL" if move <= -30 else "time_exit"
        # A market/stop exit slips one tick. A target limit earns exactly 30 ticks.
        ticks = 30 if kind == "TP" else move - 1
        result.append(dict(status="closed", entry_at=_iso(int(stamp[i])), entry_price=entry / 4,
                           exit_kind=kind, net_usd=(ticks * 500 - 310) / 100,
                           closed_at=_iso(int(stamp[i + index]))))
    return result


def _session(path: Path, day: str) -> list[Record]:
    start = int(datetime.fromisoformat(day + "T09:30").replace(tzinfo=NY).timestamp())
    with np.load(path, allow_pickle=False) as data:
        arrays = [data[key] for key in ("stamp", "last", "size", "bid", "ask")]
    if any(a.dtype != np.int64 or a.ndim != 1 or len(a) != len(arrays[0]) for a in arrays):
        raise ValueError("Invalid historical NQ tape shape")
    if np.any(np.diff(arrays[0]) < 0):
        raise ValueError("Unordered historical NQ tape")
    left, right = arrays[0].searchsorted([start * SECOND, (start + SESSION) * SECOND])
    stamp, last, size, bid, ask = (a[left:right] for a in arrays)
    if (not len(stamp) or np.any(last <= 0) or np.any(size <= 0) or np.any(bid <= 1)
            or np.any(bid > ask)):
        raise ValueError("Missing or invalid historical NQ quotes")
    gaps = np.flatnonzero(np.diff(stamp) > 4 * SECOND).astype(np.int64) + 1
    snapshots = np.arange(start, start + SESSION - 240 + 1, 30, dtype=np.int64)
    decisions = (snapshots + 1) * SECOND
    frames = {f: _bars(stamp, last, size, start, TIMEFRAMES[f], snapshots) for f in ("15s", "1m", "5m", "15m")}
    buy = _exits(stamp, bid, ask, decisions, gaps, 1)
    sell = _exits(stamp, bid, ask, decisions, gaps, -1)
    rows = []
    # Reset candle coverage at each observed gap. Future gaps cannot affect earlier features.
    starts = np.concatenate((stamp[:1], stamp[gaps]))
    periods = starts.searchsorted(snapshots * SECOND, side="right")
    for i, decision in enumerate(decisions):
        at = _iso(int(decision))
        coverage = int(starts[max(0, int(periods[i]) - 1)]) / SECOND
        chart = {"frames": {f: bars[i] for f, bars in frames.items()}, "coverage_started_at": coverage}
        evidence = {"quote": {"timestamp": _iso(int(decision) - SECOND)}, "model_input": {"chart": chart}}
        features = learning_ideas.features({"decided_at": at}, evidence)
        rows.append({"day": day, "decided_at": at, "expiry": "2026-12",
                     "features": features, "BUY": buy[i], "SELL": sell[i]})
    return rows


def load(through: str) -> list[Record]:
    """Build chronological historical tape through an inclusive New York date."""
    if date.fromisoformat(through).isoformat() != through:
        raise ValueError("Expected YYYY-MM-DD")
    rows = []
    for day, prefix in FILES.items():
        path = SOURCES / f"{prefix}_{day}.npz"
        if day <= through and path.is_file():
            rows.extend(_session(path, day))
    return rows

