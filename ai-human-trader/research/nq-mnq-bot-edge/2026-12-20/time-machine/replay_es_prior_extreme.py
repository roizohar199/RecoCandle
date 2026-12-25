"""Compare the historical ES-momentum rule with an ES prior-session breakout."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from replay import GAP, SECOND, Tape, timestamp, write_csv
from replay_es_confirmation import compare, native_breakouts, read_tape, recorded_breakouts, trial
from weak_8s import TickConfirmation

NY = ZoneInfo("America/New_York")
LOCAL = ZoneInfo("Asia/Jerusalem")
HOUR = 3600 * SECOND
HOLDS = (5, 15, 30)


def start(day):
    return datetime.combine(day - timedelta(days=1), time(18), NY)


def finish(day):
    return datetime.combine(day, time(17), NY)


def prior(day):
    return day - timedelta(days=3 if day.weekday() == 0 else 1)


def levels(tape, day):
    begin, end = (timestamp(d.isoformat()) for d in (start(day), finish(day)))
    left, right = tape.t.searchsorted([begin, end])
    stamps = tape.t[left:right]
    if (not len(stamps) or stamps[0] - begin > 60 * SECOND or end - stamps[-1] > 60 * SECOND
            or len(np.unique((stamps - begin) // HOUR)) != 23
            or (len(stamps) > 1 and np.max(np.diff(stamps)) > 120 * SECOND)):
        return None
    trades = tape.last[left:right]
    return int(trades.max()), int(trades.min())


class EsBreak:
    def __init__(self, tape, day, high, low):
        self.tape = tape
        self.left = int(tape.t.searchsorted(timestamp(start(day).isoformat())))
        right = int(tape.t.searchsorted(timestamp(finish(day).isoformat())))
        trades = tape.last[self.left:right]
        self.inside = {
            "BUY": np.flatnonzero(trades <= high) + self.left,
            "SELL": np.flatnonzero(trades >= low) + self.left,
        }

    def seconds_beyond(self, at, side):
        tape = self.tape
        latest = int(tape.t.searchsorted(at, side="right")) - 1
        if latest < self.left or at - tape.t[latest] > GAP:
            return None
        inside = self.inside[side]
        count = int(inside.searchsorted(latest, side="right"))
        if not count or inside[count - 1] == latest:
            return 0
        cross = int(inside[count - 1]) + 1
        gaps = int(tape.gaps.searchsorted(latest, side="right"))
        if gaps:
            # Measure only continuous time beyond the level after the most recent gap.
            cross = max(cross, int(tape.gaps[gaps - 1]))
        return int(tape.t[latest] - tape.t[cross]) / SECOND


def summaries(rows):
    result = []
    variants = ("level_15s", "weak_level_15s", "level_5s", "level_30s")
    for group in ("all", "BUY", "SELL"):
        group_rows = [row for row in rows if group == "all" or row["side"] == group]
        for name in variants:
            reports = [{**row, "baseline_kind": row["es_wait_kind"], "baseline_net_cents": row["es_wait_net_cents"]}
                       for row in group_rows]
            result.append({"side": group, "confirmed": sum(row[name + "_confirmed"] for row in group_rows),
                           **compare(reports, name)})
        compared = [row for row in group_rows if row["level_15s_confirmed"]]
        result.append({"side": group, "confirmed": len(compared), **compare(compared, "es_wait"),
                       "variant": "confirmed_group_only"})
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for flag in ("ledger", "nq", "es", "output"):
        cli.add_argument(f"--{flag}", required=True, type=Path)
    args = cli.parse_args()
    days = [date(2026, 12, day) for day in (14, 15, 16, 17, 18, 21, 22)]
    file_days = {(day + timedelta(days=offset)).strftime("%Y%m%d") for day in days for offset in (-1, 0, 1)}
    nq = read_tape(args.nq, file_days, TickConfirmation)
    es = read_tape(args.es, file_days, Tape)
    coverage, rows = {}, []
    with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for day in days:
            end = finish(day)
            if day.day == 22:
                end = datetime.combine(day, time(22, 5), LOCAL)
            previous = levels(es, prior(day))
            reasons = Counter()
            coverage[day.isoformat()] = {"prior_day": prior(day).isoformat(), "counts": reasons}
            if previous is None:
                reasons["prior_session_incomplete"] += 1
                continue
            high, low = previous
            coverage[day.isoformat()].update(es_high=high / 4, es_low=low / 4)
            signal = EsBreak(es, day, high, low)
            select = native_breakouts if day.day >= 21 else recorded_breakouts
            for entry, saved in select(db, start(day), end):
                why, row = trial(entry, saved, nq, es, timestamp(end.isoformat()))
                if row is None:
                    reasons[why] += 1
                    continue
                decision_at = timestamp(row["decision_at"])
                age = signal.seconds_beyond(decision_at, row["side"])
                if age is None:
                    reasons["es_decision_gap"] += 1
                    continue
                reasons["matched"] += 1
                row.update(day=day.isoformat(), hold_seconds=age)
                for seconds in HOLDS:
                    name = f"level_{seconds}s"
                    confirmed = age >= seconds
                    row.update({name + "_confirmed": confirmed,
                                name + "_kind": row["es_wait_kind"] if confirmed else "no_confirmation",
                                name + "_net_cents": row["es_wait_net_cents"] if confirmed else 0})
                confirmed = not row["weak"] or age >= 15
                row.update(weak_level_15s_confirmed=confirmed,
                           weak_level_15s_kind=row["es_wait_kind"] if confirmed else "no_confirmation",
                           weak_level_15s_net_cents=row["es_wait_net_cents"] if confirmed else 0)
                rows.append(row)
    args.output.mkdir(parents=True, exist_ok=False)
    summary = summaries(rows)
    write_csv(args.output / "trials.csv", rows)
    write_csv(args.output / "summary.csv", summary)
    (args.output / "coverage.json").write_text(json.dumps(coverage, indent=2), encoding="utf-8")
    print(json.dumps({"coverage": coverage, "summary": summary}))


if __name__ == "__main__":
    main()
