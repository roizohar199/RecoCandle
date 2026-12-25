"""Test tick confirmation for approved long breakouts decided in at least 2.8 seconds."""

import argparse
import json
import sqlite3
import zlib
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

from replay import SECOND, timestamp, write_csv
from replay_es_confirmation import compare, read_tape, recorded_breakouts
from replay_managed_exits import ZONE
from weak_8s import TickConfirmation, evaluate


def analyze(tape, db, start, end):
    coverage = Counter()
    trials = []
    for entry, (raw, blob) in recorded_breakouts(db, start, end):
        if entry["side"] != "BUY":
            continue
        summary = json.loads(raw)
        coverage["approved_longs"] += 1
        if summary["elapsed_ms"] < 2800:
            continue
        coverage["slow_longs"] += 1
        snap = json.loads(zlib.decompress(blob)).get("quote", {}).get("timestamp")
        if not snap:
            coverage["missing_snapshot"] += 1
            continue
        at = summary["decided_at"]
        measure = tape.weak(timestamp(at))
        if measure is None:
            coverage["unknown_strength"] += 1
        else:
            opening, close, normal = measure
            coverage["weak_candidate" if 4 * (close - opening) <= normal else "strong_candidate"] += 1
        if timestamp(at) + 181 * SECOND > timestamp(end.isoformat()):
            coverage["near_session_cutoff"] += 1
            continue
        row = {"id": entry["id"], "side": "BUY", "snapshot": snap, "at": at, "setup": "breakout"}
        result = evaluate(tape, row)
        if not result or result["status"] != "matched":
            coverage[result["status"] if result else "invalid_trial"] += 1
            continue
        coverage["matched"] += 1
        coverage["weak"] += int(result["weak"])
        trials.append({"day": start.date().isoformat(), "elapsed_ms": summary["elapsed_ms"], "weak": result["weak"],
                       **row, "baseline_kind": result["now_kind"], "baseline_net_cents": result["now_net_cents"],
                       "wait_kind": result["confirm_kind"], "wait_net_cents": result["confirm_net_cents"]})
    return trials, dict(coverage)


def summarize(day, scope, rows):
    result = compare(rows, "wait")
    if not rows:
        result.update(baseline_net_usd=None, net_usd=None, delta_usd=None)
    return {"day": day, "scope": scope, **result}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--nq", type=Path, required=True)
    cli.add_argument("--ledger", type=Path, required=True)
    cli.add_argument("--days", type=date.fromisoformat, nargs="+", required=True)
    cli.add_argument("--last-cutoff", type=datetime.fromisoformat, help="Optional timezone-aware end for the last date")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    days = sorted(set(args.days))
    prefixes = {f"{day:%Y%m%d}" for day in set(days) | {day + timedelta(days=1) for day in days}}
    tape = read_tape(args.nq, prefixes, TickConfirmation)
    all_trials, results, coverage = [], [], {}
    with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for day in days:
            start = datetime.combine(day, time(1), ZONE)
            end = datetime.combine(day + timedelta(days=1), time(), ZONE)
            if args.last_cutoff and day == days[-1]:
                end = min(end, args.last_cutoff)
            rows, coverage[day.isoformat()] = analyze(tape, db, start, end)
            results.append(summarize(day.isoformat(), "weak_only", [row for row in rows if row["weak"]]))
            all_trials.extend(rows)
    results.append(summarize("all", "all_slow_longs", all_trials))
    results.append(summarize("all", "weak_only", [row for row in all_trials if row["weak"]]))
    args.output.mkdir(parents=True, exist_ok=False)
    if all_trials:
        write_csv(args.output / "trials.csv", all_trials)
    write_csv(args.output / "summary.csv", results)
    (args.output / "coverage.json").write_text(json.dumps(coverage, indent=2), encoding="utf-8")
    print(json.dumps({"coverage": coverage, "results": results}))


if __name__ == "__main__":
    main()
