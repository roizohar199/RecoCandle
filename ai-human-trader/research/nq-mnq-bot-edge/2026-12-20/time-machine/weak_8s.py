"""Test tick confirmation inside the original decision lifetime, only for weak setups."""

import argparse
import hashlib
import json
import sqlite3
import zlib
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np

from replay import (
    BAR, EDGE, GAP, SECOND, Tape, dump, freeze_decisions, freeze_tapes, metrics, read_tapes,
    timestamp, write_csv,
)
from technical import scan

DEADLINE = 8 * SECOND
ORDER_DELAY = SECOND
BASE_SLIPPAGE = 1


class TickConfirmation(Tape):
    def weak(self, at):
        close = at // BAR * BAR
        edges = close + np.arange(-4, 1) * BAR
        parts = self.t.searchsorted(edges)
        starts, ends = parts[:-1], parts[1:]
        if (np.any(starts == ends) or np.any(self.t[starts] - edges[:-1] > GAP)
                or np.any(edges[1:] - self.t[ends - 1] > GAP)
                or self.gaps.searchsorted(starts[0], side="right") != self.gaps.searchsorted(ends[-1])):
            return None
        ranges = [int(self.last[a:b].max() - self.last[a:b].min())
                  for a, b in zip(starts[:-1], ends[:-1], strict=True)]
        normal = max(1, sorted(ranges)[1])
        return int(self.last[starts[-1]]), int(self.last[ends[-1] - 1]), normal

    def bounded_trade(self, at, deadline, sign):
        first = int(self.t.searchsorted(at + ORDER_DELAY, side="right"))
        if first == len(self.t) or self.t[first] > deadline:
            successor = int(self.t.searchsorted(deadline, side="right"))
            if successor == len(self.t) or self.t[successor] - deadline > GAP:
                return {"kind": "missing_deadline_tape"}
            return {"kind": "deadline", "net_cents": 0}
        return self.trade(at, sign, BASE_SLIPPAGE)

    def confirm(self, at, deadline, sign):
        last_viable = deadline - ORDER_DELAY
        start = int(self.t.searchsorted(at, side="right"))
        past = int(self.t.searchsorted(last_viable, side="right"))
        if start == 0 or at - self.t[start - 1] > GAP:
            return {"kind": "missing_decision_tick"}
        ref = start - 1
        gap_at = int(self.gaps.searchsorted(ref, side="right"))
        gap = int(self.gaps[gap_at]) if gap_at < len(self.gaps) else len(self.t)
        last = min(past, gap)
        hits = np.flatnonzero(
            (sign * (self.last[start:last] - self.last[ref]) >= 2)
            & (sign * (self.bid[start:last] - self.bid[ref]) >= 2)
            & (sign * (self.ask[start:last] - self.ask[ref]) >= 2)
        )
        if len(hits):
            stamp = int(self.t[start + int(hits[0])])
            return {"confirmation_ms": (stamp - at) / (SECOND / 1000),
                    **self.bounded_trade(stamp, deadline, sign)}
        if past >= len(self.t) or gap <= past or self.t[past] - last_viable > GAP:
            return {"kind": "missing_confirmation_window"}
        return {"kind": "no_confirmation", "net_cents": 0}


def evaluate(tape, row):
    if row["side"] not in ("BUY", "SELL") or not row["snapshot"]:
        return None
    at, snapshot = timestamp(row["at"]), timestamp(row["snapshot"])
    sign = 1 if row["side"] == "BUY" else -1
    deadline = snapshot + DEADLINE
    if not snapshot <= at < deadline - ORDER_DELAY:
        return {**row, "status": "decision_outside_deadline"}
    baseline = tape.bounded_trade(at, deadline, sign)
    if baseline["kind"] not in ("TP", "SL", "TIME"):
        return {**row, "status": "baseline_" + baseline["kind"]}
    measure = tape.weak(at)
    if measure is None:
        return {**row, "status": "strength_coverage_missing"}
    opening, close, normal = measure
    displacement = sign * (close - opening)
    weak = 4 * displacement <= normal
    filtered = tape.confirm(at, deadline, sign) if weak else baseline
    status = "matched" if "net_cents" in filtered else filtered["kind"]
    return {**row, "status": status, "weak": weak, "body_share": displacement / normal,
            **{f"{arm}_{key}": val for arm, outcome in (("now", baseline), ("confirm", filtered))
               for key, val in outcome.items()}}


def collate(trials):
    groups = defaultdict(list)
    for row in trials:
        for day in (row["day"], "all"):
            for setup in (row["setup"], "all"):
                groups[(day, setup, row["cohort"], "all_decisions")].append(row)
                if not row["prior_entry_study"]:
                    groups[(day, setup, row["cohort"], "excluding_prior_entry_study")].append(row)
    for (day, setup, cohort, scope), rows in sorted(groups.items()):
        matched = [row for row in rows if row["status"] == "matched"]
        weak = [row for row in matched if row["weak"]]
        now, confirm = (metrics(matched, arm) for arm in ("now", "confirm"))
        yield {"day": day, "setup": setup, "cohort": cohort, "scope": scope, "observed": len(rows),
               "matched": len(matched), "weak": len(weak),
               "weak_skipped": sum(r["confirm_kind"] in ("no_confirmation", "deadline") for r in weak),
               "SL_saved": sum(r["now_kind"] == "SL" and r["confirm_kind"] != "SL" for r in weak),
               "TP_missed": sum(r["now_kind"] == "TP" and r["confirm_kind"] != "TP" for r in weak),
               "SL_new": sum(r["now_kind"] != "SL" and r["confirm_kind"] == "SL" for r in weak),
               "TP_new": sum(r["now_kind"] != "TP" and r["confirm_kind"] == "TP" for r in weak),
               "net_delta_usd": round(confirm["net_usd"] - now["net_usd"], 2),
               **{f"{arm}_{key}": val for arm, data in (("now", now), ("confirm", confirm))
                  for key, val in data.items()}}


def snapshot_rows(ledger, days):
    rows = list(freeze_decisions(ledger, days))
    known = EDGE / "2026-12-15/entry-price-wait-all-2316/frozen"
    old_ids = set().union(*(json.loads((known / file).read_text(encoding="utf-8-sig")).keys()
                             for file in ("orders.json", "signals.json")))
    ids = {row["id"] for row in rows}
    snapshots = {}
    slots = ",".join("?" for _ in days)
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for key, evidence in db.execute(f"SELECT id,evidence FROM decisions WHERE day IN ({slots})", days):
            if key in ids:
                quote = json.loads(zlib.decompress(evidence))["quote"]
                snapshots[key] = quote.get("timestamp")
    return [{**row, "snapshot": snapshots.get(row["id"]), "prior_entry_study": row["id"] in old_ids}
            for row in rows]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ledger", type=Path, required=True)
    cli.add_argument("--tick-dir", type=Path, required=True)
    cli.add_argument("--days", nargs="+", type=lambda s: date.fromisoformat(s).isoformat(), required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    if args.tick_dir.name != "NQ 03-27":
        cli.error("Expected the dated NQ 03-27 tape")
    rows = snapshot_rows(args.ledger, args.days)
    if not rows:
        cli.error("No recorded NQ 03-27 decisions on the requested dates")
    args.output.mkdir(parents=True)
    dump(args.output / "decisions.json", rows)
    checksums = freeze_tapes(args.tick_dir, rows, args.output)
    ticks = read_tapes(args.output / "ncd", checksums)
    tape = TickConfirmation(ticks)
    diagnostics = {}
    for day in sorted(set(args.days)):
        if date.fromisoformat(day).weekday() >= 5:
            continue
        for stamp, setup, side in scan(tape, ticks, date.fromisoformat(day), diagnostics):
            at = datetime.fromtimestamp(stamp / SECOND, UTC).isoformat()
            rows.append({"id": f"{setup}-{side}-{stamp}", "day": day, "at": at, "snapshot": at,
                         "setup": setup, "side": side, "prior_entry_study": False, "cohort": "reconstructed"})
    trials = [t for row in sorted(rows, key=lambda r: r["at"]) if (t := evaluate(tape, row)) is not None]
    dump(args.output / "manifest.json", {
        "days": args.days, "contract": "NQ 03-27", "tick_count": len(ticks),
        "ncd_sha256": checksums, "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "observed": dict(Counter(r["cohort"] for r in rows)), "coverage": dict(Counter(t["status"] for t in trials)),
        "unattributed_wait": sum(row["side"] is None for row in rows),
        "previous_entry_study_ids": sum(row["prior_entry_study"] for row in rows),
        "technical": diagnostics,
    })
    write_csv(args.output / "trials.csv", trials)
    write_csv(args.output / "summary.csv", collate(trials))


if __name__ == "__main__":
    main()
