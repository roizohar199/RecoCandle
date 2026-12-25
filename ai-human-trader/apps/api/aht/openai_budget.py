"""Persistent reservation of a verified OpenAI credit grant."""

import sqlite3
from calendar import monthrange
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import astra_pacing

MAX_MONTHLY_MICROS = 100_000_000


class ReservationExceeded(RuntimeError):
    """OpenAI reported a cost above the amount reserved for its request."""


@dataclass(frozen=True)
class BudgetReservation:
    id: str


@dataclass(frozen=True)
class BudgetSnapshot:
    period_start: datetime
    period_end: datetime
    limit_micros: int
    spent_micros: int
    authorized: bool
    blocked: bool

    @property
    def remaining_micros(self) -> int:
        if not self.authorized or self.blocked:
            return 0
        return max(0, self.limit_micros - self.spent_micros)


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Budget timestamps must include a timezone")
    return value.astimezone(UTC)


def _monthly_boundary(anchor: datetime, months: int) -> datetime:
    year_offset, zero_month = divmod(anchor.month - 1 + months, 12)
    year, month = anchor.year + year_offset, zero_month + 1
    day = min(anchor.day, monthrange(year, month)[1])
    return _utc(anchor.replace(year=year, month=month, day=day))


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    # Missing files must only be created by explicit grant initialization.
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=2)) as connection, connection:
        connection.execute("PRAGMA synchronous=FULL")
        yield connection


class BudgetGuard:
    """Reserve conservatively before I/O and reconcile reported usage afterwards."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        with _connect(self.path) as connection:
            config = connection.execute(
                "SELECT monthly_limit_micros, renewal_anchor, timezone_key FROM configuration"
            ).fetchone()
            if config is None:
                raise RuntimeError("The OpenAI budget ledger has not been initialized")
        configured_limit, serialized_anchor, timezone_key = config
        # The workstation ceiling also applies to older ledgers with a higher limit.
        self.limit_micros = min(configured_limit, MAX_MONTHLY_MICROS)
        anchor = datetime.fromisoformat(serialized_anchor)
        self._anchor = anchor.astimezone(ZoneInfo(timezone_key)) if timezone_key else anchor
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            astra_pacing.initialize(connection, self.path, datetime.now(UTC))

    def astra_capacity(self, now: datetime) -> astra_pacing.Capacity:
        with _connect(self.path) as connection:
            connection.execute("BEGIN")
            return astra_pacing.capacity(connection, _utc(now), self._snapshot(connection, now))

    @classmethod
    def initialize(
        cls, path: Path, *, monthly_limit_micros: int, renewal_anchor: datetime, opening_spent_micros: int
    ) -> "BudgetGuard":
        """Create a ledger and authorize the anchor's already verified grant."""
        if not 0 < monthly_limit_micros <= MAX_MONTHLY_MICROS or opening_spent_micros < 0:
            raise ValueError("Monthly limit must be positive and at most $100, with nonnegative opening spend")
        first_cycle = _utc(renewal_anchor).isoformat()
        resolved = path.resolve()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.touch(exist_ok=False)
        timezone_key = renewal_anchor.tzinfo.key if isinstance(renewal_anchor.tzinfo, ZoneInfo) else None
        with _connect(resolved) as connection:
            connection.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE configuration (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    monthly_limit_micros INTEGER NOT NULL CHECK (monthly_limit_micros > 0),
                    renewal_anchor TEXT NOT NULL,
                    timezone_key TEXT
                );
                CREATE TABLE periods (
                    period_start TEXT PRIMARY KEY,
                    spent_micros INTEGER NOT NULL CHECK (spent_micros >= 0),
                    blocked INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1))
                );
                CREATE TABLE reservations (
                    id TEXT PRIMARY KEY,
                    period_start TEXT NOT NULL REFERENCES periods(period_start),
                    reserved_micros INTEGER NOT NULL CHECK (reserved_micros > 0),
                    actual_micros INTEGER CHECK (actual_micros >= 0)
                );
            """)
            connection.execute("INSERT INTO configuration VALUES (1, ?, ?, ?)",
                               (monthly_limit_micros, renewal_anchor.isoformat(), timezone_key))
            connection.execute("INSERT INTO periods (period_start, spent_micros) VALUES (?, ?)",
                               (first_cycle, opening_spent_micros))
        return cls(resolved)

    def _period(self, now: datetime) -> tuple[datetime, datetime]:
        utc_now = _utc(now)
        local = utc_now.astimezone(self._anchor.tzinfo)
        months = 12 * (local.year - self._anchor.year) + local.month - self._anchor.month
        start = _monthly_boundary(self._anchor, months)
        if utc_now < start:
            months -= 1
            start = _monthly_boundary(self._anchor, months)
        if months < 0:
            raise ValueError("The clock is before the initial OpenAI grant period")
        return start, _monthly_boundary(self._anchor, months + 1)

    def _snapshot(self, connection: sqlite3.Connection, now: datetime) -> BudgetSnapshot:
        start, end = self._period(now)
        title = start.isoformat()
        row = connection.execute("SELECT spent_micros FROM periods WHERE period_start = ?", (title,)).fetchone()
        blocked = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM periods WHERE blocked = 1 OR period_start > ?)", (title,)
        ).fetchone()[0]
        return BudgetSnapshot(start, end, self.limit_micros, row[0] if row else 0, row is not None, bool(blocked))

    def snapshot(self, now: datetime) -> BudgetSnapshot:
        with _connect(self.path) as connection:
            return self._snapshot(connection, now)

    def authorize_period(self, now: datetime, opening_spent_micros: int) -> None:
        """Enable this cycle after its OpenAI credit grant has been checked."""
        if opening_spent_micros < 0:
            raise ValueError("Opening spend cannot be negative")
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(connection, now)
            if snapshot.authorized or snapshot.blocked:
                raise ValueError("The OpenAI grant period is already authorized or blocked")
            connection.execute("INSERT INTO periods (period_start, spent_micros) VALUES (?, ?)",
                               (snapshot.period_start.isoformat(), opening_spent_micros))

    def tighten_remaining(self, now: datetime, verified_remaining_micros: int) -> None:
        """Account for additional spending observed in the same grant elsewhere in the organization."""
        if verified_remaining_micros < 0:
            raise ValueError("A verified remaining balance cannot be negative")
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(connection, now)
            if not snapshot.authorized or snapshot.blocked:
                raise ValueError("The OpenAI grant period is not authorized or has been blocked")
            # A recent upper bound is already deducted but may still be refunded. Apply a verified
            # reduction to the pre-request balance, so settlement cannot undo a manual tightening.
            in_flight = connection.execute(
                """SELECT coalesce(sum(r.reserved_micros), 0)
                   FROM reservations r JOIN model_usage u ON u.id=r.id
                   WHERE r.period_start=? AND r.actual_micros IS NULL AND u.requested_at>=?""",
                (snapshot.period_start.isoformat(), (_utc(now)-timedelta(seconds=30)).isoformat()),
            ).fetchone()[0]
            reduction = snapshot.remaining_micros + in_flight - verified_remaining_micros
            if reduction > 0:
                connection.execute("UPDATE periods SET spent_micros = spent_micros + ? WHERE period_start = ?",
                                   (reduction, snapshot.period_start.isoformat()))

    def reserve(self, cost_micros: int, now: datetime, *,
                astra: astra_pacing.Request | None = None, mini: bool = False) -> BudgetReservation | None:
        if cost_micros <= 0:
            raise ValueError("An OpenAI request reservation must be positive")
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(connection, now)
            if cost_micros > snapshot.remaining_micros:
                return None
            reservation = BudgetReservation(uuid4().hex)
            if astra is not None:
                astra_pacing.claim(connection, _utc(now), reservation.id, astra, snapshot, cost_micros)
            period = snapshot.period_start.isoformat()
            connection.execute(
                "UPDATE periods SET spent_micros = spent_micros + ? WHERE period_start = ?", (cost_micros, period)
            )
            connection.execute("INSERT INTO reservations (id, period_start, reserved_micros) VALUES (?, ?, ?)",
                               (reservation.id, period, cost_micros))
            if astra is not None or mini:
                connection.execute("INSERT INTO model_usage VALUES (?, ?, ?)",
                                   (reservation.id, "astra" if astra is not None else "mini", _utc(now).isoformat()))
        return reservation

    def settle(self, reservation: BudgetReservation, actual_micros: int, *, unsent: bool = False) -> None:
        """Settle once. A request with unknown usage keeps its reservation in full."""
        if actual_micros < 0 or (unsent and actual_micros):
            raise ValueError("Reported OpenAI cost cannot be negative")
        with _connect(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT period_start, reserved_micros, actual_micros FROM reservations WHERE id = ?",
                (reservation.id,),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown OpenAI request reservation")
            period, reserved_micros, original_actual = row
            if original_actual is not None:
                if original_actual != actual_micros:
                    raise ValueError("The OpenAI request was already settled at a different cost")
                return
            delta = actual_micros - reserved_micros
            connection.execute("UPDATE reservations SET actual_micros = ? WHERE id = ?",
                               (actual_micros, reservation.id))
            if unsent:
                connection.execute("DELETE FROM astra_advances WHERE id = ?", (reservation.id,))
                connection.execute("DELETE FROM astra_requests WHERE id = ?", (reservation.id,))
            connection.execute(
                "UPDATE periods SET spent_micros = spent_micros + ?, blocked = MAX(blocked, ?) WHERE period_start = ?",
                (delta, int(delta > 0), period),
            )
        if delta > 0:
            raise ReservationExceeded("The reported OpenAI cost exceeded its reservation. Further requests are blocked.")
