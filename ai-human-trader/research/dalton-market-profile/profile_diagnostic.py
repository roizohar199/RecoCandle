"""Recompute the NQ profile diagnostic from frozen local NinjaTrader tapes."""

import csv
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT / "scripts"))
sys.path.insert(0, str(PROJECT / "apps/api"))

from replay_formula26 import NY, SECOND, archives


def profile(weights, offset):
    tied = np.flatnonzero(weights == weights.max())
    center = (len(weights) - 1) / 2
    poc = int(tied[np.argmin(np.abs(tied - center))])
    low = high = poc
    mass = int(weights[poc])
    target = int(weights.sum()) * 7
    while 10 * mass < target:
        left = int(weights[low - 1]) if low > 0 else -1
        right = int(weights[high + 1]) if high + 1 < len(weights) else -1
        if left >= right:
            low -= 1
            mass += left
        else:
            high += 1
            mass += right
    return tuple((offset + index) / 4 for index in (poc, low, high))


def session(day, tape_path, size_path, *, include_value_area=False):
    start = int(datetime.fromisoformat(f"{day}T09:30").replace(tzinfo=NY).timestamp())
    with np.load(tape_path, allow_pickle=False) as tape:
        stamp, price = tape["stamp"], tape["last"]
        if size_path is None:
            size = tape["size"]
        else:
            with np.load(size_path, allow_pickle=False) as volumes:
                size = volumes["volume"]
    if not (len(stamp) == len(price) == len(size)) or np.any(np.diff(stamp) < 0):
        raise ValueError(f"Unaligned tape for {day}")
    first, last = stamp.searchsorted(np.array([start, start + 390 * 60]) * SECOND)
    stamp, price, size = stamp[first:last], price[first:last], size[first:last]
    if len(np.unique(stamp // (15 * SECOND))) != 1560 or np.any(size <= 0):
        raise ValueError(f"Incomplete tape for {day}")
    seconds = (stamp - start * SECOND) // SECOND
    for minutes in (60, 390):
        prefix = seconds < minutes * 60
        prices = price[prefix]
        offset = int(prices.min())
        levels = prices - offset
        level_count = int(levels.max()) + 1
        bracket_rows = np.unique((seconds[prefix] // 1800) * level_count + levels)
        tpo = np.bincount(bracket_rows % level_count, minlength=level_count)
        volume = np.bincount(levels, weights=size[prefix], minlength=level_count)
        tpo_poc, tpo_low, tpo_high = profile(tpo, offset)
        volume_poc, volume_low, volume_high = profile(volume, offset)
        row = {
            "day": day,
            "minutes": minutes,
            "tpo_poc": tpo_poc,
            "volume_poc": volume_poc,
            "gap_points": abs(tpo_poc - volume_poc),
            "va_equal": (tpo_low, tpo_high) == (volume_low, volume_high),
        }
        if include_value_area:
            row["tpo_value_area"] = [tpo_low, tpo_high]
            row["volume_value_area"] = [volume_low, volume_high]
        yield row


def main():
    cohorts = archives(True)
    directory = PROJECT / "var/backtest-structure-setups/sir-new-sessions"
    additional = PROJECT / "research/nq-mnq-bot-edge/2026-12-17/formula26/additional_days"
    with (additional / "coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
        tapes = {row["day"]: additional / "tapes" / row["tape"] for row in csv.DictReader(stream)
                 if row["group"] == "complete"}
    archive = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    for row in archive["included"]:
        day = row["day"]
        path = directory / f"{day}.npz"
        if not path.exists():
            path = tapes[day]
        if day in cohorts or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"Unexpected cohort day or checksum mismatch for {day}")
        cohorts[day] = (path, None)
    rows = [row for day, paths in sorted(cohorts.items()) for row in session(day, *paths)]
    snapshot = json.loads(Path(__file__).with_name("profile-diagnostic.json").read_text(encoding="utf-8"))
    expected = [{name: row[name] for name in rows[0]} for row in snapshot["rows"]]
    if rows != expected:
        raise ValueError("Recomputed profiles differ from the diagnostic snapshot")
    for minutes in (60, 390):
        sample = [row for row in rows if row["minutes"] == minutes]
        gaps = [row["gap_points"] for row in sample]
        print(json.dumps({
            "minutes": minutes,
            "sessions": len(sample),
            "poc_different": sum(gap > 0 for gap in gaps),
            "poc_gap_ge_7_5": sum(gap >= 7.5 for gap in gaps),
            "median_gap_points": float(np.median(gaps)),
            "value_areas_equal": sum(row["va_equal"] for row in sample),
        }))


if __name__ == "__main__":
    main()
