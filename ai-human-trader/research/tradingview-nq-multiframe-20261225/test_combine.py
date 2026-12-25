"""Run beside combine.py with python -B -m unittest -v test_combine."""

import csv
import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from combine import FIELDS, ROOT, SECONDS, Bar, aggregate, combine, read_pages

START = 1_735_689_600  # 2025-01-01 00:00 UTC


def row(i, volume=1):
    return [START + i * 300, 100 + i, 103 + i, 98 + i, 101 + i, volume]


def write(path, rows, header=FIELDS):
    with path.open("w", newline="", encoding="utf-8") as stream:
        data = csv.writer(stream)
        data.writerow(header)
        data.writerows(rows)
    return path


def read(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        out = ROOT / "bars"
        out.mkdir(exist_ok=True)
        temp = TemporaryDirectory(dir=out)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.direct = self.root / "direct"
        self.dated = self.root / "dated"
        self.out = self.root / "bars"
        self.direct.mkdir()
        self.dated.mkdir()
        for interval in SECONDS:
            write(self.direct / f"{interval}-0000.csv", [row(0)])

    def test_reversed_pages_sorted_oldest_first_and_counts_match_files(self):
        write(self.direct / "5m-0000.csv", [row(4), row(5)])
        write(self.direct / "5m-0001.csv", [row(0), row(1, 0)])
        report = combine(self.root)
        self.assertEqual(len(report["files"]), 7)
        self.assertEqual(json.loads((self.out / "coverage.json").read_text()), report)
        summary = read(self.out / "coverage.csv")
        item = next(r for r in summary if r["interval"] == "5m")
        self.assertEqual(item["file"], "continuous/NQ1!-5m.csv")
        data = read(self.out / item["file"])
        self.assertEqual([int(b["time"]) for b in data], [row(i)[0] for i in (0, 1, 4, 5)])
        self.assertEqual(data[0]["time_utc"], "2025-01-01T00:00:00Z")
        self.assertEqual(int(item["bars"]), len(data))
        self.assertEqual(item["gaps"], "1")
        self.assertEqual(item["longest_gap_seconds"], "900")
        self.assertEqual(item["nonpositive_volume"], "1")
        self.assertEqual(item["missing_volume"], "0")
        self.assertEqual(combine(self.root), report)

    def test_one_contract_only_exactly_complete_buckets_across_page_boundaries(self):
        write(self.dated / "NQM2025-5m-0001.csv", [row(0), row(1)])
        write(self.dated / "NQM2025-5m-0000.csv", [row(i, i) for i in range(2, 8)])
        write(self.dated / "NQH2025-5m-0000.csv", [row(8), row(9)])
        write(self.dated / "NQH2025-1m-0000.csv", [row(2)])
        report = combine(self.root)
        dated = self.out / "dated"
        derived = self.out / "derived"
        self.assertEqual(len(read(dated / "NQH2025-1m.csv")), 1)
        self.assertEqual(len(read(dated / "NQM2025-5m.csv")), 8)
        self.assertFalse((derived / "NQ1!-15m.csv").exists())
        self.assertEqual(read(derived / "NQH2025-15m.csv"), [])
        self.assertEqual(len(read(derived / "NQM2025-15m.csv")), 2)
        self.assertEqual(read(derived / "NQM2025-30m.csv"), [{
            "time": str(START), "open": "100", "high": "108", "low": "98", "close": "106",
            "volume": "16", "time_utc": "2025-01-01T00:00:00Z",
        }])
        totals = next(r for r in report["totals"] if r["kind"] == "derived" and r["interval"] == "15m")
        self.assertEqual(totals["bars"], 2)
        self.assertEqual(totals["incomplete_buckets_skipped"], 3)

    def test_missing_and_nonpositive_volume_preserved_without_inventing_aggregates(self):
        write(self.dated / "NQZ2025-5m-0000.csv",
              [row(i, v) for i, v in enumerate([0, 0, 0, "NA", 1, 1, 2, -1, 0])])
        write(self.dated / "NQH2025-5m-0000.csv", [row(i)[:-1] for i in range(3)], FIELDS[:-1])
        report = combine(self.root)
        meta = next(r for r in report["files"] if r["file"] == "dated/NQZ2025-5m.csv")
        self.assertEqual((meta["missing_volume"], meta["nonpositive_volume"]), (1, 5))
        self.assertEqual([r["volume"] for r in read(self.out / "derived/NQZ2025-15m.csv")], ["0", "", ""])
        self.assertEqual(read(self.out / "derived/NQH2025-15m.csv")[0]["volume"], "")
        self.assertEqual(read(self.out / "dated/NQZ2025-5m.csv")[7]["volume"], "-1")

    def test_missing_middle_candle_or_edges_are_skipped(self):
        bars = [Bar(START + i * 300, 1, 2, 1, 2, Decimal("0.1")) for i in (1, 2, 3, 5, 6, 7, 8, 9)]
        derived, skipped = aggregate(bars, "15m")
        self.assertEqual(skipped, 3)
        self.assertEqual(len(derived), 1)
        self.assertEqual(derived[0].time, START + 1800)
        self.assertEqual(derived[0].volume, Decimal("0.3"))
        self.assertEqual(aggregate(bars, "30m"), ([], 2))

    def test_duplicate_timestamp_and_missing_page_rejected_without_changing_output(self):
        combine(self.root)
        original = (self.out / "coverage.csv").read_bytes()
        write(self.direct / "5m-0000.csv", [row(0), row(1)])
        write(self.dated / "NQU2025-5m-0000.csv", [row(1)])
        write(self.dated / "NQU2025-5m-0002.csv", [row(0)])
        with self.assertRaisesRegex(ValueError, "Missing page 0001"):
            combine(self.root)
        write(self.dated / "NQU2025-5m-0001.csv", [row(0, 3)])
        with self.assertRaisesRegex(ValueError, "duplicate timestamp"):
            combine(self.root)
        self.assertEqual((self.out / "coverage.csv").read_bytes(), original)
        self.assertEqual(len(read(self.out / "continuous/NQ1!-5m.csv")), 1)

    def test_malformed_rows_and_grid_validation(self):
        for col, value, issue in [(0, START + 60, "misaligned"), (1, "NaN", "invalid OHLC"),
                                  (2, 100, "invalid OHLC"), (3, 101, "invalid OHLC"),
                                  (5, "Infinity", "nonfinite volume"), (4, "bad", "invalid timestamp or number")]:
            with self.subTest(col=col, value=value):
                invalid = row(0)
                invalid[col] = value
                path = write(self.direct / "5m-0000.csv", [invalid])
                with self.assertRaisesRegex(ValueError, issue):
                    read_pages([path], "5m")


if __name__ == "__main__":
    unittest.main()
