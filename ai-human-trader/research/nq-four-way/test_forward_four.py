from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

import forward_four as runner


class TestForward(TestCase):
    def test_weak_pairs_and_open_gaps(self):
        rows = []
        for base, confirm, weak in (("SL", "no_confirmation", True), ("TP", "SL", True),
                                    ("SL", "TP", True), ("TP", "TP", False), ("SL", "exit_gap", True)):
            exit_data = {"TP": 14690, "SL": -15810, "no_confirmation": 0}
            fixed = {"kind": base, "net_cents": exit_data[base], "entry": 100, "stop_ticks": 30}
            result = {"kind": confirm}
            if confirm in exit_data:
                result["net_cents"] = exit_data[confirm]
            if confirm != "no_confirmation":
                result.update(entry=100, stop_ticks=30)
            rows.append(dict(weak=weak, fixed=fixed, confirmation=result, dynamic=fixed, early=fixed))
        report = runner.summary("2026-12-28", rows)
        self.assertEqual((report["original"], report["matched"], report["missing"]), (5, 4, 1))
        weak = report["weak"]
        self.assertEqual((weak["pairs"], weak["sl_saved"], weak["tp_missed"], weak["new_sl"], weak["new_tp"]),
                         (3, 2, 1, 1, 1))
        self.assertEqual((weak["base_usd"], weak["confirmed_usd"], weak["delta_usd"]), (-169.3, -11.2, 158.1))

    def test_after_close_and_backfill(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"journal.db").touch()
            sample = root/"ticks"
            sample.write_text("test")
            def update(hour, minute):
                return runner.update(root/"journal.db", root, root/"history", root/"web",
                                     datetime(2026, 12, 28, hour, minute, tzinfo=runner.NY))
            with patch.object(runner, "tickets", return_value=[{"id":"new"}]), \
                 patch.object(runner, "collect", return_value=([], 22, 23)) as collect, \
                 patch.object(runner, "tape_for") as tape, patch.object(runner, "replay_session", return_value=[]) as replay:
                self.assertEqual(update(17, 5)["days"], [])
                self.assertEqual(update(17, 20)["missing"][0]["reason"], "ticks")
                collect.return_value = ([sample], 23, 23)
                tape.return_value.t = [runner.session("2026-12-28")[1] - 1]
                self.assertEqual(len(update(17, 20)["days"]), 1)
                self.assertEqual(update(17, 30)["missing"], [])
                self.assertEqual(replay.call_count, 1)
                sample.write_text("more ticks")
                update(17, 40)
                self.assertEqual(replay.call_count, 2)


if __name__ == "__main__":
    main()
