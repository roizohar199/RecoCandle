"""Offline evaluation of archived paper trades for one pinned configuration."""

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import datetime
from typing import Any

import numpy as np

from .contracts import trading_day
from .settings import Settings
from .storage import Store


def evaluate(rows: list[dict[str, Any]], minimum_days: int, seed: int) -> dict[str, Any]:
    daily: dict[str, float] = defaultdict(float)
    for row in rows:
        trade = row["data"]["trade"]
        day = trading_day(datetime.fromisoformat(trade["exit_at"])).isoformat()
        daily[day] += float(trade["pnl"])
    days = sorted(daily)
    minimum = 2 * minimum_days
    if len(days) < minimum:
        return {"status": "insufficient_sample", "observed_days": len(days), "required_days": minimum,
                "closed_trades": len(rows)}
    windows = []
    testing_days = []
    for start in range(minimum_days, len(days), minimum_days):
        training = days[max(0, start - minimum_days):start]
        testing = days[start:start + minimum_days]
        if len(testing) < minimum_days:
            break
        testing_days.extend(testing)
        windows.append({
            "training": [training[0], training[-1]], "testing": [testing[0], testing[-1]],
            "training_net": round(sum(daily[day] for day in training), 2),
            "testing_net": round(sum(daily[day] for day in testing), 2),
            "flat_baseline": 0,
        })
    held_out = days[-minimum_days:]
    # Each draw samples complete observed trading days and preserves intraday P&L dependence.
    values = np.array([daily[day] for day in held_out])
    rng = np.random.default_rng(seed)
    samples = rng.choice(values, size=(4000, len(values)), replace=True).sum(axis=1)
    intervals = np.quantile(samples, [0.025, 0.50, 0.975]).tolist()
    return {
        "status": "evaluated", "closed_trades": len(rows), "observed_trade_days": len(days),
        "out_of_sample": {"start": held_out[0], "end": held_out[-1], "net": float(values.sum()),
                          "flat_baseline": 0},
        "walk_forward_windows": windows, "walk_forward_test_days": len(testing_days),
        "bootstrap": {"seed": seed, "draws": 4000, "unit": "observed trade day",
                      "net_quantiles_2_5_50_97_5": intervals},
    }


async def load_rows(database: str, model: str, prompt: str, run_id: str | None) -> list[dict[str, Any]]:
    store = Store(database)
    try:
        await store.initialize()
        result: list[dict[str, Any]] = []
        cursor = None
        while True:
            batch = await store.history("trade", 200, cursor)
            if not batch:
                return result
            cursor = batch[-1]["sequence"]
            result.extend(row for row in batch if row["data"]["run_id"] == run_id
                          and row["data"]["trade"]["model"] == model
                          and row["data"]["trade"]["prompt"] == prompt)
    finally:
        await store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--prompt", default="aht-market-v1")
    parser.add_argument("--run-id", help="Evaluate one replay separately from real-time paper trades")
    parser.add_argument("--window-days", type=int, default=20)
    parser.add_argument("--seed", type=int, default=1782)
    args = parser.parse_args()
    if not 20 <= args.window_days <= 500 or args.seed < 0:
        parser.error("Window must be 20–500 observed trade days and seed must be non-negative")
    settings = Settings.from_env()
    rows = asyncio.run(load_rows(settings.database_url, args.model, args.prompt, args.run_id))
    print(json.dumps(evaluate(rows, args.window_days, args.seed), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
