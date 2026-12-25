"""Fit once on TRAIN. Select the expected-value cutoff on VALIDATION only."""
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import importlib.util
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / ".deps"))
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from execution import metrics, simulate
from signals import iso

NUMERIC = ["delta", "atr14", "depth_ticks", "elapsed_s", "session_hour", "spread_ticks", "distance_ticks"]
FEATURES = ["side", *NUMERIC]
THRESHOLDS = (-20, 0, 10, 20)
OUTCOMES = ("TP", "SL", "TIMEOUT")


def features(rows):
    return pd.DataFrame([{k: r.get(k) for k in FEATURES} for r in rows], columns=FEATURES)


def fit(rows):
    labels = [r["outcome"] for r in rows]
    if set(labels) != set(OUTCOMES):
        raise ValueError(f"Missing training class: {set(OUTCOMES) - set(labels)}")
    preprocess = ColumnTransformer([
        ("numbers", Pipeline([("missing", SimpleImputer(strategy="median")), ("scale", StandardScaler())]), NUMERIC),
        ("side", Pipeline([("missing", SimpleImputer(strategy="most_frequent")),
                           ("encode", OneHotEncoder(handle_unknown="ignore"))]), ["side"]),
    ])
    model = Pipeline([("features", preprocess), ("classifier", LogisticRegression(
        alpha=1.0, solver="lbfgs", max_iter=1000, random_state=0))])
    model.fit(features(rows), labels)
    averages = {kind: float(np.mean([r["net_usd"] for r in rows if r["outcome"] == kind])) for kind in OUTCOMES}
    return model, averages


def predict(model, averages, rows):
    probs = model.predict_proba(features(rows))
    result = {}
    for row, values in zip(rows, probs, strict=True):
        p = dict(zip(model.classes_, map(float, values), strict=True))
        result[row["id"]] = {**{f"p_{kind}": p[kind] for kind in OUTCOMES},
                            "expected_usd": sum(p[k] * averages[k] for k in OUTCOMES)}
    return result


def choose(rows, scores):
    base = metrics(simulate(rows, "A", lambda _: True))
    tests = []
    for threshold in THRESHOLDS:
        result = metrics(simulate(rows, "C", lambda r: scores[r["id"]]["expected_usd"] >= threshold))
        result["threshold"] = threshold
        result["eligible"] = result["closed"] > 0 and result["closed"] >= base["closed"] * .25
        tests.append(result)
    viable = [r for r in tests if r["eligible"]]
    if not viable:
        raise ValueError("No threshold had at least 25% of A's closed validation trades")
    best = max(viable, key=lambda r: (r["net_usd"], r["closed"], -r["threshold"]))
    return best["threshold"], base, tests


def wilson_source(path):
    spec = importlib.util.spec_from_file_location("nq_tp_sl_filter", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def wilson(module, history, test, update=False):
    stats = defaultdict(module.Results)
    def add(row):
        stats[row["side"]].add(module.Signal(datetime.fromisoformat(iso(row["stamp"])),
            datetime.fromisoformat(iso(row["exit_stamp"])), "Absorption + Retest",
            "LONG" if row["side"] == "BUY" else "SHORT", row["outcome"], row["net_usd"]))
    for row in history:
        add(row)
    frozen = {k: dict(tp=v.tp, sl=v.sl, timeout=v.timeout, lower=v.wilson_lower(), net_usd=round(v.net_pnl, 2))
              for k, v in stats.items()}
    pending = iter(sorted((r for r in test if r.get("outcome")), key=lambda r: r["exit_stamp"]))
    closed = next(pending, None)
    allowed = set()
    for row in test:
        while update and closed and closed["exit_stamp"] < row["stamp"]:
            add(closed)
            closed = next(pending, None)
        past = stats[row["side"]]
        if past.hits >= 50 and past.wilson_lower() > .5 and past.net_pnl > 0:
            allowed.add(row["id"])
    return allowed, frozen
