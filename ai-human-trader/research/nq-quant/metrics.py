"""Read-only scoring of matched NQ opportunities, never model or threshold selection.

Two distinct units are reported. The chronological ledger uses only fills that
the model could execute, whereas the signal ledger includes every independent
accepted path, including overlaps. All USD calculations use integer cents.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

SEED = 421
REPS = 10_000
BASE = "Baseline"
OUTCOMES = ("TP", "SL", "TIMEOUT")
DIMENSIONS = [("setup",), ("side",), ("setup", "side"), ("hour",), ("regime",), ("volatility",)]


def ratio(num, den):
    return float(num / den) if den else np.nan


def wilson(wins, n, z=1.959963984540054):
    """Descriptive interval only. Paired inference below resamples whole trading days."""
    if not n:
        return np.nan, np.nan
    p = wins / n
    mid = p + z * z / (2 * n)
    width = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    denom = 1 + z * z / n
    return max(0.0, (mid - width) / denom), min(1.0, (mid + width) / denom)


def _cents(x):
    return np.rint(np.asarray(x, dtype=float) * 100).astype(np.int64)


def _chronological(df):
    # Parsing avoids ordering equal seconds with and without fractional precision incorrectly.
    utc = pd.to_datetime(df["at"], utc=True, format="ISO8601")
    return df.iloc[utc.argsort(kind="stable")].reset_index(drop=True)


def _check(df, days):
    if df.empty or BASE not in set(df.model):
        raise ValueError("Missing baseline or signals")
    if list(days) != sorted(set(days)) or not set(df.day).issubset(days):
        raise ValueError("Trading days must be unique and ordered and contain all signals")
    if df[["day", "id", "at", "model", "accepted", "executed"]].isna().any().any():
        raise ValueError("Missing identifier or decision")
    if df.duplicated(["model", "id"]).any() or not set(df.outcome).issubset(OUTCOMES):
        raise ValueError("Duplicate signal or unlabelled outcome")
    if (df.executed & ~df.accepted).any():
        raise ValueError("Rejected signal marked executed")
    if not np.isfinite(df[["gross", "commission", "slippage", "net"]]).all().all():
        raise ValueError("Nonfinite path value")
    if not np.allclose(df.gross - df.commission - df.slippage, df.net, rtol=0, atol=0.005):
        raise ValueError("Gross does not reconcile with costs and net")
    if not df.groupby("id").size().eq(df.model.nunique()).all():
        raise ValueError("Models do not share the same signal IDs")
    cols = [
        "day",
        "at",
        "setup",
        "side",
        "hour",
        "regime",
        "volatility",
        "outcome",
        "net",
        "gross",
        "commission",
        "slippage",
    ]
    if df.groupby("id")[cols].nunique(dropna=False).gt(1).any().any():
        raise ValueError("Signal context or simulated fill differed by model")


def _loss_streak(pnl):
    # A flat trade breaks a losing streak.
    return int(np.diff(np.flatnonzero(np.r_[True, pnl >= 0, True])).max() - 1)


def _curve(pnl):
    wealth = np.r_[0, np.cumsum(pnl)]
    return wealth, np.maximum.accumulate(wealth) - wealth


def _daily_net(frame, days):
    return (
        pd.Series(_cents(frame.net), index=frame.day.to_numpy())
        .groupby(level=0)
        .sum()
        .reindex(days, fill_value=0)
        .to_numpy()
    )


def _stats(g, days, flag, base):
    passed = g.accepted.to_numpy(dtype=bool)
    fill = g[flag].to_numpy(dtype=bool)
    pnl_all = _cents(g.net)
    pnl = pnl_all[fill]
    outcome = g.outcome.to_numpy()
    tp = int(np.sum(fill & (outcome == "TP")))
    sl = int(np.sum(fill & (outcome == "SL")))
    trades = len(pnl)
    low, high = wilson(tp, tp + sl)
    gross = _cents(g.gross)[fill]
    commission = _cents(g.commission)[fill].sum()
    slippage = _cents(g.slippage)[fill].sum()
    net = pnl.sum()
    dd = _curve(pnl)[1].max()
    daily = _daily_net(g.loc[fill], days)
    # For fixed capital, dividing daily P&L by that constant cancels from both ratios.
    std = daily.std(ddof=1) if len(daily) > 1 else 0
    downside = np.sqrt(np.square(np.minimum(daily, 0).astype(float)).mean())
    pos = pnl[pnl > 0].sum()
    neg = -pnl[pnl < 0].sum()
    result = dict(
        model=g.model.iloc[0],
        signals=len(g),
        accepted=int(passed.sum()),
        rejected=int((~passed).sum()),
        blocked=int((passed & ~fill).sum()),
        trades=trades,
        tp=tp,
        sl=sl,
        other=trades - tp - sl,
        win_rate=ratio(tp, tp + sl),
        tp_rate=ratio(tp, trades),
        positive_rate=ratio((pnl > 0).sum(), trades),
        win_low=low,
        win_high=high,
        gross_profit=gross[gross > 0].sum() / 100,
        gross_loss=gross[gross < 0].sum() / 100,
        gross=gross.sum() / 100,
        commission=commission / 100,
        slippage=slippage / 100,
        costs=(commission + slippage) / 100,
        net=net / 100,
        profit_factor=ratio(pos, neg) if neg or not pos else np.inf,
        max_drawdown=dd / 100,
        avg_net=ratio(net / 100, trades),
        ev=g.loc[fill, "ev"].mean(),
        coverage=ratio(trades, len(g)),
        net_per_signal=ratio(net / 100, len(g)),
        loss_streak=_loss_streak(pnl),
        sharpe=ratio(np.sqrt(252) * daily.mean(), std),
        sortino=ratio(np.sqrt(252) * daily.mean(), downside),
        recovery=ratio(net, dd),
        winning_days=int((daily > 0).sum()),
        losing_days=int((daily < 0).sum()),
        flat_days=int((daily == 0).sum()),
        rejected_tp=int(np.sum(~passed & (outcome == "TP"))),
        rejected_sl=int(np.sum(~passed & (outcome == "SL"))),
        rejected_other=int(np.sum(~passed & (outcome == "TIMEOUT"))),
        rejected_losses=-pnl_all[(~passed) & (pnl_all < 0)].sum() / 100,
        rejected_profits=pnl_all[(~passed) & (pnl_all > 0)].sum() / 100,
    )
    if base is not None:
        # Only baseline trades that actually disappeared count as savings. A
        # replacement entry can also displace a later, still-approved baseline trade.
        old = g.id.isin(base.index).to_numpy()
        lost = old & ~fill
        extra = ~old & fill
        saved = -pnl_all[lost & (pnl_all < 0)].sum()
        missed = pnl_all[lost & (pnl_all > 0)].sum()
        added = pnl_all[extra].sum()
        improvement = net - _cents(base.net).sum()
        if improvement != saved - missed + added:
            raise ValueError("Signal pairing does not reconcile the P&L difference")
        result.update(
            retention=ratio(trades, len(base)),
            kept_fraction=ratio((old & fill).sum(), len(base)),
            improvement=improvement / 100,
            saved_loss=saved / 100,
            missed_profit=missed / 100,
            missed_tp=int(np.sum(lost & (outcome == "TP"))),
            saved_sl=int(np.sum(lost & (outcome == "SL"))),
            baseline_rejected_tp=int(np.sum(old & ~passed & (outcome == "TP"))),
            baseline_rejected_sl=int(np.sum(old & ~passed & (outcome == "SL"))),
            displaced=int(np.sum(lost & passed)),
            extra_trades=int(extra.sum()),
            extra_tp=int(np.sum(extra & (outcome == "TP"))),
            extra_sl=int(np.sum(extra & (outcome == "SL"))),
            extra_net=added / 100,
        )
    return result


def summary(df, days, flag="executed"):
    """Compute ledgers on matched opportunities. Use accepted for the independent ledger."""
    ordered = _chronological(df)
    base = (
        ordered.loc[(ordered.model == BASE) & ordered[flag]].set_index("id")
        if BASE in set(df.model)
        else None
    )
    return pd.DataFrame([_stats(g, days, flag, base) for _, g in ordered.groupby("model", sort=False)])


def _daily(df, days, flag):
    parts = {}
    for name, g in df.groupby("model", sort=False):
        fills = g.loc[g[flag]]
        tab = pd.DataFrame(index=pd.Index(days, name="day"))
        tab["signals"] = g.groupby("day").size().reindex(days, fill_value=0)
        for key, label in zip(OUTCOMES, ("tp", "sl", "other")):
            tab[label] = fills.outcome.eq(key).groupby(fills.day).sum().reindex(days, fill_value=0)
        tab["net"] = _daily_net(fills, days) / 100
        tab["model"] = name
        parts[name] = tab
    ref = parts[BASE][["tp", "sl", "other", "net"]].add_prefix("baseline_")
    data = pd.concat([tab.join(ref) for tab in parts.values()]).reset_index()
    data["difference"] = (data.net - data.baseline_net).round(2)
    return data.sort_values("day", kind="stable")


def _holm(p):
    p = np.asarray(p, dtype=float)
    order = np.argsort(p)
    corrected = np.empty_like(p)
    corrected[order] = np.minimum(1.0, np.maximum.accumulate(p[order] * np.arange(len(p), 0, -1)))
    return corrected


def _paired_p(delta):
    """Two-sided daily sign-flip null under exchangeability of paired model labels."""
    d = delta[delta != 0]
    n = len(d)
    if not n:
        return 1.0, "all_tied"
    if n <= 16:
        masks = np.arange(2**n)[:, None] >> np.arange(n)
        sims = (2 * (masks & 1) - 1) @ d
        return float((np.abs(sims) >= abs(d.sum())).mean()), "exact"
    signs = 2 * np.random.default_rng(SEED + 1).integers(0, 2, (REPS, n), dtype=np.int8) - 1
    return (1 + int((np.abs(signs @ d) >= abs(d.sum())).sum())) / (REPS + 1), "monte_carlo"


def _permutation_dd(df, days, flag, perms):
    """Permute day order preserving each day's entire intraday trade path."""
    paths = {day: _curve(_cents(g.net)) for day, g in df.loc[df[flag]].groupby("day")}
    desc = np.zeros((len(days), 4), dtype=np.int64)
    for i, day in enumerate(days):
        if day in paths:
            eq, dd = paths[day]
            desc[i] = eq[-1], eq.min(), eq.max(), dd.max()
    total, low, high, intra = desc.T
    start = np.cumsum(total[perms], axis=1) - total[perms]
    peaks = np.maximum.accumulate(start + high[perms], axis=1)
    previous = np.pad(peaks[:, :-1], ((0, 0), (1, 0)))
    cross = previous - (start + low[perms])
    max_dd = np.maximum(intra.max(), cross.max(axis=1))
    return np.quantile(max_dd, [0.5, 0.95]) / 100


def _inference(df, daily, days, flag):
    rng = np.random.default_rng(SEED)
    n = len(days)
    sample = rng.integers(0, n, (REPS, n))
    permutations = rng.random((REPS, n)).argsort(axis=1)
    rows = []
    for name, g in df.groupby("model", sort=False):
        if name == BASE:
            continue
        tab = daily.loc[daily.model == name]
        delta = _cents(tab.difference)
        sim_delta = delta[sample].sum(axis=1) / 100
        counts = tab.signals.to_numpy()[sample].sum(axis=1)
        ci_low, ci_high = np.quantile(sim_delta, [0.025, 0.975])
        per = sim_delta[counts > 0] / counts[counts > 0]
        low_s, high_s = np.quantile(per, [0.025, 0.975])
        pvalue, method = _paired_p(delta)
        extreme = int(np.argmax(np.abs(delta)))
        median_dd, stress_dd = _permutation_dd(g, days, flag, permutations)
        rows.append(
            dict(
                model=name,
                days=n,
                active_days=int((delta != 0).sum()),
                days_ahead=int((delta > 0).sum()),
                days_behind=int((delta < 0).sum()),
                days_tied=int((delta == 0).sum()),
                improvement=delta.sum() / 100,
                ci_low=ci_low,
                ci_high=ci_high,
                per_signal=ratio(delta.sum() / 100, tab.signals.sum()),
                per_signal_low=low_s,
                per_signal_high=high_s,
                probability_better=(sim_delta > 0).mean(),
                probability_tied=(sim_delta == 0).mean(),
                p_value=pvalue,
                p_method=method,
                extreme_day=days[extreme],
                without_extreme=(delta.sum() - delta[extreme]) / 100,
                dd_mc_median=median_dd,
                dd_mc_p95=stress_dd,
                draws=REPS,
                seed=SEED,
            )
        )
    result = pd.DataFrame(rows)
    if rows:
        result["p_holm"] = _holm(result.p_value)
        # A degenerate few-day bootstrap is never evidence of superiority.
        result["few_active_days"] = result.active_days < 10
        result["positive_evidence"] = (result.p_holm < 0.05) & (result.ci_low > 0) & ~result.few_active_days
    return result


def calibration(df):
    """All scored opportunities, including rejected ones. Binary endpoint is TP vs all others."""
    from sklearn.metrics import auc, average_precision_score, precision_recall_curve, roc_auc_score

    scores, bins = [], []
    for model, group in df.groupby("model", sort=False):
        p = group[["p_tp", "p_sl", "p_timeout"]].to_numpy(dtype=float)
        if model == BASE and np.isnan(p).all():
            continue
        if (
            not np.isfinite(p).all()
            or (p < 0).any()
            or (p > 1).any()
            or not np.allclose(p.sum(axis=1), 1.0, atol=1e-7, rtol=0)
        ):
            raise ValueError(f"Invalid probabilities for {model}")
        y = (group.outcome.to_numpy()[:, None] == np.array(OUTCOMES)).astype(float)
        target, pred = y[:, 0], p[:, 0]
        if target.min() != target.max():
            roc = roc_auc_score(target, pred)
            ap = average_precision_score(target, pred)
            precision, recall, _ = precision_recall_curve(target, pred)
            pr = auc(recall, precision)
        else:
            roc = ap = pr = np.nan
        ix = np.minimum(9, np.floor(pred * 10).astype(int))
        ece = 0.0
        # Resample complete sessions for each bin; report support explicitly.
        # Empty resamples do not identify a conditional success probability.
        day_ids, all_days = pd.factorize(group.day, sort=True)
        day_count = len(all_days)
        blocks = np.random.default_rng(SEED).integers(0, day_count, (REPS, day_count))
        for b in np.unique(ix):
            use = ix == b
            n = int(use.sum())
            wins = int(target[use].sum())
            lo, hi = wilson(wins, n)
            probability = pred[use].mean()
            actual = wins / n
            ece += n * abs(actual - probability) / len(group)
            totals = np.bincount(day_ids[use], minlength=day_count)
            successes = np.bincount(day_ids[use], weights=target[use], minlength=day_count)
            sim_n = totals[blocks].sum(axis=1)
            sim_k = successes[blocks].sum(axis=1)
            valid = sim_n > 0
            active = int((totals > 0).sum())
            limits = (
                np.quantile(sim_k[valid] / sim_n[valid], [0.025, 0.975]) if active >= 2 else (np.nan, np.nan)
            )
            bins.append(
                dict(
                    model=model,
                    lower=b / 10,
                    upper=(b + 1) / 10,
                    count=n,
                    tp=wins,
                    mean_probability=probability,
                    actual_rate=actual,
                    win_low=lo,
                    win_high=hi,
                    days_with_signals=active,
                    day_low=limits[0],
                    day_high=limits[1],
                    nonempty_draws=int(valid.sum()),
                )
            )
        binary_true_p = np.where(target > 0, pred, 1 - pred)
        scores.append(
            dict(
                model=model,
                signals=len(group),
                brier=np.mean((target - pred) ** 2),
                log_loss=-np.log(np.maximum(binary_true_p, 1e-15)).mean(),
                roc_auc=roc,
                pr_auc=pr,
                average_precision=ap,
                ece=ece,
                mean_probability=pred.mean(),
                actual_rate=target.mean(),
                multiclass_brier=np.mean(((y - p) ** 2).sum(axis=1)),
                multiclass_log_loss=-np.log(np.maximum((p * y).sum(axis=1), 1e-15)).mean(),
            )
        )
    return pd.DataFrame(scores), pd.DataFrame(bins)


def _charts(df, bins, days, out):
    # Figure works headlessly with no interactive window, GUI event loop or server.
    from matplotlib.figure import Figure

    models = list(df.model.unique())
    colors = dict(
        zip(models, ("#102f4d", "#a05195", "#107870", "#e4762a", "#4787b7", "#c14261", "#76992b", "#553e99"))
    )
    paths = pd.DataFrame()
    for model, g in df.groupby("model", sort=False):
        eq, dd = _curve(_cents(g.net.where(g.executed, 0)))
        paths[model] = eq / 100
        paths[model + "_dd"] = -dd / 100
    for filename, suffix, title in [
        ("equity", "", "Cumulative net P&L"),
        ("drawdown", "_dd", "Drawdown from peak"),
    ]:
        fig = Figure(figsize=(11, 5), layout="constrained")
        ax = fig.subplots()
        ax.grid(axis="y", color="#e1e6ec")
        ax.axhline(0, color="#687483", lw=0.7)
        seen = {}
        for model in models:
            key = tuple(paths[model + suffix])
            seen.setdefault(key, []).append(model)
        for i, matched in enumerate(seen.values()):
            model = matched[0]
            y = paths[model + suffix]
            ax.step(
                y.index,
                y,
                where="post",
                color=colors.get(model),
                label=model
                if len(matched) == 1
                else f"{len(matched)} identical curves\n" + "\n".join(matched),
                lw=2.4 if model == BASE else 1.5,
                ls=["-", "--", ":", "-."][i % 4],
            )
        ax.set_title(f"NQ   |   {title}   |   {days[0]} – {days[-1]}", loc="left")
        ax.set_xlabel("Original signal index, chronological fills")
        ax.set_ylabel("USD")
        ax.legend(loc="upper left", bbox_to_anchor=(1, 1), frameon=False)
        fig.savefig(out / (filename + ".png"), dpi=140)
    if bins.empty:
        return
    nrows = (bins.model.nunique() + 2) // 3
    fig = Figure(figsize=(11, 3.3 * nrows), layout="constrained")
    axes = fig.subplots(nrows, 3, squeeze=False).ravel()
    for ax in axes:
        ax.set_visible(False)
    for ax, (model, group) in zip(axes, bins.groupby("model", sort=False)):
        ax.set_visible(True)
        ax.plot([0, 1], [0, 1], ls="--", lw=1, color="#687483")
        x, y = group.mean_probability, group.actual_rate
        enough = group.days_with_signals > 1
        ax.vlines(
            x[enough], group.day_low[enough], group.day_high[enough], color=colors.get(model), alpha=0.55
        )
        ax.plot(x, y, lw=1, color=colors.get(model))
        ax.scatter(x, y, s=15 + 130 * (group["count"] / group["count"].sum()), color=colors.get(model))
        ax.set(xlim=(0, 1), ylim=(0, 1), title=model, xlabel="Predicted P(TP)", ylabel="Observed TP rate")
        ax.grid(alpha=0.2)
    fig.suptitle(
        "NQ   |   P(TP) reliability by 10% bin   |   Point size reflects count, bars show day bootstrap 95% if >1 day"
    )
    fig.savefig(out / "reliability.png", dpi=140)


def evaluate(df, days, out):
    """Write independent and chronological ledgers for a frozen out-of-sample period."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    days = list(days)
    _check(df, days)
    df = _chronological(df)
    # A shared at/id order also aligns simultaneous opportunities in the two ledgers.
    df = df.assign(_utc=pd.to_datetime(df["at"], utc=True, format="ISO8601"))
    df = df.sort_values(["_utc", "id"], kind="stable").drop(columns="_utc")

    def save(table, name):
        table.to_csv(out / f"{name}.csv", index=False, float_format="%.10g", encoding="utf-8-sig")

    chrono = summary(df, days)
    save(chrono, "comparison")
    save(summary(df, days, "accepted"), "independent")
    for flag, prefix in [("executed", ""), ("accepted", "independent_")]:
        daily = _daily(df, days, flag)
        save(daily, prefix + "daily")
        save(_inference(df, daily, days, flag), prefix + "significance")
    by = []
    for dims in DIMENSIONS:
        for keys, group in df.groupby(list(dims), dropna=False, sort=False):
            tab = summary(group, days)
            tab.insert(0, "dimension", "+".join(dims))
            tab.insert(1, "value", " / ".join(map(str, keys)))
            by.append(tab)
    save(pd.concat(by, ignore_index=True), "breakdowns")
    scores, bins = calibration(df)
    save(scores, "calibration")
    save(bins, "calibration_curve")
    _charts(df, bins, days, out)
    return chrono
