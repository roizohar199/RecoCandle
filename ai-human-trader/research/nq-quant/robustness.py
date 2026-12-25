"""Diagnostics only. No selection, threshold changes or feedback to the saved models."""

import joblib
import pandas as pd
import numpy as np
from engine import attach, partition
from market import C, FEE
import metrics


def save(out, name, df):
    df.to_csv(out / (name + ".csv"), index=False, encoding="utf-8-sig", float_format="%.12g")


def audit_groups(out, x, y, days, engine):
    specialists = joblib.load(out / "specialists.joblib")
    stress = []
    daily = []
    paired = []
    signals = []
    by_side = []
    whole = []
    for label, (columns, key, local) in specialists.items():
        mask = (x[columns] == list(key)).all(axis=1)
        sub = x[mask]
        if sub.empty:
            continue
        base = engine.score(sub, "Baseline", offline=True)
        overlay = local.score(sub, "Logistic", offline=True).assign(model="local")
        for slip in C["slips"]:
            all_rows = x.merge(y[y.slip == slip], on=["day", "id"], validate="1:1")
            valid = partition(all_rows, days)
            tab = pd.concat([attach(base, valid), attach(overlay, valid)], ignore_index=True)
            for fee in [FEE, C["stress_fee_usd"], C["legacy_fee_usd"]]:
                z = tab.assign(commission=fee, net=(tab.gross - tab.slippage - fee).round(2))
                stress.append(metrics.summary(z, days).assign(slip=slip, fee=fee, group=label))
            if slip != 1:
                continue
            signals.append(tab.assign(group=label))
            d = metrics._daily(tab, days, "executed")
            daily.append(d.assign(group=label))
            test = metrics._inference(tab, d, days, "executed")
            paired.append(test.assign(group=label))
            for side, g in tab.groupby("side"):
                by_side.append(metrics.summary(g, days).assign(group=label, side=side))
            all_base = engine.score(x, "Baseline", offline=True)
            overlay_all = (
                pd.concat([all_base[~mask], overlay]).sort_values(["stamp", "id"]).assign(model="local")
            )
            chrono = pd.concat([attach(all_base, valid), attach(overlay_all, valid)], ignore_index=True)
            whole.append(metrics.summary(chrono, days).assign(group=label))
    for lst, f in (
        (stress, "specialist_stress"),
        (daily, "specialist_daily"),
        (whole, "specialist_portfolio"),
        (signals, "specialist_signals"),
        (by_side, "specialist_side"),
    ):
        if lst:
            save(out, f, pd.concat(lst, ignore_index=True))
    if paired:
        p = pd.concat([pd.read_csv(out / "significance.csv").assign(group="all"), *paired], ignore_index=True)
        p["holm_including_specialists"] = metrics._holm(p.p_value)
        save(out, "combined_inference", p)


def audit_selection(out, train, cal, val, engine):
    """Leave one feature out on VAL only. Hold the selected L1/L2 family fixed."""
    from models import _Classifier, _loss

    columns = engine.filters["Logistic"].features
    family = engine.filters["Logistic"].name
    base = _loss(val, engine.filters["Logistic"].predict(val))
    records = []
    from threadpoolctl import threadpool_limits

    with threadpool_limits(limits=1):
        for k in columns:
            alt = _Classifier(train, cal, [j for j in columns if j != k], family)
            score = _loss(val, alt.predict(val))
            records.append(
                dict(variable=k, log_loss_without=score, log_loss_all=base, loss_increase=score - base)
            )
    save(
        out, "single_variable_validation", pd.DataFrame(records).sort_values("loss_increase", ascending=False)
    )


def audit_forecasts(out, engine, x, known):
    # Forecast diagnostics by setup and side with support. Class probabilities never
    # used to invent labels for an opportunity lacking a credible exit.
    from sklearn.metrics import roc_auc_score

    intervals = []
    for name in engine.filters:
        pred = engine.score(x, name, offline=True)
        z = pred.merge(known[["id", "outcome"]], on="id")
        for cols in (["side"], ["setup"], ["setup", "side"]):
            for key, g in z.groupby(cols):
                p = g.p_tp.to_numpy()
                truth = (g.outcome == "TP").astype(int)
                intervals.append(
                    dict(
                        model=name,
                        group="|".join(key),
                        signals=len(g),
                        days=g.day.nunique(),
                        roc_auc=(roc_auc_score(truth, p) if truth.nunique() > 1 else np.nan),
                        brier=float(((p - truth) ** 2).mean()),
                        p_hat=p.mean(),
                        actual=truth.mean(),
                    )
                )
    save(out, "forecast_by_group", pd.DataFrame(intervals))
