"""Compare recorded breakouts and sweeps using point-in-time context."""
import argparse
import json
import sqlite3
import zlib
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from replay import GAP, SECOND, dump, freeze_tapes, metrics, read_tapes, timestamp, write_csv
from weak_8s import DEADLINE, ORDER_DELAY, TickConfirmation

SHORT_HOLD = 2 * SECOND
TARGET_TICKS = 30
OUTCOMES = {"TP", "SL", "TIME"}


def candidates(ledger, days, end, sweeps_only=False):
    marks = ", ".join("?" for _ in days)
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for summary, blob in db.execute(f"SELECT summary,evidence FROM decisions WHERE day IN ({marks}) ORDER BY decided_at,id", days):
            row = json.loads(summary)
            if (not row["eligible"] or row["expiry"] != "2027-03"
                    or timestamp(row["decided_at"]) >= end):
                continue
            evidence = json.loads(zlib.decompress(blob))
            context, quote = evidence["context"], evidence["quote"]
            trigger = context.get("local_trigger") or quote.get("scanner_context") or {}
            if sweeps_only:
                if (row["side"] not in ("BUY", "SELL") or trigger.get("setup") != "sweep"
                        or trigger.get("side") != row["side"] or trigger.get("frame") != "15s"):
                    continue
                group = "long_sweep" if row["side"] == "BUY" else "short_sweep"
                level = trigger.get("level")
            elif row["side"] == "SELL" and row["setup"] == "breakout":
                group = "short_breakout"
                level = (context.get("confirmation") or {}).get("level") or trigger.get("level")
            elif row["side"] == "BUY" and trigger.get("setup") == "sweep" and trigger.get("side") == "BUY":
                group = "long_sweep"
                level = trigger.get("level")
            else:
                continue
            yield {"id": row["decision_id"], "day": row["day"], "group": group, "at": row["decided_at"],
                   "snapshot": quote.get("timestamp"), "level": level, "journal_setup": row["setup"],
                   "book": evidence.get("book_at_decision"),
                   "data": (evidence.get("model_input") or {}).get("data") or {}}


def closed_bars(row, frame, seconds, cutoff):
    data = row["data"]
    columns = data.get("bar_columns") or []
    candles = (data.get("bars") or {}).get(frame) or []
    if candles and isinstance(candles[0], list):
        if not {"time", "open", "high", "low", "close"} <= set(columns):
            return []
        candles = [dict(zip(columns, bar, strict=True)) for bar in candles]
    return [bar for bar in candles if bar["time"] + seconds <= cutoff]


def short_filter(row, tape, at, deadline, baseline):
    bars = closed_bars(row, "15s", 15, timestamp(row["snapshot"]) // SECOND)[-4:]
    if len(bars) != 4 or any(b["time"] - a["time"] != 15 for a, b in zip(bars, bars[1:])):
        return {"kind": "missing_strength"}
    median_ticks = max(1, sorted(round(4 * (b["high"] - b["low"])) for b in bars[:3])[1])
    last = bars[-1]
    bearish_ticks = round(4 * (last["open"] - last["close"]))
    if 4 * bearish_ticks > median_ticks:
        return baseline
    if row["level"] is None:
        return {"kind": "missing_breakout_level"}
    level = round(4 * row["level"])
    stop_at = at + SHORT_HOLD
    if stop_at + ORDER_DELAY >= deadline:
        return {"kind": "skip_deadline", "net_cents": 0}
    ref = int(tape.t.searchsorted(at, side="right")) - 1
    end = int(tape.t.searchsorted(stop_at))
    if (ref < 0 or end == len(tape.t) or at - tape.t[ref] > GAP
            or tape.t[end] - stop_at > GAP or np.any(np.diff(tape.t[ref:end + 1]) > GAP)):
        return {"kind": "missing_hold_ticks"}
    if tape.t[end] + ORDER_DELAY >= deadline:
        return {"kind": "skip_deadline", "net_cents": 0}
    if np.any(tape.last[ref:end + 1] >= level) or np.any(tape.ask[ref:end + 1] >= level):
        return {"kind": "skip_reclaim", "net_cents": 0}
    return tape.bounded_trade(int(tape.t[end]), deadline, -1)


def sweep_filter(row, tape, at, baseline, sign):
    book = row["book"] or {}
    if not row["level"] or not book.get("bid") or not book.get("ask") or not book.get("timestamp"):
        return {"kind": "missing_reclaim_context"}
    if not 0 <= at - timestamp(book["timestamp"]) <= GAP:
        return {"kind": "missing_decision_book"}
    cutoff = timestamp(row["snapshot"]) // SECOND
    fast = closed_bars(row, "15s", 15, cutoff)
    slow = closed_bars(row, "5m", 300, cutoff)
    if not fast or cutoff - fast[-1]["time"] >= 30 or len(slow) < 5:
        return {"kind": "missing_structure"}
    level = round(4 * row["level"])
    # Check the reclaim only from the completed bar onward.
    start = int(tape.t.searchsorted((fast[-1]["time"] + 15) * SECOND, side="left"))
    end = int(tape.t.searchsorted(at, side="right"))
    if (start >= end or tape.t[start] - (fast[-1]["time"] + 15) * SECOND > GAP
            or at - tape.t[end - 1] > GAP or np.any(np.diff(tape.t[start:end]) > GAP)):
        return {"kind": "missing_hold_ticks"}
    exit_quote = book["bid"] if sign == 1 else book["ask"]
    if (sign * (round(4 * fast[-1]["close"]) - level) <= 0
            or sign * (round(4 * exit_quote) - level) <= 0
            or np.any(sign * (tape.last[start:end] - level) < 0)):
        return {"kind": "skip_lost_reclaim", "net_cents": 0}
    # Normalize prices so resistance above a long and support below a short
    # are both pivots in the direction of the trade.
    far_edge = "high" if sign == 1 else "low"
    pivots = [sign * round(4 * bar[far_edge]) for bar in slow]
    entry_quote = sign * round(4 * (book["ask"] if sign == 1 else book["bid"])) + 1
    nearest = min((pivot for left, pivot, right in zip(pivots, pivots[1:], pivots[2:])
                   if pivot > left and pivot >= right and pivot >= entry_quote), default=None)
    if nearest is not None and nearest - entry_quote < TARGET_TICKS:
        return {"kind": "skip_resistance_within_target" if sign == 1 else "skip_support_within_target",
                "net_cents": 0, "room_ticks": nearest - entry_quote}
    return baseline


def trial(row, tape):
    result = {k: v for k, v in row.items() if k not in {"book", "data"}}
    at = timestamp(row["at"])
    if not row["snapshot"]:
        return {**result, "status": "missing_snapshot"}
    snap = timestamp(row["snapshot"])
    deadline = snap + DEADLINE
    if not snap <= at < deadline - ORDER_DELAY:
        return {**result, "status": "decision_outside_deadline"}
    sign = 1 if row["group"] == "long_sweep" else -1
    baseline = tape.bounded_trade(at, deadline, sign)
    if baseline["kind"] not in OUTCOMES:
        return {**result, "status": "baseline_" + baseline["kind"]}
    filtered = (short_filter(row, tape, at, deadline, baseline) if row["group"] == "short_breakout"
                else sweep_filter(row, tape, at, baseline, sign))
    return {**result, "status": "matched" if "net_cents" in filtered else filtered["kind"],
            **{f"{arm}_{key}": value for arm, outcome in (("now", baseline), ("confirm", filtered))
               for key, value in outcome.items()}}


def summary(rows, label, group):
    rows = [row for row in rows if row["group"] == group]
    matched = [row for row in rows if row["status"] == "matched"]
    skipped = Counter(row["confirm_kind"] for row in matched if row["confirm_kind"].startswith("skip_"))
    return {"sample": label, "setup": group, "observed": len(rows), "matched": len(matched),
            "days_measured": len({row["day"] for row in matched}),
            "changed": sum(row["now_fill_stamp"] != row.get("confirm_fill_stamp") for row in matched),
            "SL_saved": sum(row["now_kind"] == "SL" and row["confirm_kind"] != "SL" for row in matched),
            "TP_missed": sum(row["now_kind"] == "TP" and row["confirm_kind"] != "TP" for row in matched),
            "SL_added": sum(row["now_kind"] != "SL" and row["confirm_kind"] == "SL" for row in matched),
            "TP_added": sum(row["now_kind"] != "TP" and row["confirm_kind"] == "TP" for row in matched),
            "skips": dict(skipped), "excluded": dict(Counter(row["status"] for row in rows if row["status"] != "matched")),
            **{f"{arm}_{key}": value for arm in ("now", "confirm") for key, value in metrics(matched, arm).items()}}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ledger", type=Path, required=True)
    cli.add_argument("--tick-dir", type=Path, required=True)
    cli.add_argument("--today", required=True)
    cli.add_argument("--sweeps-only", action="store_true", help="Use aligned 15s sweeps in both directions")
    cli.add_argument("--days", nargs="+", required=True)
    cli.add_argument("--before-at", required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    if args.tick_dir.name != "NQ 03-27":
        cli.error("Use the dated NQ 03-27 NinjaTrader cache")
    rows = list(candidates(args.ledger, args.days, timestamp(args.before_at), args.sweeps_only))
    args.output.mkdir(parents=True)
    manifest = freeze_tapes(args.tick_dir, rows, args.output)
    ticks = read_tapes(args.output / "ncd", manifest)
    tape = TickConfirmation(ticks)
    outcomes = [trial(row, tape) for row in rows]
    today = [row for row in outcomes if row["day"] == args.today]
    older = [row for row in outcomes if row["day"] != args.today]
    cohorts = [(today, "today"), (older, "additional")]
    if args.sweeps_only:
        ny_open = datetime.fromisoformat(args.today + "T09:30:00").replace(tzinfo=ZoneInfo("America/New_York"))
        cash_open = timestamp(ny_open.isoformat())
        cohorts.extend((([r for r in today if timestamp(r["at"]) < cash_open], "today_before_cash"),
                        ([r for r in today if timestamp(r["at"]) >= cash_open], "today_cash")))
    groups = ("short_sweep" if args.sweeps_only else "short_breakout", "long_sweep")
    results = [summary(part, label, group) for part, label in cohorts for group in groups]
    dump(args.output / "run.json", {"before_at": args.before_at, "days": args.days, "ticks": len(tape.t),
         "tick_range_utc": [datetime.fromtimestamp(int(t) / SECOND, UTC).isoformat() for t in (tape.t[0], tape.t[-1])],
         "ncd_sha256": manifest, "sweeps_only": args.sweeps_only, "summary": results})
    write_csv(args.output / "trials.csv", outcomes)
    write_csv(args.output / "summary.csv", results)


if __name__ == "__main__":
    main()

