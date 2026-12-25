"""Offline signal -> probability -> net EV -> gate -> simulated risk checks.

The public scoring interface sees only an explicit list of pre-decision features.
No order transport, trading account, broker SDK, scheduler or model API.
"""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from market import C, S, FEATURES, session
from models import CLASSES, fit_models, fit_logistic

INPUT = [
    "id",
    "at",
    "day",
    "stamp",
    "setup",
    "side",
    "hour",
    "regime",
    "volatility",
    "feature_last_tick",
    *FEATURES,
]
NAMES = ["Baseline", "Wilson", "Logistic", "Bayes", "XGBoost", "LightGBM", "Regime", "Ensemble"]


def clean(frame):
    if not (frame.feature_last_tick < frame.stamp).all():
        raise ValueError("Feature from or after decision")
    if frame.id.duplicated().any() or not frame.stamp.is_monotonic_increasing:
        raise ValueError("Invalid event ordering")
    if not frame.side.isin(["LONG", "SHORT"]).all():
        raise ValueError("Invalid direction")
    return frame[INPUT].copy()


def partition(frame, days, next_day=None):
    # Purge by label availability as well as signal timestamp. Time-based embargo
    # at the beginning of each block and before the next partition's boundary.
    lag = C["purge_and_embargo_seconds"] * S
    left = session(days[0])[0] + lag
    right = min(session(days[-1])[1], session(next_day)[0] - lag if next_day else float("inf"))
    part = frame.loc[
        frame.day.isin(days)
        & (frame.stamp >= left)
        & (frame.exit_stamp < right)
        & frame.outcome.isin(CLASSES)
    ].copy()
    return part.reset_index(drop=True)


def block(f, reserve_missing=False):
    """Dispatcher, one position including pending entry and one signal-minute at most.

    A future result is consumed only when the simulated clock has reached the exit.
    'reserve_missing' is a conservative sensitivity keeping the unknown slot occupied.
    """
    busy = -1
    last_minute = -1
    streak = {}
    pending = None
    reason = []
    executed = []
    for row in f.itertuples(index=False):
        if pending is not None and row.stamp > busy:
            side, kind = pending
            streak[side] = (streak.get(side, (0, 0))[0] + 1 if kind == "SL" else 0, busy)
            pending = None
        n, stop = streak.get(row.side, (0, -1))
        why = ""
        if not row.accepted:
            why = row.reject
        elif row.stamp <= busy:
            why = "position_open_or_pending"
        elif row.snapshot // (60 * S) <= last_minute:
            why = "same_minute"
        elif row.setup != "absorption" and n >= 2 and row.stamp - stop <= 60 * S and row.event <= stop:
            why = "same_side_stop"
        elif pd.isna(row.outcome) or row.outcome not in CLASSES:
            why = "unresolved_" + str(row.failure)
            if reserve_missing and row.failure != "late_fill":
                busy = session(row.day)[1]
        else:
            if not (row.stamp < row.fill_stamp <= row.exit_stamp < session(row.day)[1]):
                raise ValueError("Out-of-order or cross-session trade")
            last_minute = int(row.snapshot) // (60 * S)
            busy = int(row.exit_stamp)
            pending = (row.side, row.outcome) if row.setup != "absorption" else None
        reason.append(why)
        executed.append(not why)
    return f.assign(executed=executed, skip=reason)


@dataclass
class Engine:
    filters: dict
    payoffs: dict
    thresholds: dict
    version: str
    enabled: bool = False

    def predict(self, frame, name):
        src = clean(frame)
        if name == "Baseline":
            return src.assign(
                model=name,
                p_tp=np.nan,
                p_sl=np.nan,
                p_timeout=np.nan,
                ev=np.nan,
                uncertainty=np.nan,
                ci_low=np.nan,
                ci_high=np.nan,
                eligible=True,
            )
        pred = self.filters[name]
        p = pred.predict(src)
        if not (np.isfinite(p).all() and np.allclose(p.sum(1), 1) and (p >= 0).all()):
            raise ValueError("Probability mass")
        lo, hi = pred.interval(src).T if name == "Bayes" else (np.nan, np.nan)
        eligible = pred.eligible(src) if name == "Wilson" else True
        entropy = -(p * np.log(np.maximum(p, 1e-15))).sum(1) / np.log(3)
        return src.assign(
            model=name,
            p_tp=p[:, 0],
            p_sl=p[:, 1],
            p_timeout=p[:, 2],
            ev=p @ np.array([self.payoffs[k] for k in CLASSES]),
            uncertainty=entropy,
            ci_low=lo,
            ci_high=hi,
            eligible=eligible,
        )

    def decide(self, pred, cut=None):
        name = pred.model.iloc[0]
        if name == "Baseline":
            reason = np.full(len(pred), "")
        elif name == "Wilson":
            reason = np.where(pred.eligible, "", "wilson_n_or_bound_or_net")
        else:
            if cut is None:
                cut = self.thresholds[name]
            reason = np.select(
                [pred.p_tp < cut, pred.ev <= 0], ["probability_below_cut", "nonpositive_ev"], default=""
            )
        return pred.assign(
            threshold=np.nan if cut is None else cut,
            accepted=reason == "",
            reject=reason,
            version=self.version,
        )

    def score(self, frame, model, *, offline=False):
        """Fail closed outside the isolated replay. Supply a chronological prefix for HMM."""
        if not offline or self.enabled:
            raise RuntimeError("Only offline replay supported")
        return self.decide(self.predict(frame, model))


def attach(scores, labels, reserve_missing=False):
    # Join paths only AFTER the model decision. The join is never a feature.
    fields = [
        "id",
        "snapshot",
        "send",
        "event",
        "entry_price",
        "exit_price",
        "stop",
        "target",
        "fill_stamp",
        "exit_stamp",
        "outcome",
        "slippage",
        "commission",
        "gross",
        "net",
        "failure",
    ]
    joined = scores.merge(labels[fields], on="id", how="inner", sort=False, validate="1:1")
    return block(joined, reserve_missing)


def tune(engine, name, validation):
    pred = engine.predict(validation, name)
    base = attach(engine.score(validation, "Baseline", offline=True), validation)
    min_trades = max(C["minimum"], np.ceil(base.executed.sum() * C["retention"]))
    grid = []
    for cut in C["thresholds"]:
        f = attach(engine.decide(pred, cut), validation)
        x = f.loc[f.executed]
        grid.append(
            dict(
                model=name,
                threshold=cut,
                trades=len(x),
                tp=int((x.outcome == "TP").sum()),
                sl=int((x.outcome == "SL").sum()),
                net=round(float(x.net.sum()), 2),
                eligible=bool(len(x) >= min_trades),
                minimum=int(min_trades),
                retention=len(x) / max(1, int(base.executed.sum())),
            )
        )
    ok = [r for r in grid if r["eligible"]]
    winner = max(ok, key=lambda g: (g["net"], -g["threshold"])) if ok else grid[0]
    engine.thresholds[name] = winner["threshold"]
    for r in grid:
        r.update(selected=r == winner, diagnostic_only=not bool(ok))
    return grid


def fit(train, cal, val, version):
    for a, b in ((train, cal), (cal, val)):
        if a.exit_stamp.max() + C["purge_and_embargo_seconds"] * S >= b.stamp.min():
            raise ValueError("Labels cross the embargo")
    for df in (train, cal, val):
        clean(df)
    predictors = fit_models(train, cal, val, FEATURES)
    payoff = {
        k: float(train.loc[train.outcome == k, "net"].mean()) if (train.outcome == k).any() else 0.0
        for k in CLASSES
    }
    engine = Engine(predictors, payoff, {}, version)
    grid = []
    for name in NAMES[2:]:
        grid.extend(tune(engine, name, val))
    return engine, grid


def score_all(engine, src, paths, reserve=False):
    return pd.concat(
        [attach(engine.score(src, name, offline=True), paths, reserve) for name in NAMES], ignore_index=True
    )


def ablate(train, cal, val, engine, fold):
    # Diagnostic only: variable groups fixed in advance. No group removed from test model.
    rows = []
    for removed, cols in {"none": [], **C["feature_groups"]}.items():
        features = [k for k in FEATURES if k not in cols]
        obj = fit_logistic(train, cal, val, features) if cols else engine.filters["Logistic"]
        alt = Engine({"Logistic": obj}, engine.payoffs, engine.thresholds.copy(), engine.version)
        scored = alt.score(val, "Logistic", offline=True)
        p = scored[["p_tp", "p_sl", "p_timeout"]].to_numpy()
        prob = p[np.arange(len(p)), [CLASSES.index(i) for i in val.outcome]]
        f = attach(scored, val)
        x = f.loc[f.executed]
        rows.append(
            dict(
                period=fold,
                removed=removed,
                model=obj.metadata["selected"],
                loss=float(-np.log(np.maximum(prob, 1e-12)).mean()),
                brier=float(((p[:, 0] - (val.outcome == "TP").to_numpy()) ** 2).mean()),
                validation_n=len(f),
                trades=len(x),
                net=round(float(x.net.sum()), 2),
                threshold=alt.thresholds["Logistic"],
            )
        )
    for row in rows:
        row.update(
            loss_increase=row["loss"] - rows[0]["loss"], net_benefit=round(rows[0]["net"] - row["net"], 2)
        )
    return rows
