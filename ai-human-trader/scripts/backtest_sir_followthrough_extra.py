"""Check unchanged SIR follow-through on non-overlapping archived sessions."""

import argparse
import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from scripts.backtest_sir_followthrough import compare
from scripts.backtest_sir_new_sessions import ADDITIONAL, DELAYS, checksum, coverage, session_bounds
from scripts.backtest_structure_setups import replay
from scripts.replay_formula26 import archives

from aht.learning_archive import SECOND


def run_sample(feeds, cohort):
    rows = []
    for day, tape in sorted(feeds.items()):
        for confirm in (False, True):
            variant = "ema_then_next_15s" if confirm else "ema_only"
            rows.extend(dict(cohort=cohort, variant=variant, **r) for r in replay(
                day, tape, sir_trend=True, sir_followthrough=confirm)
                if r["timeframe_seconds"] == 60 and r["delay_ms"] in DELAYS)
    return rows


def describe(rows, feeds):
    return dict(dates=sorted(feeds), all=compare(rows, feeds.keys()),
                december=compare(rows, {d for d in feeds if d.startswith("2026-12")}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-followthrough", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous = set(json.loads(args.previous_followthrough.read_text())["days"])
    complete = {day: pair[0] for day, pair in archives(True).items()}
    partial = {}
    prefix_coverage = {}
    chosen = {"2026-11-26", "2026-12-07", "2026-12-08"}
    with (ADDITIONAL / "coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            day = row["day"]
            if day not in chosen:
                continue
            path = ADDITIONAL / "tapes" / row["tape"]
            if checksum(path) != row["sha256"]:
                raise ValueError(f"Source checksum differs for {day}")
            _, start = session_bounds(day)
            minutes = int(row["usable_minutes"])
            end = start + minutes * 60 * SECOND
            with np.load(path, allow_pickle=False) as data:
                tick_times = data["stamp"]
                inspected = coverage(tick_times, start)
                if inspected["closed_15s_buckets"] != 4 * minutes or tick_times[-1] >= end:
                    raise ValueError(f"Missing bars or data beyond freeze on {day}")
            partial[day] = path
            prefix_coverage[day] = dict(
                **inspected, minutes=minutes, source_hash=row["sha256"],
                window_end_ny=datetime.fromtimestamp(end / SECOND, UTC)
                .astimezone(ZoneInfo("America/New_York")).isoformat(),
            )
    assert set(partial) == chosen
    assert not previous.intersection(complete) and not previous.intersection(partial)
    assert not complete.keys() & partial.keys()
    complete_rows = run_sample(complete, "full_session_new_to_followthrough")
    partial_rows = run_sample(partial, "partial_session_new_to_tick_SIR")
    combined = complete_rows + partial_rows
    report = dict(
        complete=describe(complete_rows, complete), partial=describe(partial_rows, partial),
        partial_coverage=prefix_coverage, previous_followthrough_days=sorted(previous),
        full_session_note="Known to the EMA-only tick study, never used for the previous next-15s tick backtest.",
        partial_session_note="New to both SIR tick variants. Prefixes from 09:30 NY only. Kept separate from full dates.",
        rules="Unchanged next-15s retest confirmation compared with EMA alone using identical 30/30 quote-fill rules.",
    )
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    with (args.output / "trades.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for t in combined for k in t)))
        writer.writeheader()
        writer.writerows(combined)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
