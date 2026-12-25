"""Focused tests independent of the running server and the live marker."""
import tempfile
import unittest
from pathlib import Path

from train import FEATURES, encode, fit_registry, install, pd, predict

# isort: split
# Import after train bootstraps the isolated dependencies.
import run
from market import session


def sample(n=40):
    rows = []
    for i in range(n):
        win = i % 2 == 1
        rows.append({"id":str(i), "setup":"breakout", "side":"SHORT", "day":run.DAYS[i//10],
                     "outcome":"TP" if win else "SL", "net":144.86 if win else -160.14,
                     **dict.fromkeys(FEATURES, float(win))})
    return pd.DataFrame(rows)


class TrainingTests(unittest.TestCase):
    def test_model_is_independent_of_unrelated_signals(self):
        data = sample()
        one = fit_registry(data)
        more = pd.concat([data, data.assign(id="long"+data.id, side="LONG", atr=10.)], ignore_index=True)
        two = fit_registry(more)
        self.assertEqual(one["groups"]["breakout:SHORT"], two["groups"]["breakout:SHORT"])
        self.assertNotIn("coef", one["groups"]["breakout:LONG"])
        self.assertEqual(encode(one), encode(fit_registry(data)))

    def test_no_future_label_used_and_exit_purged(self):
        frame = sample().assign(day=run.DAYS[1], stamp=session(run.DAYS[1])[0] + 5000000000,
                                exit_stamp=session(run.DAYS[1])[1] - 1)
        frame.loc[0,"exit_stamp"] = session(run.DAYS[2])[0] + 1
        known = run.partition(frame, [run.DAYS[1]], run.DAYS[2])
        self.assertEqual(len(known),len(frame)-1)
        with self.assertRaises(ValueError):
            fit_registry(frame.assign(feature_last_tick=frame.stamp))

    def test_forecast_only_needs_decision_columns(self):
        data = sample()
        pack = fit_registry(data)
        future = data.assign(day=run.DAYS[-1])
        masked = future.drop(columns=["net","outcome"])
        pd.testing.assert_frame_equal(predict(pack, masked), predict(pack, future.assign(net=9e5, outcome="SL")))
        with self.assertRaises(ValueError):
            predict(pack, data)
        self.assertTrue(predict(pack, masked.assign(side="LONG")).p_tp.isna().all())

    def test_small_or_one_sided_history_cannot_filter(self):
        for frame in (sample(29),sample().assign(outcome="TP"),sample().assign(day="2026-12-14")):
            votes = predict(fit_registry(frame),frame.assign(day="2026-12-28"))
            self.assertTrue(votes.accepted.all() and votes.ev.isna().all())

    def test_publication_requires_nt_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            for args in [("pooled","nt"),("pair","tv")]:
                with self.assertRaises(ValueError):
                    install(fit_registry(sample(), *args), Path(tmp))
            state = install(fit_registry(sample()),Path(tmp))
            self.assertEqual((state["trained"],state["filters"]),(1,0))


if __name__ == "__main__":
    unittest.main()
