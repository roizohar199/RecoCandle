"""Run with python -B -m unittest -v test_extended in this directory."""

import csv
import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from extended import ROOT, build, iso, lead, session_date


def stamp(value):
    return int(datetime.fromisoformat(value + "Z").timestamp())


def bars(start, n, price):
    return [(start + i * 300, price + i, price + i + 3, price + i - 2, price + i + 1, i) for i in range(n)]


class ExtendedTests(unittest.TestCase):
    def setUp(self):
        folder = ROOT / "extended"
        folder.mkdir(exist_ok=True)
        temp = TemporaryDirectory(dir=folder)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.inputs = self.root / "bars/dated"
        self.inputs.mkdir(parents=True)

    def write(self, contract, data):
        path = self.inputs / f"{contract}-5m.csv"
        with path.open("w", newline="", encoding="utf8") as stream:
            writer = csv.writer(stream)
            writer.writerow(("time", "open", "high", "low", "close", "volume", "time_utc"))
            writer.writerows((*row, iso(row[0])) for row in data)

    def read(self, name, interval=None):
        with (self.root / "extended" / f"{name}.csv").open(encoding="utf8") as stream:
            return [r for r in csv.DictReader(stream) if interval is None or r["interval"] == interval]

    def test_calendar_and_chicago_dst(self):
        self.assertEqual(lead(date(2025, 3, 16)), "NQH2025")
        self.assertEqual(lead(date(2025, 3, 17)), "NQM2025")
        self.assertEqual(lead(date(2025, 12, 15)), "NQH2026")
        self.assertEqual(lead(date(2026, 9, 14)), "NQZ2026")
        for start, monday in [("2025-03-16T22:00", date(2025, 3, 17)),
                              ("2025-12-14T23:00", date(2025, 12, 15))]:
            self.assertEqual(session_date(stamp(start)), monday)
            self.assertNotEqual(session_date(stamp(start) - 1), monday)

    def test_roll_preserves_raw_prices_and_excludes_other_contracts(self):
        friday = stamp("2025-06-13T20:30")
        sunday = stamp("2025-06-15T22:00")
        self.write("NQM2025", bars(friday, 6, 100) + bars(sunday, 6, 110))
        self.write("NQU2025", bars(friday, 6, 200) + bars(sunday, 6, 210))
        report = build(self.root)
        self.assertEqual(report["frames"]["5m"]["bars"], 12)
        self.assertEqual(report["frames"]["15m"]["bars"], 4)
        first, second = self.read("30m")
        self.assertEqual((first["contract"], first["close"]), ("NQM2025", "106"))
        self.assertEqual((second["contract"], second["open"]), ("NQU2025", "210"))
        self.assertEqual(second["contract_changed"], "1")
        self.assertEqual(second["session_date"], "2025-06-16")
        self.assertEqual(second["gap_seconds"], str(49 * 3600))
        self.assertEqual(second["unobserved_slots"], "0")
        self.assertEqual(second["volume"], "15")
        self.assertEqual(self.read("rolls", "30m")[0]["roll_gap_points"], "104")
        self.assertEqual(self.read("gaps", "30m")[0]["missing_contract_slots"], "0")
        self.assertEqual(report, build(self.root))

    def test_missing_contract_is_audited_and_no_fallback_or_false_roll_price(self):
        before = stamp("2024-12-13T21:30")
        missing = stamp("2024-12-15T23:00")
        after = stamp("2025-03-16T22:00")
        self.write("NQZ2024", bars(before, 6, 100) + bars(missing, 6, 110))
        self.write("NQM2025", bars(missing, 6, 200) + bars(after, 6, 210))
        report = build(self.root)
        self.assertEqual(report["missing_contracts"], ["NQH2025"])
        self.assertEqual(report["missing_contract_sessions"], 65)
        self.assertEqual(report["frames"]["5m"]["missing_contract_slots"], 65 * 276)
        self.assertEqual(len(self.read("5m")), 12)
        self.assertEqual(self.read("coverage", "5m")[1]["status"], "missing_contract")
        self.assertEqual(int(self.read("gaps", "5m")[0]["missing_contract_slots"]), 65 * 276)
        self.assertEqual([r["roll_gap_points"] for r in self.read("rolls", "5m")], ["", ""])

    def test_intraday_hole_has_no_fill_or_incomplete_aggregation(self):
        data = bars(stamp("2025-06-16T14:00"), 12, 100)
        data.pop(1)
        data[2] = (*data[2][:-1], None)
        self.write("NQU2025", data)
        report = build(self.root)
        self.assertEqual(len(self.read("5m")), 11)
        self.assertEqual(len(self.read("15m")), 3)
        self.assertEqual(self.read("15m")[0]["volume"], "")
        self.assertEqual(len(self.read("30m")), 1)
        self.assertEqual(self.read("30m")[0]["time_utc"], "2025-06-16T14:30:00Z")
        self.assertEqual(self.read("gaps", "5m")[0]["gap_seconds"], "300")
        self.assertEqual(self.read("gaps", "5m")[0]["unobserved_slots"], "1")
        self.assertEqual(report["frames"]["15m"]["unobserved_slots"], 1)
        self.assertEqual(self.read("coverage", "5m")[0]["status"], "partial")

    def test_seconds_only_for_missing_same_contract(self):
        self.write("NQZ2024", bars(stamp("2024-12-13T21:30"), 6, 100))
        self.write("NQM2025", bars(stamp("2025-03-16T22:00"), 6, 210))
        folder = self.root / "derived_eth"
        folder.mkdir()
        with (folder / "1m.csv").open("w", encoding="utf8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow("time contract open high low close volume".split())
            for symbol, start in [("NQH2025","2025-02-20T14:00"), ("NQM2025","2025-03-16T22:00")]:
                for i in range(59):
                    writer.writerow([stamp(start)+60*i, symbol, 2, 5, 1, 3, 6])
        report = build(self.root)
        self.assertEqual(report["reconstructed_contracts"], ["NQH2025"])
        self.assertEqual(report["contracts"]["NQH2025"]["selected"], 11)
        self.assertEqual(len(self.read("30m")), 3)
        self.assertEqual(self.read("30m")[1]["source"], "tv_dated_from_seconds")
        self.assertEqual(self.read("30m")[1]["volume"], "180")
        self.assertEqual(self.read("30m")[2]["open"], "210")

    def test_duplicate_in_input_is_rejected(self):
        data = bars(stamp("2025-06-16T14:00"), 1, 100)
        self.write("NQU2025", data + data)
        with self.assertRaisesRegex(ValueError, "duplicate timestamp"):
            build(self.root)


if __name__ == "__main__":
    unittest.main()
