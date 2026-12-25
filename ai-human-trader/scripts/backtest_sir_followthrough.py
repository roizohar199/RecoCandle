"""Measure a next-bar SIR confirmation on the same frozen NinjaTrader sample."""

import argparse
import csv
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from scripts.backtest_sir_new_sessions import ADDITIONAL, DELAYS, checksum
from scripts.backtest_structure_setups import replay

from aht.learning_archive import SECOND


def ledger(trades):
    counts = Counter(t["exit_kind"] or "unresolved" for t in trades)
    return dict(tp=counts["TP"], sl=counts["SL"], time_exit=counts["time_exit"],
                unresolved=counts["unresolved"], net_usd=round(sum(t["net_usd"] or 0 for t in trades), 2))


def formation_key(trade):
    return trade["day"], trade["side"], trade["formation"]


def compare(rows, days):
    result = {}
    for delay in DELAYS:
        a, b = ([t for t in rows if t["delay_ms"] == delay and t["day"] in days and t["variant"] == v]
                for v in ("ema_only", "ema_then_next_15s"))
        left, right = {formation_key(t): t for t in a}, {formation_key(t): t for t in b}
        assert len(left) == len(a) and len(right) == len(b)
        dropped = [t for k, t in left.items() if k not in right]
        added = [t for k, t in right.items() if k not in left]
        changed = [dict(day=k[0], side=k[1], formation=k[2], before=left[k]["exit_kind"], after=right[k]["exit_kind"],
                        net_change=round((right[k]["net_usd"] or 0) - (left[k]["net_usd"] or 0), 2))
                   for k in left.keys() & right.keys() if left[k]["net_usd"] != right[k]["net_usd"]]
        result[str(delay)] = dict(ema=ledger(a), followthrough=ledger(b), excluded_baseline=ledger(dropped),
                                  newly_executed=ledger(added), changed_matches=changed,
                                  net_delta_usd=round(ledger(b)["net_usd"] - ledger(a)["net_usd"], 2))
    return result


def audit_next_candle(tape, trade):
    end = trade["retest_at"]
    with np.load(tape, allow_pickle=False) as data:
        stamp, last = data["stamp"], data["last"]
        start_idx, end_idx = stamp.searchsorted([end * SECOND, (end + 15) * SECOND])
        bar = last[start_idx:end_idx] / 4
    assert len(bar)
    buy = trade["side"] == "BUY"
    needed = trade["retest_high"] + .25 if buy else trade["retest_low"] - .25
    actual = float(bar[-1])
    return {
        "formation": trade["formation"], "retest_closed_utc": datetime.fromtimestamp(end, UTC).isoformat(),
        "trend_close": trade["trend_close"], "ema9": trade["ema9"], "previous_ema9": trade["ema9_previous"],
        "entry_utc": trade["entry_at"], "entry_price": trade["entry_price"], "stop_fill_utc": trade["closed_at"],
        "stop_distance_ticks": 30, "next_open": float(bar[0]), "next_high": float(bar.max()),
        "next_low": float(bar.min()), "next_close": actual, "required_close": needed,
        "next_candle_closed_in_required_direction": actual >= needed if buy else actual <= needed,
        "net_usd": trade["net_usd"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous = json.loads((args.frozen / "summary.json").read_text())
    with (ADDITIONAL / "coverage.csv").open(encoding="utf-8-sig", newline="") as f:
        archived = {r["day"]: ADDITIONAL / "tapes" / r["tape"] for r in csv.DictReader(f)}
    tapes = {}
    trades = []
    for r in previous["included"]:
        day = r["day"]
        path = args.frozen / f"{day}.npz"
        if not path.is_file():
            path = archived[day]
        if checksum(path) != r["sha256"]:
            raise ValueError(f"Frozen tape checksum mismatch on {day}")
        tapes[day] = path
        for confirm in (False, True):
            variant = "ema_then_next_15s" if confirm else "ema_only"
            trades.extend(dict(variant=variant, **t) for t in replay(day, path, sir_trend=True,
                          sir_followthrough=confirm) if t["timeframe_seconds"] == 60 and t["delay_ms"] in DELAYS)
    paired = compare(trades, tapes.keys())
    for delay, pair in paired.items():
        old = previous["all"][delay]["ema_5m"]
        assert all(pair["ema"][k] == old[k] for k in ("tp", "sl", "time_exit", "unresolved", "net_usd")), (delay, pair)
    december = previous["december_dates"]
    stops = [audit_next_candle(tapes[t["day"]], t) for t in trades
             if t["variant"] == "ema_only" and t["delay_ms"] == 1000 and t["day"] in december
             and t["exit_kind"] == "SL"]
    report = dict(days=previous["dates"], december_days=december, all=paired, december=compare(trades, december),
                  december_stop_audit=stops, fill_model=previous["fill_model"],
                  extra_rule="First actionable EMA-aligned retest. Only the immediately following 15s close can qualify. Close at least one tick beyond retest high for long or below retest low for short, preserve structural invalidation and original quote distance band. Apply latency after the new close.")
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    with (args.output / "trades.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for t in trades for k in t)))
        writer.writeheader()
        writer.writerows(trades)
    print(json.dumps({k: report[k] for k in ("all", "december", "december_stop_audit")}, indent=2))


if __name__ == "__main__":
    main()
