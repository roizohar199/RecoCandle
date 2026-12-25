"""Paired NQ replay for the December 24 short range proposal. Read-only journals."""
import csv
import json
import sqlite3
import sys
import zlib
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT / "apps/api"), str(ROOT / "research/nq-absorption-comparison")]
from aht import learning_ideas as ideas
from forward import NY, SOURCE, collect, load
from replay import GAP, SECOND, timestamp
from weak_8s import TickConfirmation, DEADLINE, ORDER_DELAY

DAY = "2026-12-24"
ID = "nq_f648332a3bb849e9d548"
OUT = ROOT / "var/time-machine/short-range-5m-2026-12-24"
DATES = [date(2026, 12, n) for n in (14, 15, 16, 17, 18, 21, 22, 23, 24)]


def database(name):
    return sqlite3.connect((ROOT / "var" / (name + ".sqlite3")).as_uri() + "?mode=ro", uri=True)


def journal():
    with closing(database("entry-review")) as db:
        entries = {r["id"]: r for (payload,) in db.execute(
            "SELECT payload FROM entries WHERE decided_at >= '2026-12-14' AND decided_at < '2026-12-25'"
        ) if (r := json.loads(payload)).get("execution_account") == "Sim101"
            and r.get("side") == "SELL" and r.get("setup") == "breakout" and r.get("closed")}
    with closing(database("learning")) as db:
        saved = json.loads(db.execute("SELECT ideas FROM lab_days WHERE day=?", (DAY,)).fetchone()[0])
        rule = next(item["rule"] for item in saved if item["rule"]["id"] == ID)
        assert ideas.idea_id(rule) == ID and rule["trend"] == "5m" and rule["session"] == "any"
        groups = defaultdict(list)
        for key, summary, blob in db.execute(
            "SELECT id,summary,evidence FROM decisions WHERE day BETWEEN '2026-12-13' AND ? "
            "AND json_extract(summary,'$.side')='SELL' AND json_extract(summary,'$.setup')='breakout' "
            "AND json_extract(summary,'$.eligible')=1 ORDER BY decided_at", (DAY,)):
            record = json.loads(summary)
            if record["expiry"] != "2027-03":
                continue
            evidence = json.loads(zlib.decompress(blob))
            at = datetime.fromisoformat(record["decided_at"]).astimezone(NY)
            day = at.date() + timedelta(days=int(at.hour >= 18))
            features = ideas.features(record, evidence)
            groups[day].append((key, timestamp(record["decided_at"]), timestamp(evidence["quote"]["timestamp"]),
                                features, entries.get(key)))
    return rule, groups


def closed_bars(tape, start, end, seconds):
    edges = np.arange(start, end + 1, seconds, dtype=np.int64)
    cuts = tape.t.searchsorted(edges * SECOND)
    bars = {}
    for stamp, a, b in zip(edges, cuts[:-1], cuts[1:]):
        if a == b:
            continue
        prices = tape.last[a:b]
        bars[int(stamp)] = dict(time=int(stamp), open=int(prices[0])/4, close=int(prices[-1])/4,
                                high=int(prices.max())/4, low=int(prices.min())/4)
    return bars


def price_signals(tape, start, end, rule):
    minutes = closed_bars(tape, start, end, 60)
    five = closed_bars(tape, start, end, 300)
    base = {k: v for k, v in rule.items() if k != "id"}
    base["trend"] = "any"
    for boundary in range(start + 600, end, 60):
        m = [minutes.get(boundary - 60*i) for i in (4, 3, 2, 1)]
        last = boundary // 300 * 300
        f = [five.get(last - 600), five.get(last - 300)]
        if not all(m) or not all(f):
            continue
        change = f[1]["close"] - f[0]["close"]
        features = dict(frames={"1m": {"SELL": ideas._patterns(m, -1)}},
                        trends={"5m": "SELL" if change < 0 else "BUY" if change > 0 else "flat"})
        if not ideas.matches(base, features):
            continue
        at = boundary * SECOND
        yield at, ideas.matches(rule, features)


def paired(day, key, cohort, result, held, **extra):
    kind = result["kind"]
    known = kind in ("TP", "SL", "TIME")
    net = result["net_cents"] if known else None
    return dict(day=day.isoformat(), id=key, cohort=cohort, confirmed=held,
                outcome=kind, base_cents=net, filtered_cents=(net if held else 0) if known else None,
                **extra)


def summary(records):
    valid = [r for r in records if r["base_cents"] is not None]
    kept = [r for r in valid if r["confirmed"]]
    base, filtered = (Counter(r["outcome"] for r in group) for group in (valid, kept))
    a = sum(r["base_cents"] for r in valid)
    b = sum(r["filtered_cents"] for r in valid)
    return dict(signals=len(records), matched=len(valid), missing=len(records)-len(valid),
                base_tp=base["TP"], base_sl=base["SL"], base_time=base["TIME"], net=a/100,
                kept=len(kept), tp=filtered["TP"], sl=filtered["SL"], time=filtered["TIME"],
                sl_saved=base["SL"]-filtered["SL"], tp_missed=base["TP"]-filtered["TP"],
                filtered_net=b/100, delta=(b-a)/100)


def main():
    rule, records = journal()
    rows = []
    for day in DATES:
        start = datetime.combine(day - timedelta(days=1), time(18), NY)
        end = datetime.combine(day, time(13, 15) if day.isoformat() == DAY else time(17), NY)
        paths, hours, expected = collect(SOURCE, start, end, "NQ 03-27")
        if hours != expected:
            raise ValueError("Missing hours on " + str(day))
        ticks = load(paths)
        tape = TickConfirmation(ticks)
        # Sensitivity only: keep the same fills, but assume no quote changes between Last prints.
        continuous = TickConfirmation(ticks)
        continuous.gaps = np.array([], dtype=np.int64)
        for at, held in price_signals(tape, int(start.timestamp()), int(end.timestamp()), rule):
            result = tape.bounded_trade(at, at + DEADLINE, -1)
            rows.append(paired(day, at, "1m", result, held))
            estimate = continuous.bounded_trade(at, at + DEADLINE, -1) if result["kind"] == "exit_gap" else result
            rows.append(paired(day, at, "1m_estimate", estimate, held))
        for key, at, snapshot, features, entry in records[day]:
            if not timestamp(start.isoformat()) <= at < timestamp(end.isoformat()):
                continue
            if "5m" not in features.get("trends", {}):
                continue
            confirm = features["trends"]["5m"] == "SELL"
            both = ideas.matches(rule, features)
            result = (tape.bounded_trade(at, snapshot + DEADLINE, -1)
                      if snapshot <= at < snapshot + DEADLINE - ORDER_DELAY else {"kind": "deadline"})
            rows.append(paired(day, key, "decisions_5m", result, confirm))
            rows.append(paired(day, key, "decisions_both", result, both))
            estimate = continuous.bounded_trade(at, snapshot + DEADLINE, -1) if result["kind"] == "exit_gap" else result
            rows.append(paired(day, key, "decisions_5m_estimate", estimate, confirm))
            rows.append(paired(day, key, "decisions_both_estimate", estimate, both))
            if entry is not None:
                kind = {"Take Profit": "TP", "Stop Loss": "SL"}.get(entry["exit_kind"], "OTHER")
                actual = dict(kind=kind, net_cents=round(100*entry["gross_pnl_usd"]/entry["quantity"])-310)
                rows.append(paired(day, key, "journal_5m", actual, confirm))
                rows.append(paired(day, key, "journal_both", actual, both))
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["cohort"], row["day"]].append(row)
        grouped[row["cohort"], "all"].append(row)
    report = [dict(cohort=k, day=d, **summary(group)) for (k,d),group in sorted(grouped.items())]
    OUT.mkdir(parents=True, exist_ok=True)
    for name, data in (("summary", report), ("signals", rows)):
        with (OUT / (name + ".csv")).open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    print(json.dumps([r for r in report if r["day"] in (DAY, "all")]))


if __name__ == "__main__":
    main()
