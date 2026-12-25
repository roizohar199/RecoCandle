"""Rebuild regular-session NQ bars from the local TradingView dated-contract 1s exports.

From the project root run
    .venv/Scripts/python.exe -B research/tradingview-nq-multiframe-20261225/derived_rth/build.py
"""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
PAIRS = HERE.parents[1] / "nq-quant" / "pairs"
sys.path.insert(0, str(PAIRS))

import tv_archive as tv  # noqa: E402

MINUTES = 390
FRAMES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1D": MINUTES}
HEAD = ("time", "end_exclusive", "start_ny", "end_ny", "day", "contract", "timeframe", "session",
        "source", "open", "high", "low", "close", "volume", "duration_minutes", "partial", "traded_seconds")
SOURCE = "derived_tv_1s_dated"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def calendar():
    info = json.loads((tv.OUT / "provenance.json").read_text("utf8"))
    hashes = {Path(p).name: h for p, h in info["sha256"].items()}
    for path in (PAIRS / "tv_archive.py", tv.OUT / "coverage.csv", tv.SOURCE / "tape-inventory.json",
                 tv.SOURCE / "source" / "decode.py"):
        require(tv.digest(path) == hashes[path.name], f"Changed input {path.name}")
    with (tv.OUT / "coverage.csv").open(encoding="utf8", newline="") as f:
        rows = list(csv.DictReader(f))
    dates = [row["day"] for row in rows]
    require(dates == sorted(set(dates)), "Duplicate or unordered archive calendar")
    selected = [row["day"] for row in rows if row["status"] == "complete"]
    require([len(selected), selected[0], selected[-1]] == [info["days"], info["first"], info["last"]],
            "Calendar disagrees with the frozen archive")
    return {row["day"]: row for row in rows}


def minutes_for(day, symbol, tape, quality):
    require(tv.lead(day) == symbol and day.weekday() < 5, "Wrong dated contract or weekday")
    require(tape.shape == (tv.LENGTH, 5) and quality.shape == (tv.LENGTH,) and (quality == 1).all(),
            "Incomplete or conflicting transport")
    start = int(datetime.combine(day, time(9, 30), tv.NY).timestamp())
    cash = tape[tv.OPEN:tv.END]
    require(len(cash) == MINUTES * 60, "Wrong RTH boundary")
    traded = cash[:, 0] > 0
    require((cash[~traded] == 0).all(), "Nonempty second with no opening price")
    bars = tv.bars(cash, start, 60)
    require(None not in bars and all(b.volume > 0 for b in bars), "Empty RTH minute")
    prints = traded.reshape(-1, 60).sum(axis=1)
    first, high, low, last, volume = cash[traded].T
    final = (first[0] * tv.TICK, high.max() * tv.TICK, low.min() * tv.TICK, last[-1] * tv.TICK,
             int(volume.sum()), int(traded.sum()))
    return bars, prints, final


def aggregate(bars, printed, final, width):
    require(len(bars) == len(printed) == MINUTES and width > 0, "Expected complete cash session")
    result = []
    for i in range(0, MINUTES, width):
        group = bars[i:i+width]
        start = bars[0].time + 60 * i
        require(all(bar.time == start + j * 60 for j, bar in enumerate(group)), "Noncontiguous minute")
        bar = tv.Bar(start, group[0].open, max(b.high for b in group), min(b.low for b in group),
                     group[-1].close, sum(b.volume for b in group))
        result.append((bar, len(group), int(printed[i:i+width].sum())))
    actual = (result[0][0].open, max(b.high for b, _, _ in result), min(b.low for b, _, _ in result),
              result[-1][0].close, sum(b.volume for b, _, _ in result), sum(n for _, _, n in result))
    require(actual == final, "Timeframe OHLCV or print coverage differs from the raw tape")
    return result


def write_days(stage, coverage):
    included = [d for d, row in coverage.items() if row["status"] == "complete"]
    completed = {}
    counts, partial = Counter(), Counter()
    with ExitStack() as stack:
        writers = {}
        for frame in FRAMES:
            out = stack.enter_context((stage / f"{frame}.csv").open("w", encoding="utf8", newline=""))
            writers[frame] = csv.writer(out)
            writers[frame].writerow(HEAD)
        for day, symbol, tape, quality, *_ in tv.archive():
            key = day.isoformat()
            audit = coverage[key]
            require(symbol == audit["contract"] and int(audit["missing"]) == (quality == 0).sum()
                    and int(audit["conflicts"]) == (quality == -1).sum()
                    and int(audit["observed_seconds"]) == (tape[:, 0] > 0).sum(), "Archive audit mismatch")
            if audit["status"] != "complete":
                continue
            require(key not in completed, "Repeated date")
            minutes, printed, daily = minutes_for(day, symbol, tape, quality)
            completed[key] = {"traded_seconds": daily[-1], "volume": daily[-2]}
            for frame, width in FRAMES.items():
                groups = aggregate(minutes, printed, daily, width)
                completed[key][frame] = len(groups)
                for b, size, n in groups:
                    finish = b.time + size * 60
                    writers[frame].writerow((
                        b.time, finish, datetime.fromtimestamp(b.time, tv.NY).isoformat(),
                        datetime.fromtimestamp(finish, tv.NY).isoformat(), key, symbol, frame, "RTH", SOURCE,
                        b.open, b.high, b.low, b.close, b.volume, size, int(size < width), n))
                    counts[frame] += 1
                    partial[frame] += int(size < width)
    require(list(completed) == included, "Missing or unordered complete dates")
    with (stage / "coverage.csv").open("w", encoding="utf8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["day", "contract", "status", "archive_09_17_missing", "archive_09_17_conflicts",
                         "rth_traded_seconds", "rth_volume", *FRAMES])
        for key, row in coverage.items():
            c = completed.get(key, {})
            writer.writerow([key, row["contract"], row["status"], row["missing"], row["conflicts"],
                             c.get("traded_seconds"), c.get("volume"), *(c.get(frame, 0) for frame in FRAMES)])
    return included, counts, partial


def build(out=HERE):
    coverage = calendar()
    with TemporaryDirectory(dir=out) as directory:
        stage = Path(directory)
        days, counts, partial = write_days(stage, coverage)
        data = dict(
            source=SOURCE, sessions=len(days), first=days[0], last=days[-1],
            archive_status=Counter(row["status"] for row in coverage.values()),
            calendar="America/New_York 09:30 inclusive to 16:00 exclusive. Require complete audited "
                     "09:00-17:00 dated-contract packets. No interpolation or empty RTH minutes.",
            instrument="CME_MINI dated NQ. Roll on Monday of third Friday week. No back adjustment. "
                       "Computed from local TradingView 1s OHLCV exports. These are derived cash-session bars.",
            clocks="Unix seconds UTC. end_exclusive bounds each interval. NY columns carry DST offsets. "
                   "Every bucket starts at 09:30 plus whole widths. partial=1 marks the shortened last "
                   "1h or 4h candle, fully covered to 16:00. 1D is one complete 390-minute cash session.",
            audit="Each output timeframe reaggregated to daily OHLCV and traded-second totals and checked "
                  "against the underlying 1s tape. Known seconds without trades have zero volume.",
            inputs={str(p.relative_to(tv.RESEARCH)): tv.digest(p) for p in
                    (Path(__file__).resolve(), PAIRS / "tv_archive.py", tv.OUT / "coverage.csv",
                     tv.OUT / "provenance.json", tv.SOURCE / "tape-inventory.json", tv.SOURCE / "source/decode.py")},
            bars=counts, partial_bars=partial,
            sha256={p.name: tv.digest(p) for p in sorted(stage.glob("*.csv"))},
        )
        (stage / "provenance.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf8")
        for name in [*data["sha256"], "provenance.json"]:
            (stage / name).replace(out / name)
        print(len(days), days[0], days[-1], counts, partial)


if __name__ == "__main__":
    build()
