"""Build unadjusted front-contract NQ bars from the local dated 5m CSVs.

Run python -B extended.py after combine.py. Uses the America/Chicago zone database.
"""

import calendar
import csv
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CT = ZoneInfo("America/Chicago")
DAY = timedelta(days=1)
FRAMES = {"5m": 300, "15m": 900, "30m": 1800}


@lru_cache(maxsize=None)
def lead(day: date) -> str:
    """Mirror research/nq-quant/pairs/tv_archive.py without its research dependencies."""
    for year in (day.year, day.year + 1):
        for month, code in zip((3, 6, 9, 12), "HMUZ", strict=True):
            first = date(year, month, 1)
            third_friday = first + timedelta(days=14 + (calendar.FRIDAY - first.weekday()) % 7)
            if day < third_friday - timedelta(days=4):
                return f"NQ{code}{year}"
    raise AssertionError(day)


def session_date(t: int) -> date:
    local = datetime.fromtimestamp(t, CT)
    return local.date() + timedelta(days=local.hour >= 17)


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


class Candle(NamedTuple):
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None


def load(root: Path):
    selected = {}
    contracts = {}
    for path in sorted((root / "bars/dated").glob("NQ*-5m.csv")):
        symbol = path.stem.split("-")[0]
        if not re.fullmatch(r"NQ[HMUZ]\d{4}", symbol):
            raise ValueError(f"Unexpected dated contract {path.name}")
        count = kept = previous = 0
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                t = int(row["time"])
                if t <= previous or t % 300 or row["time_utc"] != iso(t):
                    raise ValueError(f"Invalid or duplicate timestamp in {path.name}: {t}")
                previous = t
                count += 1
                day = session_date(t)
                if lead(day) != symbol:
                    continue
                if day.weekday() >= 5 or datetime.fromtimestamp(t, CT).hour == 16 or t in selected:
                    raise ValueError(f"Unexpected session or duplicate lead bar {symbol} {iso(t)}")
                prices = [Decimal(row[k]) for k in ("open", "high", "low", "close")]
                volume = Decimal(row["volume"]) if row["volume"] else None
                if not all(v.is_finite() for v in prices) or (volume is not None and not volume.is_finite()):
                    raise ValueError(f"Nonfinite input for {symbol} at {iso(t)}")
                if prices[1] != max(prices) or prices[2] != min(prices):
                    raise ValueError(f"Invalid OHLC for {symbol} at {iso(t)}")
                selected[t] = Candle(*prices, volume)
                kept += 1
        if not count:
            raise ValueError(f"Empty dated source {path.name}")
        contracts[symbol] = {"rows": count, "selected": kept, "excluded": count - kept}
    if not selected:
        raise ValueError("No dated 5m lead bars found. Run combine.py first.")
    return selected, contracts


def bucket(selected: dict[int, Candle], start: int, step: int) -> Candle | None:
    if step == 300:
        return selected.get(start)
    try:
        rows = [selected[t] for t in range(start, start + step, 300)]
    except KeyError:
        return None
    volumes = [r.volume for r in rows if r.volume is not None and r.volume >= 0]
    volume = sum(volumes, Decimal(0)) if len(volumes) == len(rows) else None
    return Candle(rows[0].open, max(r.high for r in rows), min(r.low for r in rows), rows[-1].close, volume)


def sessions(first: int, end: int):
    day = session_date(first)
    while day <= session_date(end - 1):
        if day.weekday() < 5:
            start_ct = int(datetime.combine(day - DAY, time(17), CT).timestamp())
            end_ct = int(datetime.combine(day, time(16), CT).timestamp())
            yield day, max(start_ct, first), min(end_ct, end)
        day += DAY


def supplement_missing_contracts(root, selected, contracts):
    """Use complete buckets of a missing *same* contract from verified seconds, never a substitute."""
    path = root / "derived_eth/1m.csv"
    start, end = min(selected), max(selected)
    needed = {lead(d) for d, _, _ in sessions(start, end + 300)} - contracts.keys()
    if not path.exists() or not needed:
        return
    with path.open(encoding="utf8", newline="") as stream:
        scoped = (r for r in csv.DictReader(stream) if r["contract"] in needed)
        for t, group in groupby(scoped, key=lambda r: int(r["time"])//300 * 300):
            rows = list(group)
            if not start < t < end or [int(r["time"]) for r in rows] != list(range(t,t+300,60)):
                continue
            symbol = lead(session_date(t))
            if t in selected or any(r["contract"] != symbol for r in rows):
                raise ValueError(f"Invalid minute contract or overlap at {iso(t)}")
            selected[t] = Candle(Decimal(rows[0]["open"]),max(Decimal(r["high"]) for r in rows),
                                 min(Decimal(r["low"]) for r in rows),Decimal(rows[-1]["close"]),
                                 sum(Decimal(r["volume"]) for r in rows))
            receipt = contracts.setdefault(symbol, {"source":"tv_dated_from_seconds", "rows":0,
                                                    "selected":0, "excluded":0})
            receipt["rows"] += 1
            receipt["selected"] += 1


def write_frame(stage, frame, selected, contracts, days, coverage, gaps, rolls):
    step = FRAMES[frame]
    previous = None
    first_seen, last_seen = {}, {}
    count = expected = skipped = missing_contract_slots = gap_count = absent_total = changes = 0
    source = "dated_5m" if step == 300 else "derived_from_dated_5m"
    with (stage / f"{frame}.csv").open("w", encoding="utf8", newline="") as stream:
        out = csv.writer(stream)
        out.writerow(("time", "time_utc", "end_exclusive", "session_date", "contract", "open", "high", "low",
                      "close", "volume", "gap_seconds", "unobserved_slots", "contract_changed", "source"))
        for day, start, end in days:
            symbol = lead(day)
            available = symbol in contracts
            slots = range(-(-start // step) * step, end - step + 1, step)
            observed = 0
            expected += len(slots)
            if not available:
                absent_total += len(slots)
            for t in slots:
                candle = bucket(selected, t, step)
                if candle is None:
                    skipped += 1
                    if not available:
                        missing_contract_slots += 1
                    continue
                elapsed, changed = None, False
                if previous:
                    prev, old, close = previous
                    elapsed = t - (prev + step)
                    changed = old != symbol
                    changes += int(changed)
                    if elapsed or changed:
                        gap_count += 1
                        gaps.writerow((frame, iso(prev + step), iso(t), old, symbol, int(changed), elapsed,
                                       skipped, missing_contract_slots, candle.open - close))
                out.writerow((t, iso(t), t + step, day, symbol, *candle, elapsed, skipped if previous else None,
                              int(changed), contracts[symbol].get("source",source)))
                first_seen.setdefault(symbol, (t, candle.open))
                last_seen[symbol] = (t, candle.close)
                previous = t, symbol, candle.close
                observed += 1
                count += 1
                skipped = missing_contract_slots = 0
            status = ("missing_contract" if not available else "no_full_slot" if not slots else
                      "unobserved" if not observed else "partial" if observed < len(slots) else "complete")
            coverage.writerow((frame, day, symbol, iso(start), iso(end), len(slots), observed,
                               len(slots) - observed, status))

    for day, _, _ in days:
        old, new = lead(day - DAY), lead(day)
        if old == new:
            continue
        before, after = last_seen.get(old), first_seen.get(new)
        both = before and after
        rolls.writerow((frame, day, old, new, iso(before[0]) if before else "", iso(after[0]) if after else "",
                        after[0] - before[0] - step if both else None, after[1] - before[1] if both else None))
    return {
        "bars": count, "source": ("mixed_dated" if any("source" in c for c in contracts.values()) else source),
        "gaps": gap_count,
        "first_utc": iso(min(t for t, _ in first_seen.values())) if count else None,
        "last_utc": iso(previous[0]) if previous else None,
        "nominal_slots": expected, "unobserved_slots": expected - count,
        "missing_contract_slots": absent_total, "observed_contract_changes": changes,
    }


def build(root: Path = ROOT):
    selected, contracts = load(root)
    supplement_missing_contracts(root, selected, contracts)
    days = list(sessions(min(selected), max(selected) + 300))
    out = root / "extended"
    out.mkdir(exist_ok=True)
    report = {
        "roll": "Unadjusted. Use the next quarterly NQ contract starting Monday of the third Friday's "
                "week, by CME session date. Never substitute another contract.",
        "clock": "Unix seconds UTC and ISO openings. End is exclusive. CME session date advances at "
                 "17:00 America/Chicago. The audit is bounded by the first and last selected 5m bars.",
        "coverage": "Nominal weekdays from 17:00 CT on the prior date to 16:00 CT. Unobserved slots "
                    "include holidays, shorter sessions and sparse trading. No interpolation. Only complete "
                    "15m and 30m buckets. Missing or negative child volume leaves derived volume blank.",
        "gaps": "gap_seconds counts elapsed time after the prior bar ends, including closures. "
                "unobserved_slots excludes normal weekends and daily pauses. Gap points = new open minus "
                "prior close, unadjusted. Scheduled rolls without both contracts have blank gaps.",
        "missing_contracts": sorted({lead(d) for d, _, _ in days} - contracts.keys()),
        "missing_contract_sessions": sum(lead(d) not in contracts for d, _, _ in days),
        "contracts": contracts, "frames": {},
        "reconstructed_contracts": [s for s, c in contracts.items() if c.get("source")],
    }
    with TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        with ((stage / "coverage.csv").open("w", newline="", encoding="utf8") as a,
              (stage / "gaps.csv").open("w", newline="", encoding="utf8") as b,
              (stage / "rolls.csv").open("w", newline="", encoding="utf8") as c):
            coverage, gaps, rolls = csv.writer(a), csv.writer(b), csv.writer(c)
            coverage.writerow(("interval", "session_date", "contract", "window_start_utc", "window_end_utc",
                               "nominal_slots", "bars", "unobserved_slots", "status"))
            gaps.writerow(("interval", "previous_end_utc", "next_open_utc", "previous_contract", "contract",
                           "contract_changed", "gap_seconds", "unobserved_slots", "missing_contract_slots",
                           "open_minus_close_points"))
            rolls.writerow(("interval", "scheduled_session", "from_contract", "to_contract",
                            "last_old_open_utc", "first_new_open_utc", "gap_seconds", "roll_gap_points"))
            for frame in FRAMES:
                report["frames"][frame] = write_frame(stage, frame, selected, contracts, days,
                                                      coverage, gaps, rolls)
        if report["frames"]["5m"]["bars"] != len(selected):
            raise ValueError("Selected source bars were lost in session assignment")
        (stage / "coverage.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        for path in stage.iterdir():
            path.replace(out / path.name)
    return report


if __name__ == "__main__":
    print(json.dumps(build(), indent=2))
