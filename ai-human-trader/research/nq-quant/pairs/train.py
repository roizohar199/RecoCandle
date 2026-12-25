"""Fit independent small L2 classifiers. One portable scorer for evaluation and deployment."""
# ruff: noqa: E402
import hashlib
import json
import os
import sys
from inspect import signature
from pathlib import Path

HERE = Path(__file__).resolve().parent
Q = HERE.parent
ROOT = Q.parents[1]
sys.path[:0] = [str(Q / ".deps"), str(Q), str(ROOT / "apps/api")]
for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[key] = "1"

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from aht.quant_engine import (
    FEATURES,
    KEYS,
    MIN_CLASS,
    MIN_DAYS,
    MIN_TRAIN,
    THRESHOLD,
    VERSION,
    QuantEngine,
    forecast,
)

PROTOCOL = json.loads((HERE / "protocol.json").read_text("utf8"))
assert list(FEATURES) == PROTOCOL["features"] and PROTOCOL["id"] == VERSION


def encode(pack):
    return (json.dumps(pack, sort_keys=True, allow_nan=False, indent=2) + "\n").encode()


def group_key(scope, setup, side):
    if scope == "pair":
        return f"{setup}:{side}"
    if scope == "setup":
        return setup
    if scope == "pooled":
        return "*"
    raise ValueError("Unknown scope")


def fit_one(frame):
    counts = {str(k): int(v) for k, v in frame.outcome.value_counts().items()}
    group = dict(n=len(frame), counts=counts, days=int(frame.day.nunique()))
    if (len(frame) < MIN_TRAIN or group["days"] < MIN_DAYS or
            min(counts.get(label, 0) for label in ("SL", "TP")) < MIN_CLASS):
        return group
    matrix = frame[list(FEATURES)].to_numpy(dtype=float)
    transform = StandardScaler()
    z = transform.fit_transform(matrix)
    args = dict(max_iter=500, tol=1e-8, random_state=421, solver="lbfgs")
    if "alpha" in signature(LogisticRegression).parameters:
        args.update(alpha=10.0, l1_ratio=0.0)
    else:
        args.update(C=0.1)
    lr = LogisticRegression(**args).fit(z, frame.outcome)
    if max(lr.n_iter_) >= 500:
        raise ValueError("Logistic regression did not converge")
    group.update(mean=transform.mean_.tolist(), scale=transform.scale_.tolist(),
                 classes=lr.classes_.tolist(), coef=lr.coef_.tolist(), intercept=lr.intercept_.tolist(),
                 payoff={str(k): float(v) for k, v in frame.groupby("outcome").net.mean().items()})
    # Check model serialization in memory before any holdout evaluation.
    check = json.loads(encode(group))
    batch = matrix[:64]
    portable = [forecast(check, dict(zip(FEATURES, row, strict=True))) for row in batch]
    scores = [[r["p_" + c.lower()] for c in lr.classes_] for r in portable]
    np.testing.assert_allclose(scores, lr.predict_proba(transform.transform(batch)), atol=1e-12, rtol=0)
    return group


def fit_registry(train_frame, scope="pair", source="nt"):
    if source not in {"tv", "nt"} or train_frame.empty:
        raise ValueError("Training data or provenance missing")
    if (train_frame.id.duplicated().any() or not train_frame.side.isin(["SHORT", "LONG"]).all()
            or not train_frame.outcome.isin(["SL", "TP", "TIMEOUT"]).all()
            or not np.isfinite(train_frame.net).all()):
        raise ValueError("Invalid labels")
    if "feature_last_tick" in train_frame and not (train_frame.feature_last_tick < train_frame.stamp).all():
        raise ValueError("Features from the future")
    frame = train_frame[np.isfinite(train_frame[list(FEATURES)]).all(axis=1)].copy()
    frame["key"] = [group_key(scope, a, b) for a, b in zip(frame.setup, frame.side, strict=True)]
    groups = {k: fit_one(g) for k, g in frame.groupby("key", sort=True)}
    if scope == "pair" and source == "nt":
        if set(groups) - set(KEYS):
            raise ValueError("Review unknown setup before export")
        for k in KEYS:
            groups.setdefault(k, dict(n=0, counts={}, days=0))
    return dict(version=VERSION, source=source, instrument="NQ", expiry="2027-03" if source == "nt" else None,
                first_day=str(train_frame.day.min()), last_day=str(train_frame.day.max()),
                ticks=30, threshold=THRESHOLD, features=list(FEATURES), scope=scope, groups=groups,
                protocol_sha256=hashlib.sha256(encode(PROTOCOL)).hexdigest(),
                training_ids_sha256=hashlib.sha256(encode(sorted(map(str, frame.id)))).hexdigest(),
                missing_features=len(train_frame)-len(frame))


def predict(pack, test_frame):
    if not test_frame.empty and str(test_frame.day.min()) <= pack["last_day"]:
        raise ValueError("Test must follow training")
    if "feature_last_tick" in test_frame and not (test_frame.feature_last_tick < test_frame.stamp).all():
        raise ValueError("Feature leakage")
    records = test_frame[["setup", "side", *FEATURES]].to_dict("records")
    return pd.DataFrame([forecast(pack["groups"].get(group_key(pack["scope"], r["setup"], r["side"])), r)
                         for r in records], index=test_frame.index)


def install(pack, dest):
    if pack["source"] != "nt" or pack["scope"] != "pair":
        raise ValueError("Only the NQ decision pair package can be installed")
    raw = encode(pack)
    digest = hashlib.sha256(raw).hexdigest()
    dest.mkdir(exist_ok=True, parents=True)
    target = dest / (digest + ".json")
    if target.exists() and target.read_bytes() != raw:
        raise ValueError("Existing artifact damaged")
    if not target.exists():
        tmp = target.with_suffix(".new")
        tmp.write_bytes(raw)
        tmp.replace(target)
    marker = dest / "nq-pairs.enabled"
    next_marker = dest / "nq-pairs.next"
    next_marker.write_text(digest + "\n", encoding="ascii")
    engine = QuantEngine(next_marker, "2027-03")
    if engine.status != "ready" or engine.state()["filters"] or not engine.state()["trained"]:
        raise ValueError("Scoring package self-test failed")
    next_marker.replace(marker)
    return engine.state()
