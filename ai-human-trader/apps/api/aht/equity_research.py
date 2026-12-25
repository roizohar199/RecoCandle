"""Compare futures-only and stock-assisted NQ signals on synchronized one-minute CSV files."""

import argparse
import asyncio
import csv
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from numpy.typing import NDArray

from .equities import SYMBOLS, equity_context, return_bps
from .lean import ChartObserver, LeanSettings
from .vision import ChartInput

MINUTE = 60
LOOKBACK = 5
HOLD = 3
COST_POINTS = 2 * 0.25 + 2 * 1.55 / 20
EARLY_LOOKBACK = ("1h", 60), ("15m", 15), ("5m", 5), ("1m", 1)
NEW_YORK = ZoneInfo("America/New_York")
DEFAULT_RESEARCH_SYMBOLS = ("NVDA", "AAPL", "TSLA", "MSFT", "AMZN", "GOOG", "META", "AMD", "AVGO")
FloatArray = NDArray[np.float64]


@dataclass(frozen=True)
class Bar:
    opening: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Sample:
    timestamp: int
    day: date
    known_price: float
    outcome_points: float
    nq: tuple[float, ...]
    equities: tuple[float, ...]


def load_bars(path: Path, omitted: dict[str, int]) -> dict[int, Bar]:
    bars = {}
    seen = set()
    rejected = 0
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            dt = datetime.fromisoformat(row["datetime"])
            if dt.utcoffset() is None or dt.second or dt.microsecond:
                raise ValueError(f"{path.name} requires minute-open timestamps with an explicit UTC offset")
            local = dt.astimezone(NEW_YORK)
            wall = local.hour * 60 + local.minute
            if local.weekday() >= 5 or not 570 <= wall < 960:
                continue
            stamp = int(dt.timestamp())
            if stamp in seen:
                raise ValueError(f"{path.name} contains duplicate minute timestamps")
            seen.add(stamp)
            values = tuple(float(row[key]) for key in ("open", "high", "low", "close", "volume"))
            opening, high, low, close, volume = values
            if (not all(np.isfinite(values)) or volume < 0
                or not 0 < low <= min(opening, close) <= max(opening, close) <= high):
                rejected += 1
                continue
            bars[stamp] = Bar(opening, high, low, close, volume)
    if rejected:
        omitted[path.stem] = rejected
    return bars


def windows(nq: dict[int, Bar], stocks: dict[str, dict[int, Bar]]) -> tuple[list[Sample], list[list[float]]]:
    shared = sorted(nq.keys() & set.intersection(*(set(bars) for bars in stocks.values())))
    days = {stamp: datetime.fromtimestamp(stamp, NEW_YORK).date() for stamp in nq}
    aligned = set(shared)
    returns = {stamp: (return_bps(nq[stamp].close, nq[stamp - MINUTE].close), *(
        return_bps(bars[stamp].close, bars[stamp - MINUTE].close) for bars in stocks.values()))
        for stamp in shared if stamp - MINUTE in aligned and days[stamp - MINUTE] == days[stamp]}
    correlations: list[list[float]] = []
    for lag in range(-3, 4):
        pairs = [(returns[stamp + lag * MINUTE][0], *values[1:]) for stamp, values in returns.items()
                 if stamp + lag * MINUTE in returns and days[stamp + lag * MINUTE] == days[stamp]]
        if len(pairs) < 2:
            raise ValueError("Insufficient overlapping futures and equity minute data")
        values = np.array(pairs, dtype=float)
        with np.errstate(invalid="ignore", divide="ignore"):
            corr = np.corrcoef(np.column_stack((values, values[:, 1:].mean(axis=1))).T)[0, 1:]
        if not np.isfinite(corr).all():
            raise ValueError("Price history has constant returns for one or more instruments")
        correlations.append([float(lag), float(len(pairs)), *np.round(corr, 5).tolist()])

    samples = []
    for stamp in returns:
        # Three-minute exit windows are disjoint and always lie within the same trading day.
        if ((stamp // MINUTE) % HOLD or any(stamp - j * MINUTE not in returns for j in range(LOOKBACK))
            or any(days.get(stamp + j * MINUTE) != days[stamp] for j in range(-LOOKBACK, HOLD + 1))):
            continue
        entry = nq[stamp + MINUTE].opening
        exit_price = nq[stamp + HOLD * MINUTE].close
        samples.append(Sample(stamp, days[stamp], nq[stamp].close, exit_price - entry,
                              tuple(returns[stamp - j * MINUTE][0] for j in range(LOOKBACK)), returns[stamp][1:]))
    return samples, correlations


def train_predict(x: FloatArray, y: FloatArray, future: FloatArray) -> FloatArray:
    center = x.mean(axis=0)
    scale = x.std(axis=0)
    scale[scale < 1e-9] = 1
    normalized = (x - center) / scale
    penalty = np.eye(x.shape[1]) * len(x) * 0.01
    coefficients = np.linalg.solve(normalized.T @ normalized + penalty, normalized.T @ (y - y.mean()))
    return np.asarray((future - center) / scale @ coefficients + y.mean(), dtype=float)


def evaluate_actions(actions: FloatArray, samples: list[Sample]) -> tuple[dict[str, Any], FloatArray]:
    pnl = (np.asarray([sample.outcome_points for sample in samples]) * actions - COST_POINTS * abs(actions)) * 20
    selected = pnl[actions != 0]
    return {"trades": len(selected), "wins": int(sum(selected > 0)),
            "net_usd": round(float(selected.sum()), 2),
            "mean_usd": round(float(selected.mean()), 2) if len(selected) else None}, pnl


def compare(baseline: FloatArray, equities: FloatArray, samples: list[Sample]) -> dict[str, Any]:
    base, base_pnl = evaluate_actions(baseline, samples)
    extra, extra_pnl = evaluate_actions(equities, samples)
    daily: dict[date, float] = {}
    for sample, difference in zip(samples, extra_pnl - base_pnl, strict=True):
        daily[sample.day] = daily.get(sample.day, 0.0) + difference
    values = np.asarray(list(daily.values()))
    interval = None
    if len(values) >= 10:
        draws = np.random.default_rng(1782).choice(values, size=(4000, len(values)), replace=True).sum(axis=1)
        interval = np.quantile(draws, [0.025, 0.975]).round(2).tolist()
    return {"nq_only": base, "with_equities": extra, "changed_decisions": int(sum(baseline != equities)),
            "delta_net_usd": round(float(values.sum()), 2),
            "daily_bootstrap_95pct_usd": interval}


def out_of_sample(samples: list[Sample], minimum_days: int = 20) -> tuple[dict[str, Any], list[Sample]]:
    days = sorted({sample.day for sample in samples})
    if len(days) < minimum_days:
        raise ValueError(f"Need at least {minimum_days} overlapping sessions for the chronological comparison")
    first_test_day = days[int(len(days) * 0.7)]
    train = [sample for sample in samples if sample.day < first_test_day]
    test = [sample for sample in samples if sample.day >= first_test_day]
    x_train = np.asarray([sample.nq + sample.equities for sample in train])
    x_test = np.asarray([sample.nq + sample.equities for sample in test])
    y = np.asarray([sample.outcome_points / sample.known_price * 10_000 for sample in train])
    prices = np.asarray([sample.known_price for sample in test])

    def actions(features: slice) -> FloatArray:
        predicted = train_predict(x_train[:, features], y, x_test[:, features]) * prices / 10_000
        return np.where(abs(predicted) > COST_POINTS, np.sign(predicted), 0.0)

    result = compare(actions(slice(LOOKBACK)), actions(slice(None)), test)
    result.update(training_days=days.index(first_test_day), test_days=len(days) - days.index(first_test_day),
                  test_start=first_test_day.isoformat(), test_end=days[-1].isoformat(), test_windows=len(test))
    return result, test


def chart_at(nq: dict[int, Bar], sample: Sample) -> ChartInput:
    chart_end = sample.timestamp + MINUTE
    frames: dict[str, list[dict[str, Any]]] = {}
    for frame, minutes in EARLY_LOOKBACK:
        width = minutes * MINUTE
        groups: dict[int, list[Bar]] = {}
        first_minute = (chart_end // width - 31) * width
        for stamp in range(first_minute, chart_end, MINUTE):
            if stamp in nq:
                groups.setdefault(stamp // width * width, []).append(nq[stamp])
        frames[frame] = [{"time": bucket, "open": bars[0].opening, "high": max(b.high for b in bars),
                          "low": min(b.low for b in bars), "close": bars[-1].close,
                          "volume": sum(b.volume for b in bars), "vwap": 0}
                         for bucket, bars in groups.items()]
    return ChartInput(frames, "NQ historical minute bars", {})


async def paired_model(nq: dict[int, Bar], stocks: tuple[str, ...], test: list[Sample],
                       requested: int) -> dict[str, Any]:
    settings = LeanSettings.from_env()
    if not settings.api_key or not settings.allow_ai:
        raise ValueError("Configure the authorized OpenAI API key before running the model replay")
    observer = ChartObserver(settings.api_key, settings.model)
    count = min(requested, len(test))
    samples = [test[index * len(test) // count + len(test) // (2 * count)] for index in range(count)]
    limit = asyncio.Semaphore(3)

    async def pair(sample: Sample) -> tuple[float, float] | None:
        chart = chart_at(nq, sample)
        bar = nq[sample.timestamp]
        quote = {"timestamp": datetime.fromtimestamp(sample.timestamp + MINUTE, UTC).isoformat(),
                 "last": bar.close, "volume": bar.volume, "source": "historical completed minute bar"}
        context = equity_context({symbol: {"return_60s_bps": value}
                                  for symbol, value in zip(stocks, sample.equities, strict=True)})
        direction = {"BUY": 1.0, "SELL": -1.0, "WAIT": 0.0}
        async with limit:
            try:
                baseline = await observer.decide(chart, quote)
                updated = await observer.decide(chart, {**quote, "nasdaq_equities": context})
            except Exception:
                return None
            return direction[baseline.action], direction[updated.action]

    try:
        results = await asyncio.gather(*(pair(sample) for sample in samples))
    finally:
        await observer.close()
    successful = [(sample, result) for sample, result in zip(samples, results, strict=True) if result is not None]
    report: dict[str, Any] = {"model": settings.model, "paired_attempts": count, "paired_success": len(successful)}
    if successful:
        points, actions = zip(*successful, strict=True)
        matrix = np.array(actions)
        report.update(compare(matrix[:, 0], matrix[:, 1], list(points)))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Folder containing NQ.csv and one CSV per stock")
    parser.add_argument("--stocks", nargs="+", choices=SYMBOLS, default=DEFAULT_RESEARCH_SYMBOLS)
    parser.add_argument("--minimum-days", type=int, default=20,
                        help="Lower to 5 for an explicitly exploratory comparison on a one-week sample")
    parser.add_argument("--paired-model-windows", type=int, default=0,
                        help="Run paired OpenAI calls for this many holdout windows using authorized CSV data")
    args = parser.parse_args()
    if not 0 <= args.paired_model_windows <= 60 or len(set(args.stocks)) != len(args.stocks):
        parser.error("Choose 0–60 model windows and a list of distinct stocks")
    if args.minimum_days < 5:
        parser.error("Use at least five overlapping trading sessions")
    omitted: dict[str, int] = {}
    nq = load_bars(args.folder / "NQ.csv", omitted)
    stocks = {symbol: load_bars(args.folder / f"{symbol}.csv", omitted) for symbol in args.stocks}
    samples, lead = windows(nq, stocks)
    finding, test = out_of_sample(samples, args.minimum_days)
    report: dict[str, Any] = {"stocks": list(stocks), "timezone": "America/New_York",
                             "minute_outcomes": "next minute open to third minute close",
                             "round_trip_cost_usd": round(20 * COST_POINTS, 2),
                             "invalid_bars_omitted": omitted,
                             "lead_columns": ["stock_lead_minutes", "pairs", *stocks, "equal_weight_basket"],
                             "stock_lead_correlation": lead, "linear_holdout": finding}
    if args.paired_model_windows:
        report["paired_openai_replay"] = asyncio.run(paired_model(nq, tuple(stocks), test, args.paired_model_windows))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
