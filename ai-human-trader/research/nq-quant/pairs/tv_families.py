"""Supplemental diagnostic on previously studied TradingView one-second proxies.

Run .venv/Scripts/python.exe -B research/nq-quant/pairs/tv_families.py
Only reads local inputs. No live export or calibration on evaluation sessions.
"""

from train import FEATURES, THRESHOLD, encode, fit_registry, np, pd, predict

# isort: split

from pathlib import Path

import models
from threadpoolctl import threadpool_limits
from tv_check import INPUTS, digest, dispatch, load, reports, require, splits, training

HERE = Path(__file__).resolve().parent
OUT = HERE / "results" / "tv_families"
LABELS = list(models.CLASSES)


def predictors(rows):
    """Explicit whitelist. No directional order-flow approximation."""
    x = rows[INPUTS].copy()
    require(np.isfinite(x[list(FEATURES)].to_numpy()).all(), "Missing feature")
    x["eff_band"] = np.select([x.efficiency < .18, x.efficiency >= .55],
                              ["low", "high"], default="middle")
    x["expanded"] = x.expansion > 1.5
    return x


class ProxyBayes(models.Bayes):
    # Adapted hierarchy with fixed buckets from ../market.py. Do not infer VWAP/flow.
    fields = ["setup", "side", "eff_band", "expanded"]


def fit(rows, tr, evaluation):
    all_train = training(rows, tr, evaluation)
    fit_days = tr[:len(tr) * 8 // 10]
    cal_days = tr[len(fit_days):len(tr) * 9 // 10]
    blend_days = tr[len(fit_days) + len(cal_days):]
    core = training(rows, fit_days, cal_days)
    cal = training(rows, cal_days, blend_days)
    blend = training(rows, blend_days, evaluation)
    require(len(core) + len(cal) + len(blend) == len(all_train), "Incomplete train partition")
    require(set(core.outcome) == {"TP", "SL"} and set(all_train.outcome) == set(core.outcome),
            "Revisit protocol for changed training support")
    for frame in (core, cal, blend, all_train):
        require(np.isfinite(frame[list(FEATURES)].to_numpy()).all(), "Missing feature")
    core = core.join(predictors(core)[["eff_band", "expanded"]])
    blend = blend.join(predictors(blend)[["eff_band", "expanded"]])
    state = models._StateModel(core, ["efficiency", "atr", "rv"])
    members = {
        "Bayes": ProxyBayes(core),
        "GMM": models.Regime(core, "GMM", state),
        "L2": models._Classifier(core, cal, FEATURES, "L2"),
        "LightGBM": models._Classifier(core, cal, FEATURES, "LightGBM"),
        "XGBoost": models._Classifier(core, cal, FEATURES, "XGBoost"),
    }
    ensemble = models.Ensemble(members, blend)
    members.update(Ensemble=ensemble, HMM=models.Regime(core, "HMM", state),
                   L1=models._Classifier(core, cal, FEATURES, "L1"))
    reference = {scope: fit_registry(all_train, scope, "tv") for scope in ("pooled", "setup", "pair")}
    wilson = models.Wilson(all_train)
    payoffs = {key: f.groupby("outcome").net.mean().to_dict()
               for key, f in [("core", core), ("all_train", all_train)]}
    metadata = dict(
        core_days=fit_days, calibration_days=cal_days, blending_days=blend_days,
        n_core=len(core), n_calibration=len(cal), n_blending=len(blend), n_train=len(all_train),
        payoffs=payoffs, wilson=wilson.metadata,
        methods={name: m.metadata for name, m in members.items()},
    )
    return reference, wilson, members, metadata


def gate(probs, payoff):
    require(np.isfinite(probs).all() and (probs >= 0).all() and
            np.allclose(probs.sum(axis=1), 1), "Invalid probabilities")
    require((probs[:, 2] == 0).all(), "TIMEOUT unsupported in training")
    ev = sum(probs[:, LABELS.index(k)] * v for k, v in payoff.items())
    return (probs[:, 0] >= THRESHOLD) & (ev > 0), ev


def score(rows, ref, wilson, members, metadata):
    x = predictors(rows)
    # Feed every observable candidate to the forward filter before selecting
    # usable paths. A future gap cannot remove a state transition.
    valid = rows.failure.eq("")
    test = rows.loc[valid]
    yield "Baseline", test.assign(accepted=True, p_tp=np.nan, ev=np.nan)
    for name, pack in ref.items():
        pred = predict(pack, x[INPUTS])
        require(pred.p_tp.notna().all(), "Missing reference score")
        yield name, test.join(pred.loc[valid, ["accepted", "p_tp", "ev"]])
    bound = wilson.predict(x)
    accepted, ev = gate(bound, metadata["payoffs"]["all_train"])
    eligible = wilson.eligible(x)
    yield "Wilson", test.assign(accepted=eligible[valid], p_tp=np.nan, ev=np.nan)
    yield "Wilson_EV", test.assign(accepted=(eligible & accepted)[valid], p_tp=np.nan, ev=ev[valid])
    for name, model in members.items():
        p = model.predict(x)
        accepted, ev = gate(p, metadata["payoffs"]["core"])
        yield name, test.assign(accepted=accepted[valid], p_tp=p[valid, 0], ev=ev[valid])


def reliability(frame, split, name):
    """All priced observations, including rejects and overlapping signals."""
    if frame.p_tp.isna().all():
        return {}, []
    require(frame.p_tp.notna().all(), "Partial predictions")
    p = frame.p_tp.to_numpy()
    y = frame.outcome.eq("TP").to_numpy(dtype=float)
    pos = np.clip(p, 1e-15, 1 - 1e-15)
    values = []
    for i in range(10):
        mask = np.minimum(9, (10*p).astype(int)) == i
        if mask.any():
            values.append(dict(split=split, model=name, decile=i, n=int(mask.sum()),
                               mean_p=float(p[mask].mean()), tp_rate=float(y[mask].mean())))
    return dict(mean_p=p.mean(), observed_tp=y.mean(), brier=np.square(p-y).mean(),
                log_loss=-np.mean(y*np.log(pos) + (1-y)*np.log1p(-pos)),
                ece=sum(v["n"] * abs(v["mean_p"] - v["tp_rate"]) for v in values)/len(p)), values


def run(out=OUT):
    rows, days = load()
    plan = splits(days)
    tr, va = plan["validation"]
    train_again, te = plan["test"]
    require(tr == train_again and [len(tr), len(va), len(te)] == [259, 87, 87] and tr+va+te == days,
            "Unexpected evaluation dates")
    out.mkdir(parents=True, exist_ok=True)
    note = dict(
        command=".venv/Scripts/python.exe -B research/nq-quant/pairs/tv_families.py",
        files={p.name: digest(p) for p in [Path(__file__), HERE / "protocol.json",
               HERE / "train.py", HERE / "tv_check.py", HERE.parent / "models.py",
               HERE / "tv_data/provenance.json"]},
        inputs="Technical proxies on dated NQ TradingView 1s OHLCV. See tv_data/provenance.json. "
               "No actual bot decisions or fills. Reused historical dates and previously observed comparators.",
        features=list(FEATURES), train=tr, validation=va, test=te,
        ledger="Same resolved paths and single-position dispatch as tv_check.py. "
               "Rows with unknown eventual outcomes are omitted. Gap-related selection can bias results.",
        methods="Reference pooled, setup and pair models use all 259 training days. Original Wilson "
                "uses 50+ outcomes, positive realized net and a one-sided 95% lower bound above 50%. "
                "Wilson_EV also applies the common gate to the lower bound. Neither is a calibrated probability. "
                "Adapted families use first 80% of training days for fitting, next 10% for supervised "
                "temperature calibration and tree stopping, remainder for the original top-three blend. "
                "Separate L1 and causal HMM diagnostics do not enter the blend. No holdout tuning.",
        adaptations="Original models.py implementations. Bayes hierarchy uses setup, side, "
                    "efficiency below .18 or at least .55 or middle, and expansion >1.5. "
                    "Three-state diagonal GMM and forward HMM use efficiency, ATR and RV. "
                    "Other classifiers use eight predictors plus setup and direction. "
                    "Calibration uses all priced observations before execution gating. "
                    "Brier and log loss refer to TP vs the rest. ECE uses ten equal-width probability bands.",
        decision="P(TP) >= .51 and positive EV from fit-period observed outcome means. "
                 "No training timeouts, so no timeout probability support. "
                 "Reference registry payoffs follow each model group. Adapted families use pooled fit means.",
        interpretation="Low or zero execution can mechanically beat a losing baseline. "
                       "Review absolute net, count, drawdown and paired intervals against cash. "
                       "Unadjusted exploratory diagnostics only. No promotion or live changes.",
    )
    (out / "protocol.json").write_bytes(encode(note))
    with threadpool_limits(limits=1):
        fitted = fit(rows, tr, va)
        (out / "fit.json").write_bytes(encode(fitted[-1]))
        print("Fit frozen", flush=True)
        parts, bins = [], []
        for split, eval_days in [("validation", va), ("test", te)]:
            selected = rows.loc[rows.day.isin(eval_days)]
            blocks, quality = [], []
            cols = ["id", "day", "setup", "side", "outcome", "net", "executed", "skip", "accepted", "p_tp", "ev"]
            for name, scores in score(selected, *fitted):
                ledger = dispatch(scores).assign(model=name)
                require(not ledger.id.duplicated().any(), "Duplicate candidate")
                stats, bands = reliability(ledger, split, name)
                bins.extend(bands)
                quality.append(dict(model=name, **stats))
                blocks.append(ledger[[*cols, "model"]])
            frame = pd.concat(blocks, ignore_index=True)
            total, daily, pairs = reports(frame, eval_days, split)
            total = total.merge(pd.DataFrame(quality), on="model", validate="one_to_one")
            total["coverage"] = total.trades / total.candidates
            total["active_days"] = total.model.map(daily[daily.trades > 0].groupby("model").size()).fillna(0).astype(int)
            require((total.trades == total.TP + total.SL + total.TIMEOUT).all(), "Execution mismatch")
            parts.append((total, daily, pairs))
            frame.to_csv(out / f"{split}_scores.csv.gz", index=False,
                         compression=dict(method="gzip", compresslevel=1, mtime=1))
            print(split, total[["model", "trades", "TP", "SL", "net", "max_dd", "brier"]].to_string(index=False),
                  flush=True)
    pd.DataFrame(bins).to_csv(out / "calibration.csv", index=False)
    for i, label in enumerate(("summary", "daily", "pairs")):
        pd.concat([p[i] for p in parts], ignore_index=True).to_csv(out / f"{label}.csv", index=False)


if __name__ == "__main__":
    run()
