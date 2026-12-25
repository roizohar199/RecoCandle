"""Forward-only NQ short breakout comparison. No trading or ledger writes."""
import argparse
import json
import sqlite3
import zlib
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import numpy as np

import replay
from weak_8s import TickConfirmation

FIRST = "2026-12-25"
S = replay.SECOND
SKIP = {"kind": "skip", "net_cents": 0}


def decisions(ledger, start):
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        query = "SELECT summary,evidence FROM decisions WHERE day>=? ORDER BY decided_at,id"
        for summary, evidence in db.execute(query, (start,)):
            row = json.loads(summary)
            if (row["expiry"], row["side"], row["setup"], row["eligible"]) != ("2027-03", "SELL", "breakout", True):
                continue
            data = json.loads(zlib.decompress(evidence))
            quote = data["quote"]
            trigger = quote.get("scanner_context") or {}
            yield row["day"], row["decided_at"], quote.get("timestamp"), trigger


def ticks(source, day):
    # Include adjacent calendar dates for overnight sessions.
    dates = [date.fromisoformat(day) + timedelta(days=n) for n in (-1, 0, 1)]
    files = [p for d in dates for p in sorted(source.glob(d.strftime("%Y%m%d") + "*.Last.ncd"))]
    if files:
        return TickConfirmation(np.concatenate([
            np.fromiter(replay.decode(path), dtype=replay.TICK_DTYPE) for path in files
        ]))


def compare(tape, row):
    _, decided, snapshot, trigger = row
    if not snapshot or any(trigger.get(k) is None for k in ("trigger_close", "level", "bar_time")):
        return "missing_trigger"
    if (trigger.get("setup"), trigger.get("side"), trigger.get("frame")) != ("breakout", "SELL", "15s"):
        return "wrong_trigger"
    at = replay.timestamp(decided)
    deadline = replay.timestamp(snapshot) + 8 * S
    closed = (trigger["bar_time"] + 15) * S
    if not closed <= at < deadline - S:
        return "expired"
    if tape is None:
        return "missing_tape"
    last = int(tape.t.searchsorted(at, side="right")) - 1
    if last < 0 or at - tape.t[last] > replay.GAP:
        return "missing_decision"
    close = round(trigger["trigger_close"] * 4)
    level = round(trigger["level"] * 4)
    if tape.bid[last] > close:
        trade = tape.bounded_trade(at, deadline, -1)
        return trade["kind"] if trade["kind"] not in ("TP", "SL") else (trade, trade)
    if level - close < 8:
        return SKIP, SKIP
    candle = tape.weak(closed)
    if candle is None:
        return "missing_bars"
    opened, _, typical = candle
    if 4 * (opened - close) <= typical:
        return SKIP, SKIP
    # Require a continuous Bid below support from the close through the decision.
    first = int(tape.t.searchsorted(closed, side="right")) - 1
    if (first < 0 or closed - tape.t[first] > replay.GAP
            or np.any(np.diff(tape.t[first:last + 1]) > replay.GAP)):
        return "missing_hold"
    if np.any(tape.bid[first:last + 1] >= level):
        return SKIP, SKIP
    trade = tape.bounded_trade(at, deadline, -1)
    return trade["kind"] if trade["kind"] not in ("TP", "SL") else (SKIP, trade)


def summarize(results):
    paired = [v for v in results if isinstance(v, tuple)]
    def totals(index):
        trades = [pair[index] for pair in paired]
        return {"tp": sum(t["kind"] == "TP" for t in trades),
                "sl": sum(t["kind"] == "SL" for t in trades),
                "net_cents": sum(t["net_cents"] for t in trades)}
    baseline, exception = totals(0), totals(1)
    return {"signals": len(results), "matched": len(paired),
            "excluded": dict(Counter(v for v in results if isinstance(v, str))),
            "skip_rule": baseline, "exception_rule": exception,
            "tp_returned": exception["tp"] - baseline["tp"],
            "sl_added": exception["sl"] - baseline["sl"],
            "delta_cents": exception["net_cents"] - baseline["net_cents"]}


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--smoke", action="store_true", help="Old data for technical checks only")
    args = cli.parse_args()
    replay.HOLD = 24 * 3600 * S  # 30/30 only, no 180-second time exit
    source = Path.home() / "Documents/NinjaTrader 8/db/tick/NQ 03-27"
    by_day = {}
    for row in decisions(Path("var/learning.sqlite3"), "2026-12-24" if args.smoke else FIRST):
        if args.smoke and row[0] >= FIRST:
            continue
        by_day.setdefault(row[0], []).append(row)
    results = []
    for day, rows in by_day.items():
        tape = ticks(source, day)
        current = [compare(tape, row) for row in rows]
        print(day, json.dumps(summarize(current)))
        results.extend(current)
        del tape
    print("SMOKE ONLY" if args.smoke else "FORWARD", json.dumps(summarize(results)))


if __name__ == "__main__":
    main()
