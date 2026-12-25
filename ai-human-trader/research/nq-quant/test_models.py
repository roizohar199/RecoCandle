"""Offline tests use synthetic classifications rather than live data."""

from io import BytesIO
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / ".deps"), str(HERE)]
import joblib
import numpy as np
import pandas as pd

from models import Bayes, CLASSES, Regime, Wilson, _StateModel, fit_models


FEATURES = ["ret_1m", "atr", "rv", "always_missing"]


def fixture():
    rng = np.random.default_rng(421)
    n = 240
    changes = rng.normal(size=n)
    outcome = np.where(changes + rng.normal(size=n) > 0, "TP", "SL")
    outcome = np.where(np.arange(n) % 21 == 0, "TIMEOUT", outcome)
    frame = pd.DataFrame(
        dict(
            setup=np.where(np.arange(n) % 3, "trend", "fade"),
            side=np.where(np.arange(n) % 2, "LONG", "SHORT"),
            day=np.repeat(["01", "02", "03", "04", "05", "06"], 40),
            hour=np.arange(n) % 24,
            volatility=np.where(np.abs(changes) > 0.7, "high", "low"),
            regime=np.where(changes > 0.7, "trend", "range"),
            ret_1m=changes,
            atr=rng.uniform(0, 10, n),
            rv=rng.uniform(0, 0.1, n),
            always_missing=np.nan,
            outcome=outcome,
            net=np.where(outcome == "TP", 145.0, -160.0),
        )
    )
    frame.loc[::5, "atr"] = np.nan
    return frame.iloc[:120], frame.iloc[120:160], frame.iloc[160:200], frame.iloc[200:]


class TestModels(unittest.TestCase):
    def test_wilson_legacy_conditions(self):
        train = fixture()[0].copy()
        train["setup"], train["side"] = "x", "LONG"
        train["outcome"], train["net"] = "TP", 1.0
        self.assertFalse(Wilson(train.iloc[:49]).eligible(train[:1])[0])
        model = Wilson(train.iloc[:50])
        self.assertTrue(model.eligible(train[:1])[0])
        self.assertAlmostEqual(model.predict(train[:1])[0, 0], 50 / (50 + 1.6448536269514722**2))
        self.assertFalse(model.eligible(train[:1].assign(side="SHORT"))[0])
        train.loc[50, ["outcome", "net"]] = ["TIMEOUT", -100]
        model = Wilson(train[:51])
        self.assertFalse(model.eligible(train[:1])[0])
        self.assertAlmostEqual(model.predict(train[:1])[0, 2], 1 / 51)
        train.loc[:24, "outcome"] = "SL"
        self.assertFalse(Wilson(train.iloc[:50]).eligible(train[:1])[0])

    def test_posterior_shrinks_sparse_cells(self):
        train, _, _, test = fixture()
        model = Bayes(train)
        unseen = test.assign(setup="new")
        np.testing.assert_allclose(model.predict(unseen).sum(1), 1.0)
        self.assertAlmostEqual(model._parameters(unseen).sum(axis=1).max(), 17.5)
        lo, hi = model.interval(test).T
        p = model.predict(test)[:, 0]
        self.assertTrue(np.all((lo < p) & (p < hi)))

    def test_hmm_prefix_and_day_boundary(self):
        train, _, val, test = fixture()
        model = Regime(train, "HMM", _StateModel(train, FEATURES[:-1]))
        np.testing.assert_allclose(model.predict(test)[:8], model.predict(test.iloc[:8]))
        np.testing.assert_allclose(model.predict(test), model.predict(pd.concat([val, test]))[-len(test) :])

    def test_probabilities_reproducibility_and_serialization(self):
        train, cal, val, test = fixture()
        first = fit_models(train, cal, val, FEATURES)
        second = fit_models(train, cal, val, FEATURES)
        self.assertEqual(
            set(first), {"Wilson", "Bayes", "Regime", "Logistic", "XGBoost", "LightGBM", "Ensemble"}
        )
        self.assertEqual(
            set(first["Regime"].metadata["validation_log_loss"]), {"volatility", "regime", "GMM", "HMM"}
        )
        self.assertEqual(set(first["Logistic"].metadata["regularization_trials"]), {"L1", "L2"})
        self.assertAlmostEqual(sum(first["Ensemble"].metadata["weights"].values()), 1.0)
        path = BytesIO()
        joblib.dump(first, path)
        path.seek(0)
        loaded = joblib.load(path)
        blind = test.drop(columns=["outcome", "net"]).assign(setup="new")
        for name, model in first.items():
            with self.subTest(estimator=name):
                json.dumps(model.metadata, allow_nan=False)
                p = model.predict(blind)
                self.assertEqual(p.shape, (len(test), len(CLASSES)))
                np.testing.assert_allclose(p.sum(axis=1), 1.0)
                self.assertTrue(np.all(p >= 0))
                np.testing.assert_allclose(p, second[name].predict(blind))
                np.testing.assert_allclose(p, loaded[name].predict(blind))
                np.testing.assert_allclose(p[:10], model.predict(blind[:10]))

    def test_absent_timeout_and_leak_guard(self):
        train, cal, val, test = fixture()
        with self.assertRaises(ValueError):
            fit_models(train, cal, val, [*FEATURES, "net"])
        train = train[train.outcome != "TIMEOUT"]
        fitted = fit_models(train, cal, val, FEATURES)
        for name, model in fitted.items():
            with self.subTest(estimator=name):
                self.assertEqual(model.metadata["unsupported"], ["TIMEOUT"])
                np.testing.assert_allclose(model.predict(test)[:, 2], 0.0)

    def test_validation_extremes_do_not_change_training_transform(self):
        train, cal, val, _ = fixture()
        fit = fit_models(train, cal.assign(ret_1m=1e9), val.assign(ret_1m=-1e9), FEATURES)
        trained = fit["Logistic"].transform.named_transformers_["numeric"]
        self.assertAlmostEqual(trained.steps[-1][1].mean_[0], train["ret_1m"].mean())


if __name__ == "__main__":
    unittest.main()
