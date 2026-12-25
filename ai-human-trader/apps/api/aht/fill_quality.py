"""Read-only comparisons between native executions and the same decision's tick Replay."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from math import isfinite
from pathlib import Path
from statistics import fmean
from typing import Any
from zoneinfo import ZoneInfo

from .contracts import paper_contract
from .entry_review import execution_venue
from .learning_replay import ROUND_TURN_FEE_USD
from .tradingview_desktop import dated_symbol

Record = dict[str, Any]
NY = ZoneInfo("America/New_York")


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and isfinite(value) else None


def _clock(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _reference(book: Record, side: str, at: datetime | None) -> float | None:
    quote_at = _clock(book.get("oldest_side_at") or book.get("quote_at"))
    bid, ask = _number(book.get("bid")), _number(book.get("ask"))
    if (at is None or quote_at is None or not 0 <= (at - quote_at).total_seconds() <= 4
            or bid is None or ask is None or not 0 < bid <= ask):
        return None
    return ask if side == "BUY" else bid


def load_replays(path: Path | None, ids: list[str]) -> dict[str, tuple[Record, Record]]:
    if not path or not path.is_file() or not ids:
        return {}
    results = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='decisions' AND type='table'").fetchone():
            return {}
        for start in range(0, len(ids), 250):
            batch = ids[start:start + 250]
            marks = ",".join("?" for _ in batch)
            for key, summary, outcome in db.execute(
                f"SELECT id,summary,outcome FROM decisions WHERE id IN ({marks}) AND outcome IS NOT NULL", batch
            ):
                results[key] = json.loads(summary), json.loads(outcome)
    return results


def measure(entry: Record, replay: tuple[Record, Record] | None) -> Record | None:
    if execution_venue(entry) != "ninjatrader" or entry.get("side") not in ("BUY", "SELL"):
        return None
    side = entry["side"]
    sign = 1 if side == "BUY" else -1
    evidence = entry.get("execution_observation") or {}
    decision = evidence.get("decision") or {}
    submission = evidence.get("native_submission") or {}
    fills = evidence.get("native_fills") or []
    decided, submitted = _clock(decision.get("observed_at")), _clock(submission.get("at"))
    callbacks = [at for fill in fills if (at := _clock(fill.get("callback_at"))) is not None]
    first_callback = min(callbacks) if callbacks and len(callbacks) == len(fills) else None
    decision_price, submit_price = _reference(decision, side, decided), _reference(submission, side, submitted)
    fill_price, gross = _number(entry.get("entry_fill_price")), _number(entry.get("gross_pnl_usd"))
    quantity = entry.get("quantity")
    if type(quantity) is not int or quantity <= 0 or fill_price is None or fill_price <= 0:
        return None

    def gap(from_price: float | None, to_price: float | None) -> float | None:
        if from_price is None or to_price is None:
            return None
        return round((to_price - from_price) * sign / .25, 4)

    def elapsed(start: datetime | None, end: datetime | None) -> float | None:
        if start is None or end is None or end < start:
            return None
        return round((end - start).total_seconds() * 1000, 1)

    exit_fills = evidence.get("native_exit_fills") or []
    commissions = [_number(fill.get("commission_per_contract")) for fill in [*fills, *exit_fills]]
    known_fee = len(fills) == len(exit_fills) == quantity and all(fee is not None and fee > 0 for fee in commissions)
    fee = (round(sum(fee for fee in commissions if fee is not None), 2) if known_fee
           else round(quantity * ROUND_TURN_FEE_USD, 2))
    net = round(gross - fee, 2) if gross is not None and entry.get("closed") is True else None
    result: Record = {
        "decision_at": decided.isoformat() if decided else None, "decision_price": decision_price,
        "submit_at": submitted.isoformat() if submitted else None, "submit_price": submit_price,
        "fill_price": fill_price, "fills": fills, "decision_to_submit_ms": elapsed(decided, submitted),
        "submit_to_fill_callback_ms": elapsed(submitted, first_callback),
        "decision_to_submit_ticks": gap(decision_price, submit_price),
        "submit_to_fill_ticks": gap(submit_price, fill_price), "decision_to_fill_ticks": gap(decision_price, fill_price),
        "net_usd": net, "fees_usd": fee, "fees_reported": known_fee, "replay_status": "missing",
    }
    if replay:
        summary, outcome = replay
        expiry = summary.get("expiry")
        if (summary.get("side") != side or not isinstance(expiry, str) or not re.fullmatch(r"20\d{2}-(03|06|09|12)", expiry)
                or dated_symbol(paper_contract("NQ", expiry)) != entry.get("symbol", "").split(":")[-1]):
            result["replay_status"] = "different_signal"
        elif outcome.get("status") == "closed" and (replay_net := _number(outcome.get("net_usd"))) is not None:
            replay_fill = _number(outcome.get("entry_price"))
            replay_fee = _number(outcome.get("fee_usd"))
            replay_net = round((replay_net + (ROUND_TURN_FEE_USD if replay_fee is None else replay_fee))
                               * quantity - fee, 2)
            result.update(replay_status="matched", replay_fill_price=replay_fill,
                          replay_net_usd=replay_net, vs_replay_fill_ticks=gap(replay_fill, fill_price),
                          net_delta_usd=round(net - replay_net, 2) if net is not None else None)
        else:
            result["replay_status"] = outcome.get("reason") or "unavailable"
    return result


def _average_ticks(rows: list[tuple[int, Record]], key: str) -> float | None:
    valid = [(qty, data[key]) for qty, data in rows if data.get(key) is not None]
    return round(fmean((value for _, value in valid), weights=(qty for qty, _ in valid)), 2) if valid else None


def summarize(entries: list[Record], path: Path | None) -> list[Record]:
    replays = load_replays(path, [entry["id"] for entry in entries])
    groups: dict[tuple[str, str | None, str], list[tuple[int, Record]]] = defaultdict(list)
    for entry in entries:
        if (quality := measure(entry, replays.get(entry["id"]))) is not None:
            label = ("formula26" if entry.get("formula26_confirmation") else
                     "absorption" if entry.get("absorption_confirmation") else entry.get("setup") or "other")
            account = entry.get("execution_account") or (entry.get("execution_observation") or {}).get("execution_account")
            groups[label, account, entry["symbol"]].append((entry["quantity"], quality))
    results = []
    for (setup, account, symbol), rows in groups.items():
        paired = [data for _, data in rows if data.get("net_delta_usd") is not None]
        results.append({
            "setup": setup, "account": account, "symbol": symbol, "fills": len(rows),
            "decision_samples": sum(data["decision_to_fill_ticks"] is not None for _, data in rows),
            "submit_samples": sum(data["submit_to_fill_ticks"] is not None for _, data in rows),
            "decision_ticks": _average_ticks(rows, "decision_to_fill_ticks"),
            "submit_ticks": _average_ticks(rows, "submit_to_fill_ticks"),
            "vs_replay_fill_ticks": _average_ticks(rows, "vs_replay_fill_ticks"), "paired_closed": len(paired),
            "actual_net_usd": round(sum(p["net_usd"] for p in paired), 2) if paired else None,
            "replay_net_usd": round(sum(p["replay_net_usd"] for p in paired), 2) if paired else None,
        })
    return sorted(results, key=lambda row: (row["symbol"], row["account"] or "", row["setup"]))


def daily_strategy_sample(entries: list[Record], path: Path, day: str) -> list[Record]:
    """Use the prior day's matched outcomes to prioritize setup work, not fill failures."""
    dated = []
    for entry in entries:
        decided = _clock(entry.get("decided_at"))
        closed = _clock(entry.get("exit_observed_at"))
        if (decided and closed and decided <= closed and decided.astimezone(NY).date().isoformat() == day
                and closed.astimezone(NY).date().isoformat() == day
                and entry.get("exit_kind") in ("Take Profit", "Stop Loss", "Mixed")):
            dated.append(entry)
    replays = load_replays(path, [entry["id"] for entry in dated])
    samples = []
    for entry in dated:
        pair = measure(entry, replays.get(entry["id"]))
        if pair and pair.get("net_delta_usd") is not None:
            samples.append({
                "decision_id": entry["id"], "setup": entry.get("setup"),
                "side": entry["side"], "model": entry.get("decision_model"),
                "eligible": True, "net_usd": pair["net_usd"] / entry["quantity"],
                "replay_per_contract_usd": pair["replay_net_usd"] / entry["quantity"],
            })
    return samples
