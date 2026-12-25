"""Run from project root. Defaults to offline reporting. --install adds telemetry on next launch."""
import argparse
import hashlib
import json

from train import FEATURES, HERE, PROTOCOL, ROOT, Q, encode, fit_registry, install, np, pd, predict

# isort: split
# Local replay modules require the isolated dependency path configured in train.
import engine
import metrics
import run

OUT = HERE / "results"
DAYS = run.DAYS
SCOPES = ["pooled", "setup", "pair"]


def fit(frame, source="nt"):
    return {scope: fit_registry(frame, scope, source) for scope in SCOPES}


def compare(packs, features, labels, reserve=False):
    clean = engine.clean(features)
    ids = clean[["id", "setup", "side", "day", "at", "stamp", "hour", "regime", "volatility"]]
    streams = []
    for name in ["Baseline", *packs]:
        if name == "Baseline":
            vote = ids.assign(accepted=True, reason="baseline", ev=np.nan)
        else:
            vote = ids.join(predict(packs[name], clean))
        streams.append(engine.attach(vote.assign(model=name, reject=vote.reason), labels, reserve))
    return pd.concat(streams, ignore_index=True)


def stats(frame, days):
    return metrics.summary(frame, days)[["model", "signals", "trades", "tp", "sl", "other", "net",
                                        "max_drawdown", "missed_tp", "saved_sl", "extra_trades", "improvement"]]


def ablate(pack, features, labels, days):
    rows = []
    for feature in [None, *FEATURES]:
        copy = json.loads(encode(pack))
        if feature:
            for group in copy["groups"].values():
                for row in group.get("coef", []):
                    row[FEATURES.index(feature)] = 0
        score = compare({"pair": copy}, features, labels)
        rows.append(stats(score, days).iloc[1].to_dict() | {"neutralized": feature or "none"})
    return pd.DataFrame(rows)


def curves(scores):
    import matplotlib.pyplot as plt
    fig, (ax, dd) = plt.subplots(2, figsize=(11, 7), sharex=True)
    for name, group in scores.groupby("model", sort=False):
        y = np.r_[0, group.net.where(group.executed, 0).cumsum().to_numpy()]
        ax.plot(y, label=name)
        dd.plot(y - np.maximum.accumulate(y))
    ax.legend(ncol=4)
    ax.set_title("NQ / Dec 22-24, 2026 / historical decisions, simulated fills")
    ax.set_ylabel("Cumulative net USD")
    dd.set_ylabel("Drawdown USD")
    dd.set_xlabel("Chronological signal")
    fig.tight_layout()
    fig.savefig(OUT / "equity.png")
    plt.close(fig)


def main(publish=False):
    OUT.mkdir(parents=True, exist_ok=True)
    x, y = run.data(Q / "results")
    assert set(x.day) == set(DAYS) and DAYS[6:] == PROTOCOL["diagnostic_holdout"]
    target = DAYS[6:]
    base = run.merge(x, y, 1)
    train = run.partition(base, DAYS[:6], target[0])
    packs = fit(train)
    for name, pack in packs.items():
        (OUT / f"historical-{name}.json").write_bytes(encode(pack))
    test = x[x.day.isin(target)].reset_index(drop=True)
    known = run.partition(base, target)
    assert train.exit_stamp.max() < test.stamp.min()
    scores = compare(packs, test, known)
    metrics._check(scores, target)
    def write(name, table):
        run.csv(OUT, name, table)
    write("signals", scores)
    write("summary", metrics.summary(scores, target))
    write("independent", metrics.summary(scores, target, "accepted"))
    daily = metrics._daily(scores, target, "executed")
    write("daily", daily)
    write("paired_inference", metrics._inference(scores, daily, target, "executed"))
    write("by_pair", pd.concat([metrics.summary(g, target).assign(setup=a, side=b)
          for (a, b), g in scores.groupby(["setup","side"])], ignore_index=True))
    cal, bins = metrics.calibration(scores.dropna(subset=["p_tp"]))
    write("calibration", cal)
    write("reliability", bins)
    write("ablation", ablate(packs["pair"], test, known, target))
    write("coefficients", pd.DataFrame([{"key":key,"logit":label, **dict(zip(FEATURES, row, strict=True))}
          for key, grp in packs["pair"]["groups"].items() if "coef" in grp
          for label, row in zip(grp["classes"][-len(grp["coef"]):], grp["coef"], strict=True)]))
    unresolved = compare(packs, test, base[base.day.isin(target)], True)
    write("all_signals", unresolved)
    # Keep the reservation through the close, but never turn a missing exit into zero P&L.
    write("reserve_gaps", stats(unresolved[unresolved.id.isin(known.id)], target))
    write("excluded", base[base.day.isin(target) & ~base.id.isin(known.id)][["id","at","day","setup","side","failure"]])
    variants = {s:run.partition(run.merge(x,y,s), target) for s in (0,1,2)}
    common = set.intersection(*(set(f.id) for f in variants.values()))
    costs = []
    for s, frame in variants.items():
        same = frame[frame.id.isin(common)]
        for fee in (5.14, 7.71):
            labels = same.assign(commission=fee, net=(same.gross - same.slippage - fee).round(2))
            rerun = compare(packs, test, labels)
            metrics._check(rerun, target)
            costs.append(stats(rerun, target).assign(slip=s, fee=fee))
    write("costs", pd.concat(costs))
    wf = []
    for i in range(3, len(DAYS)):
        prior = run.partition(base, DAYS[:i], DAYS[i])
        newer = run.partition(base, [DAYS[i]])
        models = fit(prior)
        replay = compare(models, x[x.day == DAYS[i]], newer)
        wf.append(stats(replay, [DAYS[i]]).assign(day=DAYS[i], trained_through=DAYS[i-1]))
    write("walk_forward", pd.concat(wf))
    curves(scores)
    # Only after the diagnostics, train a distinct version on all resolved historical labels.
    upcoming = fit_registry(run.partition(base, DAYS))
    (OUT / "opening.json").write_bytes(encode(upcoming))
    write("inventory", pd.DataFrame([dict(key=k, n=g["n"], days=g["days"], trained="coef" in g,
          tp=g["counts"].get("TP",0), sl=g["counts"].get("SL",0), timeout=g["counts"].get("TIMEOUT",0),
          historical_n=packs["pair"]["groups"][k]["n"], historical_trained="coef" in packs["pair"]["groups"][k])
          for k,g in upcoming["groups"].items()]))
    manifest = {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (Q/"results/features.csv", Q/"results/paths.csv", Q/"protocol.json",
                          HERE/"protocol.json", HERE/"train.py", HERE/"compare.py", OUT/"opening.json",
                          ROOT/"apps/api/aht/quant_engine.py", ROOT/"apps/api/aht/quant_features.py")}
    (OUT/"manifest.json").write_bytes(encode(manifest))
    print(stats(scores, target).to_string(index=False))
    if publish:
        print(install(upcoming, ROOT / "var/quant"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Install reviewed scoring artifact locally, without veto.")
    main(parser.parse_args().install)
