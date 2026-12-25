"""Wait for NQ tick confirmation only for weak breakouts opposed by ES."""

import argparse
import json
import sqlite3
import zlib
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import numpy as np

from replay import GAP, SECOND, TICK_DTYPE, Tape, decode, timestamp, write_csv
from replay_managed_exits import MODELS, ZONE, trades_from_journal
from weak_8s import DEADLINE, ORDER_DELAY, TickConfirmation


OUTCOMES = {"TP", "SL", "TIME"}
NO_ENTRY = {"deadline", "no_confirmation"}


def read_tape(folder, days, tape_type):
    files = sorted(path for path in folder.glob("*.Last.ncd") if path.name[:8] in days and path.stat().st_size > 24)
    return tape_type(np.concatenate([np.fromiter(decode(path), dtype=TICK_DTYPE) for path in files]))


def es_direction(tape, at):
    left, right = tape.t.searchsorted([at - 15 * SECOND, at], side="right") - 1
    if (left < 0 or right == left or at - tape.t[right] > GAP or at - 15 * SECOND - tape.t[left] > GAP
            or tape.gaps.searchsorted(left, side="right") != tape.gaps.searchsorted(right, side="right")):
        return None
    # Midpoint in half ticks. Two units correspond to one ES tick.
    return int(tape.bid[right] + tape.ask[right] - tape.bid[left] - tape.ask[left])


def recorded_breakouts(db, start, end):
    for raw, blob in db.execute("SELECT summary,evidence FROM decisions WHERE decided_at>=? AND decided_at<?",
                                (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())):
        row = json.loads(raw)
        if (row["expiry"] != "2027-03" or row["eligible"] is not True or row["setup"] != "breakout"
                or row["side"] not in ("BUY", "SELL") or row["mode"] != "desktop_continuous"):
            continue
        local = datetime.fromisoformat(row["decided_at"]).astimezone(ZONE)
        if local.hour * 60 + local.minute < 990 and row["model"] in MODELS:
            continue
        yield {"id": row["decision_id"], "side": row["side"]}, (raw, blob)


def native_breakouts(db, start, end):
    for entry in trades_from_journal(start, end):
        if entry["setup"] != "breakout" or not entry["closed"]:
            continue
        observed = entry.get("exit_observed_at")
        if observed and datetime.fromisoformat(observed) > end:
            continue
        decision = db.execute("SELECT summary,evidence FROM decisions WHERE id=?",
                              (entry.get("dispatch_id") or entry["id"],)).fetchone()
        yield entry, decision


def trial(entry, decision, nq, es, cutoff):
    if decision is None:
        return "missing_decision", None
    summary, evidence = json.loads(decision[0]), json.loads(zlib.decompress(decision[1]))
    snap = evidence.get("quote", {}).get("timestamp")
    if (summary["side"] != entry["side"] or summary["setup"] != "breakout" or not snap):
        return "incompatible_decision", None
    at, snapshot = timestamp(summary["decided_at"]), timestamp(snap)
    deadline = snapshot + DEADLINE
    if not snapshot <= at < deadline - ORDER_DELAY or at + 181 * SECOND > cutoff:
        return "decision_or_exit_near_cutoff", None
    sign = 1 if entry["side"] == "BUY" else -1
    base = nq.bounded_trade(at, deadline, sign)
    if base["kind"] not in OUTCOMES:
        return f"baseline_{base['kind']}", None
    measure = nq.weak(at)
    if measure is None:
        return "missing_nq_strength", None
    opening, close, normal = measure
    weak = 4 * sign * (close - opening) <= normal
    es_move = es_direction(es, at) if weak else None
    if weak and es_move is None:
        return "missing_es_direction", None
    opposed = weak and sign * es_move <= -2
    confirmation = nq.confirm(at, deadline, sign) if weak else base
    if opposed and confirmation["kind"] not in OUTCOMES | NO_ENTRY:
        return f"confirmation_{confirmation['kind']}", None
    result = confirmation if opposed else base
    row = {"id": entry["id"], "side": entry["side"], "decision_at": summary["decided_at"],
           "weak": weak, "es_midpoint_change_ticks": es_move / 2 if weak else None,
           "es_opposed": opposed}
    for name, outcome in (("baseline", base), ("es_wait", result), ("wait_if_weak", confirmation)):
        row.update({f"{name}_kind": outcome["kind"], f"{name}_net_cents": outcome.get("net_cents")})
    return None, row


def compare(rows, variant):
    rows = [row for row in rows if row[f"{variant}_net_cents"] is not None]
    base = Counter(row["baseline_kind"] for row in rows)
    outcomes = Counter(row[f"{variant}_kind"] for row in rows)
    base_net = sum(row["baseline_net_cents"] for row in rows)
    net = sum(row[f"{variant}_net_cents"] for row in rows)
    return {"variant": variant, "sample": len(rows), "baseline_tp": base["TP"], "baseline_sl": base["SL"],
            "baseline_time": base["TIME"], "tp": outcomes["TP"], "sl": outcomes["SL"], "time": outcomes["TIME"],
            "skip": sum(outcomes[kind] for kind in NO_ENTRY),
            "sl_saved": sum(row["baseline_kind"] == "SL" and row[f"{variant}_kind"] != "SL" for row in rows),
            "new_sl": sum(row["baseline_kind"] != "SL" and row[f"{variant}_kind"] == "SL" for row in rows),
            "tp_missed": sum(row["baseline_kind"] == "TP" and row[f"{variant}_kind"] != "TP" for row in rows),
            "new_tp": sum(row["baseline_kind"] != "TP" and row[f"{variant}_kind"] == "TP" for row in rows),
            "baseline_net_usd": base_net / 100, "net_usd": net / 100, "delta_usd": (net - base_net) / 100}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--nq", type=Path, required=True)
    cli.add_argument("--es", type=Path, required=True)
    cli.add_argument("--ledger", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--recorded-days", type=date.fromisoformat, nargs="+",
                     help="Use eligible archived model decisions on the listed days")
    args = cli.parse_args()
    if args.recorded_days:
        days = set(args.recorded_days)
        limits = [(datetime.combine(day, time(1), ZONE), datetime.combine(day + timedelta(days=1), time(), ZONE))
                  for day in sorted(days)]
        tape_days = {f"{day:%Y%m%d}" for day in days | {d + timedelta(days=1) for d in days}}
    else:
        tape_days = {"20261221", "20261222"}
        limits = [(datetime.fromisoformat("2026-12-21T01:00:00+02:00"),
                   datetime.fromisoformat("2026-12-22T00:00:00+02:00")),
                  (datetime.fromisoformat("2026-12-22T01:00:00+02:00"),
                   datetime.fromisoformat("2026-12-22T22:05:00+02:00"))]
    nq = read_tape(args.nq, tape_days, TickConfirmation)
    es = read_tape(args.es, tape_days, Tape)
    pick = recorded_breakouts if args.recorded_days else native_breakouts
    trial_rows = []
    coverage = {}
    with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for start, end in limits:
            reasons = Counter()
            day = start.date().isoformat()
            for entry, decision in pick(db, start, end):
                reason, row = trial(entry, decision, nq, es, timestamp(end.isoformat()))
                reasons[reason or "matched"] += 1
                if row is not None:
                    trial_rows.append({"day": day, **row})
            coverage[day] = dict(reasons)
    reports = []
    for group, rows in (("all", trial_rows), *((day, [r for r in trial_rows if r["day"] == day])
                                               for day in coverage)):
        reports.append({"group": group, "cohort": "all", **compare(rows, "es_wait")})
        reports.append({"group": group, "cohort": "opposed", **compare([r for r in rows if r["es_opposed"]], "es_wait")})
        reports.append({"group": group, "cohort": "weak_control", **compare([r for r in rows if r["weak"]], "wait_if_weak")})
    args.output.mkdir(parents=True, exist_ok=False)
    write_csv(args.output / "trials.csv", trial_rows)
    write_csv(args.output / "summary.csv", reports)
    info = {"coverage": coverage, "ticks_es": len(es.t), "last_es": datetime.fromtimestamp(es.t[-1] / SECOND, ZONE).isoformat(),
            "ticks_nq": len(nq.t), "last_nq": datetime.fromtimestamp(nq.t[-1] / SECOND, ZONE).isoformat()}
    (args.output / "coverage.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    print(json.dumps({**info, "results": reports}))


if __name__ == "__main__":
    main()
