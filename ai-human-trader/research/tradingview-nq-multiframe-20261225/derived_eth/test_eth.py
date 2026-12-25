"""Synthetic transport controls and full read-back of derived ETH minutes."""

import csv
import json
import runpy
import unittest
from collections import Counter
from datetime import date, datetime
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

eth = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("build.py"))))
tv = eth.tv


class Transport(unittest.TestCase):
    def test_session_roll_dst_and_maintenance(self):
        for day, offset in [(date(2025, 1, 6), -5), (date(2026, 3, 16), -4)]:
            start = eth.start_of(day)
            self.assertEqual(eth.session_day(start), day)
            self.assertEqual(eth.session_day(start+eth.SECONDS-1), day)
            self.assertIsNone(eth.session_day(start+eth.SECONDS))
            self.assertIsNone(eth.session_day(start-1))
            self.assertEqual(datetime.fromtimestamp(start, tv.NY).utcoffset().total_seconds(), offset*3600)
        roll = date(2026, 3, 16)
        self.assertEqual(tv.lead(eth.session_day(eth.start_of(roll))), "NQM2026")
        self.assertEqual(tv.lead(roll-eth.DAY), "NQH2026")
        self.assertIsNone(eth.session_day(eth.start_of(roll)-24*3600))

    def test_covered_silence_missing_half_conflict_and_no_volume(self):
        tape, quality = eth.blank()
        part = tv.np.zeros((60, 5), dtype=int)
        part[3] = [400, 405, 398, 402, 7]
        part[59] = [401, 402, 397, 400, 2]
        self.assertEqual(eth.merge(tape, quality, 0, part), 0)
        self.assertEqual(eth.merge(tape, quality, 0, part), 60)
        eth.merge(tape, quality, 60, part[:30])
        eth.merge(tape, quality, 120, tv.np.zeros_like(part))
        eth.merge(tape, quality, 180, part)
        altered = part.copy()
        altered[3] = 0  # A covered silent second disagrees with a reported trade.
        eth.merge(tape, quality, 180, altered)
        eth.merge(tape, quality, 180, part)
        altered[:, 4] = 0
        eth.merge(tape, quality, 240, altered)
        flags, traded = eth.classify(tape, quality)
        self.assertEqual(flags[:5], ["valid", "uncovered", "empty", "conflict", "no_volume"])
        self.assertEqual(traded[0], 2)
        self.assertEqual(tv.bars(tape[:60], 0, 60)[0], tv.Bar(0, 100, 101.25, 99.25, 100, 9))
        self.assertEqual(quality[183], -1)
        with self.assertRaises(ValueError):
            eth.merge(tape, quality, eth.SECONDS-1, part)

    def test_excludes_both_packet_edges(self):
        from unittest.mock import patch
        with patch.object(tv, "report_markers", return_value=["edge", "a", "b", "edge"]):
            self.assertEqual(list(tv.interior(None)), ["a", "b"])


class Export(unittest.TestCase):
    def test_full_coverage_no_double_count_or_interpolation(self):
        meta = json.loads((eth.HERE / "provenance.json").read_text("utf8"))
        for path, digest in meta["sha256"].items():
            self.assertEqual(tv.digest(eth.HERE / path), digest)
        with (eth.HERE / "coverage.csv").open(newline="") as f:
            days = {r["day"]: r for r in csv.DictReader(f)}
        missing = Counter()
        with (eth.HERE / "gaps.csv").open(newline="") as f:
            for gap in csv.DictReader(f):
                size = int(gap["minutes"])
                self.assertEqual(int(gap["end_exclusive"]) - int(gap["time"]), size*60)
                missing[gap["day"]] += size
        for day, row in days.items():
            self.assertEqual(missing[day] + int(row["minutes"]), eth.MINUTES)
            self.assertEqual(int(row["minutes"]), sum(int(row[k]) for k in
                             ["rth_minutes", "overnight_minutes", "post_rth_minutes"]))
        reference_days = eth.inputs()
        seen, matched = 0, 0
        previous = -1
        with ((eth.HERE / "1m.csv").open(newline="") as f, (eth.RTH / "1m.csv").open(newline="") as ref):
            expected = csv.DictReader(ref)
            for key, batch in groupby(csv.DictReader(f), key=lambda r: r["day"]):
                rows = list(batch)
                self.assertEqual(len(rows), int(days[key]["minutes"]))
                day = date.fromisoformat(key)
                start = eth.start_of(day)
                contract = tv.lead(day)
                for row in rows:
                    t = int(row["time"])
                    self.assertGreater(t, previous)
                    self.assertTrue(start <= t < start+eth.SECONDS and t % 60 == 0)
                    self.assertEqual(row["contract"], contract)
                    self.assertTrue(0 < int(row["traded_seconds"]) <= 60 and int(row["volume"]) > 0)
                    minute = (t-start) // 60
                    if key in reference_days and eth.CASH.start <= minute < eth.CASH.stop:
                        r = next(expected)
                        self.assertTrue(all(row[k] == r[k] for k in ("contract", "time", "open", "high",
                                            "low", "close", "volume", "traded_seconds", "start_ny")))
                        matched += 1
                    previous = t
                    seen += 1
            self.assertIsNone(next(expected, None))
        self.assertEqual(matched, len(reference_days)*390)
        self.assertEqual(seen, meta["totals"]["minutes"])


if __name__ == "__main__":
    unittest.main()
