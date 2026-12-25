import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

import forward
import retest_30s
from signals import SECOND, TICKS
import numpy as np


class ForwardTests(TestCase):
    def test_retest_second_half_and_missing_ticks(self):
        for side, direction in [("BUY", 1), ("SELL", -1)]:
            row = dict(side=side, level=100, retest_at=120, confirmed_at=180, stamp=180*SECOND,
                       rejection=100+direction, close=100+direction*2, delta=5)
            prints = []
            for sec in range(59, 121):
                price = 400 if sec == 90 else 400 + direction*2
                bid = price if direction == 1 else price-1
                prints.append((sec*SECOND, price, 5, bid, bid+1))
            tape = np.array(prints, dtype=TICKS)
            flow = retest_30s.evidence(row, tape)
            self.assertEqual([h["held"] for h in flow["halves"]], [False, True])
            self.assertEqual(retest_30s.evidence(row, tape[:-1])["status"], "unavailable")
            self.assertEqual(retest_30s.evidence(row, np.delete(tape, slice(40, 45)))["status"], "unavailable")

    def test_paired_comparison_excludes_unknowns(self):
        pairs = [dict(held=held, outcome=outcome, net_usd=net) for held, outcome, net in [
            (True, "TP", 146.9), (False, "SL", -158.1), (False, "TP", 146.9),
            (False, "TIMEOUT", -23.1), (None, "TP", 146.9), (True, None, None)]]
        result = retest_30s.summarize(pairs)
        self.assertEqual((result["sl_saved"], result["tp_missed"]), (1, 1))
        self.assertEqual((result["missing_exit"], result["missing_flow"]), (1, 1))
        self.assertEqual((result["baseline"]["closed"], result["confirmed"]["closed"]), (4, 1))
        self.assertEqual(result["delta_usd"], 34.3)

    def test_catch_up_and_repeated_check(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive"
            web = root / "web"
            now = datetime(2026, 12, 30, 16, tzinfo=forward.NY)
            files = {}
            def collect(source, start, end, symbol):
                return files.get(end.date().isoformat(), []), 0, 23

            def data(paths):
                day = paths[0].stem
                end = datetime.fromisoformat(day).replace(tzinfo=forward.NY)
                hour, minute = forward.EARLY.get(end.date(), (17, 0))
                end = end.replace(hour=hour, minute=minute)
                return {"stamp": [int(end.timestamp()) * forward.SECOND - 1]}

            def days():
                return forward.update(root, archive, web, now)

            for day in ("2026-12-24", "2026-12-28", "2026-12-29"):
                file = root / (day + ".ncd")
                file.write_bytes(b"test")
                if day != "2026-12-28":
                    files[day] = [file]
            with patch.object(forward, "collect", collect), patch.object(forward, "load", data), \
                 patch.object(forward, "candidates", return_value=[]) as scan:
                first = days()
                self.assertEqual([x["day"] for x in first["missing"]], ["2026-12-28"])
                self.assertEqual(len(first["days"]), 2)
                self.assertEqual(first, days())
                self.assertEqual(scan.call_count, 2)
                files["2026-12-28"] = [root / "2026-12-28.ncd"]
                final = days()
                self.assertEqual(len(final["days"]), 3)
                self.assertEqual(final["missing"], [])
                self.assertEqual(scan.call_count, 3)
                files["2026-12-28"][0].write_bytes(b"revised")
                self.assertEqual(days(), final)
                self.assertEqual(scan.call_count, 4)
                self.assertEqual(json.loads((web / "dist/time-machine-absorption.json").read_text()), final)

    def test_freeze_and_schedule(self):
        self.assertEqual(forward.frozen()["threshold"], -20)
        end = datetime(2026, 12, 28, 17, 5, tzinfo=forward.NY)
        self.assertEqual([str(d) for d, _, _ in forward.windows(end)], ["2026-12-24"])
        self.assertEqual(forward.symbol_for(end.date()), "NQ 03-27")
        self.assertEqual(forward.symbol_for(datetime(2027, 3, 11).date()), "NQ 06-27")
        with patch.dict(forward.DIGESTS, {"model.joblib": "wrong"}):
            with self.assertRaises(ValueError):
                forward.frozen()


if __name__ == "__main__":
    main()
