from itertools import groupby
from typing import Any

import numpy as np
import pandas as pd


def _streak(values: list[float], win: bool) -> int:
    return max((sum(1 for _ in run) for result, run in groupby(
        1 if value > 0 else -1 if value < 0 else 0 for value in values
    ) if result == (1 if win else -1)), default=0)


def daily_ratios(days: dict[str, float]) -> tuple[float | None, float | None]:
    values = list(days.values())
    if len(values) < 20:
        return None, None
    mean = float(np.mean(values))
    std = float(np.std(values, ddof=1))
    downside = float(np.sqrt(np.mean(np.minimum(values, 0) ** 2)))
    return (float(np.sqrt(252) * mean / std) if std else None,
            float(np.sqrt(252) * mean / downside) if downside else None)


def performance(rows: list[dict[str, Any]]) -> dict[str, Any]:
    trades = [row["data"]["trade"] for row in rows]
    if not trades:
        return {"total_trades": 0, "net_profit": 0, "win_rate": None, "profit_factor": None,
                "expectancy": None, "maximum_drawdown": 0, "equity": [], "segments": {}}
    frame = pd.DataFrame(trades).sort_values(["exit_at", "id"])
    pnl = frame["pnl"].astype(float)
    values = pnl.tolist()
    wins = pnl[pnl > 0]
    losses = pnl[pnl < 0]
    balance = np.concatenate(([0.0], np.asarray(pnl.cumsum(), dtype=float)))
    times = pd.to_datetime(frame["entry_at"], utc=True, format="ISO8601").dt.tz_convert("America/Chicago")
    frame["entry_hour_ct"] = times.dt.strftime("%H:00")
    exits = pd.to_datetime(frame["exit_at"], utc=True, format="ISO8601").dt.tz_convert("America/Chicago")
    day_offset = pd.to_timedelta((exits.dt.hour >= 17).astype(int), unit="D")
    frame["trading_day"] = (exits.dt.tz_localize(None) + day_offset).dt.strftime("%Y-%m-%d")
    sharpe, sortino = daily_ratios({str(day): float(pnl_sum) for day, pnl_sum in
                                  frame.groupby("trading_day")["pnl"].sum().items()})
    segments = {}
    for key in ("entry_hour_ct", "session", "regime", "setup", "side", "tp_ticks", "sl_ticks", "model", "prompt"):
        stats = frame.groupby(key)["pnl"].agg(["count", "sum", "mean"]).reset_index()
        segments[key] = stats.to_dict(orient="records")
    return {
        "total_trades": len(frame), "winning_trades": len(wins), "losing_trades": len(losses),
        "win_rate": len(wins) / len(frame), "gross_profit": float(wins.sum()), "gross_loss": float(-losses.sum()),
        "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else None,
        "net_profit": float(pnl.sum()), "expectancy": float(pnl.mean()),
        "average_win": float(wins.mean()) if len(wins) else None,
        "average_loss": float(losses.mean()) if len(losses) else None,
        "maximum_drawdown": float(np.max(np.maximum.accumulate(balance) - balance)),
        "sharpe": sharpe, "sortino": sortino, "trading_days": int(frame["trading_day"].nunique()),
        "average_mae_ticks": float(frame["mae_ticks"].mean()), "average_mfe_ticks": float(frame["mfe_ticks"].mean()),
        "average_duration_s": float(frame["duration_s"].mean()), "winning_streak": _streak(values, True),
        "losing_streak": _streak(values, False), "commissions": float(frame["commissions"].sum()),
        "mean_decision_latency_ms": float(frame["decision_latency_ms"].mean()),
        "mean_fill_latency_ms": float(frame["entry_latency_ms"].mean()),
        "equity": balance[-200:].tolist(), "segments": segments,
        "calibration": [
            {"from": low / 10, "to": (low + 1) / 10, "count": int(len(bucket)),
             "observed_win_fraction": float((bucket["pnl"] > 0).mean()) if len(bucket) >= 30 else None}
            for low in range(10)
            if len(bucket := frame[(frame["confidence"] >= low / 10) &
                                   ((frame["confidence"] < (low + 1) / 10) | (low == 9))])
        ],
    }
