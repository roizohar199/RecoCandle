"""Forward-check one preselected early exit on additional dated sessions."""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import numpy as np

from replay import GAP, SECOND, TICK_DTYPE, Tape, decode, timestamp, write_csv
from replay_managed_exits import MODELS, ZONE, prices_for_entry, replay_exit, trades_from_journal


def reconstructed_entries(db, start, end):
    for payload, in db.execute("SELECT summary FROM decisions WHERE decided_at >= ? AND decided_at < ?",
                               (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())):
        row = json.loads(payload)
        if (row["expiry"] != "2027-03" or row["eligible"] is not True or row["side"] not in ("BUY", "SELL")
                or row["mode"] != "desktop_continuous"):
            continue
        local = datetime.fromisoformat(row["decided_at"]).astimezone(ZONE)
        if local.hour * 60 + local.minute < 990 and row["model"] in MODELS and row["setup"] in ("other", "breakout"):
            continue
        yield row


def reconstructed_prices(tape, row, cutoff):
    submit = timestamp(row["decided_at"]) + SECOND
    index = int(tape.t.searchsorted(submit, side="right"))
    if not 0 < index < len(tape.t) or tape.t[index] - tape.t[index - 1] > GAP:
        return "missing_entry_ticks", None
    gap_index = int(tape.gaps.searchsorted(index, side="right"))
    end = int(tape.gaps[gap_index]) if gap_index < len(tape.gaps) else len(tape.t)
    end = min(end, int(tape.t.searchsorted(cutoff, side="right")))
    sign = 1 if row["side"] == "BUY" else -1
    quotes = tape.bid if sign == 1 else tape.ask
    # One adverse tick on the modeled entry, shared by both exit policies.
    fill = int(tape.ask[index] if sign == 1 else tape.bid[index]) + sign
    return None, (int(tape.t[index]), tape.t[index:end], (quotes[index:end] - fill) * sign, 0)


def compare(prices):
    results = {}
    for delay_ms, slip in ((250, 1), (500, 2)):
        delay = delay_ms * (SECOND // 1000)
        for name in ("fixed", "early"):
            result = replay_exit(prices, name == "early", None, delay, slip, continuation=True)
            if result is None:
                return None
            results.update({f"{delay_ms}_{name}_exit": result[0], f"{delay_ms}_{name}_net_cents": result[1]})
    return results


def score(trials, delay_ms):
    pairs = [(row[f"{delay_ms}_fixed_exit"], row[f"{delay_ms}_fixed_net_cents"],
              row[f"{delay_ms}_early_exit"], row[f"{delay_ms}_early_net_cents"]) for row in trials]
    fixed = sum(row[1] for row in pairs)
    early = sum(row[3] for row in pairs)
    return {"delay_ms": delay_ms, "matched": len(pairs), "fixed_tp": sum(a == "TP" for a, _, _, _ in pairs),
            "fixed_sl": sum(a == "SL" for a, _, _, _ in pairs),
            "early_tp": sum(c == "TP" for _, _, c, _ in pairs),
            "early_sl": sum(c == "SL" for _, _, c, _ in pairs),
            "early_market": sum(c == "EARLY" for _, _, c, _ in pairs),
            "tp_missed": sum(a == "TP" and c != "TP" for a, _, c, _ in pairs),
            "sl_improved": sum(a == "SL" and d > b for a, b, _, d in pairs),
            "fixed_net_usd": fixed / 100, "early_net_usd": early / 100, "delta_usd": (early - fixed) / 100}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--tick-dir", type=Path, required=True)
    cli.add_argument("--ledger", type=Path, required=True)
    cli.add_argument("--actual-day", type=date.fromisoformat, required=True)
    cli.add_argument("--recorded-days", type=date.fromisoformat, nargs="*", default=[])
    cli.add_argument("--compare-entry-model", action="store_true",
                     help="Compare actual and modeled fills for each of the same recorded decisions")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    days = set(args.recorded_days) | {args.actual_day}
    prefixes = {f"{day:%Y%m%d}" for day in days | {d + timedelta(days=1) for d in days}}
    tape = Tape(np.concatenate([np.fromiter(decode(path), dtype=TICK_DTYPE)
                                for path in sorted(args.tick_dir.glob("*.Last.ncd")) if path.name[:8] in prefixes]))
    grouped = defaultdict(list)
    coverage = {}
    paired = {"actual": [], "modeled": []}
    with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for day in sorted(days):
            start = datetime.combine(day, time(1), ZONE)
            end = datetime.combine(day + timedelta(days=1), time(), ZONE)
            cutoff = timestamp(end.isoformat())
            actual = day == args.actual_day
            cohort = "native_fills" if actual else "reconstructed_entries"
            candidates = trades_from_journal(start, end) if actual else reconstructed_entries(db, start, end)
            missing = Counter()
            for row in candidates:
                if actual and not row.get("closed"):
                    missing["still_open"] += 1
                    continue
                if actual:
                    reason, prices = prices_for_entry(tape, row, cutoff, GAP)
                else:
                    reason, prices = reconstructed_prices(tape, row, cutoff)
                if reason:
                    missing[reason] += 1
                    continue
                result = compare(prices)
                if result is None:
                    missing["incomplete_ticks_or_exit"] += 1
                    continue
                trade_id = row["id"] if actual else row["decision_id"]
                trial = {"id": trade_id, "day": day.isoformat(), "cohort": cohort, "side": row["side"],
                         "setup": row["setup"], **result}
                grouped[(cohort, day.isoformat())].append(trial)
                if actual and args.compare_entry_model:
                    decision = db.execute("SELECT summary FROM decisions WHERE id=?",
                                          (row.get("dispatch_id") or trade_id,)).fetchone()
                    if decision is None:
                        continue
                    decision = json.loads(decision[0])
                    if decision["side"] != row["side"]:
                        continue
                    reason, modeled = reconstructed_prices(tape, decision, cutoff)
                    shadow = compare(modeled) if reason is None else None
                    if shadow is None:
                        continue
                    paired["actual"].append(trial)
                    paired["modeled"].append({**trial, **shadow})
            matched = len(grouped[(cohort, day.isoformat())])
            coverage[day.isoformat()] = {"matched": matched, "eligible": matched + sum(missing.values()),
                                         "missing": dict(missing)}
    trials = [row for group in grouped.values() for row in group]
    results = [{"cohort": cohort, "day": day, **score(group, delay)}
               for (cohort, day), group in sorted(grouped.items()) for delay in (250, 500)]
    for cohort in ("native_fills", "reconstructed_entries"):
        group = [row for row in trials if row["cohort"] == cohort]
        results.extend({"cohort": cohort, "day": "total", **score(group, delay)} for delay in (250, 500))
    args.output.mkdir(parents=True, exist_ok=False)
    write_csv(args.output / "summary.csv", results)
    write_csv(args.output / "trials.csv", trials)
    (args.output / "coverage.json").write_text(json.dumps(coverage, indent=2), encoding="utf-8")
    if args.compare_entry_model:
        entry_comparison = [{"entry": basis, **score(group, delay)}
                            for basis, group in paired.items() for delay in (250, 500)]
        write_csv(args.output / "paired-entry-comparison.csv", entry_comparison)
        write_csv(args.output / "paired-entry-trials.csv",
                  [{"entry": basis, **row} for basis, group in paired.items() for row in group])
        print(json.dumps({"paired_entry_comparison": entry_comparison}))
    print(json.dumps({"coverage": coverage, "results": results}))


if __name__ == "__main__":
    main()
