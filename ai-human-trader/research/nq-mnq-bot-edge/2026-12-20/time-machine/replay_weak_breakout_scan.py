"""Test weak-breakout tick confirmation on additional price-only sessions."""

import argparse
import json
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from aht.setup_breakouts import short_breakout_confirmations

from replay import BAR, GAP, SECOND, TICK_DTYPE, decode, timestamp, write_csv
from replay_es_confirmation import OUTCOMES, compare
from technical import bar
from weak_8s import TickConfirmation, evaluate


NY = ZoneInfo("America/New_York")


def session(day):
    return datetime.combine(day, time(9, 30), NY), datetime.combine(day, time(17), NY)


def quote_index(tape, at):
    index = int(tape.t.searchsorted(at, side="right")) - 1
    if index < 0 or at - tape.t[index] > GAP:
        return None
    return index


def candidates(tape, ticks, day):
    start, end = session(day)
    edges = np.arange(int(start.timestamp()) - 60, int(end.timestamp()), 15, dtype=np.int64)
    indexes = tape.t.searchsorted(edges * SECOND)
    for position in range(4, len(edges) - 12):
        boundary = int(edges[position])
        i = int(indexes[position])
        if i >= len(tape.t) or not 0 <= tape.t[i] - boundary * SECOND <= GAP:
            continue
        starts, ends = indexes[position - 4:position], indexes[position - 3:position + 1]
        if np.any(starts >= ends) or tape.gaps.searchsorted(starts[0], side="right") != tape.gaps.searchsorted(i, side="right"):
            continue
        candles = [bar(ticks, int(at), left, right)
                   for at, left, right in zip(edges[position - 4:position], starts, ends, strict=True)]
        stamp = int(tape.t[i])
        for side, event in short_breakout_confirmations(candles, stamp / SECOND, tape.last[i] / 4, .25).items():
            if event.bar_closed_at != boundary:
                continue
            sign = 1 if side == "BUY" else -1
            book = tape.ask if sign == 1 else tape.bid
            if 1 <= sign * (book[i] - round(event.level * 4)) <= 16:
                yield {"id": f"{day}:{boundary}:{side}", "side": side, "snapshot_stamp": stamp,
                       "level_ticks": round(event.level * 4)}


def simulate(tape, candidate, day, delay_ms):
    stamp = candidate["snapshot_stamp"]
    at = stamp + delay_ms * (SECOND // 1000)
    i = quote_index(tape, at)
    if i is None:
        return "stale_decision_quote", None
    sign = 1 if candidate["side"] == "BUY" else -1
    level = candidate["level_ticks"]
    book = tape.ask if sign == 1 else tape.bid
    if sign * (tape.last[i] - level) < 1 or not 1 <= sign * (book[i] - level) <= 16:
        return "price_outside_entry_gate", None
    row = {**candidate, "snapshot": datetime.fromtimestamp(stamp / SECOND, NY).isoformat(),
           "at": datetime.fromtimestamp(at / SECOND, NY).isoformat(), "setup": "breakout"}
    result = evaluate(tape, row)
    if result is None or result["status"] != "matched":
        return result["status"] if result else "invalid_trial", None
    cutoff = timestamp(session(day)[1].isoformat())
    if max(result["now_exit_stamp"], result.get("confirm_exit_stamp", 0)) > cutoff:
        return "late_exit", None
    return None, {**row, "weak": result["weak"], "baseline_kind": result["now_kind"],
                  "baseline_net_cents": result["now_net_cents"], "wait_kind": result["confirm_kind"],
                  "wait_net_cents": result["confirm_net_cents"]}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ticks", type=Path, required=True)
    cli.add_argument("--days", type=date.fromisoformat, nargs="+", required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    days = sorted(set(args.days))
    prefixes = {f"{day:%Y%m%d}" for day in set(days) | {day + timedelta(days=1) for day in days}}
    files = sorted(p for p in args.ticks.glob("*.Last.ncd") if p.name[:8] in prefixes and p.stat().st_size > 24)
    ticks = np.concatenate([np.fromiter(decode(path), dtype=TICK_DTYPE) for path in files])
    tape = TickConfirmation(ticks)
    coverage = {}
    summary = []
    all_trials = []
    frozen = {day: list(candidates(tape, ticks, day)) for day in days}
    for delay_ms in (2000, 2800):
        coverage[delay_ms] = {}
        trials = []
        for day in days:
            reasons = Counter()
            day_trials = []
            for candidate in frozen[day]:
                reason, result = simulate(tape, candidate, day, delay_ms)
                reasons[reason or "matched"] += 1
                if result:
                    day_trials.append({"day": day.isoformat(), "delay_ms": delay_ms, **result})
            coverage[delay_ms][day.isoformat()] = dict(reasons)
            trials.extend(day_trials)
            summary.append({"day": day.isoformat(), "delay_ms": delay_ms,
                            "weak": sum(row["weak"] for row in day_trials), **compare(day_trials, "wait")})
        all_trials.extend(trials)
        summary.append({"day": "all", "delay_ms": delay_ms, "weak": sum(row["weak"] for row in trials),
                        **compare(trials, "wait")})
    assert all(r["baseline_kind"] in OUTCOMES and (r["weak"] or r["baseline_kind"] == r["wait_kind"])
               for r in all_trials)
    args.output.mkdir(parents=True, exist_ok=False)
    write_csv(args.output / "trials.csv", all_trials)
    write_csv(args.output / "summary.csv", summary)
    (args.output / "coverage.json").write_text(json.dumps(coverage, indent=2), encoding="utf-8")
    print(json.dumps({"ticks": len(ticks), "coverage": coverage, "summary": summary}))


if __name__ == "__main__":
    main()
