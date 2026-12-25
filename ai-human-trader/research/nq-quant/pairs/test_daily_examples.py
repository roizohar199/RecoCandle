"""Offline tests. Only use the immutable archive, synthetic journal and artificial tape."""
import csv
import hashlib
import json
import sqlite3
import tempfile
import unittest
import zlib
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import daily_examples as daily

DAY = "2026-12-28"
AT = daily.session(DAY)[0] + 1800 * daily.S  # Sunday 18:30 New York


def proposal(key="one", **kwargs):
    summary = dict(decision_id=key, decided_at=daily.market.iso(AT), side="BUY",
                   setup="pullback", model="model", eligible=True, mode="desktop_continuous",
                   expiry="2027-03", policy="baseline")
    summary.update(kwargs)
    evidence = dict(quote=dict(timestamp=daily.market.iso(AT - daily.S)), context={}, output={})
    return summary, evidence


def ticks(move=40):
    for i in range(-1800, 5):
        bid = 100000 + (i % 17 if i < 0 else move if i >= 3 else 0)
        yield (AT + i * daily.S, bid, 1, bid, bid + 1)


def stream(move=40):
    tape = daily.np.fromiter(ticks(move), dtype=daily.market.TICK_DTYPE)
    return daily.Stream(tape, *daily.session(DAY))


def read(path):
    with path.open(newline="", encoding="utf8") as file:
        return list(csv.DictReader(file))


class DailyExamples(unittest.TestCase):
    def test_original_eligible_cohort_and_historical_cutoff(self):
        skipped = Counter()
        rows = daily._archived("2026-12-24", skipped)
        self.assertEqual((len(rows), sum(skipped.values())), (421, 50))
        for r in rows:
            daily._validate(r, "2026-12-24")
        opening = json.loads((daily.HERE / "results/opening.json").read_bytes())
        digest = hashlib.sha256(daily.encode(sorted(r["id"] for r in rows))).hexdigest()
        self.assertEqual(digest, opening["training_ids_sha256"])
        prior = daily._archived("2026-12-21", Counter())
        self.assertEqual(prior, [r for r in rows if r["day"] <= "2026-12-21"])

    def test_active_pair_identity_and_evidence_clock(self):
        self.assertEqual(len(daily.KEYS), 26)
        for key in daily.KEYS:
            setup, side = key.split(":")
            s, ev = proposal(setup=setup, side="BUY" if side == "LONG" else "SELL")
            if setup == "roi_nq":
                s.update(setup="absorption", model="roi_nq_v11")
            if setup == "formula26":
                s.update(setup="reversal")
                ev["output"]["formula26"] = True
                ev["quote"]["formula26"] = {"confirmed_at": AT // daily.S}
            row = daily._candidate("one", s, ev)
            self.assertEqual((row["day"], row["setup"], row["side"]), (DAY, setup, side))
        for kw in [dict(setup="formula26"), dict(setup="prior_high_short"),
                   dict(setup="idea/unknown"), dict(side="WAIT")]:
            with self.assertRaises((KeyError, ValueError)):
                daily._candidate("one", *proposal(**kw))
        s, ev = proposal()
        ev["context"]["confirmation"] = dict(bar_closed_at=AT // daily.S + 1)
        with self.assertRaises(ValueError):
            daily._candidate("one", s, ev)
        ev["context"] = dict(quant_engine=dict(signal_id="different", side="LONG", setup="pullback"))
        with self.assertRaises(ValueError):
            daily._candidate("one", s, ev)

    def test_roi_and_dalton_require_their_original_confirmations(self):
        s, ev = proposal(setup="absorption", model="roi_nq_v11")
        ev["quote"]["absorption_setup"] = dict(side="BUY", level=25000, retest_at=AT // daily.S - 60,
                                               absorption_delta=-4, rejection_extreme=24999,
                                               confirmed_at=AT // daily.S, confirmation_close=25000)
        tape = stream()
        roi = daily._candidate("one", s, ev)
        rows, _ = daily._replay(tape, [roi])
        self.assertEqual(rows[0]["setup"], "roi_nq")
        roi["absorption"]["confirmed_at"] -= 20
        self.assertEqual(daily._replay(tape, [roi])[1], {"absorption_expired": 1})
        for setup in ("dalton_acceptance", "dalton_rejection"):
            s, ev = proposal(setup=setup, model=setup)
            ev["context"]["structure_setup"] = dict(setup=setup, side="BUY", formation=AT // daily.S - 60,
                                                    confirmed_at=AT // daily.S, low=25000, high=25000,
                                                    invalidation=24999)
            shape = daily._candidate("one", s, ev)
            self.assertEqual(daily._dispatch_check(tape, shape), "")
            shape["structure"]["confirmed_at"] -= 7
            self.assertEqual(daily._dispatch_check(tape, shape), "structure_expired")

    def test_duplicate_journal_ids_fail_before_export(self):
        examples = daily._archived("2026-12-14", Counter())
        with (patch.object(daily, "_pending", return_value={}),
              patch.object(daily, "_archived", return_value=examples + examples),
              patch.object(daily, "_write") as write):
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                daily.collect(date(2026, 12, 14))
            write.assert_not_called()

    def test_closed_features_stable_under_future_change_and_costs(self):
        row = daily._candidate("one", *proposal())
        win, loss = [daily._replay(stream(move), [row])[0][0] for move in (40, -28)]
        self.assertEqual((win["outcome"], win["net"], win["slippage"]), ("TP", 144.86, 5))
        self.assertEqual((loss["outcome"], loss["net"], loss["slippage"]), ("SL", -160.14, 10))
        self.assertEqual([win[k] for k in daily.FEATURES], [loss[k] for k in daily.FEATURES])
        daily._validate(win, DAY)
        for bad in [dict(exit_stamp=daily.session(DAY)[1]), dict(feature_last_tick=AT),
                    dict(fill_stamp=AT), dict(net=150), dict(cohort="blocked")]:
            with self.assertRaises(ValueError):
                daily._validate(dict(win, **bad), DAY)
        unresolved, skipped = daily._replay(stream(0), [row])
        self.assertEqual((unresolved, skipped), ([], {"missing_close": 1}))

    def test_cache_survives_expired_files_but_never_changed_decisions_or_tapes(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(daily, "_pending") as pending,
              patch.object(daily, "datetime", wraps=datetime) as clock,
              patch.object(daily.market, "SOURCE", Path(tmp)),
              patch.object(daily.market, "sources") as files, patch.object(daily.market, "decode") as decode):
            dest = Path(tmp)
            clock.now.return_value = datetime(2026, 12, 28, 22, 10, tzinfo=UTC)
            ncd = dest / "hour.Last.ncd"
            proposal_one = daily._candidate("one", *proposal())
            blocked = daily._candidate("two", *proposal("two", eligible=False, block="price"))

            def collect(proposals):
                pending.return_value = {DAY: proposals}
                csv_path = daily.collect(date.fromisoformat(DAY), dest)
                return csv_path.read_bytes(), json.loads((dest / "audit.json").read_bytes())

            files.side_effect = ValueError("Missing hour")
            _, audit = collect([blocked])
            self.assertFalse(audit["unavailable"])
            self.assertIn(DAY, audit["blocked_unavailable"])
            files.side_effect = None
            files.return_value = [ncd]
            ncd.write_bytes(b"original")
            decode.side_effect = lambda path: ticks()
            proposals = [proposal_one, blocked]
            original, _ = collect(proposals)
            ncd.unlink()
            files.side_effect = ValueError("Missing hour")
            restored, audit = collect(proposals)
            self.assertEqual(restored, original)
            self.assertEqual(audit["cached_unavailable"][DAY]["resolved"], 2)
            self.assertFalse(audit["unavailable"])
            self.assertEqual(len(read(dest / "blocked.csv")), 1)
            _, changed = collect([dict(proposal_one, setup="retest"), blocked])
            self.assertEqual(changed["unavailable"][DAY]["eligible"], 1)
            ncd.write_bytes(b"corrected")
            _, changed = collect(proposals)
            self.assertIn(DAY, changed["unavailable"])
            ncd.unlink()
            cache = dest / "sessions" / f"{DAY}.json"
            altered = json.loads(cache.read_bytes())
            altered["rows"][0]["net"] += 100
            cache.write_bytes(daily.encode(altered))
            _, damaged = collect(proposals)
            self.assertIn(DAY, damaged["unavailable"])
            decode.assert_called_once()

    def test_incremental_collection_readonly_cutoff_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            db = dest / "learning.sqlite3"
            ncd = dest / "hour.Last.ncd"
            ncd.write_bytes(b"stub")
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("CREATE TABLE decisions (id TEXT PRIMARY KEY, day, decided_at, summary, evidence)")
                for key, args in [("one", {}), ("preblocked", dict(eligible=False, block="price")),
                                  ("wrong", dict(expiry="2027-06")), ("wait", dict(side="WAIT")),
                                  ("other", dict(model="gpt-6.2-astra", setup="other"))]:
                    s, ev = proposal(key, **args)
                    con.execute("INSERT INTO decisions VALUES (?,?,?,?,?)",
                                (key, "2026-12-27", s["decided_at"], json.dumps(s), zlib.compress(daily.encode(ev))))
            original = db.read_bytes()
            as_of = date.fromisoformat(DAY)
            with (patch.object(daily, "JOURNAL", db), patch.object(daily, "datetime", wraps=datetime) as clock,
                  patch.object(daily.market, "sources") as files, patch.object(daily.market, "decode") as decode):
                clock.now.return_value = datetime(2026, 12, 28, 21, 59, tzinfo=UTC)
                self.assertEqual(len(read(daily.collect(as_of, dest))), 421)
                files.assert_not_called()
                clock.now.return_value = datetime(2026, 12, 28, 22, 1, tzinfo=UTC)
                files.side_effect = ValueError("Missing hour")
                self.assertEqual(len(read(daily.collect(as_of, dest))), 421)
                self.assertIn(DAY, json.loads((dest / "audit.json").read_bytes())["unavailable"])
                files.side_effect = None
                files.return_value = [ncd]
                decode.side_effect = lambda path: ticks()
                path = daily.collect(as_of, dest)
                self.assertEqual((len(read(path)), read(path)[-1]["id"]), (422, "one"))
                self.assertEqual([r["id"] for r in read(dest / "blocked.csv")], ["preblocked"])
                first = path.read_bytes()
                self.assertEqual(daily.collect(as_of, dest).read_bytes(), first)
                decode.assert_called_once()
                cache = dest / "sessions" / f"{DAY}.json"
                doc = json.loads(cache.read_bytes())
                doc["rows"] = []
                cache.write_bytes(daily.encode(doc))
                self.assertEqual(daily.collect(as_of, dest).read_bytes(), first)
                self.assertEqual(decode.call_count, 2)
                ncd.write_bytes(b"corrected")
                decode.side_effect = lambda path: ticks(-28)
                self.assertEqual(read(daily.collect(as_of, dest))[-1]["outcome"], "SL")
                self.assertEqual(len(read(daily.collect(date(2026, 12, 24), dest))), 421)
            self.assertEqual(db.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
