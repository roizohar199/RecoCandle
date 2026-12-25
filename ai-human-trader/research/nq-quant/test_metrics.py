import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / ".deps"), str(HERE)]

import metrics as m  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

DAYS = ["2026-12-21", "2026-12-22", "2026-12-23"]


def example():
    # Skipping trade 1 frees a slot for trade 2. The latter displaces trade 3.
    cases = [
        # day  outcome    net      base  model  accepted
        (0, "SL", -158.1, True, False, False),
        (0, "TP", 146.9, False, True, True),
        (0, "TP", 146.9, True, False, True),
        (2, "TIMEOUT", -13.1, True, True, True),
        (2, "TP", 146.9, True, False, False),
    ]
    rows = []
    for name in ["Baseline", "Bayes", "Wilson"]:
        for i, (day, kind, net, base, filled, approved) in enumerate(cases):
            passing = name == "Baseline" or (name == "Bayes" and approved)
            executed = base if name == "Baseline" else (name == "Bayes" and filled)
            slip = 0 if kind == "TP" else 5
            probs = [np.nan] * 3 if name == "Baseline" else [0.55, 0.4, 0.05]
            rows.append(
                dict(
                    model=name,
                    id=str(i),
                    day=DAYS[day],
                    at=f"{DAYS[day]}T10:00:0{i}Z",
                    setup="test",
                    side="SHORT",
                    hour=5,
                    regime="trend",
                    volatility="low",
                    accepted=passing,
                    executed=executed,
                    outcome=kind,
                    gross=net + 3.1 + slip,
                    commission=3.1,
                    slippage=slip,
                    net=net,
                    p_tp=probs[0],
                    p_sl=probs[1],
                    p_timeout=probs[2],
                    ev=np.nan if name == "Baseline" else 9.0,
                    threshold=0.51,
                )
            )
    return pd.DataFrame(rows)


class TestMetrics(unittest.TestCase):
    def test_chronological_and_independent(self):
        df = example().iloc[::-1]
        data = m.summary(df, DAYS).set_index("model")
        base = data.loc["Baseline"]
        self.assertEqual((base.tp, base.sl, base.other), (2, 1, 1))
        self.assertAlmostEqual(base.win_rate, 2 / 3)
        self.assertEqual(base.trades, 4)
        self.assertEqual(base.loss_streak, 1)
        self.assertAlmostEqual(base.max_drawdown, 158.1)
        self.assertEqual((base.winning_days, base.losing_days, base.flat_days), (1, 1, 1))
        self.assertAlmostEqual(base.net, base.gross - base.costs)
        bayes = data.loc["Bayes"]
        self.assertEqual((bayes.accepted, bayes.rejected, bayes.blocked, bayes.trades), (3, 2, 1, 2))
        self.assertEqual((bayes.rejected_tp, bayes.rejected_sl), (1, 1))
        self.assertEqual((bayes.extra_trades, bayes.displaced, bayes.missed_tp), (1, 1, 2))
        self.assertEqual((bayes.retention, bayes.kept_fraction), (0.5, 0.25))
        self.assertAlmostEqual(bayes.improvement, 11.2)
        self.assertAlmostEqual(bayes.improvement, bayes.saved_loss - bayes.missed_profit + bayes.extra_net)
        self.assertTrue(np.isnan(data.loc["Wilson"].win_rate))
        self.assertEqual(data.loc["Wilson"].max_drawdown, 0)
        self.assertEqual(data.loc["Wilson"].loss_streak, 0)
        raw = m.summary(df, DAYS, flag="accepted").set_index("model")
        self.assertEqual(raw.loc["Baseline"].trades, 5)
        self.assertEqual(raw.loc["Bayes"].missed_tp, 1)
        self.assertAlmostEqual(raw.loc["Bayes"].extra_net, 0.0)

    def test_reconciliation(self):
        data = example()
        with self.assertRaises(ValueError):
            m._check(data.iloc[:-1], DAYS)
        data.loc[0, "gross"] += 1
        with self.assertRaises(ValueError):
            m._check(data, DAYS)
        data.loc[0, "net"] += 1
        with self.assertRaises(ValueError):
            m._check(data, DAYS)

    def test_inference_and_calibration(self):
        self.assertEqual(m._paired_p(np.array([0, 2, 2, 2])), (0.25, "exact"))
        np.testing.assert_allclose(m._holm([0.05, 0.01, 0.8]), [0.1, 0.03, 0.8])
        self.assertAlmostEqual(m.wilson(5, 10)[0], 0.23659, places=4)
        data = example()
        scores, bins = m.calibration(data)
        self.assertEqual(set(scores.model), {"Bayes", "Wilson"})
        self.assertAlmostEqual(scores.iloc[0].brier, (3 * 0.45**2 + 2 * 0.55**2) / 5)
        self.assertEqual(bins["count"].sum(), 10)
        self.assertEqual(bins.tp.sum(), 6)
        self.assertEqual(bins.days_with_signals.tolist(), [2, 2])
        self.assertTrue((bins.day_low <= bins.actual_rate).all())
        self.assertTrue((bins.day_high >= bins.actual_rate).all())
        self.assertAlmostEqual(scores.iloc[0].ece, 0.05)
        data.loc[8, "p_tp"] = 0.66
        with self.assertRaises(ValueError):
            m.calibration(data)

    def test_permuted_days_keep_intraday_path(self):
        g = example().query("model == 'Baseline'")
        dd, _ = m._permutation_dd(g, DAYS, "executed", np.array([[0, 1, 2]]))
        self.assertAlmostEqual(dd, 158.1)

    def test_evaluate(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            data = example()
            result = m.evaluate(data, DAYS, root)
            self.assertEqual(result.shape[0], 3)
            daily = pd.read_csv(root / "daily.csv")
            self.assertEqual(len(daily), 9)
            self.assertEqual(daily.loc[daily.day == DAYS[1], "net"].sum(), 0.0)
            stat = pd.read_csv(root / "significance.csv")
            self.assertFalse(stat.positive_evidence.any())
            self.assertAlmostEqual(stat.loc[stat.model == "Bayes", "improvement"].iat[0], 11.2)
            rerun = m._inference(data, daily, DAYS, "executed")
            np.testing.assert_allclose(rerun.probability_better, stat.probability_better)
            for filename in [
                "comparison.csv",
                "independent.csv",
                "breakdowns.csv",
                "calibration.csv",
                "equity.png",
                "drawdown.png",
                "reliability.png",
            ]:
                self.assertTrue((root / filename).stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
