"""Compare immediate, eight-second, and next-closed-bar entry on the same weak longs."""

import argparse
import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from replay import BAR, GAP, SECOND, TICK_DTYPE, decode, timestamp, write_csv
from replay_es_confirmation import NO_ENTRY, OUTCOMES, compare
from replay_weak_breakout_scan import candidates, session, simulate
from weak_8s import BASE_SLIPPAGE, TickConfirmation


def next_close(tape, snapshot_stamp):
    signal_close = snapshot_stamp // BAR * BAR
    end = signal_close + BAR
    before, after, through = tape.t.searchsorted([signal_close, end, end + GAP])
    if (not 0 < before < after < len(tape.t) or after >= through
            or signal_close - tape.t[before - 1] > GAP
            or end - tape.t[after - 1] > GAP
            or tape.gaps.searchsorted(before - 1, side="right") != tape.gaps.searchsorted(after, side="right")):
        return {"kind": "missing_next_candle"}
    if tape.last[after - 1] < tape.last[before - 1] + 2:
        return {"kind": "no_confirmation", "net_cents": 0}
    return tape.trade(end, sign=1, slip=BASE_SLIPPAGE)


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
    coverage, reports, all_trials = {}, [], []
    for day in days:
        reasons, trials = Counter(), []
        cutoff = timestamp(session(day)[1].isoformat())
        for candidate in candidates(tape, ticks, day):
            if candidate["side"] != "BUY":
                continue
            reason, row = simulate(tape, candidate, day, 2800)
            if reason:
                reasons[reason] += 1
                continue
            if not row["weak"]:
                reasons["strong"] += 1
                continue
            outcome = next_close(tape, candidate["snapshot_stamp"])
            if outcome["kind"] not in OUTCOMES | NO_ENTRY:
                reasons[f"next_close_{outcome['kind']}"] += 1
                continue
            if outcome.get("exit_stamp", 0) > cutoff:
                reasons["next_close_late_exit"] += 1
                continue
            trials.append({"day": day.isoformat(), **row, "next_close_kind": outcome["kind"],
                           "next_close_net_cents": outcome["net_cents"]})
            reasons["matched_weak"] += 1
        for variant in ("baseline", "wait", "next_close"):
            reports.append({"day": day.isoformat(), **compare(trials, variant)})
        coverage[day.isoformat()] = dict(reasons)
        all_trials.extend(trials)
    for variant in ("baseline", "wait", "next_close"):
        reports.append({"day": "all", **compare(all_trials, variant)})
    assert len({row["id"] for row in all_trials}) == len(all_trials)
    args.output.mkdir(parents=True, exist_ok=False)
    write_csv(args.output / "trials.csv", all_trials)
    write_csv(args.output / "summary.csv", reports)
    (args.output / "coverage.json").write_text(json.dumps(coverage, indent=2), encoding="utf-8")
    print(json.dumps({"ticks": len(ticks), "coverage": coverage,
                      "totals": [r for r in reports if r["day"] == "all"]}))


if __name__ == "__main__":
    main()
