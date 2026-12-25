"""Offline forward comparison using original, frozen structural tickets."""
from contextlib import closing
from datetime import datetime, date, timedelta
from hashlib import sha256
import json
import sqlite3
import sys

from compare import (ARMS, HERE, NY, ROOT, TM, SECOND, compare, signals, table, tape_for,
                     sensitivity, session, stamp_iso)
sys.path.insert(0, str(HERE.parent / "nq-absorption-comparison"))
from forward import collect, publish, symbol_for, windows, SOURCE, WEB

FIRST = date(2026, 12, 28)
ARCHIVE = ROOT / "var/time-machine/four-way"
LEDGER = ROOT / "var/learning.sqlite3"
LOCK = {
    HERE / "protocol.json": "c0c1b2879ade48e2219f50d11af89d932fc85cc94255a50ff37d40bedfc8da19",
    HERE / "compare.py": "a9a1bed8a2d2f3cee4b35abf83474bafff321db7ecb378a6055214eff00baa1b",
    TM / "replay.py": "3bb21ec4ed4a409e1cb7c8246fd0fd10eb877082d29e47b86edbd859f23a5494",
    TM / "weak_8s.py": "ae04ef2368786f48cb04ab5025918d2e1c4ae4642f3e729279eb8e65785f75d1",
    TM / "replay_managed_exits.py": "b0e364a97e9fd61b12babfabf2d1ba90c7236456cad007a30434b0488ea69959",
    TM.parents[1] / "2026-12-17/formula26/additional_days/source/decode_nt.py":
        "96050f41b564a53045dbe22f015f49deb38aaae1d39a67aa1f5b090dd152a9a7",
}


def check_lock():
    for path, expected in LOCK.items():
        if sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen rule changed: " + path.name)
    return sha256("".join(LOCK.values()).encode()).hexdigest()


def tickets(db, day, symbol):
    key = day.isoformat()
    expiry = "20" + symbol[-2:] + "-" + symbol[3:5]
    dates = [(day - timedelta(days=1)).isoformat(), key]
    rows = [r for r in signals(db, dates, expiry) if r["day"] == key]
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate signals")
    return rows


def replay_session(tape, rows):
    results = []
    for row in rows:
        legs = compare(tape, row)
        for arm in ("dynamic", "early"):
            if any(legs[arm].get(k) != legs["fixed"].get(k) for k in ("entry", "fill_stamp")):
                raise ValueError("Different entry in exit-only arm")
        direction = 1 if row["side"] == "BUY" else -1
        candle = tape.weak(row["at"])
        weak = None if candle is None else 4 * direction * (candle[1] - candle[0]) <= candle[2]
        results.append(dict(id=row["id"], day=row["day"], side=row["side"], setup=row["setup"],
                            decision=stamp_iso(row["at"]), weak=weak, **legs))
    return results


def weak_stats(rows):
    weak = [r for r in rows if r["weak"] and r["fixed"]["kind"] in ("TP", "SL")
            and "net_cents" in r["confirmation"]]
    base = sum(r["fixed"]["net_cents"] for r in weak)
    confirm = sum(r["confirmation"]["net_cents"] for r in weak)
    return dict(pairs=len(weak), sl_saved=sum(r["fixed"]["kind"] == "SL" and r["confirmation"]["kind"] != "SL" for r in weak),
                tp_missed=sum(r["fixed"]["kind"] == "TP" and r["confirmation"]["kind"] != "TP" for r in weak),
                new_sl=sum(r["fixed"]["kind"] == "TP" and r["confirmation"]["kind"] == "SL" for r in weak),
                new_tp=sum(r["fixed"]["kind"] == "SL" and r["confirmation"]["kind"] == "TP" for r in weak),
                skipped=sum("entry" not in r["confirmation"] for r in weak),
                base_usd=base/100, confirmed_usd=confirm/100, delta_usd=(confirm-base)/100)


def summary(day, rows):
    common = [r for r in rows if all("net_cents" in r[v] for v in ARMS)]
    return dict(day=day, original=len(rows), matched=len(common), missing=len(rows)-len(common),
                rows=table(common, day), weak=weak_stats(rows))


def update(ledger=LEDGER, source=SOURCE, archive=ARCHIVE, web=WEB, now=None):
    now = (now or datetime.now(NY)).astimezone(NY)
    lock = check_lock()
    days, missing, records = [], [], []
    with closing(sqlite3.connect(ledger.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        for day, start, end in windows(now):
            if day < FIRST:
                continue
            key = day.isoformat()
            symbol = symbol_for(day)
            target = archive / (key + ".json")
            saved = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
            if saved and saved["lock"] != lock:
                raise ValueError("Mixed experiment versions")
            rows = tickets(db, day, symbol)
            if not rows:
                missing.append(dict(day=key, reason="no_signals"))
                continue
            paths, hours, expected = collect(source, start, end, symbol)
            if not paths:
                missing.append(dict(day=key, reason="ticks", hours=hours, expected=expected))
                continue
            signature = {p.name: [p.stat().st_size, p.stat().st_mtime_ns] for p in paths}
            digest = sha256(json.dumps(rows,sort_keys=True).encode()).hexdigest()
            if not saved or saved["files"] != signature or saved["signals"] != digest:
                hashes = {}
                tape = tape_for(source / symbol, key, hashes)
                if tape is None or session(key)[1] - tape.t[-1] > 60*SECOND:
                    missing.append(dict(day=key, reason="session_end"))
                    continue
                prepared = replay_session(tape, rows)
                saved = dict(day=key, symbol=symbol, lock=lock, hashes=hashes, signals=digest,
                             files=signature, records=prepared)
                publish(target, saved)
            records.extend(saved["records"])
            days.append(summary(key, saved["records"]))
    daily = [row for item in days for row in item["rows"]]
    result = dict(start=FIRST.isoformat(), days=days, missing=missing, total=summary("all", records),
                  sensitivity=[sensitivity(daily, arm) for arm in ARMS[1:]] if any(d["matched"] for d in days) else [])
    for folder in ("public", "dist"):
        publish(web / folder / "time-machine-four-way.json", result)
    return result


if __name__ == "__main__":
    update()
