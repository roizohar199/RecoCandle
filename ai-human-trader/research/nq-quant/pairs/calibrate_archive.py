"""Separate calibration diagnostics for three archived sources. Offline only, no deployment."""
from train import FEATURES, HERE, ROOT, Q, encode, np, pd

# isort: split
import run
import tv_check
from scipy.optimize import minimize_scalar
from scipy.special import softmax
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

OUT = HERE / "results" / "calibration_by_source"
ABS = ROOT / "research/nq-absorption-comparison/results"
ABS_FEATURES = ("delta", "atr14", "depth_ticks", "elapsed_s", "session_hour", "spread_ticks", "distance_ticks")


def datasets():
    tv, days = tv_check.load()
    train, valid = tv_check.splits(days)["validation"]
    test = tv_check.splits(days)["test"][1]
    yield ("TV_technical", FEATURES, tv_check.training(tv, train, valid),
           tv_check.training(tv, valid, test), tv[tv.day.isin(test) & tv.failure.eq("")])
    features, paths = run.data(Q / "results")
    nt = run.merge(features, paths, 1)
    d = run.DAYS
    yield ("NT_bot", FEATURES, run.partition(nt, d[:5], d[5]),
           run.partition(nt, [d[5]], d[6]), run.partition(nt, d[6:]))
    rows = pd.read_csv(ABS / "labels.csv", dtype={"exit_stamp": "Int64"})
    split = pd.read_json(ABS / "split.json", typ="series")
    rows = rows[rows.outcome.notna()].copy()
    rows["setup"] = "absorption_retest"
    rows["side"] = rows.side.map({"BUY":"LONG", "SELL":"SHORT"})
    rows["net"] = rows.net_usd
    parts = []
    for name in ("TRAIN", "VALIDATION", "TEST"):
        end = int(pd.Timestamp(split[name]["end"]).timestamp()) * 10000000
        part = rows[(rows.part == name) & (rows.exit_stamp < end)]
        parts.append(part)
    yield ("NT_absorption", ABS_FEATURES, *parts)


def calibrate(y, raw):
    """One scalar per group, fitted solely on validation. Keep identical class support."""
    logp = np.log(np.clip(raw, 1e-15, 1))
    def loss(t):
        p = softmax(logp/t,axis=1)
        return -np.log(np.clip(p[np.arange(len(y)),y],1e-15,1)).mean()
    best = minimize_scalar(loss, bounds=(.5, 3), method="bounded")
    if not best.success:
        raise ValueError("Calibration failed")
    return float(best.x)


def evaluate(source, cols, train, validation, test):
    rows, scores, models = [], [], {}
    def complete(frame):
        return frame[np.isfinite(frame[list(cols)].to_numpy(dtype=float)).all(axis=1)]

    for part in (train, validation, test):
        if part.id.duplicated().any():
            raise ValueError("Duplicate opportunity")
    print(source, "excluded missing features", [len(d) - len(complete(d)) for d in (train, validation, test)])
    train, validation, test = map(complete, (train, validation, test))
    for (setup, side), data in train.groupby(["setup", "side"]):
        valid = validation[(validation.setup == setup) & (validation.side == side)]
        later = test[(test.setup == setup) & (test.side == side)]
        if min(len(data),len(valid),len(later)) == 0:
            continue
        assert data.day.max() < valid.day.min() <= valid.day.max() < later.day.min()
        assert not set(data.id) & (set(valid.id)|set(later.id)) and not set(valid.id) & set(later.id)
        if (len(data) < 30 or data.day.nunique()<3 or len(valid) < 12 or
                min(data.outcome.eq(y).sum() for y in ("TP","SL")) < 8 or
                not {"TP","SL"}.issubset(set(valid.outcome))):
            continue
        scaler = StandardScaler()
        X = scaler.fit_transform(data[list(cols)].to_numpy(dtype=float))
        lr = LogisticRegression(alpha=10.0,solver="lbfgs",max_iter=500,tol=1e-8,random_state=421).fit(X,data.outcome)
        classes = list(lr.classes_)
        valid_p = lr.predict_proba(scaler.transform(valid[list(cols)].to_numpy(dtype=float)))
        temperature = calibrate(valid.outcome.map(classes.index).to_numpy(),valid_p)
        raw = lr.predict_proba(scaler.transform(later[list(cols)].to_numpy(dtype=float)))
        scaled = softmax(np.log(np.clip(raw,1e-15,1))/temperature,axis=1)
        u,v = raw[:,classes.index("TP")],scaled[:,classes.index("TP")]
        actual = later.outcome.eq("TP").to_numpy(dtype=float)
        prior = data.outcome.eq("TP").mean()
        models[f"{source}/{setup}/{side}"] = dict(features=list(cols), mean=scaler.mean_.tolist(),
                scale=scaler.scale_.tolist(),coef=lr.coef_.tolist(),intercept=lr.intercept_.tolist(),
                classes=classes,temperature=temperature,training_end=str(data.day.max()),
                validation_end=str(valid.day.max()))
        rows.append(dict(source=source,setup=setup,side=side,train=len(data),validation=len(valid),
                         validation_days=valid.day.nunique(),test=len(later),test_days=later.day.nunique(),
                         tp=int(actual.sum()),sl=int(later.outcome.eq("SL").sum()),temperature=temperature,
                         brier_prior=np.mean((prior-actual)**2),brier_raw=np.mean((u-actual)**2),
                         brier_calibrated=np.mean((v-actual)**2),predicted=v.mean(),realized=actual.mean()))
        scores.append(later[["id","day","setup","side","outcome"]].assign(source=source,p_tp_raw=u,p_tp_calibrated=v))
    return rows, scores, models


def main():
    OUT.mkdir(exist_ok=True, parents=True)
    results, scores, packs = [], [], {}
    for data in datasets():
        rows, values, models = evaluate(*data)
        results.extend(rows)
        scores.extend(values)
        packs.update(models)
    summary = pd.DataFrame(results)
    run.csv(OUT, "summary", summary)
    run.csv(OUT, "signals", pd.concat(scores,ignore_index=True))
    (OUT/"models.json").write_bytes(encode(packs))
    print(summary.round(4).to_string(index=False))


if __name__ == "__main__":
    main()
