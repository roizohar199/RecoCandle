"""Forward, read-only comparison of confirmed NQ fills with a one-point entry filter."""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .pullback_observation import NQ_CONTRACT, ROUND_TRIP, _timestamp

THRESHOLD = Decimal("1")
# Same age limit as the desktop execution path, independently applied at each capture.
MAX_QUOTE_AGE_SECONDS = 4
EXPIRY_MONTH = {"H": "03", "M": "06", "U": "09", "Z": "12"}


def _records(path: Path) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    if not path.is_file():
        return [], []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("BEGIN")  # Read dispatches and fills from the same SQLite snapshot.
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        versioned = (" WHERE json_type(payload, '$.execution_observation.version') = 'integer'"
                     " AND json_extract(payload, '$.execution_observation.version') = 1")
        entries = ([json.loads(payload) for payload, in db.execute("SELECT payload FROM entries" + versioned)]
                   if "entries" in tables else [])
        dispatches = ([(key, json.loads(payload)) for key, payload in
                       db.execute("SELECT id, payload FROM execution_dispatches" + versioned)]
                      if "execution_dispatches" in tables else [])
    return entries, dispatches


def _record_time(row: dict[str, Any]) -> datetime | None:
    click = row["execution_observation"].get("click")
    observed = _timestamp(click.get("observed_at")) if isinstance(click, dict) else None
    return observed or _timestamp(row.get("decided_at"))


def _number(value: Any) -> Decimal | None:
    if type(value) not in (float, int):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() else None


def _quote(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out = {key: value.get(key) for key in ("source", "instrument", "expiry")}
    for field in ("bid", "ask"):
        price = _number(value.get(field))
        out[field] = float(price) if price is not None else None
    for field in ("quote_at", "observed_at"):
        stamp = _timestamp(value.get(field))
        out[field] = stamp.isoformat() if stamp else None
    return out


def _executable(quote: dict[str, Any] | None, symbol: str, side: str) -> Decimal | None:
    if not quote or side not in ("BUY", "SELL"):
        return None
    expiry = f"{symbol[-4:]}-{EXPIRY_MONTH[symbol[-5]]}"
    if (quote["source"], quote["instrument"], quote["expiry"]) != ("NinjaTrader 8", "NQ", expiry):
        return None
    observed, stamp = _timestamp(quote["observed_at"]), _timestamp(quote["quote_at"])
    if observed is None or stamp is None or not 0 <= (observed - stamp).total_seconds() <= MAX_QUOTE_AGE_SECONDS:
        return None
    bid, ask = _number(quote["bid"]), _number(quote["ask"])
    if bid is None or ask is None or bid <= 0 or ask < bid:
        return None
    return ask if side == "BUY" else bid


def _adverse(start: dict[str, Any] | None, click: dict[str, Any] | None,
             symbol: str, side: str) -> Decimal | None:
    if start is None or click is None:
        return None
    first, last = _executable(start, symbol, side), _executable(click, symbol, side)
    if first is None or last is None:
        return None
    # Both timestamps have been normalized to UTC with datetime.isoformat().
    if start["observed_at"] > click["observed_at"] or start["quote_at"] > click["quote_at"]:
        return None
    return last - first if side == "BUY" else first - last


def _outcome(rows: list[dict[str, Any]]) -> tuple[str, Decimal | None]:
    closed = [row for row in rows if row.get("closed") is True]
    if not closed:
        return "pending", None
    quantities = {q for row in rows if type(q := row.get("quantity")) is int and q > 0}
    fills = {q for row in rows if (q := _number(row.get("entry_fill_price"))) is not None and q > 0}
    # A flat panel alone does not prove a bracket exit. The journal records a gross amount
    # only after it matches the two bracket orders and the closing fill.
    exits = {(str(row["exit_order_id"]), price, gross) for row in closed
             if row.get("exit_order_id") and (price := _number(row.get("exit_fill_price"))) is not None
             and price > 0 and (gross := _number(row.get("gross_pnl_usd"))) is not None}
    if len(quantities) != 1 or len(exits) != 1 or len(fills) != 1:
        return "unknown", None
    _, _, gross = exits.pop()
    return "settled", gross - ROUND_TRIP * quantities.pop()


@dataclass
class _Comparison:
    observed_entries: int = 0
    measurable_entries: int = 0
    would_skip_entries: int = 0
    ungradeable_entries: int = 0
    pending_exits: int = 0
    unknown_outcomes: int = 0
    closed_compared: int = 0
    avoided_losses: int = 0
    missed_winners: int = 0
    retained_winners: int = 0
    avoided_loss_usd: Decimal = Decimal(0)
    missed_profit_usd: Decimal = Decimal(0)
    baseline_net_usd: Decimal = Decimal(0)
    filtered_net_usd: Decimal = Decimal(0)

    def count(self, adverse: Decimal | None, outcome: str, net: Decimal | None) -> None:
        self.observed_entries += 1
        if adverse is None:
            self.ungradeable_entries += 1
            return
        self.measurable_entries += 1
        skip = adverse > THRESHOLD
        self.would_skip_entries += int(skip)
        if outcome == "pending":
            self.pending_exits += 1
        elif net is None:
            self.unknown_outcomes += 1
        else:
            self.closed_compared += 1
            self.baseline_net_usd += net
            if not skip:
                self.filtered_net_usd += net
                self.retained_winners += int(net > 0)
            elif net < 0:
                self.avoided_losses += 1
                self.avoided_loss_usd -= net
            elif net > 0:
                self.missed_winners += 1
                self.missed_profit_usd += net

    def report(self) -> dict[str, int | float]:
        values = asdict(self)
        values["delta_net_usd"] = self.filtered_net_usd - self.baseline_net_usd
        return {key: float(value) if isinstance(value, Decimal) else value for key, value in values.items()}


def entry_drift_observation(path: Path, started_at: datetime | None = None) -> dict[str, Any]:
    """Compare the same settled fills with and without a skip. No fills are substituted.

    The primary reference is the model's input, as in the historical replay. The
    separate after_decision_return comparison uses the book when the answer arrived.
    Without a start marker, only versioned prospective journal evidence qualifies.
    """
    if started_at is not None and started_at.utcoffset() is None:
        raise ValueError("Study start must include a time zone")
    orders: dict[str, list[dict[str, Any]]] = defaultdict(list)
    entries, dispatches = _records(path)
    matched_dispatches: set[str] = set()
    for row in entries:
        if NQ_CONTRACT.fullmatch(str(row.get("symbol", ""))) and row.get("order_id"):
            orders[str(row["order_id"])].append(row)
            if row.get("dispatch_id"):
                matched_dispatches.add(str(row["dispatch_id"]))

    primary = {key: _Comparison() for key in ("chart", "roi")}
    secondary = {key: _Comparison() for key in primary}
    recent: dict[str, list[dict[str, Any]]] = {key: [] for key in primary}
    first_capture = None
    for order_id, rows in orders.items():
        row = rows[0]
        strategies = {"chart" if r.get("absorption_confirmation") is None else "roi" for r in rows}
        group = "roi" if "roi" in strategies else "chart"
        symbols = {r["symbol"].removeprefix("CME_MINI:") for r in rows}
        sides = {r.get("side") for r in rows}
        capture = row["execution_observation"]
        valid = (len(strategies) == len(symbols) == len(sides) == 1
                 and all(r["execution_observation"] == capture for r in rows))
        symbol, side = row["symbol"], row.get("side", "")
        snapshot, decision, click = (_quote(capture.get(k)) for k in ("snapshot", "decision", "click"))
        at = _record_time(row)
        if started_at is not None and at is not None and at < started_at:
            continue
        if at is not None and (first_capture is None or at < first_capture):
            first_capture = at
        drift = _adverse(snapshot, click, symbol, side) if valid else None
        response_drift = _adverse(decision, click, symbol, side) if valid else None
        if (response_drift is not None and snapshot and snapshot["observed_at"]
                and decision and decision["observed_at"] < snapshot["observed_at"]):
            response_drift = None
        outcome, net = _outcome(rows)
        primary[group].count(drift, outcome, net)
        secondary[group].count(response_drift, outcome, net)
        recent[group].append({
            "order_id": order_id, "symbol": symbol, "side": side, "setup": row.get("setup"),
            "observed_at": at.isoformat() if at else None, "input": snapshot, "decision": decision, "click": click,
            "adverse_points": float(drift) if drift is not None else None,
            "decision_to_click_points": float(response_drift) if response_drift is not None else None,
            "would_skip": drift > THRESHOLD if drift is not None else None,
            "outcome": outcome if drift is not None else "ungradeable",
            "net_usd": float(net) if net is not None and drift is not None else None,
        })
    start = started_at or first_capture
    result: dict[str, Any] = {
        "threshold_points": float(THRESHOLD), "fee_per_contract_usd": float(ROUND_TRIP),
        "capture_started_at": start.astimezone(UTC).isoformat() if start else None,
        "unmatched_dispatches": sum(1 for key, record in dispatches if key not in matched_dispatches
                                    and NQ_CONTRACT.fullmatch(str(record.get("symbol", "")))
                                    and (started_at is None or (ts := _record_time(record)) is None or ts >= started_at)),
    }
    for key, comparison in primary.items():
        recent[key].sort(key=lambda r: (r["observed_at"] or "", r["order_id"]), reverse=True)
        result[key] = {**comparison.report(), "after_decision_return": secondary[key].report(),
                       "recent_entries": recent[key][:20]}
    return result
