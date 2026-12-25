"""Full dated TradingView archive. Simulate only forward predictions after a 30-session warm-up."""
from tv_check import (
    HERE,
    SCOPES,
    compare,
    dispatch,
    encode,
    fit_registry,
    load,
    pd,
    reports,
    require,
    summarize,
    training,
)

OUT = HERE / "results" / "tv_history"
WARMUP = 30
STEP = 20


def counts(frame):
    rows = []
    for model, data in frame.groupby("model", sort=False):
        trades = data[data.executed]
        win = trades.net > 0
        loss = trades.net < 0
        rows.append(dict(model=model, days=data.day.nunique(), traded_days=trades.day.nunique(),
                         **summarize(data), winners=int(win.sum()), losers=int(loss.sum()),
                         flat=int((trades.net == 0).sum()), winners_net=round(trades.loc[win,"net"].sum(),2),
                         losers_net=round(trades.loc[loss,"net"].sum(),2),
                         missing_model_trades=int(trades.p_tp.isna().sum()),
                         fees=round(trades.commission.sum(),2), slippage=round(trades.slippage.sum(),2)))
    return pd.DataFrame(rows)


def main():
    OUT.mkdir(exist_ok=True, parents=True)
    archive, days = load()
    plan = [dict(train=days[:i], evaluate=days[i:i+STEP]) for i in range(WARMUP, len(days), STEP)]
    (OUT / "plan.json").write_bytes(encode(dict(
        warmup=WARMUP, block=STEP, sessions=days, splits=plan, threshold=.51,
        source="Existing 1s TradingView technical proxies. Training on earlier TV days only. "
               "No live decision records or model transfer. 30/30. Incomplete paths excluded. "
               "Untrained pairs retain baseline. The simulation can send one at a time.",
        archive_baseline="All sessions, including warmup. Separate no-model ledger.")))
    baseline = dispatch(archive[archive.failure.eq("")].assign(accepted=True, p_tp=float("nan"), model="Baseline"))
    counts(baseline).to_csv(OUT/"all_days_baseline.csv",index=False)
    blocks = []
    for split in plan:
        train, test = split["train"], split["evaluate"]
        labels = training(archive, train, test)
        models = {scope: fit_registry(labels, scope, "tv") for scope in SCOPES[1:]}
        for name, frame in compare(archive, train, test, models):
            valid = frame[frame.failure.eq("")]
            blocks.append(dispatch(valid).assign(trained_through=train[-1], fold=test[0]))
        print(test[0],test[-1],flush=True)
    walk = pd.concat(blocks,ignore_index=True)
    require(not walk.duplicated(["id","model"]).any(), "duplicate opportunity")
    require(walk.groupby("id").size().eq(len(SCOPES)).all(), "unmatched opportunity")
    require((walk.trained_through < walk.day).all(), "future feature")
    require(walk.day.nunique() == len(days)-WARMUP, "incomplete evaluation days")
    require(walk.loc[walk.model.eq("Baseline"),"id"].tolist() ==
            baseline[baseline.day.isin(days[WARMUP:])].id.tolist(), "unmatched reference")
    result = counts(walk)
    result.to_csv(OUT/"summary.csv", index=False)
    for part, name in zip(reports(walk,days[WARMUP:],"walk_forward"),["inference","daily","pairs"],strict=True):
        part.to_csv(OUT/(name+".csv"),index=False)
    walk[walk.executed].to_csv(OUT/"trades.csv",index=False)
    scoped = walk[(walk.model == "pair") & walk.p_tp.notna()]
    counts(scoped).to_csv(OUT/"pair_scored_only.csv",index=False)
    print(result.to_string(index=False))
    print(counts(scoped).to_string(index=False))


if __name__ == "__main__":
    main()
