"""One-contract diagnostic on the original frozen bracket tickets, never a live order."""
import argparse
import csv
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo
import zlib

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TM = HERE.parent / "nq-mnq-bot-edge/2026-12-20/time-machine"
sys.path[:0] = [str(ROOT / "apps/api"), str(TM)]
from replay import GAP, SECOND, TICK_DTYPE, decode, timestamp
from replay_managed_exits import replay_exit
from weak_8s import TickConfirmation, DEADLINE, ORDER_DELAY, BASE_SLIPPAGE

NY = ZoneInfo("America/New_York")
CONFIG = json.loads((HERE / "protocol.json").read_text())
ARMS = ("fixed", "dynamic", "confirmation", "early")
OUTCOMES = {"TP", "SL", "EARLY"}


def stamp_iso(t):
    return datetime.fromtimestamp(t / SECOND, timezone.utc).isoformat()


def session(day):
    d = date.fromisoformat(day)
    start = datetime.combine(d - timedelta(days=1), datetime.min.time(), NY).replace(hour=18)
    h, m = (13, 15) if day == "2026-12-24" else (17, 0)
    end = datetime.combine(d, datetime.min.time(), NY).replace(hour=h, minute=m)
    return timestamp(start.isoformat()), timestamp(end.isoformat())


def signals(db, days, expiry="2027-03"):
    sql = """SELECT d.id,d.summary,d.evidence,b.plan FROM decisions d
             JOIN lab_brackets b ON d.id=b.id WHERE d.day=? AND b.day=d.day ORDER BY d.decided_at,d.id"""
    for day in days:
        for key, summary, blob, ticket in db.execute(sql, (day,)):
            r = json.loads(summary)
            q = json.loads(zlib.decompress(blob))["quote"]
            plan = json.loads(ticket)
            at = timestamp(r["decided_at"])
            local = datetime.fromisoformat(r["decided_at"]).astimezone(NY)
            trading_day = (local.date() + timedelta(days=int(local.hour >= 18))).isoformat()
            start, end = session(trading_day)
            if r["expiry"] != expiry:
                continue
            if not (r["decision_id"] == key and r["eligible"]
                    and r["side"] == plan["side"] and plan["expiry"] == r["expiry"]
                    and start <= at < end and plan["cutoff_s"] == at // (15*SECOND)*15
                    and plan["stop_basis"] == plan["target_basis"] == "structure"):
                raise ValueError("Inconsistent frozen ticket " + key)
            yield dict(id=key, day=trading_day, ledger_day=day, at=at, snapshot=timestamp(q["timestamp"]), side=r["side"],
                       setup=r["setup"], plan=plan)


def tape_for(source, day, manifest):
    start, end = session(day)
    d = date.fromisoformat(day)
    prefixes = [(d+timedelta(days=n)).strftime("%Y%m%d") for n in (-1,0,1)]
    chunks = []
    for prefix in prefixes:
        for path in sorted(source.glob(prefix + "*.Last.ncd")):
            first = next(decode(path)).stamp
            if start <= first < end:
                manifest[path.name] = sha256(path.read_bytes()).hexdigest()
                chunks.append(np.fromiter(decode(path), dtype=TICK_DTYPE))
    if not chunks:
        return None
    ticks = np.concatenate(chunks)
    return Broker(ticks[(ticks["stamp"] >= start) & (ticks["stamp"] < end)])


class Broker(TickConfirmation):
    """Same timing for all arms, without the default Time Machine time exit."""
    def trade(self, at, sign, slip):
        i = int(self.t.searchsorted(at + ORDER_DELAY, side="right"))
        if i == len(self.t) or i == 0 or self.t[i] - self.t[i-1] > GAP:
            return {"kind": "missing_fill"}
        price = int(self.ask[i] if sign == 1 else self.bid[i]) + sign * slip
        return self.bracket(i, price, sign, 30, 30)

    def path(self, i, entry, sign):
        index = self.gaps.searchsorted(i, side="right")
        end = int(self.gaps[index]) if index < len(self.gaps) else len(self.t)
        quotes = self.bid if sign == 1 else self.ask
        return self.t[i:end], (quotes[i:end] - entry) * sign

    def bracket(self, i, entry, sign, stop, target):
        stamps, moves = self.path(i, entry, sign)
        hits = np.flatnonzero((moves >= target) | (moves <= -stop))
        out = dict(entry=entry/4, fill_stamp=int(self.t[i]), stop_ticks=stop, target_ticks=target)
        if not len(hits):
            return dict(out, kind="exit_gap" if i+len(stamps)<len(self.t) else "session_end_unknown")
        j = int(hits[0])
        tp = moves[j] >= target
        ticks = target if tp else int(moves[j]) - BASE_SLIPPAGE
        return dict(out, kind="TP" if tp else "SL", exit_stamp=int(stamps[j]), net_cents=ticks*500-310)

    def exits(self, row, base, sign):
        plan = row["plan"]
        i = int(self.t.searchsorted(base["fill_stamp"], side="left"))
        entry = round(base["entry"]*4)
        dynamic = self.bracket(i, entry, sign, plan["stop_ticks"], plan["target_ticks"])
        stamps, moves = self.path(i, entry, sign)
        result = replay_exit((int(stamps[0]), stamps, moves, 0), True, None, SECOND//4, BASE_SLIPPAGE,
                             continuation=True)
        if result and result[0] == "EARLY":
            early = dict(base, kind="EARLY", net_cents=result[1])
            early.pop("exit_stamp", None)
        else:
            if result and (result[0], result[1]) != (base["kind"], base.get("net_cents")):
                raise ValueError("Baseline and Early Stop execution diverged before trigger")
            early = base.copy()
        return dynamic, early


def compare(tape, row):
    at, deadline = row["at"], row["snapshot"] + DEADLINE
    sign = 1 if row["side"] == "BUY" else -1
    if tape is None:
        return {v: {"kind": "missing_tape"} for v in ARMS}
    if not row["snapshot"] <= at < deadline - ORDER_DELAY:
        return {v: {"kind": "deadline", "net_cents": 0} for v in ARMS}
    base = tape.bounded_trade(at, deadline, sign)
    if "entry" not in base:
        return {v: base.copy() for v in ARMS}
    dynamic, early = tape.exits(row, base, sign)
    strength = tape.weak(at)
    if strength is None:
        confirmation = {"kind": "missing_strength"}
    elif sign * (strength[1] - strength[0]) * 4 <= strength[2]:
        confirmation = tape.confirm(at, deadline, sign)
    else:
        confirmation = base.copy()
    if confirmation.get("fill_stamp", 0) > deadline:
        raise ValueError("Late confirmation fill")
    return dict(fixed=base, dynamic=dynamic, confirmation=confirmation, early=early)


def outcomes(rows, arm):
    items = [r[arm] for r in rows]
    kinds = Counter(r["kind"] for r in items)
    opened = sum("entry" in r for r in items)
    closed = sum(kinds[k] for k in OUTCOMES)
    stops = [r["stop_ticks"] for r in items if r["kind"] == "SL"]
    skipped = kinds["deadline"] + kinds["no_confirmation"]
    total = sum(r.get("net_cents", 0) for r in items)
    return dict(signals=len(items), opened=opened, no_entry=skipped, unknown_entry=len(items)-opened-skipped,
                closed=closed, unknown_exit=opened-closed, TP=kinds["TP"], SL=kinds["SL"],
                SL_original=stops.count(30), SL_moved=sum(s!=30 for s in stops),
                Early_Stop=kinds["EARLY"], other=closed-kinds["TP"]-kinds["SL"]-kinds["EARLY"],
                net_usd=total/100, tp_sl=kinds["TP"]/kinds["SL"] if kinds["SL"] else None,
                mean_trade=round(total/closed/100,2) if closed else None,
                mean_signal=round(total/len(items)/100,2) if items and all("net_cents" in i for i in items) else None)


def table(rows, day):
    results = []
    for arm in ARMS:
        data = outcomes(rows, arm)
        if data["closed"] != sum(data[k] for k in ("TP","SL","Early_Stop","other")):
            raise ValueError("Exit counts do not reconcile")
        results.append(dict(day=day, version=arm, **data))
    for r in results:
        r["delta_usd"] = round(r["net_usd"] - results[0]["net_usd"], 2)
    return results


def sensitivity(daily, arm):
    series = [r for r in daily if r["version"] == arm and r["signals"]]
    if not series:
        return {}
    values = np.array([r["delta_usd"] for r in series])
    counts = np.array([r["signals"] for r in series])
    worst = int(np.argmax(abs(values)))
    rng = np.random.default_rng(CONFIG["bootstrap"]["seed"])
    sample = rng.integers(0, len(series), (CONFIG["bootstrap"]["samples"],len(series)))
    interval = np.quantile(values[sample].sum(axis=1)/counts[sample].sum(axis=1), [.025,.975])
    return dict(version=arm, wins=int(sum(values>0)), losses=int(sum(values<0)), ties=int(sum(values==0)),
                removed_day=series[worst]["day"], removed_delta=float(values[worst]),
                without_day_usd=round(float(values.sum()-values[worst]),2),
                delta_per_signal=round(float(values.sum()/counts.sum()),2),
                ci95_usd=[round(float(x),2) for x in interval])


def pair_coverage(raw):
    result = []
    for arm in ARMS[1:]:
        rows = [r for r in raw if "net_cents" in r["fixed"] and "net_cents" in r[arm]]
        delta = sum(r[arm]["net_cents"]-r["fixed"]["net_cents"] for r in rows)
        unknown = len(raw) - len(rows)
        result.append(dict(version=arm, matched=len(rows), unavailable=unknown,
                           delta_usd=delta/100, reversal_loss_per_missing_signal_usd=round(delta/100/unknown, 2)
                           if unknown else None))
    return result


def save_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)


def run(output, source):
    days = CONFIG["days"]
    with closing(sqlite3.connect((ROOT/"var/learning.sqlite3").as_uri()+"?mode=ro",uri=True)) as db:
        entries = list(signals(db, days))
        prior = json.loads(db.execute("SELECT report FROM lab_days WHERE day='2026-12-24'").fetchone()[0])["brackets"]
    if len(entries) != 446 or prior["sample"] != 439 or prior["delta_usd"] != -350:
        raise ValueError("Original reference changed")
    output.mkdir(parents=True,exist_ok=False)
    manifest = {}
    raw, records = [], []
    for day in days:
        tape = tape_for(source, day, manifest)
        for row in (r for r in entries if r["day"] == day):
            result = compare(tape, row)
            base = result["fixed"]
            for name in ("dynamic","early"):
                for field in ("entry","fill_stamp"):
                    if base.get(field) != result[name].get(field):
                        raise ValueError("Mismatched entry")
            common = all("net_cents" in leg for leg in result.values())
            raw.append(dict(day=day, **result))
            record = dict(id=row["id"], day=day, ledger_day=row["ledger_day"], side=row["side"], setup=row["setup"],
                          decision_utc=stamp_iso(row["at"]), snapshot_utc=stamp_iso(row["snapshot"]),
                          common=common, planned_SL=row["plan"]["stop_ticks"], planned_TP=row["plan"]["target_ticks"])
            for arm, leg in result.items():
                record.update({arm+"_"+key:value for key,value in leg.items()})
                record[arm+"_net_usd"] = leg["net_cents"]/100 if "net_cents" in leg else None
            records.append(record)
    paired = [r for r in raw if all("net_cents" in r[v] for v in ARMS)]
    daily = [item for day in days for item in table([r for r in paired if r["day"]==day], day)]
    comparable = table(paired,"all")
    full = table(raw,"all")
    for row in full:
        row["delta_usd"] = None
    comparisons = [sensitivity(daily,v) for v in ARMS[1:]]
    save_csv(output/"signals.csv", records)
    save_csv(output/"daily.csv", daily)
    save_csv(output/"summary.csv", comparable)
    save_csv(output/"coverage.csv", full)
    report = dict(protocol=CONFIG, original=dict(sample=prior["sample"], delta=prior["delta_usd"]),
                  original_signals=len(raw), paired=len(paired), summary=comparable, sensitivity=comparisons,
                  pair_coverage=pair_coverage(raw), coverage=full, files=manifest)
    (output/"report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(dict(paired=len(paired),sensitivity=comparisons)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ticks", type=Path, default=Path.home()/"Documents/NinjaTrader 8/db/tick/NQ 03-27")
    args = parser.parse_args()
    run(args.output, args.ticks)
