"""Chronological diagnostics on separate TradingView one-second technical proxies.

Run tv_archive.py first. Never train on NinjaTrader decisions or export to live.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from train import FEATURES, encode, fit_registry, np, pd, predict

HERE = Path(__file__).resolve().parent
INPUT = HERE / "tv_data"
OUTPUT = HERE / "results" / "tv"
S = 10_000_000
NY = "America/New_York"
SCOPES = ("Baseline", "pooled", "setup", "pair")
INPUTS = ["id", "day", "setup", "side", *FEATURES]
AMBIGUOUS = ("exit_gap", "same_second_both")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def audit(f, coverage):
    """Reject altered calendars, shifted/duplicate IDs and mismatched execution paths."""
    require(coverage.day.is_unique and coverage.day.is_monotonic_increasing, "Invalid calendar")
    cal = coverage[coverage.status == "complete"].set_index("day")
    require(((cal.missing == 0) & (cal.conflicts == 0)).all(), "Coverage gaps")
    require(
        f.day.isin(cal.index).all() and (f.day.map(cal.contract) == f.contract).all(), "Invalid contract/day"
    )
    require(f.id.is_unique and (f.source == "tv_1s_technical_proxy").all(), "Duplicate ID or mixed source")
    require(f.side.isin(["LONG", "SHORT"]).all(), "Invalid side")
    require(f.setup.isin(["breakout", "sweep", "sir", "breaker_block"]).all(), "Unknown setup")
    t = pd.to_datetime(f.stamp // S, unit="s", utc=True)
    ny = t.dt.tz_convert(NY)
    sec = ny.dt.hour * 3600 + ny.dt.minute * 60 + ny.dt.second
    require(
        (
            (ny.dt.strftime("%Y-%m-%d") == f.day)
            & (ny.dt.day_of_week < 5)
            & (sec >= 34200)
            & (sec < 57600)
            & (f.stamp % (15 * S) == 0)
        ).all(),
        "NY session mismatch",
    )
    require((f["at"] == t.dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")).all(), "UTC timestamp mismatch")
    require(((f.send == f.stamp + S) & (f.snapshot == f.stamp)).all(), "Dispatch clock mismatch")
    key = (
        "tv-"
        + f.contract
        + "-"
        + (f.stamp // S).astype(str)
        + "-"
        + f.setup
        + "-"
        + f.side.map({"LONG": "BUY", "SHORT": "SELL"})
    )
    require((key == f.id).all(), "Signal ID mismatch")
    valid = f.failure == ""
    for rows, field in ((f, "candidates"), (f[valid], "valid")):
        require(
            (rows.groupby("day").size().reindex(cal.index, fill_value=0) == cal[field]).all(),
            "Candidate count mismatch",
        )
    require(
        f.failure.isin(
            [
                "",
                *AMBIGUOUS,
                "entry_gap",
                "incomplete_features",
                "stale_last",
                "dispatch_no_print",
                "structure_expired",
                "breakout_lost_or_extended",
            ]
        ).all(),
        "Unknown data exclusion",
    )
    opened = valid | f.failure.isin(AMBIGUOUS)
    closed = valid | (f.failure == "same_second_both")
    require(
        (f.fill_stamp.notna() == opened).all() and (f.exit_stamp.notna() == closed).all(), "Invalid gap flags"
    )
    require(
        (f.outcome.isin(["TP", "SL", "TIMEOUT"]) == valid).all() and f.outcome[~valid].isna().all(),
        "Invalid labels",
    )
    f = f.assign(session_end=f.stamp + (61200 - sec.astype("int64")) * S)
    require(
        ((f.fill_stamp[opened] >= f.send[opened]) & (f.fill_stamp[opened] <= f.stamp[opened] + 4 * S)).all(),
        "Fill timing",
    )
    require(
        (
            (f.exit_stamp[closed] > f.fill_stamp[closed]) & (f.exit_stamp[closed] <= f.session_end[closed])
        ).all(),
        "Cross-session label",
    )
    x = f[opened]
    sign = np.where(x.side == "LONG", 1, -1)
    require(np.isfinite(x[list(FEATURES)].to_numpy(float)).all(), "Feature gaps")
    require(
        ((x.target - x.entry_price) * sign == 7.5).all() and ((x.entry_price - x.stop) * sign == 7.5).all(),
        "Wrong bracket",
    )
    x = f[valid]
    sign = np.where(x.side == "LONG", 1, -1)
    move = (x.exit_price - x.entry_price) * sign
    require(
        ((x.outcome != "TP") | (move == 7.5)).all() and ((x.outcome != "SL") | (move <= -7.75)).all(),
        "Invalid barrier fill",
    )
    require(
        np.allclose(x.commission, 5.14)
        and np.allclose(x.slippage, np.where(x.outcome == "TP", 5, 10))
        and np.allclose(x.net, x.gross - x.commission - x.slippage)
        and np.allclose(x.net, move * 20 - x.commission),
        "PnL inconsistent with fills or fees",
    )
    return f.sort_values(["stamp", "id"]).reset_index(drop=True), cal.index.tolist()


def load():
    meta = json.loads((INPUT / "provenance.json").read_text("utf8"))
    hashes = {Path(k).name: v for k, v in meta["sha256"].items()}
    for path in [INPUT / "coverage.csv", INPUT / "paths.csv", HERE / "tv_archive.py"]:
        require(digest(path) == hashes[path.name], f"Source changed: {path.name}")
    f = pd.read_csv(INPUT / "paths.csv", dtype={"fill_stamp": "Int64", "exit_stamp": "Int64"})
    f["failure"] = f.failure.fillna("")
    return audit(f, pd.read_csv(INPUT / "coverage.csv"))


def splits(days):
    """One frozen validation/test pair and four non-overlapping chronological test folds."""
    require(len(days) >= 10 and sorted(set(days)) == days, "Need at least ten ordered unique sessions")
    cut = [len(days) * k // 10 for k in range(6, 11)]
    plans = {"validation": (days[: cut[0]], days[cut[0] : cut[2]]), "test": (days[: cut[0]], days[cut[2] :])}
    for i, (a, b) in enumerate(zip(cut, cut[1:])):
        plans[f"wf{60 + 10 * i}"] = days[:a], days[a:b]
    return plans


def training(f, train_days, eval_days):
    require(train_days[-1] < eval_days[0], "Split leakage")
    # All features start within the day, well after 09:00. Purge by label availability too.
    end = pd.Timestamp(train_days[-1] + " 17:00", tz=NY).timestamp()
    next_open = pd.Timestamp(eval_days[0] + " 09:00", tz=NY).timestamp()
    limit = int(min(end, next_open - 300)) * S
    return f.loc[
        f.day.isin(train_days) & (f.failure == "") & (f.exit_stamp <= limit), [*INPUTS, "outcome", "net"]
    ]


def dispatch(frame, reserve=False):
    """Block at signal time. Exit stamp is the exclusive end of the last occupied second."""
    require(frame.stamp.is_monotonic_increasing, "Signals out of order")
    busy = -1
    reason = []
    for accepted, stamp, failure, exit_time, end in zip(
        frame.accepted, frame.stamp, frame.failure, frame.exit_stamp, frame.session_end, strict=True
    ):
        if not reserve and failure:
            why = failure
        elif not accepted:
            why = "model_filter"
        elif stamp < busy:
            why = "position_open_or_pending"
        else:
            why = failure
            busy = int(end if failure == "exit_gap" else exit_time)
        reason.append(why)
    return frame.assign(skip=reason, executed=np.asarray(reason) == "")


def compare(f, train_days, eval_days, packs):
    test = f.loc[f.day.isin(eval_days) & f.failure.isin(["", *AMBIGUOUS])]
    require(not test.empty and train_days[-1] < eval_days[0], "Invalid test window")
    # The scorer never sees an outcome, execution price, failure flag or exit time.
    inputs = test[INPUTS]
    for model in SCOPES:
        if model == "Baseline":
            scored = test.assign(accepted=True, reason="baseline", p_tp=np.nan)
        else:
            pred = predict(packs[model], inputs)
            require(pred.index.equals(inputs.index), "Score order mismatch")
            scored = test.join(pred)
        yield model, scored.assign(model=model)


def summarize(g):
    trades = g[g.executed]
    equity = np.r_[0.0, trades.net.cumsum().to_numpy()]
    counts = trades.outcome.value_counts()
    count = len(trades)
    return dict(
        candidates=len(g),
        scored=int(g.p_tp.notna().sum()),
        accepted=int(g.accepted.sum()),
        busy=int((g.skip == "position_open_or_pending").sum()),
        trades=count,
        TP=int(counts.get("TP", 0)),
        SL=int(counts.get("SL", 0)),
        TIMEOUT=int(counts.get("TIMEOUT", 0)),
        net=round(float(trades.net.sum()), 2),
        avg=round(float(trades.net.mean()), 2) if count else None,
        max_dd=round(float(np.max(np.maximum.accumulate(equity) - equity)), 2),
    )


def paired(daily, days, model):
    """Resample paired whole days, retaining zero-trade days and serial ordering within a day."""
    net = daily.pivot(index="day", columns="model", values="net").reindex(days).fillna(0.0)
    indices = np.random.default_rng(421).integers(0, len(days), size=(5000, len(days)))
    result = dict(days=len(days))
    # A high delta vs a losing scanner can simply mean fewer trades. Include cash and setup-only.
    for name, base in (("base", net.Baseline), ("setup", net.setup), ("cash", 0.0)):
        delta = (net[model] - base).to_numpy()
        left, right = np.quantile(delta[indices].mean(axis=1), [0.025, 0.975])
        if name == "base":
            result.update(
                better=int((delta > 0).sum()), worse=int((delta < 0).sum()), tied=int((delta == 0).sum())
            )
        result[f"delta_vs_{name}"] = round(float(delta.sum()), 2)
        result[f"daily_vs_{name}_ci_low"] = round(float(left), 2)
        result[f"daily_vs_{name}_ci_high"] = round(float(right), 2)
    return result


def reports(frame, days, split):
    daily, per_pair, total = [], [], []
    for model, g in frame.groupby("model", sort=False):
        aggregates = {d: summarize(day) for d, day in g.groupby("day")}
        empty = summarize(g.iloc[:0])
        daily.extend(dict(split=split, model=model, day=d, **aggregates.get(d, empty)) for d in days)
        for (setup, side), rows in g.groupby(["setup", "side"]):
            per_pair.append(dict(split=split, model=model, setup=setup, side=side, **summarize(rows)))
        total.append(dict(split=split, model=model, **summarize(g)))
    days_df = pd.DataFrame(daily)
    for row in total:
        row.update(paired(days_df, days, row["model"]))
    pairs = pd.DataFrame(per_pair)
    for table, keys in ((days_df, ["day"]), (pairs, ["setup", "side"])):
        baseline = table[table.model == "Baseline"].set_index(keys)
        reference = table[keys].join(baseline, on=keys)
        for col in ("net", "trades", "TP", "SL"):
            table["delta_" + col] = (table[col] - reference[col]).round(2)
    return pd.DataFrame(total), days_df, pairs


def run(out=OUTPUT):
    f, days = load()
    plans = splits(days)
    out.mkdir(exist_ok=True, parents=True)
    protocol = dict(
        inputs=digest(INPUT / "provenance.json"),
        code={p.name: digest(p) for p in [Path(__file__), HERE / "train.py", HERE / "protocol.json"]},
        days=days,
        diagnostic="Reused 1s TradingView technical proxies only, independent of actual decisions and live export.",
        split="Floor deciles. Train at 60% then freeze for validation and test. No threshold tuning. "
        "Separate expanding walk-forward refit on past sessions only. Walk-forward overlaps fixed dates.",
        execution="See tv_data/provenance.json. 1 NQ 30/30. One slot from decision to exclusive exit, ID tie-break. "
        "Closed paths shared. Exclusions counted in exclusions.csv. Missing models pass through. "
        "Sensitivity reserves gaps to 17:00 and same-second ties until end of hit second. "
        "Sensitivity net excludes these unknown outcomes, it is not a bound on missing PnL.",
        ci="5,000 paired-day draws seed 421. Percentile 95% USD/day vs technical Baseline, setup-only and cash. "
        "No multiplicity adjustment. Daily and pair deltas compare to the same technical Baseline.",
        plans={k: dict(train=a, evaluate=b) for k, (a, b) in plans.items()},
    )
    (out / "splits.json").write_bytes(encode(protocol))
    exclusions, summaries, sensitivities, walks = [], [], [], []
    last_train = None
    for name, (train_days, eval_days) in plans.items():
        if last_train != train_days:
            train = training(f, train_days, eval_days)
            packs = {m: fit_registry(train, m, "tv") for m in SCOPES[1:]}
            last_train = train_days
        require(all(p["source"] == "tv" for p in packs.values()), "Unexpected model source")
        test = f[f.day.isin(eval_days)]
        counts = test.failure.replace("", "resolved").value_counts().to_dict()
        exclusions.append(dict(split=name, total=len(test), train_n=len(train), **counts))
        blocks = []
        for model, scores in compare(f, train_days, eval_days, packs):
            main = dispatch(scores.loc[scores.failure == ""])
            sensitivity = dispatch(scores, reserve=True)
            sensitivities.append(
                dict(
                    split=name,
                    model=model,
                    **summarize(sensitivity),
                    unresolved_gap=int((sensitivity.skip == "exit_gap").sum()),
                    unresolved_tie=int((sensitivity.skip == "same_second_both").sum()),
                )
            )
            blocks.append(main)
        frame = pd.concat(blocks, ignore_index=True)
        summaries.append(reports(frame, eval_days, name))
        if name.startswith("wf"):
            walks.append(frame)
        print(name, "train", len(train), "test", counts, flush=True)
    walk_days = [d for k, (_, test_days) in plans.items() if k.startswith("wf") for d in test_days]
    walk = pd.concat(walks, ignore_index=True)
    require(not walk.duplicated(["id", "model"]).any(), "Overlapping walk-forward tests")
    summaries.append(reports(walk, walk_days, "walk_forward"))
    pd.DataFrame(exclusions).fillna(0).to_csv(out / "exclusions.csv", index=False)
    pd.DataFrame(sensitivities).to_csv(out / "sensitivity.csv", index=False)
    for i, file in enumerate(("summary", "daily", "pairs")):
        combined = pd.concat([s[i] for s in summaries], ignore_index=True)
        combined.to_csv(out / f"{file}.csv", index=False)
        if i == 0:
            print(combined[combined.split.isin(["test", "walk_forward"])].to_string(index=False))


if __name__ == "__main__":
    run()
