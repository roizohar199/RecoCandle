"""Pre-test diagnostics, never used for tuning the global models."""

import joblib
import pandas as pd

import metrics
from market import FEATURES, C
from engine import Engine, fit_logistic, attach, tune


def specialist_fit(train, cal, val, engine, out):
    models = {}
    grid = []
    counts = []
    for cols in (["side"], ["setup"], ["setup", "side"]):
        for key, g in train.groupby(cols, sort=True):
            sub = [d.loc[(d[cols] == list(key)).all(axis=1)] for d in (cal, val)]
            name = "|".join(key)
            enough = len(g) >= 30 and min(len(z) for z in sub) >= 10 and g.outcome.nunique() > 1
            counts.append(dict(group=name, train=len(g), cal=len(sub[0]), val=len(sub[1]), trained=enough))
            if enough:
                obj = fit_logistic(g, *sub, FEATURES)
                pay = {
                    k: float(g.loc[g.outcome == k, "net"].mean()) if g.outcome.eq(k).any() else 0.0
                    for k in engine.payoffs
                }
                alt = Engine({"Logistic": obj}, pay, {}, engine.version + "-" + name)
                grid.extend([dict(group=name, **r) for r in tune(alt, "Logistic", sub[1])])
                models[name] = (cols, key, alt)
    pd.DataFrame(grid).to_csv(out / "specialist_grid.csv", index=False)
    pd.DataFrame(counts).to_csv(out / "specialist_counts.csv", index=False)
    joblib.dump(models, out / "specialists.joblib", compress=3)


def specialist_test(out, known, days, engine):
    rows = []
    for label, (cols, key, alt) in joblib.load(out / "specialists.joblib").items():
        sub = known[(known[cols] == list(key)).all(axis=1)]
        if not len(sub):
            continue
        stats = []
        for m, n, name in (
            (engine, "Baseline", "Baseline"),
            (engine, "Logistic", "pooled"),
            (alt, "Logistic", "local"),
        ):
            frame = attach(m.score(sub, n, offline=True), sub).assign(model=name)
            stats.append(frame)
        f = pd.concat(stats, ignore_index=True)
        tab = metrics.summary(f, days)
        scores, _ = metrics.calibration(f)
        rows.append(
            tab.merge(scores[["model", "roc_auc", "brier", "log_loss"]], on="model", how="left").assign(
                group=label
            )
        )
    if rows:
        pd.concat(rows).to_csv(out / "specialist_test.csv", index=False)


def ranking(out, engine, val, x, known, days):
    """Freeze Q75 on validation, compare rank on test, independent from deployment gates."""
    limits = (
        {k: float(engine.predict(val, k).p_tp.quantile(0.75)) for k in engine.filters}
        if val is not None
        else None
    )
    if limits is not None:
        from market import write

        write(out / "validation_q75.json", limits)
        return
    import json

    limits = json.loads((out / "validation_q75.json").read_text())
    aggregate = []
    descriptive = []
    for k in engine.filters:
        p = engine.predict(x, k)
        scored = engine.decide(p)
        scored = scored[scored.id.isin(known.id)].copy()
        for rule in [*C["thresholds"], "Q75"]:
            threshold = limits[k] if rule == "Q75" else rule
            q = scored.assign(accepted=scored.p_tp >= threshold, reject="diagnostic_cut")
            tab = attach(q, known)
            active = tab[tab.executed]
            kept = tab[tab.accepted]
            other = tab[~tab.accepted]
            aggregate.append(
                dict(
                    model=k,
                    cut=rule,
                    probability=threshold,
                    n=len(kept),
                    tp_rate=kept.outcome.eq("TP").mean(),
                    below_rate=other.outcome.eq("TP").mean(),
                    independent_net=round(kept.net.sum(), 2),
                    trades=len(active),
                    tp=active.outcome.eq("TP").sum(),
                    sl=active.outcome.eq("SL").sum(),
                    net=round(active.net.sum(), 2),
                )
            )
        descriptive.append(
            dict(
                model=k,
                min_p=scored.p_tp.min(),
                max_p=scored.p_tp.max(),
                max_ev=scored.ev.max(),
                mean_ev=scored.ev.mean(),
                n_ev_positive=(scored.ev > 0).sum(),
            )
        )
    pd.DataFrame(aggregate).to_csv(out / "rank_only.csv", index=False)
    pd.DataFrame(descriptive).to_csv(out / "forecast_range.csv", index=False)
