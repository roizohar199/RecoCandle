"""Read-only forward comparison of repeated TradingView NQ short pullback entries."""

import json
import re
import sqlite3
from collections import defaultdict, deque
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ISRAEL = ZoneInfo("Asia/Jerusalem")
NQ_CONTRACT = re.compile(r"(?:CME_MINI:)?NQ[HMUZ]\d{4}")
ROUND_TRIP = Decimal("3.10")


def _timestamp(value: Any, *, israel_wall_time: bool = False) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        if not israel_wall_time:
            return None
        dt = dt.replace(tzinfo=ISRAEL)
        if dt.utcoffset() != dt.replace(fold=1).utcoffset():
            return None  # Unresolvable DST fold or nonexistent local time.
    return dt.astimezone(UTC)


def _journal(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
            return []
        return [json.loads(payload) for payload, in db.execute("SELECT payload FROM entries")]


def pullback_observation(path: Path, started_at: datetime) -> dict[str, Any]:
    """Grade confirmed journal fills by submission time, independently of their exit or P&L."""
    if started_at.utcoffset() is None:
        raise ValueError("Study start must include a time zone")
    start = started_at.astimezone(UTC)
    orders: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in _journal(path):
        if (row.get("setup") == "pullback" and row.get("side") == "SELL" and row.get("absorption_confirmation") is None
                and NQ_CONTRACT.fullmatch(str(row.get("symbol", ""))) and row.get("order_id")):
            orders[str(row["order_id"])].append(row)

    timed: list[tuple[datetime, datetime, str, list[dict[str, Any]]]] = []
    ungradable = 0
    for order_id, versions in orders.items():
        submitted = {dt for row in versions
                     if (dt := _timestamp(row.get("entry_placed_at"), israel_wall_time=True)) is not None}
        decided = [dt for row in versions if (dt := _timestamp(row.get("decided_at"))) is not None]
        if len(submitted) != 1:
            if any(dt >= start for dt in (*submitted, *decided)):
                ungradable += 1
            continue
        at = submitted.pop()
        if at >= start:
            timed.append((at, min(decided, default=at), order_id, versions))

    baseline = Decimal(0)
    filtered = Decimal(0)
    last_bucket: int | None = None
    kept_id: str | None = None
    avoided = missed = blocked = completed = pending = unknown = 0
    recent: deque[dict[str, Any]] = deque(maxlen=20)
    for at, _, order_id, versions in sorted(timed, key=lambda entry: entry[:3]):
        bucket = int(at.timestamp()) // 300
        repeat = bucket == last_bucket
        anchor_id = kept_id if repeat else None
        if repeat:
            blocked += 1
        else:
            last_bucket, kept_id = bucket, order_id

        quantities = {q for row in versions if type(q := row.get("quantity")) is int and q > 0}
        closed = [row for row in versions if row.get("closed") is True]
        grosses = {Decimal(str(v)) for row in closed
                   if type(v := row.get("gross_pnl_usd")) in (float, int) and Decimal(str(v)).is_finite()}
        net = None
        if not closed:
            pending += 1
            status = "pending"
        elif len(quantities) != 1 or len(grosses) != 1:
            unknown += 1
            status = "unknown"
        else:
            net = grosses.pop() - ROUND_TRIP * next(iter(quantities))
            completed += 1
            baseline += net
            status = "settled"
            if repeat:
                avoided += int(net < 0)
                missed += int(net > 0)
            else:
                filtered += net
        recent.append({
            "order_id": order_id, "submitted_at": at.isoformat(),
            "candle_start_utc": datetime.fromtimestamp(bucket * 300, UTC).isoformat(),
            "blocked": repeat, "previous_kept_order_id": anchor_id, "outcome": status,
            "net_usd": float(net) if net is not None else None,
        })

    return {
        "started_at": start.isoformat(), "eligible_fills": len(timed), "kept_fills": len(timed) - blocked,
        "blocked_fills": blocked, "completed_fills": completed, "pending_fills": pending,
        "unknown_outcomes": unknown, "ungradable_submissions": ungradable,
        "avoided_losses": avoided, "missed_winners": missed, "baseline_net_usd": float(baseline),
        "filtered_net_usd": float(filtered), "difference_usd": float(filtered - baseline),
        "round_trip_fee_usd": float(ROUND_TRIP), "recent_entries": list(reversed(recent)),
    }
