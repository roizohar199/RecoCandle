"""Replay management on realized NQ entry fills with one contract per entry."""

import argparse
import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import numpy as np

from replay import GAP, SECOND, TICK_DTYPE, Tape, decode, timestamp, write_csv


ZONE = ZoneInfo("Asia/Jerusalem")
VARIANTS = {"fixed": (False, None), "early": (True, None), "lock": (False, 16), "both": (True, 16)}
REFINED_VARIANTS = {
    "fixed": (False, None), "early": (True, None), "lock_at_5": (False, 20), "lock_at_6": (False, 24),
    "early_and_lock_at_5": (True, 20), "early_and_lock_at_6": (True, 24),
}
MODELS = {"gpt-4.1-mini-2025-04-14", "gpt-6.2-astra"}


def trades_from_journal(start, until):
    page = 1
    while True:
        with urlopen(f"http://127.0.0.1:8765/api/lean/entries?page={page}", timeout=10) as response:
            payload = json.load(response)
        for row in payload["entries"]:
            at = datetime.fromisoformat(row["decided_at"]).astimezone(ZONE)
            if not (start <= at < until and row["execution_account"] == "Sim101" and row["symbol"] == "NQH2027"):
                continue
            if at.hour * 60 + at.minute < 990 and row["decision_model"] in MODELS and row["setup"] in {"other", "breakout"}:
                continue
            yield row
        if not payload["has_more"]:
            break
        page += 1


def prices_for_entry(tape, row, until, max_gap):
    observation = row.get("execution_observation") or {}
    fills = observation.get("native_fills") or []
    callback = max((timestamp(fill["callback_at"]) for fill in fills if fill.get("callback_at")), default=None)
    price = row.get("entry_fill_price")
    if callback is None or price is None:
        return "missing_fill", None
    sign = 1 if row["side"] == "BUY" else -1
    index = int(tape.t.searchsorted(callback, side="right"))
    previous = index - 1
    if previous < 0 or index >= len(tape.t) or tape.t[index] - tape.t[previous] > max_gap:
        return "missing_entry_ticks", None
    gap_index = int(tape.gaps.searchsorted(previous, side="right"))
    end = int(tape.gaps[gap_index]) if gap_index < len(tape.gaps) else len(tape.t)
    end = min(end, int(tape.t.searchsorted(until, side="right")))
    quotes = tape.bid if sign == 1 else tape.ask
    average_ticks = price * 4
    anchor = math.floor(average_ticks + 0.5) if sign == 1 else math.ceil(average_ticks - 0.5)
    anchor_offset_cents = round((anchor - average_ticks) * sign * 500)
    return None, (callback, tape.t[index:end], (quotes[index:end] - anchor) * sign, anchor_offset_cents)


def replay_exit(prices, early, lock_trigger, delay, slippage, *, continuation=False):
    fill_at, stamps, moves, anchor_offset_cents = prices
    stop = -30
    amend_at = exit_at = adverse_at = None
    for stamp, ticks in zip(stamps, moves, strict=True):
        if ticks >= 30:
            return "TP", 14690 + anchor_offset_cents
        if ticks <= stop:
            return ("LOCK" if stop == 12 else "SL"), (int(ticks) - slippage) * 500 - 310 + anchor_offset_cents
        if exit_at is not None and stamp >= exit_at:
            return "EARLY", (int(ticks) - slippage) * 500 - 310 + anchor_offset_cents
        if amend_at is not None and stamp >= amend_at:
            if ticks >= 13:
                stop = 12
            amend_at = None
        if lock_trigger is not None and stop < 12 and amend_at is None and ticks >= lock_trigger and exit_at is None:
            amend_at = stamp + delay
        if early and stop < 12 and exit_at is None and stamp - fill_at <= 8 * SECOND:
            if ticks > -16:
                adverse_at = None
            elif not continuation or (adverse_at is not None and stamp > adverse_at and ticks <= -17):
                exit_at = stamp + delay
            elif adverse_at is None:
                adverse_at = stamp
    return None


def evaluate(tape, rows, until, delay_ms, slippage, max_gap=GAP, *, refined=False):
    trials = []
    missing = Counter()
    cutoff = timestamp(until.isoformat())
    variants = REFINED_VARIANTS if refined else VARIANTS
    for row in rows:
        observed = row.get("exit_observed_at")
        if not row.get("closed") or (observed and datetime.fromisoformat(observed) > until):
            missing["still_open"] += 1
            continue
        reason, prices = prices_for_entry(tape, row, cutoff, max_gap)
        if reason is not None:
            missing[reason] += 1
            continue
        results = {name: replay_exit(prices, early, trigger, delay_ms * (SECOND // 1000), slippage,
                                     continuation=refined)
                   for name, (early, trigger) in variants.items()}
        if any(result is None for result in results.values()):
            missing["incomplete_ticks_or_exit"] += 1
            continue
        trial = {key: row[key] for key in ("id", "side", "setup", "decided_at", "entry_fill_price", "exit_kind")}
        for name, (kind, cents) in results.items():
            trial.update({f"{name}_exit": kind, f"{name}_net_cents": cents})
        trials.append(trial)
    return trials, dict(missing)


def summaries(trials, *, refined=False):
    baseline = sum(row["fixed_net_cents"] for row in trials)
    for name in REFINED_VARIANTS if refined else VARIANTS:
        outcomes = Counter(row[f"{name}_exit"] for row in trials)
        net = sum(row[f"{name}_net_cents"] for row in trials)
        yield {"variant": name, "sample": len(trials), **{kind: outcomes[kind] for kind in ("TP", "SL", "EARLY", "LOCK")},
               "TP_missed": sum(row["fixed_exit"] == "TP" and row[f"{name}_exit"] != "TP" for row in trials),
               "SL_improved": sum(row["fixed_exit"] == "SL" and row[f"{name}_net_cents"] > row["fixed_net_cents"]
                                  for row in trials),
               "net_usd": net / 100, "delta_usd": (net - baseline) / 100}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--tick-dir", type=Path, required=True)
    cli.add_argument("--until", type=datetime.fromisoformat, required=True)
    cli.add_argument("--max-gap-seconds", type=int, choices=(4, 5), default=4)
    cli.add_argument("--refined", action="store_true", help="Require continuation for early exit and test 5/6-point locks")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    until = args.until.astimezone(ZONE)
    start = until.replace(hour=1, minute=0, second=0, microsecond=0)
    files = sorted(args.tick_dir.glob(f"{until:%Y%m%d}*.Last.ncd"))
    ticks = np.concatenate([np.fromiter(decode(path), dtype=TICK_DTYPE) for path in files])
    tape = Tape(ticks)
    max_gap = args.max_gap_seconds * SECOND
    tape.gaps = np.flatnonzero(np.diff(tape.t) > max_gap) + 1
    rows = list(trades_from_journal(start, until))
    tape_end = datetime.fromtimestamp(int(tape.t[-1]) / SECOND, ZONE).isoformat()
    args.output.mkdir(parents=True, exist_ok=False)
    print(json.dumps({"journal_entries": len(rows), "last_tick": tape_end, "ticks": len(ticks),
                      "cutoff": until.isoformat()}))
    for delay, slippage in ((250, 1), (500, 2)):
        trials, missing = evaluate(tape, rows, until, delay, slippage, max_gap, refined=args.refined)
        result = list(summaries(trials, refined=args.refined))
        print(json.dumps(dict(delay_ms=delay, slippage_ticks=slippage, missing=missing, results=result)))
        write_csv(args.output / f"trials-{delay}ms.csv", trials)
        write_csv(args.output / f"summary-{delay}ms.csv", result)


if __name__ == "__main__":
    main()
