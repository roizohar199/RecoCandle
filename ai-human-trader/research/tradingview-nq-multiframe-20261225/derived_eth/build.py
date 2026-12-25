"""Recover full-session minutes from the local TradingView dated NQ second exports.

From the project root run
    .venv/Scripts/python.exe -B research/tradingview-nq-multiframe-20261225/derived_eth/build.py
"""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, time, timedelta
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
PAIRS = HERE.parents[1] / "nq-quant" / "pairs"
sys.path.insert(0, str(PAIRS))

import tv_archive as tv  # noqa: E402

np = tv.np
RTH = HERE.parent / "derived_rth"
INVENTORY = tv.SOURCE / "tape-inventory.json"
DAY = timedelta(days=1)
SECONDS = 23 * 3600
MINUTES = SECONDS // 60
CASH = slice(15 * 60 + 30, 22 * 60)  # 09:30 to 16:00, counted from 18:00
HEADER = ["time", "open", "high", "low", "close", "volume", "contract", "day", "time_utc",
          "start_ny", "traded_seconds", "session", "source"]
SOURCE = "derived_tv_1s_dated"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def session_day(stamp):
    clock = datetime.fromtimestamp(stamp, tv.NY)
    if clock.hour == 17:
        return None
    day = clock.date() + DAY if clock.hour >= 18 else clock.date()
    return day if day.weekday() < 5 else None


def start_of(day):
    return int(datetime.combine(day - DAY, time(18), tv.NY).timestamp())


def inputs():
    raw = json.loads((tv.OUT / "provenance.json").read_text("utf8"))
    hashes = {Path(k).name: v for k, v in raw["sha256"].items()}
    for p in (INVENTORY, PAIRS / "tv_archive.py", tv.SOURCE / "source" / "decode.py"):
        require(tv.digest(p) == hashes[p.name], f"Source changed: {p.name}")
    rth = json.loads((RTH / "provenance.json").read_text("utf8"))
    require(tv.digest(RTH / "1m.csv") == rth["sha256"]["1m.csv"], "Changed RTH minute reference")
    dates = set()
    with (RTH / "coverage.csv").open(encoding="utf8", newline="") as f:
        require(tv.digest(RTH / "coverage.csv") == rth["sha256"]["coverage.csv"], "Changed RTH calendar")
        for row in csv.DictReader(f):
            if row["status"] == "complete":
                dates.add(row["day"])
    require(len(dates) == rth["sessions"] == raw["days"], "RTH reference date count")
    return dates


def inventory(counts):
    grouped = defaultdict(list)
    seen = set()
    for item in json.loads(INVENTORY.read_text("utf8")):
        path = tv.SOURCE / "source" / item["file"]
        digest = tv.digest(path)
        require(digest == item["sha256"], f"Hash mismatch for {path.name}")
        if digest in seen:
            counts["duplicate_files"] += 1
            continue
        seen.add(digest)
        grouped[item["symbol"]].append(path)
    return grouped


def blank():
    return np.zeros((SECONDS, 5), dtype=np.int32), np.zeros(SECONDS, dtype=np.int8)


def merge(tape, quality, offset, chunk):
    """A conflicting overlap stays quarantined even if a third report agrees with the first."""
    require(0 <= offset and offset + len(chunk) <= len(tape), "Transport crosses session edge")
    target = tape[offset:offset+len(chunk)]
    status = quality[offset:offset+len(chunk)]
    overlap = status != 0
    if overlap.any():
        conflict = overlap & np.any(target != chunk, axis=1)
        status[conflict] = -1
    target[~overlap] = chunk[~overlap]
    status[~overlap] = 1
    return int(overlap.sum())


def archive(counts):
    """Retain only one contract in memory. A covered second with no prints has a known zero row."""
    groups = inventory(counts)
    for symbol in sorted(groups, key=lambda v: (v[3:], "HMUZ".index(v[2]))):
        days = {}
        for path in sorted(groups[symbol]):
            counts["files"] += 1
            counts["excluded_edges"] += 2
            for packet in tv.interior(path):
                name, batch, _, _, _, _, width = tv.packet_fields(packet)
                if name != "CME_MINI:" + symbol:
                    counts["foreign"] += 1
                    continue
                day = session_day(batch)
                if day is None:
                    counts["outside_session"] += 1
                    continue
                if tv.lead(day) != symbol:
                    counts["off_roll"] += 1
                    continue
                if day not in days:
                    days[day] = blank()
                span = 30 if width == 1 else int(packet.split("|", 3)[2])
                _, _, ticks = tv.read_packet(packet, name)
                chunk = np.zeros((span, 5), dtype=np.int32)
                records = np.asarray(ticks, dtype=np.int64)
                chunk[records[:, 0] - batch] = records[:, 1:]
                counts["overlap_seconds"] += merge(*days[day], batch - start_of(day), chunk)
                counts["accepted_packets"] += 1
        print(symbol, len(days), "sessions", flush=True)
        for day in sorted(days):
            yield day, symbol, *days[day]


def classify(tape, quality):
    # Prioritize conflict if both conflict and missing seconds occur in the same minute.
    complete = quality.reshape(-1, 60)
    trades = (tape[:, 0] > 0).reshape(-1, 60).sum(axis=1)
    volume = tape[:, 4].reshape(-1, 60).sum(axis=1)
    flags = np.select([(complete < 0).any(axis=1), (complete == 0).any(axis=1), trades == 0, volume <= 0],
                      ["conflict", "uncovered", "empty", "no_volume"], default="valid")
    return flags.tolist(), trades


def gaps(start, flags):
    cursor = 0
    for kind, run in groupby(flags):
        size = sum(1 for _ in run)
        if kind != "valid":
            yield start + cursor*60, start + (cursor+size)*60, size, kind
        cursor += size


def verify_reference(bar, symbol, key, traded, reference):
    prior = next(reference, None)
    require(prior and prior["day"] == key and prior["contract"] == symbol and
            (int(prior["time"]), *(float(prior[k]) for k in ("open", "high", "low", "close")),
             int(prior["volume"])) == tuple(bar) and int(prior["traded_seconds"]) == traded,
            f"RTH conflict at {key} {bar.time}")


def write_session(day, symbol, tape, quality, reference, writer, gap_writer):
    start, key = start_of(day), day.isoformat()
    flags, trades = classify(tape, quality)
    bars = tv.bars(tape, start, 60)
    counts = Counter(flags)
    runs = list(gaps(start, flags))
    gap_writer.writerows((key, symbol, *r) for r in runs)
    compared = 0
    valid = []
    for i, (b, status) in enumerate(zip(bars, flags, strict=True)):
        if status != "valid":
            continue
        valid.append(i)
        if reference is not None and CASH.start <= i < CASH.stop:
            verify_reference(b, symbol, key, trades[i], reference)
            compared += 1
        writer.writerow([*b, symbol, key, datetime.fromtimestamp(b.time, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         datetime.fromtimestamp(b.time, tv.NY).isoformat(), trades[i], "ETH", SOURCE])
    expected = 390 if reference is not None else 0
    require(compared == expected and len(flags) == MINUTES, "Incomplete RTH validation")
    n = counts["valid"]
    return dict(day=key, contract=symbol, status="complete" if n == MINUTES else "partial" if n else "absent",
                minutes=n, overnight_minutes=flags[:CASH.start].count("valid"),
                rth_minutes=flags[CASH].count("valid"), post_rth_minutes=flags[CASH.stop:].count("valid"),
                missing_seconds=int((quality == 0).sum()), conflict_seconds=int((quality < 0).sum()),
                uncovered_minutes=counts["uncovered"], conflict_minutes=counts["conflict"],
                empty_minutes=counts["empty"], no_volume_minutes=counts["no_volume"],
                gap_runs=len(runs), longest_gap_minutes=max((r[2] for r in runs), default=0),
                first_time=start + 60*valid[0] if valid else None, last_time=start + 60*valid[-1] if valid else None,
                verified_rth_minutes=compared)


def write_files(stage, dates):
    counts, coverage = Counter(), {}
    with ((RTH / "1m.csv").open(encoding="utf8", newline="") as ref,
          (stage / "1m.csv").open("w", encoding="utf8", newline="") as rows,
          (stage / "gaps.csv").open("w", encoding="utf8", newline="") as missing):
        reference = csv.DictReader(ref)
        writer, gap_writer = csv.writer(rows), csv.writer(missing)
        writer.writerow(HEADER)
        gap_writer.writerow(["day", "contract", "time", "end_exclusive", "minutes", "reason"])
        previous = None
        for day, symbol, tape, quality in archive(counts):
            require(previous is None or day > previous, "Unordered or duplicate NQ session")
            if previous:
                gap = previous + DAY
                while gap < day:
                    if gap.weekday() < 5:
                        require(gap.isoformat() not in dates, "Missing RTH day")
                        coverage[gap] = write_session(gap, tv.lead(gap), *blank(), None, writer, gap_writer)
                    gap += DAY
            coverage[day] = write_session(day, symbol, tape, quality, reference if day.isoformat() in dates else None,
                                          writer, gap_writer)
            previous = day
        require(next(reference, None) is None, "Unmatched RTH reference")
    audit = list(coverage.values())
    with (stage / "coverage.csv").open("w", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(audit[0]))
        writer.writeheader()
        writer.writerows(audit)
    return counts, audit


def build(out=HERE):
    dates = inputs()
    with TemporaryDirectory(dir=out) as folder:
        stage = Path(folder)
        counts, rows = write_files(stage, dates)
        totals = {key: sum(r[key] for r in rows) for key in rows[0]
                  if key.endswith(("_minutes", "_seconds")) and key != "longest_gap_minutes"
                  or key in ("minutes", "gap_runs")}
        require(totals["verified_rth_minutes"] == len(dates) * 390, "Missing RTH cross-checks")
        valid = [r for r in rows if r["minutes"]]
        info = dict(
            source=SOURCE, session="ETH", trading_days=len(valid), first_day=valid[0]["day"],
            last_day=valid[-1]["day"], first_time=valid[0]["first_time"], last_time=valid[-1]["last_time"],
            status=Counter(r["status"] for r in rows), totals=totals, packets=counts,
            calendar="America/New_York, 18:00 on the previous date through 17:00 exclusive on a weekday. "
                     "Coverage uses a nominal 1380-minute grid. Holiday closures and partial days remain gaps. "
                     "The overnight segment ends at 09:30. The post-RTH segment starts at 16:00.",
            contracts="One dated NQ contract per NY trading day. Roll on the Monday of the third Friday week. "
                      "No back adjustment. UTC bar opens in Unix seconds, 60-second intervals.",
            minutes="Verify source hashes and packet checksums. Exclude each file's first and last packets. "
                    "Keep only minutes with all 60 seconds covered, zero conflicts, at least one traded second "
                    "and positive volume. Known silent seconds never carry forward prior prices. "
                    "Uncovered includes missing or partially present minutes. Conflicts take precedence.",
            validation=dict(sessions=len(dates), minutes=totals["verified_rth_minutes"], differences=0,
                            fields="day, contract, time, open, high, low, close, volume, traded_seconds"),
            inputs={str(p.relative_to(tv.RESEARCH)): tv.digest(p) for p in (
                Path(__file__).resolve(), PAIRS / "tv_archive.py", tv.OUT / "provenance.json", INVENTORY,
                tv.SOURCE / "source" / "decode.py", RTH / "1m.csv", RTH / "coverage.csv", RTH / "provenance.json")},
            sha256={p.name: tv.digest(p) for p in sorted(stage.glob("*.csv"))},
        )
        (stage / "provenance.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf8")
        for name in [*info["sha256"], "provenance.json"]:
            (stage / name).replace(out / name)
        print(len(valid), valid[0]["day"], valid[-1]["day"], totals, counts, info["status"])


if __name__ == "__main__":
    build()
