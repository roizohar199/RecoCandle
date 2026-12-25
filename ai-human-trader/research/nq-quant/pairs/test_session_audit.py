"""Session boundaries, recorded probabilities and actual fill accounting."""
import json
import sqlite3
import tempfile
import unittest
import zlib
from datetime import date
from pathlib import Path

from session_audit import audit, window


class SessionAuditTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.day = date(2026, 12, 28)
        self.lab = sqlite3.connect(self.dir / "learning.sqlite3")
        self.book = sqlite3.connect(self.dir / "entry-review.sqlite3")
        self.addCleanup(self.lab.close)
        self.addCleanup(self.book.close)
        self.lab.execute("CREATE TABLE decisions(id, day, decided_at, summary, evidence)")
        self.book.execute("CREATE TABLE entries(id, decided_at, payload)")

    def add(self, key, at, p, ev, kind, gross, prior=False, quantity=1, closed=True):
        vote = dict(signal_id=key, p_tp=p, ev=ev, threshold=.51, action="DEFER", regime="trend",
                    uncertainty=.5, estimate="historical_prior" if prior else "pair")
        context = dict(execution_venue="ninjatrader", execution_account="Sim101",
                       execution_quantity=quantity, quant_engine=vote)
        summary = dict(side="BUY", setup="other", decided_at=at, expiry="2027-03")
        self.lab.execute("INSERT INTO decisions VALUES(?,?,?,?,?)",
                         (key, at[:10], at, json.dumps(summary), zlib.compress(json.dumps(dict(context=context)).encode())))
        self.lab.commit()
        row = dict(execution_observation=context, side="BUY", symbol="NQH2027", closed=closed, quantity=quantity,
                   entry_fill_price=27305.0, exit_kind=kind, gross_pnl_usd=gross)
        self.book.execute("INSERT INTO entries VALUES(?,?,?)", (key, at, json.dumps(row)))
        self.book.commit()

    def test_session_and_counterfactual(self):
        start, close = window(self.day)
        self.assertEqual(start.isoformat(), "2026-12-27T23:00:00+00:00")
        self.add("a", start.isoformat(), .45, -5, "Stop Loss", -160)
        self.add("b", "2026-12-28T14:04:00+00:00", .54, 4, "Take Profit", 150)
        self.add("c", "2026-12-28T14:06:00+00:00", .33, -43, "Take Profit", 150, prior=True)
        self.add("d", "2026-12-28T14:08:00+00:00", .71, 37, "Market", 40)
        self.add("e", "2026-12-28T14:10:00+00:00", .45, -2, "Stop Loss", -150, quantity=2)
        self.add("f", close.isoformat(), .5, 0, "Stop Loss", -150)
        self.add("g", "2026-12-28T15:00:00+00:00", .61, 21, "", None, closed=False)
        report = audit(self.day, self.dir)
        self.assertEqual(report["signals"], 5)
        self.assertEqual(report["scores"]["open"], 1)
        self.assertEqual(report["actual"]["TP"], 2)
        self.assertEqual(report["actual"]["other"], 1)
        self.assertEqual(report["actual"]["net"], 167.6)
        self.assertEqual(report["filtered_same_fills"]["net"], 330.7)
        self.assertEqual(report["omitted"]["SL"], 1)
        self.assertEqual(report["net_difference"], 163.1)
        self.assertFalse(report["issues"])

    def test_mismatched_score_cannot_be_used_to_exclude_trade(self):
        self.add("a", window(self.day)[0].isoformat(), .4, -4, "Take Profit", 150)
        self.book.execute("UPDATE entries SET payload=json_set(payload,'$.execution_observation.quant_engine.ev',2)")
        self.book.commit()
        report = audit(self.day, self.dir)
        self.assertIn(["a", "decision_fill_mismatch"], report["issues"])
        self.assertIsNone(report["filtered_same_fills"])
        self.assertEqual(report["unscored_fills"], 1)


if __name__ == "__main__":
    unittest.main()
