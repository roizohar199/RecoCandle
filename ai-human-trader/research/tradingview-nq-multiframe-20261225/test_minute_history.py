import csv
import json
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import minute_history as m


class MinuteHistory(TestCase):
    def test_roll(self):
        self.assertEqual(m.front(date(2026, 12, 11)), "NQZ2026")
        self.assertEqual(m.front(date(2026, 12, 14)), "NQH2027")
        self.assertEqual(m.front(date(2026, 3, 16)), "NQM2026")

    def test_no_intrasession_splicing(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = int(datetime(2026, 12, 13, 23, tzinfo=UTC).timestamp())

            def make(name, mins, contract=None):
                p = root / name
                p.parent.mkdir(exist_ok=True, parents=True)
                with p.open("w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(m.FIELDS[:9] if contract else m.FIELDS[:7])
                    for i in mins:
                        t = start+i*60
                        row = [t, 100, 101, 99, 100, 5, datetime.fromtimestamp(t, UTC).isoformat()]
                        w.writerow(row + (["2026-12-14", contract] if contract else []))
            make("bars/continuous/NQ1!-1m.csv", [0, 1, 1440])
            make("bars/dated/NQZ2026-1m.csv", [0, 1, 2, 3, 4, 5])
            make("bars/dated/NQH2027-1m.csv", [0, 2, 3])
            make("derived_eth/1m.csv", [0, 1, 2], "NQH2027")
            m.build(root)
            path = root / "minute_history"
            with (path/"1m.csv").open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([int(r["time"])-start for r in rows], [0, 120, 180, 86400])
            self.assertEqual([r["contract"] for r in rows], ["NQH2027"]*3+["NQ1!"])
            self.assertEqual([r["new_segment"] for r in rows], ["1", "1", "0", "1"])
            self.assertEqual(rows[0]["day"], "2026-12-14")
            self.assertEqual(json.loads((path/"summary.json").read_bytes())["bars"], 4)
