"""Offline comparison of decision-time entry and closed-candle confirmation."""

import argparse
import csv
import hashlib
import json
import shutil
import sqlite3
import sys
import zlib
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
EDGE = HERE.parents[1]
sys.path.insert(0, str(EDGE / "2026-12-17/formula26/additional_days/source"))
from decode_nt import SECOND, decode  # noqa: E402

GAP = 4 * SECOND
BAR = 15 * SECOND
HOLD = 180 * SECOND
SLIPPAGE = (0, 1, 2)
SETUPS = (
    "breakout", "pullback", "reversal", "retest", "range", "other", "absorption",
    "prior_high_short", "formula26", "sir", "breaker_block", "dalton_acceptance", "dalton_rejection",
)
TICK_DTYPE = np.dtype([("stamp", "i8"), ("last", "i4"), ("size", "i8"), ("bid", "i4"), ("ask", "i4")])


def timestamp(value):
    at = datetime.fromisoformat(value).astimezone(UTC)
    return int(at.replace(microsecond=0).timestamp()) * SECOND + at.microsecond * 10


def freeze_decisions(ledger, days):
    slots = ",".join("?" for _ in days)
    sql = f"SELECT summary,evidence FROM decisions WHERE day IN ({slots}) ORDER BY decided_at,id"
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for summary, evidence in db.execute(sql, days):
            record, context = json.loads(summary), json.loads(zlib.decompress(evidence))
            if record["expiry"] != "2027-03":
                continue
            action = record["side"]
            trigger = context["context"].get("local_trigger") or {}
            setup, side = record["setup"], action
            cohort = "approved" if record["eligible"] else "blocked"
            if action == "WAIT":
                cohort = "wait"
                setup = {"breakout": "breakout", "sweep": "reversal"}.get(trigger.get("setup"), "unattributed")
                side = trigger.get("side") if setup != "unattributed" else None
                if (not trigger.get("detected_at") or side not in ("BUY", "SELL")
                    or timestamp(trigger["detected_at"]) > timestamp(record["decided_at"])):
                    setup, side = "unattributed", None
            elif context["output"].get("formula26") is True and context["quote"].get("formula26"):
                setup = "formula26"
            yield {
                "id": record["decision_id"], "day": record["day"], "at": record["decided_at"],
                "model": record["model"], "cohort": cohort, "setup": setup, "side": side,
                "trigger_at": trigger.get("detected_at"), "trigger_frame": trigger.get("frame"),
                "block": record.get("block"),
            }


def freeze_tapes(source, decisions, output):
    date_prefixes = {
        (date.fromisoformat(row["day"]) + timedelta(days=offset)).strftime("%Y%m%d")
        for row in decisions for offset in (-1, 0, 1)
    }
    frozen = output / "ncd"
    frozen.mkdir()
    manifest = {}
    for path in sorted(source.glob("*.Last.ncd")):
        if path.name[:8] not in date_prefixes:
            continue
        copy = frozen / path.name
        shutil.copyfile(path, copy)
        manifest[copy.name] = hashlib.sha256(copy.read_bytes()).hexdigest()
    if not manifest:
        raise ValueError(f"No dated Last files in {source}")
    return manifest


def read_tapes(frozen, manifest):
    chunks = []
    for name, digest in sorted(manifest.items()):
        path = frozen / name
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Frozen tape checksum mismatch: {name}")
        chunks.append(np.fromiter(decode(path), dtype=TICK_DTYPE))
    return np.concatenate(chunks)


class Tape:
    def __init__(self, ticks):
        self.t = np.ascontiguousarray(ticks["stamp"])
        self.last, self.bid, self.ask = ticks["last"], ticks["bid"], ticks["ask"]
        if (not len(ticks) or np.any(np.diff(self.t) < 0)
                or np.any(self.last <= 0) or np.any(self.bid <= 0) or np.any(self.bid > self.ask)):
            raise ValueError("Unordered tape or invalid NinjaTrader tick prices")
        self.gaps = np.flatnonzero(np.diff(self.t) > GAP) + 1

    def confirmation(self, at, sign):
        before = int(self.t.searchsorted(at, side="right")) - 1
        if before < 0 or at - self.t[before] > GAP:
            return "missing_decision_quote", None
        start = ((at + BAR - 1) // BAR) * BAR
        end = start + BAR
        left, right = self.t.searchsorted([start, end])
        if (left == right or right == len(self.t)
                or self.t[left] - start > GAP or end - self.t[right - 1] > GAP
                or self.t[right] - end > GAP
                or self.gaps.searchsorted(before, side="right") != self.gaps.searchsorted(right, side="right")):
            return "missing_confirmation_tape", None
        close = int(self.last[right - 1])
        if sign * (close - self.last[left]) <= 0 or sign * (close - self.last[before]) < 1:
            return "no_confirmation", None
        return "confirmed", end

    def trade(self, at, sign, slip):
        send = at + SECOND
        i = int(self.t.searchsorted(send, side="right"))
        if i == len(self.t) or self.t[i] - send > GAP:
            return {"kind": "missing_fill"}
        entry = int(self.ask[i] if sign == 1 else self.bid[i]) + sign * slip
        exit_quotes = self.bid if sign == 1 else self.ask
        horizon = int(self.t.searchsorted(self.t[i] + HOLD))
        gap_at = int(self.gaps.searchsorted(i, side="right"))
        gap = int(self.gaps[gap_at]) if gap_at < len(self.gaps) else len(self.t)
        moves = (exit_quotes[i + 1:min(horizon + 1, gap)] - entry) * sign
        hits = np.flatnonzero(np.abs(moves) >= 30)
        if len(hits):
            index = int(hits[0])
            kind = "TP" if moves[index] >= 30 else "SL"
        elif horizon < gap:
            index, kind = horizon - i - 1, "TIME"
        else:
            return {"kind": "exit_gap" if gap < len(self.t) else "end_of_tape"}
        ticks = 30 if kind == "TP" else int(moves[index]) - slip
        return {"kind": kind, "net_cents": ticks * 500 - 310, "entry": entry / 4,
                "fill_stamp": int(self.t[i]), "exit_stamp": int(self.t[i + 1 + index])}


def compare(tape, row):
    if row["side"] not in ("BUY", "SELL"):
        return
    sign = 1 if row["side"] == "BUY" else -1
    at = timestamp(row["at"])
    confirmation, after = tape.confirmation(at, sign)
    for slip in SLIPPAGE:
        now = tape.trade(at, sign, slip)
        delayed = tape.trade(after, sign, slip) if after else {"kind": confirmation}
        if confirmation == "no_confirmation":
            delayed["net_cents"] = 0
        yield {**row, "slip": slip,
               "comparable": "net_cents" in now and "net_cents" in delayed,
               **{f"{label}_{k}": v for label, trade in (("now", now), ("confirm", delayed))
                  for k, v in trade.items()}}


def metrics(rows, variant):
    outcomes = Counter(r[f"{variant}_kind"] for r in rows)
    amounts = [r[f"{variant}_net_cents"] for r in rows if r[f"{variant}_kind"] in ("TP", "SL", "TIME")]
    equity = np.cumsum([0, *amounts], dtype=np.int64)
    wins, losses = sum(max(n, 0) for n in amounts), -sum(min(n, 0) for n in amounts)
    return {"trades": len(amounts), "TP": outcomes["TP"], "SL": outcomes["SL"], "time": outcomes["TIME"],
            "skip": outcomes["no_confirmation"], "net_usd": sum(amounts) / 100,
            "expectancy_usd": round(sum(amounts) / (100 * len(amounts)), 2) if amounts else None,
            "profit_factor": round(wins / losses, 3) if losses else None,
            "drawdown_usd": int((np.maximum.accumulate(equity) - equity).max()) / 100}


def report(trials):
    groups = defaultdict(list)
    for row in trials:
        for day, setup, cohort in (
            (row["day"], row["setup"], row["cohort"]),
            ("all", row["setup"], row["cohort"]),
            (row["day"], "all", row["cohort"]),
            ("all", "all", row["cohort"]),
        ):
            groups[(day, setup, cohort, row["slip"])].append(row)
    for (day, setup, cohort, slip), rows in sorted(groups.items()):
        common = [r for r in rows if r["comparable"]]
        skipped = [r for r in common if r["confirm_kind"] == "no_confirmation"]
        discard = Counter(f"{r['now_kind']}/{r['confirm_kind']}" for r in rows if not r["comparable"])
        yield {"day": day, "setup": setup, "cohort": cohort, "slip": slip, "observed": len(rows),
               "matched": len(common), "days": len({r["day"] for r in common}), "excluded": dict(discard),
               "saved_losses": sum(r["now_net_cents"] < 0 for r in skipped),
               "missed_winners": sum(r["now_net_cents"] > 0 for r in skipped),
               **{f"{v}_{k}": x for v in ("now", "confirm") for k, x in metrics(common, v).items()}}


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(path, rows):
    records = list(rows)
    fields = dict.fromkeys(key for row in records for key in row)
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(fields))
        writer.writeheader()
        writer.writerows(records)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ledger", type=Path)
    cli.add_argument("--tick-dir", type=Path, help="NinjaTrader db/tick/NQ 03-27")
    cli.add_argument("--frozen-run", type=Path, help="Reuse copied decisions and checksum-verified tapes")
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--days", nargs="+", type=lambda s: date.fromisoformat(s).isoformat())
    args = cli.parse_args()
    if args.frozen_run:
        config = json.loads((args.frozen_run / "run_config.json").read_text(encoding="utf-8"))
        decisions = json.loads((args.frozen_run / "decisions.json").read_text(encoding="utf-8"))
        days = config["days"]
    else:
        if not args.ledger or not args.days or not args.tick_dir or args.tick_dir.name != "NQ 03-27":
            cli.error("Provide --ledger, --days and the dated NQ 03-27 --tick-dir, or --frozen-run")
        days = sorted(set(args.days))
        decisions = list(freeze_decisions(args.ledger, days))
    args.output.mkdir(parents=True)
    if not decisions:
        raise ValueError("No March NQ decisions on the requested dates")
    dump(args.output / "decisions.json", decisions)
    if args.frozen_run:
        manifest = config["ncd_sha256"]
        shutil.copytree(args.frozen_run / "ncd", args.output / "ncd")
    else:
        manifest = freeze_tapes(args.tick_dir, decisions, args.output)
    ticks = read_tapes(args.output / "ncd", manifest)
    dump(args.output / "run_config.json", {
        "days": days, "contract": "NQ 03-27", "tick_count": len(ticks),
        "observed_setups": sorted(set(r["setup"] for r in decisions)),
        "untested_setups": sorted(set(SETUPS) - {r["setup"] for r in decisions}),
        "unattributed_wait_by_day": dict(Counter(r["day"] for r in decisions if r["side"] is None)),
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "ncd_sha256": manifest, "slippage_ticks": SLIPPAGE,
        "order_delay_ms": 1000, "hold_seconds": 180, "stop_ticks": 30, "target_ticks": 30,
        "fee_cents": 310,
    })
    tape = Tape(ticks)
    trials = [trial for row in decisions for trial in compare(tape, row)]
    write_csv(args.output / "trades.csv", trials)
    write_csv(args.output / "summary.csv", report(trials))


if __name__ == "__main__":
    main()
