"""Count Formula 26 candidates on frozen NQZ2026 tapes, entirely offline.

Run from ai-human-trader with PYTHONPATH=apps/api. Use --extended to add the
other complete, volume-verified sessions. No model calls, orders or fill estimates.
"""

import argparse
import csv
import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from aht import formula26 as f
from aht.learning_archive import FILES, NY, SECOND, SESSION, SOURCES, Vector

Bar = dict[str, Any]
KINDS = ("candle", "swing")
HISTORY = 480
RESEARCH = Path(__file__).resolve().parents[1] / "research/nq-mnq-bot-edge"


def archives(extended: bool) -> dict[str, tuple[Path, Path | None]]:
    paths: dict[str, tuple[Path, Path | None]] = {
        day: (SOURCES / f"{prefix}_{day}.npz", None) for day, prefix in FILES.items()
    }
    if not extended:
        return paths
    # The additional NinjaTrader NQ 12-26 tapes have a separate aligned
    # volume file. Verify both halves against the same frozen manifest row.
    volume = RESEARCH / "2026-12-15/entry-wait-technical-2316/roinq"
    older = RESEARCH / "2026-12-14/short-15s-additional/tapes"
    newer = RESEARCH / "2026-12-15/short-pullback-impact-newdays-2300/tapes"
    with (volume / "coverage_t2.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            day = row["day"]
            if day in paths:
                continue
            name = f"{day}.npz"
            tape = (newer if row["origin"] == "native" else older) / name
            for path, key in ((tape, "source_sha"), (volume / name, "volume_sha")):
                if hashlib.sha256(path.read_bytes()).hexdigest() != row[key]:
                    raise ValueError(f"Archive checksum mismatch for {path}")
            paths[day] = (tape, volume / name)
    return paths


def _local(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, NY).isoformat()


def _bar(time: int, prices: Vector, sizes: Vector) -> Bar:
    # The archives store prices as integer NQ ticks, including Last and Bid.
    return {
        "time": time, "open": int(prices[0]) / 4, "high": int(prices.max()) / 4,
        "low": int(prices.min()) / 4, "close": int(prices[-1]) / 4, "volume": int(sizes.sum()),
    }


def replay(day: str, path: Path, volume: Path | None, within_window: bool = True) -> dict[str, Any]:
    start = int(datetime.fromisoformat(day + "T09:30").replace(tzinfo=NY).timestamp())
    end = start + SESSION
    with np.load(path, allow_pickle=False) as tape:
        stamp, last, bid, ask = (tape[k] for k in ("stamp", "last", "bid", "ask"))
        if volume is None:
            size = tape["size"]
        else:
            with np.load(volume, allow_pickle=False) as sizes:
                size = sizes["volume"]
    if any(x.dtype.kind != "i" or x.ndim != 1 or len(x) != len(stamp) for x in (stamp, last, size, bid, ask)):
        raise ValueError(f"Invalid NQ tape shape for {day}")
    if (not len(stamp) or np.any(np.diff(stamp) < 0) or np.any(last <= 0)
            or np.any(size <= 0) or np.any(bid <= 0) or np.any(bid > ask)):
        raise ValueError(f"Invalid NQ trade or quote for {day}")
    first_tick, after_close = stamp.searchsorted([start * SECOND, end * SECOND])
    if len(np.unique(stamp[first_tick:after_close] // (60 * SECOND))) != SESSION // 60:
        raise ValueError(f"Incomplete regular session for {day}")

    # A left search excludes prints at the close from the candle. The same
    # index selects the first trade in the following interval for confirmation.
    minutes: list[Bar] = []
    short: list[Bar] = []
    active: list[f.Level] = []
    anchors: set[tuple[str, int]] = set()
    revisited: set[tuple[str, int]] = set()
    rejected: set[tuple[str, int]] = set()
    seen: set[tuple[str, int]] = set()
    examples: list[Bar] = []
    rejections: list[Bar] = []
    touches: dict[str, Any] = {}
    warmup = 0
    for boundary in range(start - (HISTORY - 1) * 60, end, 15):
        right = int(stamp.searchsorted(boundary * SECOND))
        if boundary % 60 == 0:
            first = int(stamp.searchsorted((boundary - 60) * SECOND))
            if first == right:
                minutes.clear()
            else:
                minutes.append(_bar(boundary - 60, last[first:right], size[first:right]))
                minutes = minutes[-HISTORY:]
            if boundary == start:
                warmup = len(minutes)
            if boundary >= start and boundary % f.PERIOD == 0:
                active = f.levels(minutes, boundary)
                anchors.update((x.kind, x.impulse_at) for x in active)
        if boundary <= start:
            continue
        left = int(stamp.searchsorted((boundary - 15) * SECOND))
        if left == right:
            short.clear()
            continue
        short.append(_bar(boundary - 15, last[left:right], size[left:right]))
        short = short[-2:]
        if right == len(stamp) or stamp[right] >= (boundary + 15) * SECOND:
            continue
        first_at = int(stamp[right]) / SECOND
        items = [item for item in active if (item.kind, item.impulse_at) not in seen]
        eligible: list[f.Level] = []
        for item in items:
            bar = short[-1]
            if (bar["time"] >= item.ready_at and first_at < item.impulse_at + f.PERIOD + f.LIFETIME
                    and bar["low"] <= item.level + f.ZONE and bar["high"] >= item.level - f.ZONE):
                revisited.add((item.kind, item.impulse_at))
                touches.setdefault(item.kind, {
                    "impulse_at": _local(item.impulse_at), "level": item.level,
                    "time": _local(bar["time"]), "low": bar["low"], "high": bar["high"],
                    "close": bar["close"],
                    "prior_low": short[-2]["low"] if len(short) == 2 else None,
                })
            if len(short) != 2 or not f.rejection(item, short, boundary):
                continue
            eligible.append(item)
            key = (item.kind, item.impulse_at)
            if key not in rejected:
                rejected.add(key)
                rejections.append({
                    "kind": item.kind, "impulse_at": _local(item.impulse_at), "level": item.level,
                    "confirmed_at": _local(boundary), "first_trade_at": _local(first_at),
                    "first_last": int(last[right]) / 4, "first_bid": int(bid[right]) / 4,
                    "bars_15s": [{**b, "time": _local(b["time"])} for b in short],
                })
        if not eligible:
            continue
        # Replay in recorded order. Once a quote qualifies, the remaining
        # trades in this window cannot change that decision.
        stop = int(stamp.searchsorted((boundary + f.MAX_AGE) * SECOND, side="right"))
        for i in range(right, stop if within_window else right + 1):
            at, price, current_bid = int(stamp[i]) / SECOND, int(last[i]) / 4, int(bid[i]) / 4
            signal = f.candidate(eligible, short, at, price, current_bid)
            if signal is None:
                continue
            kind, impulse = signal["kind"], signal["impulse_at"]
            if kind not in KINDS or signal["confirmed_at"] != boundary or (kind, impulse) in seen:
                raise ValueError(f"Inconsistent Formula 26 confirmation at {_local(at)}")
            seen.add((kind, impulse))
            examples.append({
                "kind": kind, "impulse_at": _local(impulse), "ready_at": _local(signal["ready_at"]),
                "high": signal["high"], "low": signal["low"], "level": signal["level"],
                "confirmed_at": _local(boundary), "candidate_at": _local(at),
                "rejection_15s": [{**b, "time": _local(b["time"])} for b in short],
                "last": price, "bid": current_bid,
            })
            break
    return {
        "day": day, "warmup_minutes": warmup, "impulses": len({t for _, t in anchors}),
        "levels": _counts(anchors), "revisited": _counts(revisited), "rejections": _counts(rejected),
        "candidates": len(seen), "by_kind": _counts(seen),
        "first_touches": touches, "first_rejections": rejections, "examples": examples,
    }


def _counts(keys: set[tuple[str, int]]) -> dict[str, int]:
    counts = Counter(kind for kind, _ in keys)
    return {k: counts[k] for k in KINDS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extended", action="store_true", help="Include additional volume-verified dates")
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--within-window", action="store_true", default=True,
                        help="Check trades throughout the confirmation window (default)")
    timing.add_argument("--first-trade", dest="within_window", action="store_false",
                        help="Check only the first trade after the 15s close")
    args = parser.parse_args()
    paths = archives(args.extended)
    sessions = [replay(day, *paths[day], within_window=args.within_window) for day in sorted(paths)]
    print(json.dumps({
        "contract": "NQZ2026", "session": "09:30-16:00 America/New_York",
        "session_count": len(sessions), "impulses": sum(s["impulses"] for s in sessions),
        "timing": "within-window" if args.within_window else "first-trade",
        "max_age_seconds": f.MAX_AGE, "revisit_zone_points": f.ZONE,
        **{field: {k: sum(s[field][k] for s in sessions) for k in KINDS}
           for field in ("levels", "revisited", "rejections", "by_kind")},
        "candidates": sum(s["candidates"] for s in sessions),
        "sessions": sessions,
    }, indent=2))


if __name__ == "__main__":
    main()
