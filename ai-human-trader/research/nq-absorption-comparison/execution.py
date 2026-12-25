"""Shared one-contract execution and independent position accounting."""
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from aht.absorption import AbsorptionSignal
from aht.learning_replay import _Exit, _HOLD, _MAX_GAP
from signals import NY, SECOND, iso

GAP = int(_MAX_GAP.total_seconds() * SECOND)
HOLD = int(_HOLD.total_seconds() * SECOND)


def label(signal, tape, end):
    at = signal["stamp"]
    sign = 1 if signal["side"] == "BUY" else -1
    if not signal["actionable"]:
        return dict(block="not_actionable")
    times = tape["stamp"]
    send = at + SECOND
    i = int(times.searchsorted(send, side="right"))
    if i >= len(times) or times[i] >= end or times[i] - times[i-1] > GAP:
        return dict(block="missing_entry_ticks")
    if times[i] - at > 8 * SECOND:
        return dict(block="expired")
    event = AbsorptionSignal(signal["side"], signal["level"], signal["retest_at"], signal["delta"],
                             signal["rejection"], signal["confirmed_at"], signal["close"])
    if not event.actionable(SimpleNamespace(last=tape["last"][i-1] / 4), send / SECOND):
        return dict(block="reversed_before_send")
    fill = int(times[i])
    entry = (int(tape["ask" if sign == 1 else "bid"][i]) + sign) / 4
    levels = dict(stop_ticks=30, target_ticks=30, stop_price=entry - sign * 7.5,
                  target_price=entry + sign * 7.5)
    trade = dict(entry_stamp=fill, entry_price=entry, **levels)
    exit_model = _Exit(levels)
    quotes = tape["bid" if sign == 1 else "ask"]
    for j in range(i, len(times)):
        stamp = int(times[j])
        if stamp >= end or (j > i and stamp - times[j-1] > GAP):
            break
        if tape["bid"][j] <= 0 or tape["ask"][j] < tape["bid"][j]:
            break
        exit_model.check(datetime.fromtimestamp(stamp / SECOND, NY), int(quotes[j]) / 4, entry,
                         sign, stamp - fill >= HOLD)
        if result := exit_model.result:
            kind = result["exit_kind"]
            return dict(**trade, outcome="TIMEOUT" if kind == "time_exit" else kind,
                        exit_stamp=stamp, exit_price=result["exit_price"], net_usd=result["net_usd"])
    # An unknown exit cannot be scored. Reserve the position through its maximum lifetime.
    return dict(**trade, block="missing_exit_ticks", exit_stamp=min(end, fill + HOLD))


def usable(rows, boundary):
    return [r for r in rows if r.get("outcome") and r["exit_stamp"] < boundary]


def simulate(rows, version, accept, scores=None):
    busy_until = -1
    decisions = []
    for row in rows:
        score = (scores or {}).get(row["id"], {})
        reason = ""
        if row["stamp"] <= busy_until:
            reason = "position_open"
        elif not row["actionable"]:
            reason = "not_actionable"
        elif not accept(row):
            reason = "filter"
        elif row.get("block"):
            reason = row["block"]
        entered = not reason or reason == "missing_exit_ticks"
        if entered:
            busy_until = row["exit_stamp"]
        record = dict(id=row["id"], day=row["day"], part=row["part"], symbol=row["symbol"],
                      side=row["side"], setup="Absorption + Retest", version=version, signal_time=iso(row["stamp"]),
                      decision="OPEN" if entered else "SKIP", skip_reason=reason if not entered else "",
                      data_issue=row.get("block", ""), **score)
        for key in ("entry_price", "stop_price", "target_price", "exit_price", "outcome", "net_usd"):
            record[key] = row.get(key) if entered else None
        record["entry_time"] = iso(row["entry_stamp"]) if entered else None
        record["exit_time"] = iso(row["exit_stamp"]) if entered and row.get("outcome") else None
        decisions.append(record)
    return decisions


def metrics(records):
    closed = [r for r in records if r.get("outcome")]
    equity = peak = drawdown = 0
    for trade in closed:
        equity += round(trade["net_usd"] * 100)
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    counts = {key: sum(r["outcome"] == key for r in closed) for key in ("TP", "SL", "TIMEOUT")}
    hits = counts["TP"] + counts["SL"]
    opened = sum(r["decision"] == "OPEN" for r in records)
    return dict(candidates=len(records), opened=opened, closed=len(closed), unknown=opened-len(closed),
                coverage=opened / len(records) if records else None, **counts,
                tp_ratio=counts["TP"] / hits if hits else None, net_usd=equity / 100,
                mean_usd=round(equity / 100 / len(closed), 2) if closed else None, max_drawdown_usd=drawdown/100)
