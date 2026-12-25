"""Authenticated, at-most-once receipt of live v11 triangles from NinjaTrader."""
import asyncio
import json
import sqlite3
from collections import deque
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from .absorption import MAX_CONFIRMATION_AGE, AbsorptionSignal
from .contracts import Model

Record = dict[str, Any]


class Triangle(Model):
    side: Literal["BUY", "SELL"]
    level: float = Field(gt=0, le=10_000_000, multiple_of=.25, strict=True)
    retest_at: int = Field(strict=True, gt=0, multiple_of=60)
    absorption_delta: int = Field(strict=True, ge=1)
    rejection_extreme: float = Field(gt=0, le=10_000_000, multiple_of=.25, strict=True)
    confirmed_at: int = Field(strict=True, gt=0, multiple_of=60)
    confirmation_close: float = Field(gt=0, le=10_000_000, multiple_of=.25, strict=True)

    @model_validator(mode="after")
    def confirmed(self) -> Self:
        sign = 1 if self.side == "BUY" else -1
        if (self.confirmed_at <= self.retest_at or sign * (self.rejection_extreme - self.level) <= 0
                or sign * (self.confirmation_close - self.rejection_extreme) <= 0):
            raise ValueError("Not a confirmed absorption retest")
        return self


class RoiMessage(Model):
    kind: Literal["heartbeat", "signal"]
    instrument: Literal["NQ"]
    expiry: str = Field(pattern=r"^20[0-9]{2}-(03|06|09|12)$")
    sent_at: int = Field(strict=True, gt=0)
    signal: Triangle | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.kind == "signal") != (self.signal is not None):
            raise ValueError("Invalid indicator message")
        if self.signal and self.signal.confirmed_at > self.sent_at:
            raise ValueError("Future confirmation")
        return self


class RoiInbox:
    """Claim before dispatch. Never re-queue an old signal on restart or re-arm."""

    def __init__(self, path: Path, expiry: str):
        self.path = path
        self.expiry = expiry
        self.recent: deque[Record] = deque(maxlen=30)
        self.last_contact_at: str | None = None
        self.pending: AbsorptionSignal | None = None
        self.active_since = 0.0
        self._write = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self.error = False
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS triangles (
                expiry TEXT NOT NULL, stamp INTEGER NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(expiry,stamp))""")
            for raw, in db.execute("SELECT data FROM triangles ORDER BY stamp DESC LIMIT 30").fetchall():
                row = json.loads(raw)
                if row["status"] in ("waiting", "dispatched", "waiting_for_order"):
                    row["status"] = "uncertain"
                    db.execute("UPDATE triangles SET data=? WHERE expiry=? AND stamp=?",
                               (json.dumps(row), row["expiry"], row["confirmed_at"]))
                self.recent.append(row)

    def _save(self, row: Record, insert: bool) -> bool:
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            values = (json.dumps(row, ensure_ascii=False), row["expiry"], row["confirmed_at"])
            query = ("INSERT OR IGNORE INTO triangles(data,expiry,stamp) VALUES(?,?,?)" if insert else
                     "UPDATE triangles SET data=? WHERE expiry=? AND stamp=?")
            return db.execute(query, values).rowcount == 1

    async def _persist(self, row: Record) -> None:
        async with self._write:
            try:
                if not await asyncio.to_thread(self._save, row.copy(), False):
                    self.error = True
            except sqlite3.Error:
                self.error = True

    def change(self, event: AbsorptionSignal, status: str | None = None, **details: Any) -> None:
        row = next((r for r in self.recent if r["confirmed_at"] == event.confirmed_at
                    and r["expiry"] == self.expiry), None)
        if row is None:
            return
        if status:
            row["status"] = status
            if self.pending is event and status != "waiting":
                self.pending = None
        row.update(details)
        task = asyncio.create_task(self._persist(row))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def flush(self) -> None:
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks))

    async def receive(self, message: RoiMessage, now: datetime, mode: str, busy: bool) -> str:
        valid_contract = message.expiry == self.expiry
        stamp = now.timestamp()
        if abs(message.sent_at - stamp) > 30:
            return "expired"
        if valid_contract:
            self.last_contact_at = now.isoformat()
        if message.signal is None:
            return "heartbeat" if valid_contract else "wrong_contract"
        event = AbsorptionSignal(**message.signal.model_dump())
        since = self.active_since
        async with self._write:
            if not valid_contract:
                status = "wrong_contract"
            elif not 0 <= stamp - event.confirmed_at <= MAX_CONFIRMATION_AGE:
                status = "expired"
            elif mode not in ("desktop", "desktop_continuous"):
                status = mode
            elif event.confirmed_at < since or self.active_since != since:
                status = "unarmed"
            elif busy or self.pending:
                status = "busy"
            else:
                status = "waiting"
            row = dict(**asdict(event), expiry=message.expiry, status=status, received_at=now.isoformat())
            try:
                if not await asyncio.to_thread(self._save, row, True):
                    return "duplicate"
            except sqlite3.Error:
                self.error = True
                return "review_error"
            self.recent.appendleft(row)
            if status == "waiting":
                if self.active_since != since:
                    self.change(event, "cancelled")
                    return "cancelled"
                self.pending = event
            return status

    def summary(self) -> Record:
        return dict(source="indicator", last_contact_at=self.last_contact_at,
                    recent=list(self.recent), error=self.error)
