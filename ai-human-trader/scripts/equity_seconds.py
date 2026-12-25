"""Measure seconds-scale stock/NQ lead and lag from a local, timestamped quote CSV.

Required columns: symbol,event_at,received_at,bid,ask. Use NQ for one specific
contract and one UTC-aware timestamp for the feed event and another for receipt
on the same machine for every symbol. Correct a known clock offset before export.
This tool reads a file; it never sends orders.
"""

import argparse
import csv
import json
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from numpy.typing import NDArray

NEW_YORK = ZoneInfo("America/New_York")
MICROSECONDS = 1_000_000
LAGS = tuple(range(-5, 6))
FLOATS = NDArray[np.float64]
Quote = tuple[int, int, float]


def timestamp_utc(value: str) -> tuple[int, datetime]:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("event_at and received_at need an explicit UTC offset")
    return round(parsed.timestamp() * MICROSECONDS), parsed.astimezone(NEW_YORK)


def load_quotes(path: Path, symbols: tuple[str, ...]) -> dict[str, dict[date, list[Quote]]]:
    quotes: dict[str, dict[date, list[Quote]]] = {symbol: defaultdict(list) for symbol in symbols}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if not {"symbol", "event_at", "received_at", "bid", "ask"}.issubset(rows.fieldnames or []):
            raise ValueError("CSV columns must include symbol,event_at,received_at,bid,ask")
        for line, row in enumerate(rows, start=2):
            symbol = row["symbol"].strip().upper()
            if symbol not in quotes:
                continue
            try:
                event_us, event = timestamp_utc(row["event_at"])
                receipt_us, receipt = timestamp_utc(row["received_at"])
                bid, ask = float(row["bid"]), float(row["ask"])
                if not 0 < bid <= ask < float("inf"):
                    raise ValueError("invalid or crossed bid/ask")
            except ValueError as error:
                raise ValueError(f"Row {line}: {error}") from error
            if event.weekday() < 5 and event.date() == receipt.date() and time(9, 30) <= event.time() < time(16):
                quotes[symbol][event.date()].append((event_us, receipt_us, (bid + ask) / 2))
    return quotes


def align(samples: list[Quote], grid: NDArray[np.int64], receipt_clock: bool, max_age_us: int) -> FLOATS:
    samples.sort(key=lambda quote: (quote[1], quote[0]) if receipt_clock else quote[:2])
    ordered = np.asarray(samples, dtype=float)
    if receipt_clock:
        # A quote that arrives after a newer event does not roll the known market back.
        ordered = ordered[ordered[:, 0] >= np.maximum.accumulate(ordered[:, 0])]
    arrivals = ordered[:, int(receipt_clock)]
    known = np.searchsorted(arrivals, grid, side="right") - 1
    index = np.maximum(known, 0)
    age = grid - ordered[index, 0]
    mid = np.where((known >= 0) & (age <= max_age_us), ordered[index, 2], np.nan)
    return np.diff(np.log(mid), prepend=np.nan)


def daily_correlations(
    quotes: dict[str, dict[date, list[Quote]]], stocks: tuple[str, ...], receipt_clock: bool, max_age_us: int
) -> dict[str, dict[date, tuple[int, FLOATS]]]:
    result: dict[str, dict[date, tuple[int, FLOATS]]] = {name: {} for name in (*stocks, "basket")}
    largest_lag = max(LAGS)
    for day, futures in sorted(quotes["NQ"].items()):
        start = datetime.combine(day, time(9, 30), NEW_YORK)
        end = datetime.combine(day, time(16), NEW_YORK)
        grid = np.arange(int(start.timestamp()) * MICROSECONDS, int(end.timestamp()) * MICROSECONDS,
                         MICROSECONDS, dtype=np.int64)
        nq = align(futures, grid, receipt_clock, max_age_us)
        lagged = np.column_stack([nq[largest_lag + lag:len(nq) - largest_lag + lag] for lag in LAGS])
        eligible = np.isfinite(lagged).all(axis=1)
        stock_returns = {name: align(quotes[name][day], grid, receipt_clock, max_age_us)
                         for name in stocks if day in quotes[name]}
        if len(stock_returns) == len(stocks):
            # Same constituent set at every decision second. Missing quotes stay missing.
            stock_returns["basket"] = np.mean(list(stock_returns.values()), axis=0)
        for name, returns in stock_returns.items():
            moves = returns[largest_lag:-largest_lag]
            both = eligible & np.isfinite(moves)
            if both.sum() < 60:
                continue
            with np.errstate(divide="ignore", invalid="ignore"):
                covariance = np.asarray(np.corrcoef(np.column_stack((moves[both], lagged[both])).T), dtype=float)
                correlations = covariance[0, 1:]
            if np.isfinite(correlations).all():
                result[name][day] = int(both.sum()), correlations
    return result


def summarize(daily: dict[date, tuple[int, FLOATS]]) -> dict[str, object]:
    if not daily:
        return {"sessions": 0, "paired_seconds": 0, "correlation_by_lag_s": {}}
    return {
        "sessions": len(daily),
        "paired_seconds": sum(count for count, _ in daily.values()),
        "correlation_by_lag_s": dict(zip(LAGS, np.mean([values for _, values in daily.values()], axis=0)
                                         .round(5).tolist(), strict=True)),
    }


def compare(
    events: dict[date, tuple[int, FLOATS]], receipts: dict[date, tuple[int, FLOATS]]
) -> dict[str, object]:
    days = sorted(set(events).intersection(receipts))
    # Use earlier sessions to choose a candidate lag, reserve whole later sessions for checking it.
    if len(days) < 10:
        return {"status": "insufficient_overlapping_sessions", "sessions": len(days), "minimum": 10}
    split = int(0.6 * len(days))
    discover, holdout = days[:split], days[split:]
    training = np.mean([receipts[day][1] for day in discover], axis=0)
    selected = max((index for index, lag in enumerate(LAGS) if lag > 0), key=lambda index: training[index])
    at_zero = LAGS.index(0)
    result: dict[str, object] = {"status": "exploratory_holdout", "stock_lead_s": LAGS[selected],
                                 "discovery_sessions": len(discover), "holdout_sessions": len(holdout)}
    for clock, daily in (("event", events), ("receipt", receipts)):
        held = np.asarray([daily[day][1] for day in holdout])
        result[clock] = {"mean_correlation": round(float(held[:, selected].mean()), 5),
                         "same_second_mean_correlation": round(float(held[:, at_zero].mean()), 5),
                         "positive_sessions": int((held[:, selected] > 0).sum())}
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("--stocks", nargs="+", default=["NVDA", "AAPL", "TSLA"])
    parser.add_argument("--max-quote-age-ms", type=int, default=1000)
    args = parser.parse_args()
    stocks = tuple(symbol.upper() for symbol in args.stocks)
    if not 1 <= args.max_quote_age_ms <= 1000 or len(set(stocks)) != len(stocks) or "NQ" in stocks:
        parser.error("Use distinct stocks other than NQ and a quote-age limit of 1–1000 milliseconds")
    quotes = load_quotes(args.quotes, ("NQ", *stocks))
    times = {symbol: [(received - event) / 1000 for day in parts.values() for event, received, _ in day]
             for symbol, parts in quotes.items()}
    max_age_us = args.max_quote_age_ms * 1000
    usable: dict[str, dict[date, list[Quote]]] = {}
    for symbol, days in quotes.items():
        accepted = {day: [quote for quote in rows if 0 <= quote[1] - quote[0] <= max_age_us]
                    for day, rows in days.items()}
        usable[symbol] = {day: rows for day, rows in accepted.items() if rows}
    event = daily_correlations(usable, stocks, False, max_age_us)
    receipt = daily_correlations(usable, stocks, True, max_age_us)
    result = {
        "quote_counts": {symbol: len(values) for symbol, values in times.items()},
        "usable_quote_counts": {symbol: sum(map(len, days.values())) for symbol, days in usable.items()},
        "receipt_minus_event_ms_p05_p50_p95": {
            symbol: np.percentile(values, [5, 50, 95]).round(2).tolist() if values else None
            for symbol, values in times.items()
        },
        "positive_lag_interpretation": "stocks lead NQ on the named clock",
        "event_time_by_stock": {name: summarize(rows) for name, rows in event.items()},
        "receipt_time_by_stock": {name: summarize(rows) for name, rows in receipt.items()},
        "basket_holdout": compare(event["basket"], receipt["basket"]),
    }
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
