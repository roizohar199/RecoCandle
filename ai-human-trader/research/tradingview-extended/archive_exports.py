"""Archive existing NQ/MNQ TradingView CSVs and index their actual export coverage."""

import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


SYMBOL = re.compile(r"CME_MINI_((?:M?NQ|M?ES)(?:1!|[HMUZ]\d{4}))(?=[_, .]|$)", re.I)
CHART_NAME = re.compile(r"^CME_MINI_[^,]+,\s*([\d]+[A-Za-z]*)")


def classify(path):
    with path.open("r", encoding="utf-8-sig", newline="") as fd:
        reader = csv.DictReader(fd)
        columns = reader.fieldnames or []
        if {"time", "open", "high", "low", "close"} <= set(columns):
            return "chart_ohlcv"
        if {"Trade number", "Signal", "Net PnL USD"} <= set(columns):
            if path.name.startswith(("1S_OHLCV_Export_", "Joint_1S_Year_", "Joint_1S_Turbo_", "Joint_1S_Tape_")):
                return "strategy_csv_possible_second_data"
            return "strategy_trades"
        return "other_csv"


def chart_coverage(path):
    with path.open("r", encoding="utf-8-sig", newline="") as fd:
        ticks = [int(float(row["time"])) for row in csv.DictReader(fd) if row.get("time")]
    if len(ticks) < 2:
        return {"rows": len(ticks)}
    if any(a >= b for a, b in zip(ticks, ticks[1:])):
        raise ValueError(f"Out-of-order or duplicate bars: {path.name}")
    match = CHART_NAME.match(path.name)
    return {"rows": len(ticks), "interval": match[1] if match else "",
            "first_utc": datetime.fromtimestamp(ticks[0], UTC).isoformat(),
            "last_utc": datetime.fromtimestamp(ticks[-1], UTC).isoformat()}


def write_index(archive, rows):
    buffer = io.StringIO(newline="")
    fields = dict.fromkeys(key for row in rows for key in row)
    writer = csv.DictWriter(buffer, fieldnames=list(fields))
    writer.writeheader()
    writer.writerows(rows)
    archive.writestr("manifest.csv", buffer.getvalue().encode("utf-8-sig"))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--downloads", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    args.output.mkdir(exist_ok=False, parents=True)
    cover, counts, aliases = [], Counter(), {}
    with (ZipFile(args.output / "chart-ohlcv.zip", "x", ZIP_DEFLATED, compresslevel=2) as chart,
          ZipFile(args.output / "strategy-exports.zip", "x", ZIP_DEFLATED, compresslevel=2) as strategy):
        manifests = {"chart": [], "strategy": []}
        for path in sorted(args.downloads.glob("*.csv")):
            match = SYMBOL.search(path.name)
            if not match:
                continue
            kind = classify(path)
            if kind == "other_csv":
                counts["unrecognized_header"] += 1
                continue
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            bucket = "chart" if kind == "chart_ohlcv" else "strategy"
            key = (bucket, digest)
            counts[f"{kind}_seen"] += 1
            unique = key not in aliases
            if unique:
                aliases[key] = f"{match[1].upper()}/{path.name}"
                (chart if bucket == "chart" else strategy).write(path, aliases[key])
                counts[f"{kind}_unique"] += 1
            details = chart_coverage(path) if bucket == "chart" and unique else {}
            row = {"original_file": path.name, "symbol": match[1].upper(), "category": kind,
                   "archived_path": aliases[key], "bytes": path.stat().st_size, "sha256": digest, **details}
            manifests[bucket].append(row)
            if details:
                cover.append(row)
        for category, archive in (("chart", chart), ("strategy", strategy)):
            write_index(archive, manifests[category])
            archive.writestr("README.txt", "Deduplicated local TradingView CSV exports. See manifest.csv for original names. "
                             "Chart OHLCV is not a Bid/Ask or exchange tick feed. Strategy filenames and coverage vary. "
                             "Possible second-data exports keep their original CSV and are not presumed to be fully decoded.")
    (args.output / "chart-coverage.json").write_text(json.dumps(cover, indent=2), encoding="utf-8")
    (args.output / "counts.json").write_text(json.dumps(counts, indent=2), encoding="utf-8")
    for name in ("chart-ohlcv.zip", "strategy-exports.zip"):
        with ZipFile(args.output / name) as archive:
            if archive.testzip() is not None:
                raise OSError(f"ZIP verification failed: {name}")
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
