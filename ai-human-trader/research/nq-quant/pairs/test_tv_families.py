"""Local unit and saved-result checks for the supplemental TV comparison."""

import unittest

import tv_families as families
from tv_families import np, pd


class FamilyTests(unittest.TestCase):
    def test_threshold_ev_and_unseen_class(self):
        p = np.array([[.53, .47, 0], [.51, .49, 0], [.5, .5, 0]])
        decision, ev = families.gate(p, {"TP": 144.86, "SL": -160.14})
        self.assertEqual(decision.tolist(), [True, False, False])
        self.assertLess(ev[1], 0)
        decision, _ = families.gate(p, {"TP": 180.0, "SL": -100.0})
        self.assertEqual(decision.tolist(), [True, True, False])
        with self.assertRaises(ValueError):
            families.gate(np.array([[.52, .47, .01]]), {"TP": 150, "SL": -155})

    def test_inputs_cannot_read_outcomes_or_fill_missing(self):
        raw = pd.DataFrame([dict.fromkeys(families.INPUTS, 1)])
        a = families.predictors(raw.assign(outcome="TP", exit_price=1, failure=""))
        b = families.predictors(raw.assign(outcome="SL", exit_price=123, failure="exit_gap"))
        pd.testing.assert_frame_equal(a, b)
        self.assertEqual(set(a), {*families.INPUTS, "eff_band", "expanded"})
        with self.assertRaises(ValueError):
            families.predictors(raw.assign(atr=np.nan))

    def test_reliability_uses_rejects(self):
        frame = pd.DataFrame(dict(p_tp=[.1, .9], outcome=["SL", "TP"], executed=[False, True]))
        stats, bins = families.reliability(frame, "test", "diagnostic")
        self.assertAlmostEqual(stats["brier"], .01)
        self.assertAlmostEqual(stats["ece"], .1)
        self.assertEqual(sum(v["n"] for v in bins), 2)

    def test_forward_filter_unchanged_when_future_appended(self):
        rng = np.random.default_rng(413)
        data = pd.DataFrame(rng.normal(size=(100, 3)), columns=["efficiency", "rv", "atr"])
        data["day"] = "2025-02-04"
        state = families.models._StateModel(data[:60], ["efficiency", "rv", "atr"])
        np.testing.assert_array_equal(state.states(data[60:], True)[:10], state.states(data[60:70], True))

    @unittest.skipUnless((families.OUT / "summary.csv").exists() and
                         (families.OUT.parent / "tv/summary.csv").exists(), "Run both diagnostics first")
    def test_shared_ledger_identical_to_main_report(self):
        fields = ["split", "model", "candidates", "trades", "TP", "SL", "net", "max_dd"]
        original = pd.read_csv(families.OUT.parent / "tv/summary.csv")[fields]
        supplement = pd.read_csv(families.OUT / "summary.csv")[fields]
        expected = original[original.split.isin(["validation", "test"])]
        actual = supplement[supplement.model.isin(expected.model)]
        pd.testing.assert_frame_equal(actual.reset_index(drop=True), expected.reset_index(drop=True))


if __name__ == "__main__":
    unittest.main()
