"""Optional, idempotent model calls. Use a sublimit inside the existing verified monthly grant."""
import asyncio
import json
import logging
import sqlite3
import zlib
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from . import astra_pacing
from . import learning_ideas as ideas
from . import learning_router as router
from .budgeted_openai import ASTRA_MODEL, MINI_MODEL, AnalysisDeferred
from .learning import NY, Record, _json
from .openai_budget import BudgetGuard, BudgetReservation

CAP = 400_000
MAX_PAIRS = 6
LOG = logging.getLogger(__name__)


class CappedBudget(BudgetGuard):
    """Claim one upper bound for this call. Keep it in the day ledger even after settlement."""

    def __init__(self, path: Path, lab: Path, key: str):
        super().__init__(path)
        self.lab = lab
        self.key = key

    def reserve(self, cost_micros: int, now: datetime, *,
                astra: astra_pacing.Request | None = None, mini: bool = False) -> BudgetReservation | None:
        today = now.astimezone(NY).date().isoformat()
        with closing(sqlite3.connect(self.lab, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            total = db.execute("SELECT coalesce(sum(reserved),0) FROM lab_calls WHERE run_day=?",
                               (today,)).fetchone()[0]
            if cost_micros <= 0 or total + cost_micros > CAP:
                raise AnalysisDeferred("lab_limit")
            claimed = db.execute("UPDATE lab_calls SET reserved=? WHERE id=? AND run_day=? AND reserved=0",
                                 (cost_micros, self.key, today))
            if claimed.rowcount != 1:
                raise AnalysisDeferred("lab_limit")
        return super().reserve(cost_micros, now, astra=astra, mini=mini)


def _claim(path: Path, key: str, day: str) -> tuple[bool, Record]:
    today = datetime.now(NY).date().isoformat()
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        saved = db.execute("SELECT result FROM lab_calls WHERE id=?", (key,)).fetchone()
        if saved:
            return False, json.loads(saved[0]) if saved[0] else {"error": "provider_error"}
        used, count = db.execute("SELECT coalesce(sum(reserved),0),count(*) FROM lab_calls WHERE run_day=?",
                                 (today,)).fetchone()
        if used >= CAP or count >= MAX_PAIRS + 1:
            return False, {"error": "limited"}
        db.execute("INSERT INTO lab_calls(id,run_day,report_day) VALUES(?,?,?)", (key, today, day))
        return True, {}


def _store(path: Path, key: str, result: Record) -> None:
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("UPDATE lab_calls SET result=? WHERE id=?", (_json(result), key))


def _evidence(path: Path, key: str) -> Record:
    with closing(sqlite3.connect(path, timeout=2)) as db:
        data, = db.execute("SELECT evidence FROM decisions WHERE id=?", (key,)).fetchone()
    return {"model_input": json.loads(zlib.decompress(data))["model_input"]}


def cost(db: sqlite3.Connection, day: str, reason: str | None) -> Record:
    count, total = db.execute("SELECT count(*),coalesce(sum(reserved),0) FROM lab_calls "
                              "WHERE report_day=? AND run_day<>'reused'",
                              (day,)).fetchone()
    return {"attempts": count, "reserved_usd": total / 1e6, "max_usd": CAP / 1e6, "reason": reason}


def _reuse(path: Path, day: str, key: str) -> bool:
    # Preserve the outcome-blind daily sample. Only reuse a review for a selected observation.
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        entry = db.execute("SELECT answer FROM lab_confirmations WHERE id=?", (key,)).fetchone()
        if entry is None:
            return False
        db.execute("INSERT OR IGNORE INTO lab_calls(id,run_day,report_day,result) VALUES(?,'reused',?,?)",
                   ("pair:" + key, day, _json({"value": json.loads(entry[0])})))
        return True


class Reviews:
    def __init__(self, path: Path, day: str, client: AsyncOpenAI | None, budget: BudgetGuard | None):
        self.path, self.day = path, day
        self.client, self.budget = client, budget
        self.reason: str | None = None

    async def call(self, key: str, operation: Callable[[AsyncOpenAI, BudgetGuard], Awaitable[Any]]) -> Any:
        if self.client is None or self.budget is None:
            self.reason = "unavailable"
            return None
        if self.reason in {"limited", "budget"}:
            return None
        new, saved = await asyncio.to_thread(_claim, self.path, key, self.day)
        if new:
            try:
                guard = await asyncio.to_thread(CappedBudget, self.budget.path, self.path, key)
                saved = {"value": await operation(self.client, guard)}
            except AnalysisDeferred as error:
                if str(error) in {"paced", "cooldown", "duplicate", "daily_limit", "mini_reserve", "market_closed"}:
                    # A closed Astra window must not disable budgeted Mini research.
                    saved = {"error": "astra_pacing"}
                else:
                    saved = {"error": "limited" if str(error) == "lab_limit" else "budget"}
            except Exception as error:
                LOG.warning("Offline review unsuccessful (%s)", type(error).__name__)
                saved = {"error": "provider_error"}
            await asyncio.to_thread(_store, self.path, key, saved)
        if saved.get("error"):
            self.reason = saved["error"]
        return saved.get("value")

    async def propose(self, groups: list[Record]) -> tuple[str, list[Record]]:
        if not groups:
            return "local", []
        model = MINI_MODEL if date.fromisoformat(self.day).day % 2 else ASTRA_MODEL
        result = await self.call("ideas:" + self.day, lambda c, b: ideas.propose(c, b, model, groups))
        if not result and self.reason not in {"limited", "budget", "unavailable"}:
            model = router.OTHER[model]
            result = await self.call("price:" + self.day, lambda c, b: ideas.price_idea(c, b, model, groups))
            if result:
                self.reason = None
        if not result:
            self.reason = self.reason or "provider_error"
            return "local", ideas.local_ideas(groups)
        return model, list(result)

    async def pair(self, rows: list[Record]) -> None:
        choices = router.sample(rows, through_day=self.day, limit=len(rows))
        # Give first priority to setups with an already validated paper choice for this snapshot.
        chosen = [r for r in choices if r.get("selected")][:MAX_PAIRS // 2]
        choices = chosen + [r for r in choices if r not in chosen]
        for row in choices[:MAX_PAIRS]:
            key = row["decision_id"]
            if await asyncio.to_thread(_reuse, self.path, self.day, key):
                continue

            async def review(client: AsyncOpenAI, budget: BudgetGuard, decision: str = key) -> Record:
                evidence = await asyncio.to_thread(_evidence, self.path, decision)
                return await router.challenge(client, budget, evidence,
                                              deadline=datetime.now(UTC) + timedelta(seconds=8))

            answer = await self.call("pair:" + key, review)
            if answer:
                row["challenger"] = answer

