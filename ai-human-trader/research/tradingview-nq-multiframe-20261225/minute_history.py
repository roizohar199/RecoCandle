"""One file for exploring NQ minutes. Pick one source per session. No patching gaps."""
from __future__ import annotations

import csv
import json
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import groupby
from heapq import merge
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
FIELDS = "time,open,high,low,close,volume,time_utc,day,contract,source,new_segment,gap_minutes".split(",")
PRIORITY = {"tv_dated": 2, "tv_dated_from_seconds": 1, "tv_continuous": 0}


def front(day):
    for year in (day.year, day.year + 1):
        for m, code in zip((3, 6, 9, 12), "HMUZ"):
            d = date(year, m, 1)
            roll = d + timedelta(days=(4-d.weekday()) % 7 + 10)
            if day < roll:
                return "NQ" + code + str(year)
    raise ValueError(day)


def days(path, source):
    def key(r):
        instant = datetime.fromtimestamp(int(r["time"]), NY)
        return instant.date() + timedelta(days=instant.hour >= 18)
    prev = -1
    with path.open(encoding="utf-8-sig", newline="") as data:
        for day, group in groupby(csv.DictReader(data), key=key):
            symbol = path.stem.split("-")[0] if source != "tv_dated_from_seconds" else front(day)
            if source == "tv_dated" and symbol != front(day):
                continue
            rows = []
            for r in group:
                t = int(r["time"])
                if t <= prev or t % 60 or r.get("contract", symbol) != symbol:
                    raise ValueError(f"Invalid chronology/contract in {path.name}: {t} {symbol}")
                if r.get("day", day.isoformat()) != day.isoformat():
                    raise ValueError(f"Wrong session day in {path.name}: {t}")
                prev = t
                rows.append({k:r[k] for k in FIELDS[:7]} | dict(day=day.isoformat(), contract=symbol, source=source))
            yield day, source, rows


def select_day(options):
    # Largest actual number of bars, then native named contract and finally continuous.
    return max(options, key=lambda o: (len(o[2]), PRIORITY[o[1]]))


def build(root=ROOT):
    parts = [days(root/"bars/continuous/NQ1!-1m.csv", "tv_continuous"),
             days(root/"derived_eth/1m.csv", "tv_dated_from_seconds")]
    parts.extend(days(p, "tv_dated") for p in sorted((root/"bars/dated").glob("*-1m.csv")))
    out = root/"minute_history"
    out.mkdir(exist_ok=True)
    totals = Counter()
    sessions = []
    previous = None
    with (out/"1m.csv").open("w", encoding="utf8", newline="") as dest:
        writer = csv.DictWriter(dest, fieldnames=FIELDS)
        writer.writeheader()
        for day, group in groupby(merge(*parts, key=lambda o:o[0]), key=lambda o:o[0]):
            options = list(group)
            _, src, rows = select_day(options)
            totals[src] += len(rows)
            sessions.append({"day": day.isoformat(), "contract": rows[0]["contract"], "source":src,
                             "bars":len(rows), "first_utc":rows[0]["time_utc"], "last_utc":rows[-1]["time_utc"],
                             "internal_gaps":0,
                             **{k:sum(len(o[2]) for o in options if o[1] == k) for k in PRIORITY}})
            for i, r in enumerate(rows):
                gap = (int(r["time"])-int(previous["time"]))//60-1 if previous else None
                if gap is not None and gap < 0:
                    raise ValueError("Overlapping session data")
                if i and gap:
                    sessions[-1]["internal_gaps"] += 1
                new = not previous or bool(gap) or any(previous[k] != r[k] for k in ("day","source","contract"))
                writer.writerow(r | {"new_segment":int(new), "gap_minutes":gap})
                previous = r
    with (out/"sessions.csv").open("w", encoding="utf8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(sessions[0]))
        w.writeheader()
        w.writerows(sessions)
    info = dict(bars=sum(totals.values()), sources=totals, days=len(sessions),
                first_day=sessions[0]["day"], last_day=sessions[-1]["day"],
                selection="One complete source file per day, most actual minutes first; no interpolation. "
                          "Availability does not imply a complete session. No adjustment across rolls. "
                          "Each new trading day, source, contract or gap sets new_segment=1. "
                          "gap_minutes includes closed market time. NQ1! rows retain their continuous symbol.",
                roll="Dated contracts only. Roll on Monday of third Friday week, session from prior day 18 NY.")
    (out/"summary.json").write_text(json.dumps(info,indent=2)+"\n",encoding="utf8")
    print(info)


if __name__ == "__main__":
    build()
