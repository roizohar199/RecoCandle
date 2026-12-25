"""Boundary tests plus an independent read through every exported RTH candle."""

import csv
import json
import unittest
from datetime import date, datetime
from itertools import groupby

import build as rth

tv = rth.tv


class CashSession(unittest.TestCase):
    def test_clip_outside_session_and_reject_unknown_transport(self):
        day = date(2025, 7, 7)
        tape = tv.np.tile([409, 411, 408, 410, 1], (tv.LENGTH, 1))
        tape[tv.OPEN-1, 1] = tape[tv.END, 1] = 999
        tape[tv.OPEN] = 0
        quality = tv.np.ones(tv.LENGTH, dtype=int)
        minutes, prints, daily = rth.minutes_for(day, tv.lead(day), tape, quality)
        self.assertEqual(daily, (102.25, 102.75, 102, 102.5, 23399, 23399))
        for width, sizes in [(60, [60]*6 + [30]), (240, [240, 150]), (390, [390])]:
            result = rth.aggregate(minutes, prints, daily, width)
            self.assertEqual([n for _, n, _ in result], sizes)
        for bad in [0, -1]:
            quality[tv.OPEN] = bad
            with self.assertRaises(ValueError):
                rth.minutes_for(day, tv.lead(day), tape, quality)
        quality[tv.OPEN] = 1
        tape[tv.OPEN:tv.OPEN+60] = 0
        with self.assertRaises(ValueError):
            rth.minutes_for(day, tv.lead(day), tape, quality)

    def test_all_files_and_dst(self):
        meta = json.loads((rth.HERE / "provenance.json").read_text("utf8"))
        dates = {d: row["contract"] for d, row in rth.calendar().items() if row["status"] == "complete"}
        with (rth.HERE / "1D.csv").open(newline="") as f:
            daily = {row["day"]: row for row in csv.DictReader(f)}
        self.assertEqual(list(daily), list(dates))
        self.assertTrue(daily["2025-01-06"]["start_ny"].endswith("-05:00"))
        self.assertTrue(daily["2025-07-07"]["start_ny"].endswith("-04:00"))
        for frame, width in rth.FRAMES.items():
            path = rth.HERE / f"{frame}.csv"
            self.assertEqual(tv.digest(path), meta["sha256"][path.name])
            seen = []
            total = 0
            with path.open(newline="") as f:
                for day, rows in groupby(csv.DictReader(f), key=lambda r: r["day"]):
                    seen.append(day)
                    batch = list(rows)
                    total += len(batch)
                    self.assertEqual(len(batch), (390 + width - 1) // width)
                    origin = int(datetime.fromisoformat(day + "T09:30").replace(tzinfo=tv.NY).timestamp())
                    for i, row in enumerate(batch):
                        end = min(390, (i+1)*width)
                        self.assertEqual(int(row["time"]), origin + i*width*60)
                        self.assertEqual(int(row["end_exclusive"]), origin + end*60)
                        self.assertEqual(int(row["partial"]), int(end < (i+1)*width))
                        self.assertEqual(row["contract"], dates[day])
                        self.assertEqual(row["session"], "RTH")
                    self.assertEqual(batch[0]["open"], daily[day]["open"])
                    self.assertEqual(batch[-1]["close"], daily[day]["close"])
                    for key, fn in [("high", max), ("low", min), ("volume", sum), ("traded_seconds", sum)]:
                        self.assertEqual(fn(float(b[key]) for b in batch), float(daily[day][key]))
            self.assertEqual(seen, list(dates))
            self.assertEqual(total, meta["bars"][frame])


if __name__ == "__main__":
    unittest.main()
