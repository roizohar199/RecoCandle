"""Consolidate local TradingView NQ pages. Run with python -B combine.py. No network access."""

import csv
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1D": 86400}
FIELDS = ["time", "open", "high", "low", "close", "volume"]


class Bar(NamedTuple):
    time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


def find_pages(root: Path) -> dict[tuple[str, str], list[Path]]:
    pages = defaultdict(list)
    for folder, pattern in [
        ("direct", r"(1m|5m|15m|30m|1h|4h|1D)-(\d{4})"),
        ("dated", r"(NQ[HMUZ]\d{4})-(1m|5m)-(\d{4})"),
    ]:
        for path in sorted((root / folder).glob("*.csv")):
            match = re.fullmatch(pattern, path.stem)
            if match:
                symbol = "NQ1!" if folder == "direct" else match[1]
                pages[symbol, match.groups()[-2]].append(path)
    for interval in SECONDS:
        if ("NQ1!", interval) not in pages:
            raise ValueError(f"Missing continuous NQ1! {interval} pages")
    for files in pages.values():
        for index, path in enumerate(files):
            if int(path.stem.rsplit("-", 1)[1]) != index:
                raise ValueError(f"Missing page {index:04d} before {path.name}")
    return dict(pages)


def read_pages(files: list[Path], interval: str) -> list[Bar]:
    by_time = {}
    # Native daily and four-hour opens shift by an hour with daylight saving.
    alignment = min(SECONDS[interval], 3600)
    for path in files:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.reader(stream, strict=True)
            header = [s.strip().lower() for s in next(rows, [])]
            if header not in (FIELDS, FIELDS[:-1]):
                raise ValueError(f"{path.name}: unexpected OHLCV header {header}")
            before = len(by_time)
            for row in rows:
                where = f"{path.name} line {rows.line_num}"
                if len(row) != len(header):
                    raise ValueError(f"{where}: wrong field count")
                try:
                    t = int(row[0])
                    o, h, low, c = map(Decimal, row[1:5])
                    raw = row[5].strip().lower() if len(row) == 6 else ""
                    v = None if raw in {"", "null", "na", "n/a", "nan"} else Decimal(raw)
                except (ValueError, InvalidOperation) as exc:
                    raise ValueError(f"{where}: invalid timestamp or number") from exc
                if t <= 0 or t % alignment:
                    raise ValueError(f"{where}: misaligned timestamp {t} for {interval}")
                if not all(x.is_finite() for x in (o, h, low, c)) or not low <= min(o, c) <= max(o, c) <= h:
                    raise ValueError(f"{where}: invalid OHLC")
                if v is not None and not v.is_finite():
                    raise ValueError(f"{where}: nonfinite volume")
                if t in by_time:
                    raise ValueError(f"{where}: duplicate timestamp {iso(t)}")
                by_time[t] = Bar(t, o, h, low, c, v)
            if len(by_time) == before:
                raise ValueError(f"{path.name}: empty page")
    return [by_time[t] for t in sorted(by_time)]


def input_snapshot(pages: dict[tuple[str, str], list[Path]]) -> dict[Path, tuple[int, int]]:
    snapshot = {}
    for paths in pages.values():
        for path in paths:
            stat = path.stat()
            snapshot[path] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def aggregate(bars: list[Bar], interval: str) -> tuple[list[Bar], int]:
    """Input is one dated contract's ordered 5m series. Never bridge a gap."""
    step = SECONDS[interval]
    result = []
    skipped = 0
    for start, bucket in groupby(bars, key=lambda b: b.time // step * step):
        rows = list(bucket)
        if [r.time for r in rows] != list(range(start, start + step, 300)):
            skipped += 1
            continue
        volumes = [r.volume for r in rows if r.volume is not None and r.volume >= 0]
        total = sum(volumes, Decimal(0)) if len(volumes) == len(rows) else None
        result.append(Bar(start, rows[0].open, max(r.high for r in rows), min(r.low for r in rows),
                          rows[-1].close, total))
    return result, skipped


def emit(stage: Path, kind: str, symbol: str, interval: str, bars: list[Bar],
         sources: list[str], skipped: int = 0) -> dict:
    path = stage / kind / f"{symbol}-{interval}.csv"
    path.parent.mkdir(exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([*FIELDS, "time_utc"])
        writer.writerows((*bar, iso(bar.time)) for bar in bars)
    gaps = [b.time - a.time for a, b in zip(bars, bars[1:]) if b.time - a.time > SECONDS[interval]]
    return {
        "file": path.relative_to(stage).as_posix(), "kind": kind, "symbol": symbol, "interval": interval,
        "bars": len(bars), "first_utc": iso(bars[0].time) if bars else "",
        "last_utc": iso(bars[-1].time) if bars else "", "gaps": len(gaps),
        "longest_gap_seconds": max(gaps, default=0), "missing_volume": sum(b.volume is None for b in bars),
        "nonpositive_volume": sum(b.volume is not None and b.volume <= 0 for b in bars),
        "incomplete_buckets_skipped": skipped, "sources": " | ".join(sources),
    }


def coverage(files: list[dict]) -> dict:
    totals = []
    for kind in ("continuous", "dated", "derived"):
        for interval in SECONDS:
            series = [f for f in files if f["kind"] == kind and f["interval"] == interval]
            if series:
                totals.append({
                    "kind": kind, "interval": interval, "files": len(series),
                    "first_utc": min((s["first_utc"] for s in series if s["bars"]), default=""),
                    "last_utc": max(s["last_utc"] for s in series),
                    **{k: sum(s[k] for s in series) for k in
                       ("bars", "gaps", "missing_volume", "nonpositive_volume", "incomplete_buckets_skipped")},
                })
    return {
        "time": "Bar open in UTC, Unix seconds and ISO 8601. Native bars are preserved as supplied.",
        "counts": "Dated contracts can overlap. Totals count individual contract bars, not a spliced series.",
        "gaps": "Adjacent openings farther apart than one interval, including market closures and DST. "
                "Longest gap is the open-to-open difference. No interpolation.",
        "derived": "Only complete UTC-aligned sets of three or six 5m bars from a single dated contract. "
                   "Skipped counts cover partially populated buckets only.",
        "volume": "Missing is blank. Native zero and negative values are counted and preserved. "
                  "Derived volume is blank if any component is missing or negative.",
        "totals": totals, "files": files,
    }


def combine(root: Path = ROOT) -> dict:
    pages = find_pages(root)
    snapshot = input_snapshot(pages)
    out = root / "bars"
    out.mkdir(exist_ok=True)
    records = []
    # Stage the full pass so a malformed or still-arriving page cannot replace a verified file.
    with TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        for (symbol, interval), paths in pages.items():
            kind = "continuous" if symbol == "NQ1!" else "dated"
            bars = read_pages(paths, interval)
            sources = [p.relative_to(root).as_posix() for p in paths]
            native = emit(stage, kind, symbol, interval, bars, sources)
            records.append(native)
            if kind == "dated" and interval == "5m":
                for width in ("15m", "30m"):
                    derived, skipped = aggregate(bars, width)
                    records.append(emit(stage, "derived", symbol, width, derived,
                                        ["bars/" + native["file"]], skipped))
        report = coverage(records)
        with (stage / "coverage.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=records[0].keys())
            writer.writeheader()
            writer.writerows(records)
        (stage / "coverage.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if input_snapshot(pages) != snapshot:
            raise ValueError("A source page changed during consolidation. Run again after the write completes.")
        for rel in [r["file"] for r in records] + ["coverage.csv", "coverage.json"]:
            dest = out / rel
            dest.parent.mkdir(exist_ok=True)
            (stage / rel).replace(dest)
    return report


if __name__ == "__main__":
    print(json.dumps(combine()["totals"], indent=2))
