"""Local review of entries acknowledged by the workstation."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .tradingview_desktop import OrderRow

PAGE_SIZE = 20


def execution_venue(record: dict[str, Any]) -> str | None:
    value = record.get("execution_venue") or (record.get("execution_observation") or {}).get("execution_venue")
    if value in ("ninjatrader_sim101", "ninjatrader"):
        return "ninjatrader"
    return "tradingview" if value == "tradingview" else None


class EntryReview:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=1)) as connection, connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS entries (
                id TEXT PRIMARY KEY, decided_at TEXT NOT NULL, payload TEXT NOT NULL
            )""")
            yield connection

    def save(self, records: dict[str, dict[str, Any]]) -> None:
        with self._connect() as connection:
            connection.executemany("""INSERT INTO entries (id, decided_at, payload) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET payload = excluded.payload""",
                [(entry_id, record["decided_at"], json.dumps(record, ensure_ascii=False))
                 for entry_id, record in records.items()])

    def claim_prior_high(self, symbol: str, session: str, closed_at: datetime) -> bool:
        """Reserve one attempt before dispatch, including across restarts or an ambiguous click."""
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS review_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            result = connection.execute("INSERT OR IGNORE INTO review_metadata (key, value) VALUES (?, ?)",
                                        (f"prior_high:{symbol}:{session}", closed_at.isoformat()))
            return result.rowcount == 1

    def claim_setup(self, symbol: str, signals: dict[str, int], decided_at: datetime) -> bool:
        """Consume coincident signals together, even across restart or an uncertain dispatch."""
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS review_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            keys = [(f"validated:{symbol}:{key}:{stamp}", decided_at.isoformat()) for key, stamp in signals.items()]
            inserted = connection.executemany("INSERT OR IGNORE INTO review_metadata (key,value) VALUES(?,?)", keys)
            return bool(keys) and inserted.rowcount == len(keys)

    def start_drift_observation(self, since: datetime) -> datetime:
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS review_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute("INSERT OR IGNORE INTO review_metadata (key, value) VALUES ('drift_v1_start', ?)",
                               (since.isoformat(),))
            row = connection.execute("SELECT value FROM review_metadata WHERE key = 'drift_v1_start'").fetchone()
            return datetime.fromisoformat(row[0])

    def save_dispatches(self, records: dict[str, dict[str, Any]]) -> None:
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS execution_dispatches (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            # A retry keeps the first observation made at this native dispatch.
            connection.executemany("INSERT OR IGNORE INTO execution_dispatches (id, payload) VALUES (?, ?)",
                                   [(key, json.dumps(record, ensure_ascii=False)) for key, record in records.items()])

    def save_dispatch_outcomes(self, records: dict[str, dict[str, str | None]]) -> None:
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS dispatch_outcomes (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            connection.executemany("INSERT INTO dispatch_outcomes VALUES (?, ?) "
                                   "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                                   [(key, json.dumps(record, ensure_ascii=False)) for key, record in records.items()])

    def save_link_trace(self, dispatch_id: str, trace: dict[str, Any]) -> None:
        """Only new bot rows are retained. Do not copy the prior order grid."""
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS order_link_checks (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            connection.execute("INSERT INTO order_link_checks(id,payload) VALUES(?,?) "
                               "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                               (dispatch_id, json.dumps(trace, ensure_ascii=False)))

    def save_manual_receipts(self, receipts: dict[tuple[str, str, str], dict[str, Any]]) -> None:
        """Attach a panel observation only to its already verified manual exit."""
        with self._connect() as connection:
            for (key, order_id, exit_id), receipt in receipts.items():
                connection.execute("""
                    UPDATE entries SET payload = json_set(
                        payload, '$.execution_observation.manual_exit.ticket_return', json(?))
                    WHERE id = ? AND json_extract(payload, '$.order_id') = ?
                      AND json_extract(payload, '$.exit_order_id') = ?
                      AND json_extract(payload, '$.closed') = 1
                      AND json_extract(payload, '$.exit_kind') = 'Manual'
                      AND json_extract(payload, '$.execution_observation.manual_exit.verified_flat_reads') = 2
                      AND json_type(payload, '$.execution_observation.manual_exit.ticket_return') IS NULL
                """, (json.dumps(receipt), key, order_id, exit_id))

    def page(self, number: int) -> dict[str, Any]:
        if not self.path.exists():
            return {"entries": [], "has_more": False}
        with self._connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute("""SELECT payload FROM entries ORDER BY decided_at DESC, id DESC
                LIMIT ? OFFSET ?""", (PAGE_SIZE + 1, (number - 1) * PAGE_SIZE)).fetchall()
            page: dict[str, Any] = {"entries": [json.loads(row[0]) for row in rows[:PAGE_SIZE]],
                                    "has_more": len(rows) > PAGE_SIZE}
            if number == 1 and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_dispatches'"
            ).fetchone():
                # Keep attempts out of trade counts and P&L. An entry with the
                # same dispatch ID supersedes the attempt in this very snapshot.
                has_outcomes = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_outcomes'"
                ).fetchone()
                join = "LEFT JOIN dispatch_outcomes o ON o.id=d.id" if has_outcomes else ""
                outcome = "o.payload" if has_outcomes else "NULL"
                attempts = connection.execute(f"""SELECT d.payload, {outcome} FROM execution_dispatches d {join}
                    WHERE NOT EXISTS (SELECT 1 FROM entries e WHERE e.id=d.id)
                    ORDER BY d.rowid DESC LIMIT ?""", (PAGE_SIZE,)).fetchall()
                if attempts:
                    page["unconfirmed_dispatches"] = [
                        {**{key: attempt.get(key) for key in ("dispatch_id", "decided_at", "symbol", "side", "setup")},
                         **{key: attempt[key] for key in ("execution_venue", "execution_account") if attempt.get(key)},
                         **({"bridge_outcome": json.loads(receipt)} if receipt else {})}
                        for attempt, receipt in ((json.loads(payload), receipt) for payload, receipt in attempts)
                    ]
            return page

    def native_entries(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
                return []
            return [json.loads(payload) for payload, in db.execute("""
                SELECT payload FROM entries WHERE coalesce(
                    json_extract(payload,'$.execution_venue'),
                    json_extract(payload,'$.execution_observation.execution_venue')
                ) IN ('ninjatrader', 'ninjatrader_sim101')
                ORDER BY decided_at DESC, id DESC
            """)]


def bracket_exit(entry: OrderRow, orders: tuple[OrderRow, ...], prior_orders: frozenset[str]) -> OrderRow | None:
    """Identify a completed bracket by its shared placement time and balanced fills."""
    if not entry.placed_at:
        return None
    related = [order for order in orders if order.order_id not in prior_orders and order.order_id != entry.order_id
               and order.symbol == entry.symbol and order.side.casefold() != entry.side.casefold()
               and order.quantity == entry.quantity and order.placed_at == entry.placed_at]
    if len(related) != 2 or {order.kind.casefold() for order in related} != {"take profit", "stop loss"}:
        return None
    filled = [order for order in related if order.status.casefold() == "filled"]
    if len(filled) == 1 and any(order.status.casefold() in {"cancelled", "canceled"} for order in related):
        return filled[0]
    return None
