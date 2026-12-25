"""Offline end-to-end, transport and isolation tests, with synthetic sessions only."""

import asyncio
import copy
import json
import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from learn_daily import (
    FEATURES,
    KEYS,
    TV_SOURCE,
    build,
    learn,
    pd,
    publish,
    session,
)

# isort: split
from train import fit_registry, install

from aht import quant_learning
from aht.quant_engine import QuantEngine, forecast

DAYS = [d.date().isoformat() for d in pd.bdate_range("2026-11-02", periods=10)]
LAST = DAYS[-1]


def synthetic(key="other:SHORT", n=10):
    setup, side = key.split(":")
    records = []
    for i, day in enumerate(DAYS):
        start, end = session(day)
        for j in range(n):
            won = j % 2 == 1
            t = start + 100_000_000 * (j + 1)
            records.append(
                dict(
                    id=f"{key}-{i}-{j}",
                    setup=setup,
                    side=side,
                    day=day,
                    stamp=t,
                    fill_stamp=t + 1,
                    feature_last_tick=t - 1,
                    exit_stamp=t + 2,
                    session_end=end,
                    source="nt",
                    outcome="TP" if won else "SL",
                    net=144.86 if won else -160.14,
                    **dict.fromkeys(FEATURES, float(won)),
                    block=None,
                )
            )
    return pd.DataFrame(records)


class DailyLearning(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = synthetic()
        self.marker = self.root / "nq-pairs.enabled"
        install(fit_registry(self.rows), self.root)
        self.base = self.marker.read_text().strip()
        self.entry = self.root / "decisions.csv"
        self.tv = self.root / "technical.csv"
        self.rows.to_csv(self.entry, index=False)

    def package(self, **kwargs):
        return build(self.entry, self.tv, LAST, self.base, self.root, **kwargs)

    def test_every_pair_can_learn_and_calibrate_without_filtering(self):
        samples = pd.concat([synthetic(k) for k in KEYS])
        samples.to_csv(self.entry, index=False)
        pack = self.package()
        self.assertEqual(len(KEYS), 26)
        self.assertEqual(pack["learning"]["trained"], 26)
        self.assertEqual(pack["learning"]["calibrated"], 26)
        digest = publish(pack, self.marker)
        engine = QuantEngine(self.marker, "2027-03")
        self.assertEqual(engine.snapshot, digest)
        self.assertEqual(engine.state()["filters"], 0)
        when = datetime(2026, 11, 16, 16, tzinfo=UTC)
        with patch("aht.quant_engine.compute", return_value=dict.fromkeys(FEATURES, 0.0)):
            for key in KEYS:
                name, side = key.split(":")
                result = engine.evaluate(name, "BUY" if side == "LONG" else "SELL", when, None, None)
                self.assertEqual(result["action"], "DEFER")
                self.assertTrue(result["calibrated"])
                self.assertEqual(result["estimate"], "pair")
                self.assertAlmostEqual(result["p_tp"] + result["p_sl"], 1)
                self.assertLess(result["ev"], 0)

    def test_unrelated_groups_cannot_change_sparse_or_fitted_estimates(self):
        frame = pd.concat([self.rows, synthetic("reversal:LONG").head(1)])
        a, _ = learn(frame, "nt", LAST)
        b, _ = learn(pd.concat([frame, synthetic("other:LONG").assign(net=99999.0)]), "nt", LAST)
        for k in ("other:SHORT", "reversal:LONG", "roi_nq:SHORT"):
            self.assertEqual(a[k], b[k])
        self.assertIsNone(b["roi_nq:SHORT"]["sample_prior"])
        self.assertNotIn("coef", a["reversal:LONG"])
        self.assertEqual(a["reversal:LONG"]["sample_prior"]["p_tp"], 0.25)

    def test_later_test_cannot_affect_calibrator_fit_or_force_adoption(self):
        x = self.rows.copy()
        first = self.package()["learning"]["groups"]
        original = next(r for r in first if r["key"] == "other:SHORT")
        x.loc[x.day > original["calibration_end"], "outcome"] = x.outcome.map({"TP": "SL", "SL": "TP"})
        groups, reports = learn(x, "nt", LAST)
        row = reports["other:SHORT"]
        self.assertEqual(row["candidate_temperature"], original["candidate_temperature"])
        self.assertLess(row["calibration_end"], row["test_start"])
        self.assertEqual(row["reason"], "calibration_not_better")
        self.assertNotIn("temperature", groups["other:SHORT"])

    def test_late_timeout_cannot_relabel_earlier_folds(self):
        x = self.rows.copy()
        a = learn(x, "nt", LAST)[1]["other:SHORT"]
        x.loc[x.index[-1], "outcome"] = "TIMEOUT"
        groups, b = learn(x, "nt", LAST)
        self.assertEqual(b["other:SHORT"]["calibration_n"], a["calibration_n"])
        self.assertEqual(b["other:SHORT"]["candidate_temperature"], a["candidate_temperature"])
        self.assertGreater(forecast(groups["other:SHORT"], dict.fromkeys(FEATURES, 0.5))["p_timeout"], 0)

    def test_reject_bad_chronology_and_cross_source_input(self):
        for change in (
            dict(stamp=self.rows.feature_last_tick),
            dict(block="stale"),
            dict(id="duplicate"),
            dict(day="2026-12-21"),
            dict(source=TV_SOURCE),
            dict(exit_stamp=self.rows.session_end + 1),
            dict(setup="sweep"),
            dict(atr=float("nan")),
        ):
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                learn(self.rows.assign(**change), "nt", LAST)

    def test_archive_and_sensor_never_supply_a_missing_primary_score(self):
        synthetic("sir:LONG").assign(source=TV_SOURCE).to_csv(self.tv, index=False)
        sensor = self.root / "sensor.csv"
        synthetic("absorption:SHORT").assign(source="nt_detector_proxy").to_csv(sensor, index=False)
        pack = self.package(detector=sensor, pending=[LAST])
        publish(pack, self.marker)
        engine = QuantEngine(self.marker, "2027-03")
        self.assertEqual(engine.learning["status"], "waiting")
        with patch("aht.quant_engine.compute", return_value=dict.fromkeys(FEATURES, 0.0)):
            t = datetime(2026, 11, 16, 16, tzinfo=UTC)
            out = engine.evaluate("sir", "BUY", t, None, None)
            self.assertIsNone(out["p_tp"])
            self.assertIsNotNone(out["archive"]["p_tp"])
            self.assertIsNone(out["detector"])
            self.assertIsNone(engine.evaluate("sir", "BUY", t.replace(hour=11), None, None)["archive"])
            self.assertIsNotNone(engine.evaluate("absorption", "SELL", t, None, None)["detector"])
            self.assertIsNone(engine.evaluate("roi_nq", "SELL", t, None, None)["detector"])

    def test_tamper_retains_last_snapshot_and_pending_vote(self):
        pack = self.package()
        engine = QuantEngine(self.marker, "2027-03")
        t = datetime(2026, 11, 16, 16, tzinfo=UTC)
        old = engine.evaluate("other", "SELL", t, None, None, study_id="same")
        digest = publish(pack, self.marker)
        self.assertTrue(engine.refresh_learning(self.marker))
        self.assertIs(engine.evaluate("other", "SELL", t, None, None, study_id="same"), old)
        (self.root / (digest + ".json")).write_text("invalid")
        self.assertFalse(engine.refresh_learning(self.marker))
        self.assertEqual(engine.snapshot, digest)
        self.assertIsNone(QuantEngine(self.marker, "2027-03").learning)
        self.assertEqual(self.marker.read_text().strip(), self.base)

    def test_invalid_package_cannot_change_assessment(self):
        pack = self.package()
        for change in (dict(filters=1), dict(base="x"), dict(expiry="2027-06"), dict(ticks=31)):
            with self.assertRaises(ValueError):
                publish(pack | change, self.marker)
        damaged = copy.deepcopy(pack)
        damaged["groups"]["other:SHORT"]["temperature"] = 9
        with self.assertRaises(ValueError):
            publish(damaged, self.marker)
        self.assertFalse((self.root / "nq-pairs.learned").exists())

    def test_closed_only(self):
        for iso, expected in [
            ("2026-12-24T18:19:00+00:00", "2026-12-23"),
            ("2026-12-24T18:20:00+00:00", "2026-12-24"),
            ("2026-12-28T22:04:00+00:00", "2026-12-24"),
            ("2026-12-28T22:05:00+00:00", "2026-12-28"),
            ("2026-09-16T21:05:00+00:00", "2026-09-16"),
        ]:
            self.assertEqual(quant_learning.closed_through(datetime.fromisoformat(iso)).isoformat(), expected)

    def test_one_background_rebuild_and_hot_load_without_rearming(self):
        engine = QuantEngine(self.marker, "2027-03")
        pack = self.package()

        async def generate(day):
            self.assertEqual(day.isoformat(), LAST)
            publish(pack, self.marker)

        async def once():
            with (
                patch.object(quant_learning, "closed_through", return_value=date.fromisoformat(LAST)),
                patch.object(quant_learning, "rebuild", AsyncMock(side_effect=generate)) as mock,
                patch.object(
                    quant_learning.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])
                ),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await quant_learning.run(engine, self.marker)
                mock.assert_awaited_once()

        asyncio.run(once())
        self.assertEqual(engine.learning["through"], LAST)
        self.assertEqual(json.loads(json.dumps(engine.state()))["filters"], 0)


if __name__ == "__main__":
    unittest.main()
