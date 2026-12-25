"""Frozen offline NQ filters. No order, account or data acquisition code.

fit_models(TRAIN, CAL, VAL, features) takes chronological decision frames.
Labels are used in TRAIN for estimation, CAL for calibration and early stopping,
VAL for selection and blending. The caller purges outcomes and enforces embargo.
No predictor reads outcomes at inference. Pass all signal rows of each day in
time order for the HMM, which resets its *filtered* state at each day boundary.
"""

from __future__ import annotations

from collections import defaultdict
from inspect import signature
from math import sqrt

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import softmax
from scipy.stats import beta
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.mixture import GaussianMixture
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from threadpoolctl import threadpool_limits


CLASSES = ("TP", "SL", "TIMEOUT")
SEED = 421
STRENGTH = 16.0
CATEGORIES = ["setup", "side"]
REGIME_FEATURES = [
    "ret_1m",
    "ret_5m",
    "slope",
    "efficiency",
    "atr",
    "rv",
    "vol_ratio",
    "ret_15s",
    "accel",
    "vwap_dist",
]


def _labels(frame):
    return np.array([CLASSES.index(s) for s in frame["outcome"]], dtype=int)


def _support(y):
    counts = np.bincount(y, minlength=3)
    return {
        "classes": list(CLASSES),
        "train_counts": dict(zip(CLASSES, counts.tolist())),
        "unsupported": [k for k, n in zip(CLASSES, counts) if n == 0],
        "seed": SEED,
        "importance": {},
    }


def _loss(frame, p):
    if not len(frame):
        raise ValueError("Expected non-empty chronological validation")
    return float(-np.log(np.maximum(p[np.arange(len(p)), _labels(frame)], 1e-12)).mean())


def _categories(frame, cols):
    return frame[cols].astype("string").fillna("<missing>").itertuples(index=False, name=None)


class Wilson:
    """Frozen version of nq_tp_sl_filter.py per setup and side.

    The threshold uses the conditional lower bound among TP/SL. The score for
    the three-outcome comparison discounts that bound by the resolved fraction.
    Unseen cells have no supporting observations and always fail the gate.
    """

    def __init__(self, train):
        counts = defaultdict(lambda: [0, 0, 0, 0.0])
        y = _labels(train)
        for key, label, pnl in zip(_categories(train, CATEGORIES), y, train["net"]):
            counts[key][label] += 1
            counts[key][3] += float(pnl)
        self.table = {}
        rows = []
        for key, (tp, sl, timeout, pnl) in counts.items():
            n = tp + sl
            lower = 0.0
            if n:
                p, z = tp / n, 1.6448536269514722
                margin = z * sqrt(p * (1 - p) / n + z**2 / (4 * n**2))
                lower = (p + z**2 / (2 * n) - margin) / (1 + z**2 / n)
            allowed = n >= 50 and lower > 0.5 and pnl > 0
            q = timeout / (n + timeout)
            self.table[key] = ((1 - q) * lower, (1 - q) * (1 - lower), q, allowed)
            rows.append(
                dict(
                    setup=key[0],
                    side=key[1],
                    tp=tp,
                    sl=sl,
                    timeout=timeout,
                    lower=lower,
                    net=pnl,
                    allowed=allowed,
                )
            )
        self.metadata = {
            **_support(y),
            "groups": rows,
            "minimum_tp_sl": 50,
            "lower_above": 0.5,
            "one_sided": 0.95,
            "net_above": 0,
            "frozen": "TRAIN",
            "score": "lower_bound * P(TP or SL)",
        }
        # No evidence of a lower bound for an unseen cell. Its lower bound
        # remains zero. Reserve the pooled timeout rate for scoring only.
        q = float(np.mean(y == 2))
        self.unseen = (0.0, 1.0 - q, q, False)

    def _read(self, df):
        return np.array([self.table.get(k, self.unseen) for k in _categories(df, CATEGORIES)], float).reshape(
            -1, 4
        )

    def predict(self, df):
        return self._read(df)[:, :3]

    def eligible(self, df):
        return self._read(df)[:, 3].astype(bool)


class _Posterior:
    """Dirichlet posterior with sibling data contributing capped prior mass.

    At each level, borrow at most STRENGTH counts from all siblings combined.
    Each training row informs only one level along a path. The prior is not
    estimated using the same cell's outcomes twice. Credible intervals are
    conditional on the fitted empirical prior, not a frequentist CI by day.
    """

    def __init__(self, keys, y):
        counts = defaultdict(lambda: np.zeros(3))
        for key, label in zip(keys, y):
            for i in range(len(key) + 1):
                counts[key[:i]][label] += 1
        self.counts = dict(counts)
        self.prior = 0.5 * (self.counts[()] > 0)

    def parameters(self, keys):
        def one(key):
            a = self.prior.copy()
            remaining = self.counts[()]
            for i in range(1, len(key) + 1):
                cell = self.counts.get(key[:i], np.zeros(3))
                siblings = remaining - cell
                # Re-cap the whole borrowed mass. More specific siblings can
                # outweigh a coarse prior but cannot add unbounded precision.
                borrowed = a - self.prior + siblings
                a = self.prior + borrowed * STRENGTH / max(STRENGTH, borrowed.sum())
                remaining = cell
            return a + remaining

        return np.array([one(k) for k in keys]).reshape(-1, 3)


class Bayes:
    fields = ["setup", "side", "hour", "regime", "volatility"]

    def __init__(self, train):
        y = _labels(train)
        self.posterior = _Posterior(_categories(train, self.fields), y)
        self.metadata = {
            **_support(y),
            "hierarchy": self.fields,
            "sibling_cap": STRENGTH,
            "prior_per_observed_class": 0.5,
            "interval": "conditional 95% Beta marginal for P(TP)",
        }

    def _parameters(self, df):
        return self.posterior.parameters(_categories(df, self.fields))

    def predict(self, df):
        a = self._parameters(df)
        return a / a.sum(axis=1, keepdims=True)

    def interval(self, df):
        a = self._parameters(df)
        b = a[:, 1:].sum(axis=1)
        lo_hi = beta.ppf([0.025, 0.975], a[:, :1], b[:, None])
        return np.where(b[:, None] == 0, 1.0, np.where(a[:, :1] == 0, 0.0, lo_hi))


def _select(candidates, val):
    """Prefer the first (simpler) candidate within 0.005 nats of best."""
    scores = {k: _loss(val, v.predict(val)) for k, v in candidates.items()}
    key = next(k for k, s in scores.items() if s <= min(scores.values()) + 0.005)
    best = candidates[key]
    best.metadata.update(selected=key, validation_log_loss=scores, simplicity_margin=0.005)
    return best


def _numeric(df, cols):
    return df[cols].astype(float).replace([np.inf, -np.inf], np.nan)


def _input(df, features):
    data = _numeric(df, features)
    for col in CATEGORIES:
        data[col] = df[col].astype("string").fillna("<missing>").astype(object)
    return data


def _calibrated(p, temperature):
    # Absent training classes must not acquire probability through scaling.
    return softmax(np.log(np.maximum(np.asarray(p, dtype=float), 1e-15)) / temperature, axis=1)


class _Classifier:
    def __init__(self, train, cal, features, name):
        self.name = name
        self.features = list(features)
        y = _labels(train)
        self.active, target = np.unique(y, return_inverse=True)
        self.metadata = {
            **_support(y),
            "estimator": name,
            "features": self.features,
            "categorical": CATEGORIES,
            "n_calibration": len(cal),
        }
        self.transform = ColumnTransformer(
            [
                (
                    "numeric",
                    make_pipeline(
                        SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True),
                        StandardScaler(),
                    ),
                    self.features,
                ),
                ("categorical", OneHotEncoder(handle_unknown="ignore", sparse_output=False), CATEGORIES),
            ],
            verbose_feature_names_out=False,
        )
        xt = np.clip(self.transform.fit_transform(_input(train, self.features)), -6.0, 6.0)
        names = list(self.transform.get_feature_names_out())
        self.temperature = 1.0
        self.metadata["preprocess"] = "TRAIN median + missing flags, standardize, clip +/-6, one-hot"
        if len(self.active) < 2:
            self.metadata["fallback"] = "single observed training class"
            return
        cy = _labels(cal)
        mask = np.isin(cy, self.active)
        yc = np.searchsorted(self.active, cy[mask])
        xc = self._x(cal)[mask] if len(cal) else xt[:0]
        self.metadata["n_supported_calibration"] = len(yc)
        if name in ("L1", "L2"):
            params = dict(
                solver="saga" if name == "L1" else "lbfgs", random_state=SEED, tol=1e-4, max_iter=2500
            )
            if "alpha" in signature(LogisticRegression).parameters:
                params.update(alpha=10.0, l1_ratio=float(name == "L1"))
            elif "deprecated" in str(signature(LogisticRegression).parameters["penalty"]):
                params.update(C=0.1, l1_ratio=float(name == "L1"))
            else:
                params.update(C=0.1, penalty=name.lower())
            self.estimator = LogisticRegression(**params).fit(xt, target)
            coef = self.estimator.coef_
            intercept = self.estimator.intercept_
            if len(coef) == 1:
                # Symmetric logits have the same probabilities as [0, z].
                coef = np.vstack([-coef / 2, coef / 2])
                intercept = np.r_[-intercept / 2, intercept / 2]
            self.metadata["importance"] = dict(zip(names, np.abs(coef).mean(axis=0).tolist()))
            self.metadata["signed_coefficients"] = {
                CLASSES[c]: dict(zip(["intercept", *names], [float(b), *row.tolist()]))
                for c, b, row in zip(self.active, intercept, coef)
            }
            self.metadata["params"] = params
        else:
            self._trees(xt, target, xc, yc, names)
        if len(yc) >= 12 and len(np.unique(yc)) > 1:
            raw = self._raw(xc)

            def score(temp):
                hit = _calibrated(raw, temp)[np.arange(len(yc)), yc]
                # Two nats of shrinkage per unit squared log-temperature.
                return -np.log(np.maximum(hit, 1e-15)).sum() + 2 * np.log(temp) ** 2

            self.temperature = float(minimize_scalar(score, method="bounded", bounds=(0.5, 4.0)).x)
        else:
            self.metadata["calibration_skipped"] = "fewer than 12 supported rows or <2 classes"
        self.metadata["temperature"] = self.temperature

    def _x(self, df):
        return np.clip(self.transform.transform(_input(df, self.features)), -6.0, 6.0)

    def _trees(self, xt, y, xc, yc, names):
        multi = len(self.active) > 2
        patience = 10 if len(yc) else None
        rounds = 120 if patience else 12
        if self.name == "XGBoost":
            import xgboost as xgb

            params = dict(
                objective="multi:softprob" if multi else "binary:logistic",
                eval_metric="mlogloss" if multi else "logloss",
                max_depth=3,
                eta=0.05,
                min_child_weight=5.0,
                reg_alpha=1.0,
                reg_lambda=8.0,
                tree_method="hist",
                seed=SEED,
                nthread=1,
            )
            if multi:
                params.update(num_class=len(self.active))
            watch = [(xgb.DMatrix(xc, label=yc, nthread=1), "cal")] if patience else []
            self.estimator = xgb.train(
                params,
                xgb.DMatrix(xt, label=y, nthread=1),
                num_boost_round=rounds,
                evals=watch,
                verbose_eval=False,
                early_stopping_rounds=patience,
            )
            if patience:
                self.estimator = self.estimator[: self.estimator.best_iteration + 1]
            self.metadata["rounds"] = self.estimator.num_boosted_rounds()
            scores = self.estimator.get_score(importance_type="total_gain")
            gain = np.array([scores.get(f"f{i}", 0.0) for i in range(len(names))], dtype=float)
        else:
            import lightgbm as lgb

            params = dict(
                objective="multiclass" if multi else "binary",
                metric="multi_logloss" if multi else "binary_logloss",
                max_depth=3,
                num_leaves=7,
                min_data_in_leaf=15,
                learning_rate=0.05,
                lambda_l1=1.0,
                lambda_l2=8.0,
                seed=SEED,
                deterministic=True,
                force_col_wise=True,
                num_threads=1,
                verbosity=-1,
            )
            if multi:
                params.update(num_class=len(self.active))
            trn = lgb.Dataset(xt, label=y)
            watch = [trn.create_valid(xc, label=yc)] if patience else None
            callbacks = [lgb.early_stopping(patience, verbose=False)] if patience else []
            self.estimator = lgb.train(
                params, trn, num_boost_round=rounds, valid_sets=watch, callbacks=callbacks
            )
            self.metadata["rounds"] = self.estimator.current_iteration()
            gain = self.estimator.feature_importance(importance_type="gain")
        self.metadata.update(params=params, max_rounds=rounds, patience=patience)
        self.metadata["importance"] = dict(zip(names, (gain / max(1e-15, gain.sum())).tolist()))

    def _raw(self, x):
        if self.name == "XGBoost":
            p = self.estimator.inplace_predict(x)
        elif self.name == "LightGBM":
            p = self.estimator.predict(x, num_threads=1)
        else:
            p = self.estimator.predict_proba(x)
        if p.ndim == 1:
            p = np.column_stack((1.0 - p, p))
        return p

    def predict(self, df):
        p = np.zeros((len(df), 3))
        if len(df):
            p[:, self.active] = (
                1.0 if len(self.active) == 1 else _calibrated(self._raw(self._x(df)), self.temperature)
            )
        return p


def fit_logistic(train, cal, val, features):
    """Select sparse L1 or ridge L2 using validation log-loss only."""
    with threadpool_limits(limits=1):
        candidates = {k: _Classifier(train, cal, features, k) for k in ("L2", "L1")}
        chosen = _select(candidates, val)
        chosen.metadata["regularization_trials"] = {
            k: {field: v.metadata.get(field) for field in ("params", "temperature", "signed_coefficients")}
            for k, v in candidates.items()
        }
        return chosen


class _StateModel:
    """GMM fit on TRAIN only. For HMM use the Gaussian components as emissions.

    A transition is estimated per consecutive observed signal in the same session
    by soft transition counts with a uniform pseudocount. Never run Viterbi or
    forward-backward smoothing on a holdout session.
    """

    def __init__(self, train, fields):
        self.fields = fields
        self.transform = make_pipeline(
            SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler()
        )
        x = np.clip(self.transform.fit_transform(_numeric(train, fields)), -6.0, 6.0)
        self.gmm = GaussianMixture(
            n_components=3, covariance_type="diag", reg_covar=0.1, n_init=2, random_state=SEED
        ).fit(x)
        probs = self.gmm.predict_proba(x)
        days = train.day.to_numpy()
        valid = days[1:] == days[:-1]
        transitions = 1.0 + probs[:-1][valid].T @ probs[1:][valid]
        self.trans = transitions / transitions.sum(1, keepdims=True)

    def states(self, df, hmm):
        x = np.clip(self.transform.transform(_numeric(df, self.fields)), -6.0, 6.0)
        probs = self.gmm.predict_proba(x)
        if hmm:
            days = df.day.to_numpy()
            for i in range(1, len(probs)):
                if days[i] == days[i - 1]:
                    # Divide out mixture prior to recover emission likelihood
                    # up to proportionality. Then apply the causal state prior.
                    probs[i] *= (probs[i - 1] @ self.trans) / self.gmm.weights_
                    probs[i] /= probs[i].sum()
        return np.argmax(probs, axis=1)


class Regime:
    def __init__(self, train, name, state=None):
        self.state, self.name = state, name
        y = _labels(train)
        self.posterior = _Posterior(self._keys(train), y)
        self.metadata = {**_support(y), "method": name, "sibling_cap": STRENGTH}
        if state:
            self.metadata.update(
                features=state.fields,
                components=3,
                covariance="diag",
                reg_covar=0.1,
                n_init=2,
                transition=state.trans.tolist() if name == "HMM" else None,
            )

    def _keys(self, df):
        if self.state is not None:
            return [(int(k),) for k in self.state.states(df, self.name == "HMM")]
        return _categories(df, [self.name])

    def predict(self, df):
        if not len(df):
            return np.empty((0, 3))
        a = self.posterior.parameters(self._keys(df))
        return a / a.sum(axis=1, keepdims=True)


def fit_regime(train, val, features):
    candidates = {name: Regime(train, name) for name in ("regime", "volatility")}
    fields = [k for k in REGIME_FEATURES if k in features and train[k].nunique() > 1]
    if len(train) >= 30 and fields and len(train[fields].drop_duplicates()) >= 3:
        state = _StateModel(train, fields)
        candidates.update({k: Regime(train, k, state) for k in ("GMM", "HMM")})
    return _select(candidates, val)


class Ensemble:
    def __init__(self, candidates, val):
        scores = {name: _loss(val, member.predict(val)) for name, member in candidates.items()}
        # Place simpler models first within a 0.005-nat tolerance. Pool the best
        # three with softmax weights based on mean validation log-loss.
        pool = list(candidates)
        rank = []
        while pool:
            floor = min(scores[k] for k in pool)
            pick = next(k for k in pool if scores[k] <= floor + 0.005)
            rank.append(pick)
            pool.remove(pick)
        self.members = {k: candidates[k] for k in rank[:3]}
        self.weights = softmax(-10.0 * np.array([scores[k] for k in self.members]))
        self.metadata = {
            **_support_from(candidates["Bayes"]),
            "validation_log_loss": scores,
            "weights": dict(zip(self.members, self.weights.tolist())),
            "weight_rule": "top 3, softmax(-10 * validation log loss)",
        }

    def predict(self, df):
        return sum(w * model.predict(df) for w, model in zip(self.weights, self.members.values()))


def _support_from(model):
    return {k: model.metadata[k] for k in ("classes", "seed", "unsupported", "train_counts", "importance")}


def fit_models(train, cal, val, features):
    if not len(train) or not len(val):
        raise ValueError("Empty training or validation set")
    if set(features) & {"net", "outcome", "exit_price", "exit_at", "pnl", "gross", "entry_price"}:
        raise ValueError("Execution data cannot be predictors")
    with threadpool_limits(limits=1):
        models = {
            "Wilson": Wilson(train),
            "Logistic": fit_logistic(train, cal, val, features),
            "Bayes": Bayes(train),
            "XGBoost": _Classifier(train, cal, features, "XGBoost"),
            "LightGBM": _Classifier(train, cal, features, "LightGBM"),
            "Regime": fit_regime(train, val, features),
        }
        models["Ensemble"] = Ensemble(
            {k: models[k] for k in ("Bayes", "Regime", "Logistic", "LightGBM", "XGBoost")}, val
        )
        return models
