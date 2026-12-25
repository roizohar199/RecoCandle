"""From project root: .venv/Scripts/python.exe -B research/nq-quant/run.py"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / ".deps"), str(HERE)]
for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[k] = "1"
os.environ["MPLBACKEND"] = "Agg"
os.environ["MPLCONFIGDIR"] = str(HERE / ".mpl")

import argparse
import json
import logging
from importlib.metadata import distributions

import joblib
import numpy as np
import pandas as pd
import metrics
from robustness import audit_groups, audit_selection, audit_forecasts
from diagnostics import ranking, specialist_fit, specialist_test
from engine import CLASSES, NAMES, ablate, attach, fit, partition, score_all
from market import C, DAYS, FEATURES, FEE, digest, iso, prepare, write


def csv(out, name, df):
    df.to_csv(out / (name + ".csv"), index=False, encoding="utf-8-sig", float_format="%.12g")


def log(event, **info):
    logging.getLogger("nq_quant").info(
        json.dumps(dict(event=event, **info), ensure_ascii=False, allow_nan=False)
    )


def merge(x, y, slip):
    return x.merge(y[y.slip == slip], on=["id", "day"], validate="1:1", sort=False)


def data(out):
    x = pd.read_csv(out / "features.csv", float_precision="round_trip").sort_values(["stamp", "id"])
    y = pd.read_csv(
        out / "paths.csv", dtype={"fill_stamp": "Int64", "exit_stamp": "Int64"}, float_precision="round_trip"
    )
    if len(y) != len(x) * len(C["slips"]):
        raise ValueError("Shared path inventory mismatch")
    return x, y


def split(df, cut):
    train_days = DAYS[: cut - 2]
    cal_days = DAYS[cut - 2 : cut - 1]
    val_days = DAYS[cut - 1 : cut]
    return (
        partition(df, train_days, cal_days[0]),
        partition(df, cal_days, val_days[0]),
        partition(df, val_days, DAYS[cut]),
    )


def fit_period(dev, cut, version):
    train, cal, val = split(dev, cut)
    engine, grid = fit(train, cal, val, version)
    removal = ablate(train, cal, val, engine, DAYS[cut - 1])
    log(
        "fit",
        version=version,
        n=[len(d) for d in (train, cal, val)],
        thresholds=engine.thresholds,
        latest_validation_exit=iso(val.exit_stamp.max()),
    )
    return engine, grid, removal


def freeze(out, x, y):
    cut = len(DAYS) - C["split"]["test"]
    assert cut == C["split"]["train"] + 2 and set(DAYS) == set(x.day)
    dev = merge(x[x.day.isin(DAYS[:cut])], y, 1)
    wf = []
    ab = []
    for i in C["rolling_validation_indices"]:
        assert C["initial_train_min_days"] + 2 <= i < cut
        m, grid, removed = fit_period(dev, i, C["version"] + "-wf-" + DAYS[i])
        ab += removed
        scored = score_all(m, x[x.day == DAYS[i]], partition(dev, [DAYS[i]], DAYS[i + 1]))
        wf.append(
            metrics.summary(scored, [DAYS[i]]).assign(
                day=DAYS[i],
                trained_until=DAYS[i - 3],
                calibration=DAYS[i - 2],
                validation=DAYS[i - 1],
                thresholds=json.dumps(m.thresholds),
            )
        )
    csv(out, "walk_forward", pd.concat(wf))
    engine, grid, removed = fit_period(dev, cut, C["version"])
    csv(out, "feature_ablation", pd.DataFrame(ab + removed))
    csv(out, "threshold_validation", pd.DataFrame(grid))
    train, cal, val = split(dev, cut)
    md = {k: m.metadata for k, m in engine.filters.items()}
    ranking(out, engine, val, None, None, None)
    specialist_fit(train, cal, val, engine, out)
    audit_selection(out, train, cal, val, engine)
    importance = [
        dict(model=k, variable=name, importance=value)
        for k, obj in md.items()
        for name, value in obj["importance"].items()
    ]
    csv(
        out,
        "feature_importance",
        pd.DataFrame(importance).sort_values(["model", "importance"], ascending=[True, False]),
    )
    csv(out, "wilson", pd.DataFrame(md["Wilson"]["groups"]))
    csv(
        out,
        "feature_coverage",
        pd.DataFrame(
            [
                dict(
                    feature=k,
                    train_support=int(train[k].notna().sum()),
                    n_unique=int(train[k].nunique()),
                    group=g,
                )
                for g, cols in C["feature_groups"].items()
                for k in cols
            ]
        ),
    )
    model_path = out / "frozen.joblib"
    joblib.dump(engine, model_path, compress=3)
    freeze_info = dict(
        version=engine.version,
        enabled=False,
        sha256=digest(model_path),
        config=C,
        steps={
            "train": list(train.day.unique()),
            "calibration": list(cal.day.unique()),
            "validation": list(val.day.unique()),
            "test": DAYS[cut:],
        },
        counts=[len(train), len(cal), len(val)],
        metadata=md,
        payoffs=engine.payoffs,
        thresholds=engine.thresholds,
        feature_columns=FEATURES,
        design_sha256=digest(out / "design.json"),
        specialists_sha256=digest(out / "specialists.joblib"),
        sources={p.name: digest(p) for p in sorted(HERE.glob("*.py"))},
        versions={d.name: d.version for d in distributions(path=[str(HERE / ".deps")])},
    )
    write(out / "freeze.json", freeze_info)
    log("frozen_before_test", digest=freeze_info["sha256"], test=DAYS[cut:])
    restored = joblib.load(model_path)
    for k in engine.filters:
        np.testing.assert_allclose(
            engine.filters[k].predict(val), restored.filters[k].predict(val), atol=1e-10
        )
    return restored, DAYS[cut:]


def stress(out, engine, x, y, days):
    tables = []
    for slip in C["slips"]:
        eligible = merge(x, y, slip)
        tab = score_all(engine, x, partition(eligible, days))
        for fee in [FEE, C["stress_fee_usd"], C["legacy_fee_usd"]]:
            scenario = tab.assign(commission=fee, net=(tab.gross - tab.slippage - fee).round(2))
            tables.append(metrics.summary(scenario, days).assign(slip_ticks=slip, fee=fee))
    csv(out, "stress", pd.concat(tables, ignore_index=True))


def diagnostics(out, engine, x, paths, days):
    full = score_all(engine, x, paths, True)
    cols = [
        "id",
        "day",
        "at",
        "model",
        "accepted",
        "reject",
        "executed",
        "skip",
        "p_tp",
        "p_sl",
        "p_timeout",
        "ev",
        "outcome",
        "failure",
        "net",
        "setup",
        "side",
        "threshold",
    ]
    csv(out, "censored_ledger", full[cols])
    complete = full[full.outcome.isin(CLASSES)]
    csv(out, "censored", metrics.summary(complete, days))
    grid = []
    keep = partition(paths, days)
    baseline = attach(engine.score(x, "Baseline", offline=True), keep)
    for name in NAMES[2:]:
        pred = engine.predict(x, name)
        for cut in C["thresholds"]:
            active = attach(engine.decide(pred, cut), keep)
            table = metrics.summary(pd.concat([baseline, active], ignore_index=True), days)
            grid.append(table.iloc[1:].assign(threshold=cut, frozen=(cut == engine.thresholds[name])))
    csv(out, "threshold_test_descriptive", pd.concat(grid))
    missing = []
    for name, group in full.groupby("model", sort=False):
        unknown = group[~group.outcome.isin(CLASSES)]
        # Independent opportunity stress only. A one-tick stop overrun is an example, not a loss bound.
        lost = unknown[(~unknown.accepted) & (unknown.failure != "late_fill")]
        missing.append(
            dict(
                model=name,
                unknown=len(unknown),
                unknown_rejected=len(lost),
                missed_if_all_tp=round(len(lost) * (150 - FEE), 2),
                saved_if_all_standard_sl=round(len(lost) * (155 + FEE), 2),
            )
        )
    csv(out, "missing_sensitivity", pd.DataFrame(missing))


def test(out, x, y, engine, days):
    x = x[x.day.isin(days)].copy()
    paths = merge(x, y, 1)
    known = partition(paths, days)
    result = score_all(engine, x, known)
    result["decision"] = np.where(result.accepted, "ACCEPT", "REJECT")
    result["realized_net"] = np.where(result.executed, result.net, 0)
    result["fill_utc"] = result.fill_stamp.map(iso)
    result["exit_utc"] = result.exit_stamp.map(iso)
    result["signal_pnl"] = np.where(result.accepted, result.net, 0)
    csv(out, "signals", result)
    result[
        [
            "id",
            "model",
            "version",
            "at",
            "day",
            "side",
            "setup",
            "regime",
            "volatility",
            "p_tp",
            "p_sl",
            "p_timeout",
            "uncertainty",
            "ev",
            "decision",
            "reject",
            "skip",
            "executed",
            "realized_net",
            *FEATURES,
        ]
    ].to_json(out / "audit.jsonl", orient="records", lines=True, double_precision=14)
    stats = metrics.evaluate(result, days, out)
    ranking(out, engine, None, x, known, days)
    specialist_test(out, known, days, engine)
    audit_groups(out, x, y, days, engine)
    audit_forecasts(out, engine, x, known)
    stress(out, engine, x, y, days)
    diagnostics(out, engine, x, paths, days)
    log("evaluated", n=len(known), unresolved=len(x) - len(known), days=days)
    print(
        stats[
            ["model", "signals", "trades", "tp", "sl", "other", "net", "max_drawdown", "improvement"]
        ].to_string(index=False)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=HERE / "reproduction")
    args = parser.parse_args()
    out = args.output.resolve()
    if not out.is_relative_to(HERE) or out == HERE:
        raise ValueError("Use a new subdirectory inside research/nq-quant")
    if (out / "freeze.json").exists():
        raise FileExistsError("Existing frozen run. Supply --output research/nq-quant/another-run")
    out.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("nq_quant")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(logging.FileHandler(out / "events.jsonl", encoding="utf-8"))
    log("start", version=C["version"], trading=False)
    prepare(out)
    x, y = data(out)
    engine, days = freeze(out, x, y)
    test(out, x, y, engine, days)
    from report import create

    create(out)
    log("finished", enabled=False)


if __name__ == "__main__":
    main()
