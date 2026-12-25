"""Spend only verified API credit. Forecast in microdollars, admit at the maximum request cost."""
import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .openai_budget import BudgetSnapshot

NY = ZoneInfo("America/New_York")
MIN_INTERVAL = 90
REVIEW = "wait_breakout"
# Cold-start estimates from the local chart workload. Billing uses the separate token price guard.
ASTRA_START = 33_000
MINI_START = 4_400
CASH_WEIGHT = 6
MAX_SAMPLES = 120
MINI_MIN_SECONDS = 30


@dataclass(frozen=True)
class Request:
    purpose: str = "research"
    events: tuple[str, ...] = ()


request = ContextVar("astra_request", default=Request())


@contextmanager
def route(purpose: str, events: tuple[str, ...] = ()) -> Iterator[None]:
    token = request.set(Request(purpose, events))
    try:
        yield
    finally:
        request.reset(token)


class Paced(Exception):
    """Another worker may have consumed the latest release or changed the available balance."""


@lru_cache(maxsize=96)
def _bounds(day: date) -> tuple[datetime, datetime, datetime, datetime]:
    def stamp(d: date, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(d, time(hour, minute), NY).astimezone(UTC)
    return stamp(day-timedelta(days=1), 18), stamp(day, 9, 30), stamp(day, 17), stamp(day, 18)


def schedule(now: datetime) -> tuple[str, list[datetime]]:
    local = now.astimezone(NY)
    day = local.date() + timedelta(days=int(local.hour >= 18))
    return day.isoformat(), list(_bounds(day))


@dataclass(frozen=True)
class Segment:
    start: datetime
    end: datetime
    day: str
    weight: int

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def _windows(now: datetime, end: datetime) -> list[Segment]:
    # A projection over local NQ weekday sessions. Unused time, including closures, rolls forward.
    day = date.fromisoformat(schedule(now)[0])
    result: list[Segment] = []
    while _bounds(day)[0] < end:
        if day.weekday() < 5:
            start, cash, close, _ = _bounds(day)
            for a, b, weight in ((start, cash, 1), (cash, close, CASH_WEIGHT)):
                lo, hi = max(now, a), min(end, b)
                if hi > lo:
                    result.append(Segment(lo, hi, day.isoformat(), weight))
        day += timedelta(days=1)
    return result


def _cost(db: sqlite3.Connection, model: str, initial: int) -> int:
    # Legacy reservations didn't store model names. Never infer them from the amount charged.
    rows = db.execute("""SELECT r.actual_micros FROM model_usage u JOIN reservations r ON r.id=u.id
        WHERE u.model=? AND r.actual_micros > 0 ORDER BY u.requested_at DESC LIMIT ?""",
                      (model, MAX_SAMPLES)).fetchall()
    # Smooth early estimates with 12 prior observations. Unknown charges stay fully reserved.
    total = 12 * initial + sum(int(r[0]) for r in rows)
    return (total + 11 + len(rows)) // (12 + len(rows))


@dataclass(frozen=True)
class Forecast:
    remaining: int
    period_end: datetime
    sessions_left: int
    mini_reserve: int
    mini_cost: int
    astra_cost: int
    projected_calls_left: int
    extra_today: int
    mini_seconds: int
    reason: str | None

    def view(self) -> dict[str, Any]:
        return dict(remaining_usd=self.remaining / 1e6, period_end=self.period_end.isoformat(),
                    sessions_left=self.sessions_left, mini_reserve_usd=self.mini_reserve / 1e6,
                    mini_cost_usd=self.mini_cost / 1e6, astra_cost_usd=self.astra_cost / 1e6,
                    projected_calls_left=self.projected_calls_left, extra_today=self.extra_today,
                    mini_seconds=self.mini_seconds, reason=self.reason)


def _forecast(db: sqlite3.Connection, now: datetime, day: str, grant: "BudgetSnapshot",
              windows: list[Segment]) -> Forecast:
    mini = _cost(db, "mini", MINI_START)
    astra = _cost(db, "astra", ASTRA_START)
    funds = grant.remaining_micros
    sessions = len({s.day for s in windows})
    total = sum(s.seconds * s.weight for s in windows)
    today = sum(s.seconds * s.weight for s in windows if s.day == day)
    seconds = sum(s.seconds for s in windows)
    # Aim for one ordinary Mini scan per 120s overnight and 60s in the cash window.
    # Protect at most 65% of remaining credit unless even 90s Astra calls cannot spend the surplus.
    desired = math.ceil(sum(s.seconds / (120 if s.weight == 1 else 60) for s in windows)) * mini
    possible = math.ceil(seconds / MIN_INTERVAL)
    maximum_mini = math.ceil(seconds / MINI_MIN_SECONDS) * mini
    reserve = min(funds, maximum_mini, max(min(desired, funds * 65 // 100), funds - possible * astra))
    calls = min(possible, (funds - reserve) // astra)
    # Allocate over the unexpired part of each session. Legacy calls are already in spent_micros.
    today_calls = min(math.ceil(sum(s.seconds for s in windows if s.day == day) / MIN_INTERVAL),
                      math.ceil(calls * today / total) if total else 0)
    base = 60 if windows and windows[0].weight == CASH_WEIGHT else 120
    interval = max(MINI_MIN_SECONDS, math.ceil(base * desired / reserve)) if reserve else MINI_MIN_SECONDS
    reason = None
    if not grant.authorized:
        reason = "budget_renewal"
    elif grant.blocked or funds < astra:
        reason = "budget_limit"
    elif not windows or now < windows[0].start:
        reason = "market_closed"
    elif not calls:
        reason = "mini_reserve"
    return Forecast(funds, grant.period_end, sessions, reserve, mini, astra, calls, today_calls, interval, reason)


@dataclass(frozen=True)
class Capacity:
    day: str
    used: int
    ready_at: datetime | None
    priority_until: datetime
    events: frozenset[str]
    now: datetime
    forecast: Forecast
    cooldown: datetime
    review_at: datetime | None
    review_count: int

    @property
    def available(self) -> int:
        return int(self.forecast.reason is None and self.ready_at is not None and self.now >= self.ready_at)

    @property
    def review_available(self) -> bool:
        return self.forecast.reason is None and self.review_at is not None and self.now >= self.review_at

    def block(self, req: Request) -> str | None:
        if self.forecast.reason:
            return self.forecast.reason
        if req.events and all(key in self.events for key in req.events):
            return "duplicate"
        if self.now < self.cooldown:
            return "cooldown"
        # Only a review tied to a specific closed candle can use the next slot early.
        if req.purpose == REVIEW and req.events and self.review_available:
            return None
        if not self.available or (req.purpose != REVIEW and self.now < self.priority_until):
            return "paced"
        return None


def initialize(db: sqlite3.Connection, path: Path, now: datetime) -> None:
    """Preserve existing grants, linked reservations and decisions through upgrades."""
    db.execute("""CREATE TABLE IF NOT EXISTS model_usage(
        id TEXT PRIMARY KEY REFERENCES reservations(id), model TEXT NOT NULL, requested_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS model_samples ON model_usage(model,requested_at DESC)")
    # Keep actual request timestamps and the original ledger schema intact on upgrade.
    db.execute("""CREATE TABLE IF NOT EXISTS astra_advances(
        id TEXT PRIMARY KEY REFERENCES astra_requests(id) ON DELETE CASCADE, slot_at TEXT NOT NULL)""")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='astra_requests'").fetchone():
        db.execute("CREATE INDEX IF NOT EXISTS astra_time ON astra_requests(requested_at)")
        return
    db.execute("""CREATE TABLE astra_requests (
        id TEXT PRIMARY KEY, session TEXT NOT NULL, requested_at TEXT NOT NULL,
        purpose TEXT NOT NULL, events TEXT NOT NULL)""")
    db.execute("CREATE INDEX astra_session ON astra_requests(session,requested_at)")
    db.execute("CREATE INDEX astra_time ON astra_requests(requested_at)")
    journal = path.with_name("learning.sqlite3")
    if path.name != "openai-budget.sqlite3" or not journal.is_file():
        return
    day, times = schedule(now)
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=1)) as lab:
        if not lab.execute("SELECT 1 FROM sqlite_master WHERE name='decisions'").fetchone():
            return
        rows = lab.execute("""SELECT id,decided_at FROM decisions WHERE decided_at>=? AND decided_at<?
            AND json_extract(summary,'$.model')='gpt-6.2-astra'""",
                           (times[0].isoformat(), times[-1].isoformat()))
        db.executemany("INSERT INTO astra_requests VALUES (?, ?, ?, 'legacy', '[]')",
                       (("legacy:" + ident, day, stamp) for ident, stamp in rows))


def capacity(db: sqlite3.Connection, now: datetime, grant: "BudgetSnapshot") -> Capacity:
    day, bounds = schedule(now)
    windows = _windows(now, grant.period_end)
    plan = _forecast(db, now, day, grant, windows)
    rows = db.execute("SELECT events,purpose FROM astra_requests WHERE session=?", (day,)).fetchall()
    used = len(rows)
    reviews = sum(row[1] == REVIEW for row in rows)
    events = frozenset(e for row in rows for e in json.loads(row[0]))
    latest = db.execute("""SELECT r.requested_at, a.slot_at FROM astra_requests r
        LEFT JOIN astra_advances a ON a.id=r.id ORDER BY r.requested_at DESC LIMIT 1""").fetchone()
    previous = datetime.fromisoformat(latest[0]) if latest else None
    cooldown = previous + timedelta(seconds=MIN_INTERVAL) if previous else bounds[0]
    ready: datetime | None = None
    review_at: datetime | None = None
    priority = bounds[0]
    if windows and plan.projected_calls_left:
        # Reconstruct spacing from the persisted last reservation. A restart cannot create a burst.
        first = windows[0]
        anchor = previous if previous is not None and bounds[0] <= previous <= now else None
        if anchor and latest and latest[1]:
            # A prepaid review occupies its original slot even after a restart. Further
            # advances must wait for that slot, so the lead can never exceed one call.
            anchor = max(anchor, datetime.fromisoformat(latest[1]))
        start = anchor or bounds[0]
        horizon = _windows(anchor, grant.period_end) if anchor else windows
        spacing = sum(s.seconds * s.weight for s in horizon) / (plan.projected_calls_left + 1)
        due = start
        if anchor:
            # Walk the overnight/cash boundary in weighted seconds rather than wall-clock hours.
            before = max(0.0, (bounds[1]-anchor).total_seconds())
            due = anchor + timedelta(seconds=min(spacing, before) + max(0.0, spacing-before)/CASH_WEIGHT)
        ready = max(first.start, cooldown, due)
        if ready >= bounds[2]:
            ready = next((s.start for s in windows if s.day != day and s.start >= cooldown), None)
        if ready is not None and ready >= grant.period_end:
            ready = None
        review_at = ready
        if (anchor and ready is not None and ready < bounds[2] and plan.projected_calls_left >= 2
                and plan.extra_today >= 2):
            # No borrowing across a session/credit boundary or from the final planned call.
            review_at = max(first.start, cooldown, anchor)
        if (used + 1) % 3 == 0 and ready is not None:
            # Protect the first half of every third opportunity, return unused priority to other setups.
            priority = min(bounds[2], max(cooldown, due) +
                           timedelta(seconds=max(MIN_INTERVAL, spacing / first.weight) / 2))
    return Capacity(day, used, ready, priority, events, now, plan, cooldown, review_at, reviews)


def claim(db: sqlite3.Connection, now: datetime, reservation: str, req: Request,
          grant: "BudgetSnapshot", maximum: int) -> None:
    cap = capacity(db, now, grant)
    if reason := cap.block(req):
        raise Paced(reason)
    if maximum > grant.remaining_micros - cap.forecast.mini_reserve:
        raise Paced("mini_reserve")
    db.execute("INSERT INTO astra_requests VALUES (?, ?, ?, ?, ?)",
               (reservation, cap.day, now.isoformat(), req.purpose, json.dumps(req.events)))
    if req.purpose == REVIEW and cap.ready_at is not None and now < cap.ready_at:
        db.execute("INSERT INTO astra_advances(id,slot_at) VALUES (?,?)",
                   (reservation, cap.ready_at.isoformat()))
