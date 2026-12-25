"""Complementary audit of the installed NQ estimator, frozen historical diagnostics only."""
import hashlib

from train import HERE, ROOT, Q, encode, fit_registry, pd

# isort: split
import engine
import metrics
import run
from compare import compare

from aht.quant_engine import THRESHOLD, historical_prior

OUT = HERE / "results" / "validation"
DAYS = run.DAYS


def crossfit(features, paths):
    """Train through the preceding session. Never calibrate on the current session."""
    folds = []
    for i in (4, 5):
        day = DAYS[i]
        prior = run.partition(paths, DAYS[:i], day)
        labels = run.partition(paths, [day], DAYS[i+1])
        pack = fit_registry(prior)
        result = compare({"pair": pack}, features[features.day == day], labels)
        folds.append(result)
    return pd.concat(folds, ignore_index=True)


def diagnostics(folds):
    rows = []
    for cutoff in run.C["thresholds"]:
        baseline = folds[folds.model == "Baseline"]
        models = folds[folds.model == "pair"].copy()
        models["accepted"] = models.p_tp.isna() | ((models.p_tp >= cutoff) & (models.ev > 0))
        models["reject"] = "threshold"
        result = engine.block(models)
        scored = result[result.p_tp.notna()]
        trades = scored[scored.executed]
        covered = baseline[baseline.id.isin(scored.id) & baseline.executed]
        rows.append(dict(threshold=cutoff, opportunities=len(scored), baseline_trades=len(covered),
                         executed=len(trades), tp=int((trades.outcome == "TP").sum()),
                         sl=int((trades.outcome == "SL").sum()), net=round(trades.net.sum(), 2),
                         retained=len(trades) / len(covered) if len(covered) else None,
                         eligible=len(trades) >= max(5, .3 * len(covered)),
                         active_days=int(trades.day.nunique()), diagnostic_only=True))
    return pd.DataFrame(rows)


def prior_check(pack, test):
    observed = test[test.model == "pair"].copy()
    rows = []
    for signal in observed.itertuples():
        if pd.notna(signal.p_tp):
            continue
        estimate = historical_prior(pack["groups"], f"{signal.setup}:{signal.side}")
        if estimate is not None:
            rows.append(dict(id=signal.id, setup=signal.setup, side=signal.side, day=signal.day,
                             p_tp=estimate["p_tp"], ev=estimate["ev"], outcome=signal.outcome,
                             net=signal.net, prior_mass=estimate["prior_mass"],
                             brier=(estimate["p_tp"] - (signal.outcome == "TP")) ** 2))
    return pd.DataFrame(rows)


def main():
    OUT.mkdir(exist_ok=True, parents=True)
    features, raw = run.data(Q / "results")
    paths = run.merge(features, raw, 1)
    folds = crossfit(features, paths)
    run.csv(OUT, "threshold_grid", diagnostics(folds))
    validation = folds[(folds.model == "pair") & folds.p_tp.notna()]
    rows = []
    for key, data in validation.groupby(["setup", "side"]):
        rows.append(dict(setup=key[0],side=key[1],signals=len(data),days=data.day.nunique(),
                         tp=int((data.outcome == "TP").sum()),sl=int((data.outcome == "SL").sum()),
                         brier=((data.p_tp - (data.outcome == "TP"))**2).mean(),
                         observed=data.outcome.eq("TP").mean(), predicted=data.p_tp.mean()))
    run.csv(OUT, "validation_support", pd.DataFrame(rows))
    train = run.partition(paths, DAYS[:6], DAYS[6])
    pack = fit_registry(train)
    assert encode(pack) == (HERE / "results/historical-pair.json").read_bytes()
    test = features[features.day.isin(DAYS[6:])]
    labels = run.partition(paths, DAYS[6:])
    scored = compare({"pair": pack}, test, labels)
    run.csv(OUT, "prior_diagnostics", prior_check(pack, scored))
    run.csv(OUT, "breakdowns", pd.concat([
        metrics.summary(group, DAYS[6:]).assign(dimension=col, category=value)
        for col in ("setup", "side", "hour", "regime", "volatility")
        for value, group in scored.groupby(col, dropna=False)
    ], ignore_index=True))
    forecast = scored[scored.p_tp.notna()]
    cal, bins = metrics.calibration(forecast.assign(model=forecast.setup + ":" + forecast.side))
    run.csv(OUT, "pair_calibration", cal)
    run.csv(OUT, "pair_reliability", bins)
    metrics._charts(scored, bins, DAYS[6:], OUT)
    inputs = [ROOT/"apps/api/aht/quant_engine.py",ROOT/"apps/api/aht/quant_features.py",
              HERE/"train.py",HERE/"session_audit.py",HERE/"validation.py",HERE/"results/opening.json"]
    manifest = dict(
        rule="Review only. No cutoff tuning or calibration on the diagnostic period.",
        threshold=THRESHOLD, validation_days=DAYS[4:6], diagnostic_days=DAYS[6:],
        files={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs})
    (OUT/"manifest.json").write_bytes(encode(manifest))
    print(diagnostics(folds).to_string(index=False))
    print(pd.DataFrame(rows).to_string(index=False))
    print(cal[["model", "signals", "brier", "roc_auc", "ece"]].to_string(index=False))


if __name__ == "__main__":
    main()
