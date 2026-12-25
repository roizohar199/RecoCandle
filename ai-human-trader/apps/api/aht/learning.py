"""Baseline simulation journal. Only separately verified prior-day publications inform the desk."""

import hashlib
import json
import logging
import sqlite3
import time
import zlib
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import learning_coverage, learning_history, learning_rules
from .contracts import BookQuote, Tick
from .equities import SYMBOLS
from .learning_paper import PaperBook
from .learning_replay import METHOD, FollowThrough, Replay
from .learning_router import quant_decision
from .market import Market
from .vision import ChartInput

NY = ZoneInfo("America/New_York")
LOG = logging.getLogger(__name__)
Record = dict[str, Any]
_trace: ContextVar[Record | None] = ContextVar("decision_trace", default=None)
METHOD_EN = ("One simulated NQ per signal. First subsequent bid/ask, one adverse tick on entry, stop and "
             "180-second time exits, target at limit, $3.10 round trip. Gaps over 4s invalidate open legs.")


@contextmanager
def recording(enabled: bool) -> Iterator[Record]:
    """Task-local so a simultaneous second opinion cannot overwrite the primary request."""
    request: Record = {}
    token = _trace.set(request if enabled else None)
    try:
        yield request
    finally:
        _trace.reset(token)


def capture_input(model: str, instructions: str, payload: Record, chart: ChartInput, picture: bytes,
                  effort: str | None, limit: int) -> None:
    trace = _trace.get()
    if trace is not None:
        # Store the inputs to the renderer and a checksum, not screenshots or API credentials.
        trace.update(model=model, instructions=instructions, data=payload, image_detail="low",
                     image_sha256=hashlib.sha256(picture).hexdigest(), chart=vars(chart),
                     reasoning_effort=effort, max_output_tokens=limit)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _through(now: datetime) -> str:
    # Include a settlement delay. The publisher also waits for outstanding native brackets.
    return ((now.astimezone(NY) - timedelta(minutes=5)).date() - timedelta(days=1)).isoformat()


def _invalid(reason: str) -> Record:
    return {"status": "invalid", "reason": reason, "net_usd": None, "tight_net_usd": None}


def _features(quote: Record, book: Record, side: str) -> Record:
    basket = quote.get("nasdaq_equities", {})
    horizon = basket.get("basket", {}).get("15s", {})
    available = horizon.get("available", 0)
    # Missing stock data is not neutral agreement. Require the majority of the configured basket.
    breadth = horizon["advancing"] / available if available >= 6 else None
    directions: dict[str, str] = {}
    for symbol, values in basket.get("stocks", {}).items():
        if values.get("15s") in ("up", "down", "flat"):
            directions[symbol] = values["15s"]
        elif "return_15s_bps" in values:
            value = values["return_15s_bps"]
            directions[symbol] = "up" if value > 0 else "down" if value < 0 else "flat"
    leg = "ask" if side == "BUY" else "bid"
    drift = None
    if side != "WAIT" and quote.get(leg) is not None and book.get(leg) is not None:
        drift = (book[leg] - quote[leg]) * (1 if side == "BUY" else -1)
    return {"stock_count": len(basket.get("stocks", {})), "stock_breadth": breadth,
            "stock_directions": directions, "adverse_points": drift}


def recent_waits(path: Path, expiry: str) -> list[Record]:
    """Restore actual model WAITs only. Legacy rows without recorded reasons are not reconstructed."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        rows = db.execute("""
            SELECT d.decided_at,d.summary,c.answer FROM decisions d
            LEFT JOIN lab_confirmations c ON c.id=d.id
            WHERE json_extract(d.summary,'$.expiry')=? AND
                (json_extract(d.summary,'$.wait_source') IS NOT NULL OR
                 (json_extract(c.answer,'$.action')='WAIT' AND json_extract(c.answer,'$.reviewed_at') IS NOT NULL))
            ORDER BY d.decided_at DESC LIMIT 20
        """, (expiry,)).fetchall()
    result = []
    for stamp, raw, answer in rows:
        summary = json.loads(raw)
        peer = json.loads(answer) if answer else {}
        if peer.get("action") == "WAIT" and peer.get("reviewed_at"):
            result.append({"at": peer["reviewed_at"], "model": peer["model"], "source": "confirmation",
                           "reason": peer.get("reason") or None,
                           **({"es_effect": peer["es_effect"]} if peer.get("es_effect") else {})})
            if peer.get("quant_decision"):
                result[-1]["quant_decision"] = peer["quant_decision"]
        else:
            result.append({"at": stamp, "model": summary["model"], "source": summary["wait_source"],
                           "reason": summary["reason"] or None,
                           **({"es_effect": summary["es_effect"]} if summary.get("es_effect") else {})})
            if summary.get("quant_decision"):
                result[-1]["quant_decision"] = summary["quant_decision"]
    return result


def _history(path: Path) -> tuple[Record, set[str]]:
    """Read only a projection of the actual journal. No historical P&L is a training label."""
    history: Record = {"entries": 0, "closed": 0, "with_model": 0, "with_fill": 0, "net_usd": None,
                       "gross_usd": 0.0, "groups": [], "with_fee_data": 0}
    groups: dict[tuple[str, str], Record] = {}
    ids: set[str] = set()
    if not path.exists():
        return history, ids
    net_cents = 0
    known = 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
            return history, ids
        for key, payload in db.execute("SELECT id,payload FROM entries"):
            row = json.loads(payload)
            history["entries"] += 1
            history["with_model"] += int(bool(row.get("decision_model")))
            if row.get("entry_fill_price") is not None:
                ids.add(key)
            if row.get("closed") and row.get("gross_pnl_usd") is not None:
                history["closed"] += 1
                gross = row["gross_pnl_usd"]
                history["gross_usd"] = round(history["gross_usd"] + gross, 2)
                label = "absorption" if row.get("absorption_confirmation") else row.get("setup") or "other"
                side = row["side"]
                group = groups.setdefault((label, side), {"setup": label, "side": side,
                                          "trades": 0, "wins": 0, "gross_usd": 0.0})
                group["trades"] += 1
                group["wins"] += int(gross > 0)
                group["gross_usd"] = round(group["gross_usd"] + gross, 2)
                quantity = row.get("quantity")
                if isinstance(quantity, int) and quantity > 0:
                    net_cents += round(row["gross_pnl_usd"] * 100) - 310 * quantity
                    known += 1
    if known and known == history["closed"]:
        history["net_usd"] = net_cents / 100
    history.update(with_fill=len(ids), with_fee_data=known, groups=sorted(groups.values(), key=lambda g: g["gross_usd"]))
    return history, ids


def _init(db: sqlite3.Connection) -> None:
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS decisions (
            id TEXT PRIMARY KEY, day TEXT NOT NULL, decided_at TEXT NOT NULL,
            summary TEXT NOT NULL, evidence BLOB NOT NULL, status TEXT NOT NULL,
            outcome TEXT, follow TEXT
        );
        CREATE INDEX IF NOT EXISTS by_day ON decisions(day, decided_at);
        CREATE TABLE IF NOT EXISTS reviews (
            through_day TEXT PRIMARY KEY, generated_at TEXT NOT NULL, evaluation TEXT NOT NULL
        );
    """)
    with db:
        db.execute("UPDATE decisions SET status='invalid',outcome=? WHERE status='pending'",
                   (_json(_invalid("restart")),))


def _closed(db: sqlite3.Connection, through: str) -> list[Record]:
    return [{**json.loads(summary), **json.loads(result)} for summary, result in db.execute(
        "SELECT summary,outcome FROM decisions WHERE day<=? AND status='closed' ORDER BY decided_at,id",
        (through,))]


class _Study:
    """Single writer. Only this thread owns virtual orders and the daily selection."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.pending: dict[str, Replay] = {}
        self.following: dict[str, FollowThrough] = {}
        self.previous_review = ""
        self.active = "baseline"
        self.version = 1
        _init(db)
        self.paper = PaperBook(db)

    def review(self, now: datetime) -> None:
        day = _through(now)
        if self.previous_review == day:
            return
        if self.db.execute("SELECT 1 FROM decisions WHERE day<=? AND status='pending'", (day,)).fetchone():
            return
        saved = self.db.execute("SELECT evaluation FROM reviews WHERE through_day=?", (day,)).fetchone()
        if saved:
            result = json.loads(saved[0])
        else:
            result = learning_rules.evaluate(_closed(self.db, day), through_day=day)
            with self.db:
                self.db.execute("INSERT INTO reviews VALUES(?,?,?)", (day, now.isoformat(), _json(result)))
        self.active, self.version, self.previous_review = result["active"], result["version"], day

    def start(self, summary: Record, evidence: Record) -> None:
        key = summary["decision_id"]
        summary.update(policy=self.active, version=self.version)
        status = "wait" if summary["side"] == "WAIT" else "pending"
        if summary["eligible"] and summary["setup"] == "pullback" and summary["side"] == "SELL":
            # Freeze this before knowing if the first signal will close, lose coverage or win.
            stamp = datetime.fromisoformat(summary["decided_at"])
            start = stamp.replace(minute=stamp.minute // 5 * 5, second=0, microsecond=0)
            summary["repeat_pullback"] = self.db.execute("""
                SELECT 1 FROM decisions WHERE day=? AND decided_at>=? AND decided_at<=?
                AND json_extract(summary,'$.eligible')=1 AND json_extract(summary,'$.setup')='pullback'
                AND json_extract(summary,'$.side')='SELL' LIMIT 1
            """, (summary["day"], start.isoformat(), summary["decided_at"])).fetchone() is not None
        with self.db:
            self.db.execute("INSERT INTO decisions(id,day,decided_at,summary,evidence,status) VALUES(?,?,?,?,?,?)",
                            (key, summary["day"], summary["decided_at"], _json(summary),
                             zlib.compress(_json(evidence).encode(), 3), status))
        if status == "pending":
            self.pending[key] = Replay(summary["side"], datetime.fromisoformat(summary["decided_at"]),
                                       evidence.get("anchors"))
        self.paper.start(summary, evidence)

    def finish(self, key: str, result: Record) -> None:
        follow = self.pending[key].follow if result["status"] == "closed" else None
        with self.db:
            self.db.execute("UPDATE decisions SET status=?,outcome=?,follow=? WHERE id=?",
                            (result["status"], _json(result),
                             _json(follow.result) if follow and follow.result else None, key))
        if follow and follow.result is None:
            self.following[key] = follow
        del self.pending[key]

    def interrupt(self, reason: str) -> None:
        self.paper.interrupt(reason)
        for key in list(self.pending):
            self.finish(key, self.pending[key].interrupt(reason))
        with self.db:
            self.db.executemany("UPDATE decisions SET follow=? WHERE id=?",
                                [(_json({"status": "invalid", "reason": reason, "markout_ticks": None}), key)
                                 for key in self.following])
        self.following.clear()

    def feed(self, ticks: Sequence[Tick | BookQuote]) -> None:
        self.paper.feed(ticks)
        for tick in ticks:
            if not self.pending and not self.following:
                return
            for key, tracker in list(self.following.items()):
                mark = tracker.update(tick)
                if mark is not None:
                    with self.db:
                        self.db.execute("UPDATE decisions SET follow=? WHERE id=?", (_json(mark), key))
                    del self.following[key]
            for key, trial in list(self.pending.items()):
                result = trial.update(tick)
                if result is not None:
                    self.finish(key, result)


class LearningLab:
    """Bounded nonblocking producer. Loss of evidence invalidates pending simulations only."""

    def __init__(self, path: Path, history: Path):
        self.path = path
        self.history = history
        self._queue: Queue[tuple[int, str, Any]] = Queue(maxsize=2048)
        self._generation = 0
        self._stop = Event()
        self._ready = Event()
        self._thread = Thread(target=self._run, daemon=True, name="NQ paper learning")
        self.error: str | None = None

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=8)

    def fail(self, reason: str) -> None:
        self._generation += 1
        self.error = reason

    @property
    def healthy(self) -> bool:
        return self.error is None and self._thread.is_alive() and not self._stop.is_set()

    def _post(self, kind: str, value: Any) -> bool:
        if not self._stop.is_set():
            try:
                self._queue.put_nowait((self._generation, kind, value))
                return True
            except Full:
                self.fail("queue_overflow")
        return False

    def feed(self, ticks: Sequence[Tick | BookQuote], reset: bool) -> None:
        if reset:
            self._generation += 1
        self._post("ticks", ticks)

    def record_confirmation(self, key: str, answer: Record) -> None:
        self._post("confirmation", (key, answer))

    def record_quant_idea(self, key: str, vote: Record, account: str, quantity: int | None) -> None:
        """Keep the promoted signal linked to the original WAIT without rewriting its evidence."""
        try:
            data = dict(vote=vote.copy(), execution_account=account, execution_quantity=quantity)
            self._queue.put_nowait((self._generation, "quant_idea", (key, data)))
        except Full:
            LOG.warning("Could not save promoted signal score")

    def record_execution_skip(self, key: str, detail: Record) -> None:
        """Best effort only. Reserve queue space for ticks and decision evidence."""
        if self._stop.is_set() or self._queue.qsize() >= self._queue.maxsize // 2:
            return
        try:
            self._queue.put_nowait((self._generation, "execution_skip", (key, detail.copy())))
        except Full:
            pass

    @staticmethod
    def _save_execution_skip(db: sqlite3.Connection, key: str, detail: Record) -> None:
        try:
            payload = _json(detail)
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS execution_skips (
                    decision_id TEXT PRIMARY KEY, detail TEXT NOT NULL
                )""")
                db.execute("""INSERT OR IGNORE INTO execution_skips(decision_id, detail)
                              SELECT id, ? FROM decisions WHERE id=?""", (payload, key))
        except (sqlite3.Error, TypeError, ValueError, OverflowError, RecursionError):
            LOG.warning("Could not save optional execution skip diagnostics")

    def decision(self, *, at: datetime, market: Market, side: str, setup: str, model: str, reason: str,
                 quote: Record, trace: Record, block: str | None, raw: Record, elapsed_ms: float,
                 anchors: Record | None, mode: str, context: Record) -> str | None:
        key = uuid4().hex
        if isinstance(context.get("quant_engine"), dict):
            context = {**context, "quant_engine": {**context["quant_engine"], "signal_id": key}}
        current_book = market.book
        book = current_book.model_dump(mode="json") if current_book else {}
        summary = {
            "decision_id": key, "decided_at": at.astimezone(UTC).isoformat(),
            "day": at.astimezone(NY).date().isoformat(), "expiry": market.contract.contract_expiry,
            "side": side, "setup": setup, "model": model, "reason": reason[:350],
            "eligible": block is None if side != "WAIT" else None, "block": block,
            "elapsed_ms": elapsed_ms, "mode": mode, **_features(quote, book, side),
        }
        if raw.get("formula26") is True:
            summary["formula26"] = True
        if "es_context" in quote and raw.get("es_effect"):
            summary["es_effect"] = raw["es_effect"]
        if quant := quant_decision(quote, raw, model):
            summary["quant_decision"] = quant
        if raw.get("action") == "WAIT" and context.get("wait_source"):
            summary["wait_source"] = context["wait_source"]
        stocks = quote.get("nasdaq_equities", {}).get("stocks", {})
        evidence = {"schema": 1, "quote": quote, "book_at_decision": book, "model_input": trace,
                    "output": raw, "anchors": anchors, "stocks": {s: stocks.get(s) for s in SYMBOLS},
                    "context": context}
        return key if self._post("decision", (summary, evidence)) and self.healthy else None

    def _run(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=2)) as db:
                study = _Study(db)
                study.review(datetime.now(UTC))
                self._ready.set()
                generation = 0
                check_at = time.monotonic()
                last_feed = check_at
                while not self._stop.is_set() or not self._queue.empty():
                    if time.monotonic() >= check_at:
                        study.review(datetime.now(UTC))
                        check_at = time.monotonic() + 15
                    try:
                        token, kind, data = self._queue.get(timeout=.25)
                    except Empty:
                        pending = (study.pending or study.following or study.paper.pending
                                   or study.paper.brackets or study.paper.setup_trials)
                        if pending and time.monotonic() - last_feed > 8:
                            study.interrupt("feed_timeout")
                        continue
                    if kind == "execution_skip":
                        self._save_execution_skip(db, *data)
                        continue
                    if kind == "quant_idea":
                        key, detail = data
                        with db:
                            db.execute("CREATE TABLE IF NOT EXISTS quant_ideas (id TEXT PRIMARY KEY, detail TEXT)")
                            db.execute("INSERT OR IGNORE INTO quant_ideas VALUES(?,?)", (key, _json(detail)))
                        continue
                    if generation != token:
                        study.interrupt("feed_gap")
                        generation = token
                    if kind == "decision":
                        study.start(*data)
                    elif kind == "confirmation":
                        key, answer = data
                        with db:
                            db.execute("INSERT OR IGNORE INTO lab_confirmations VALUES(?,?)", (key, _json(answer)))
                    else:
                        last_feed = time.monotonic()
                        study.feed(data)
                study.interrupt("shutdown")
        except Exception:
            LOG.exception("Local learning worker stopped")
            self.error = "worker_error"
            self._stop.set()
        finally:
            self._ready.set()

    def report(self) -> Record:
        if not self._ready.wait(3) or not self.path.exists():
            raise OSError("Learning database unavailable")
        history, ids = _history(self.history)
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            current = db.execute(
                "SELECT through_day, generated_at, evaluation FROM reviews ORDER BY through_day DESC LIMIT 1"
            ).fetchone()
            if not current:
                raise OSError("Evaluation unavailable")
            day, last_review, saved = current
            result = _summarize(db, ids)
            evaluation = json.loads(saved)
            now = datetime.now(UTC)
            coverage = learning_coverage.coverage(db, self.history, now.astimezone(NY).date().isoformat())
            return {"enabled": True, "healthy": self.healthy,
                    "error": self.error, "generated_at": now.isoformat(), "through_day": day, "coverage": coverage,
                    "reviewed_at": last_review, "method": METHOD, "method_en": METHOD_EN,
                    "history": history, "historical": learning_history.report(self.path),
                    "evaluation": evaluation, **result}


def _summarize(db: sqlite3.Connection, ids: set[str]) -> Record:
    totals = dict.fromkeys(("decisions", "wait", "signals", "blocked", "pending", "invalid", "closed",
                            "days", "stocks", "linked_fills"), 0)
    rejected = {"trades": 0, "wins": 0, "net_usd": 0.0}
    groups: dict[tuple[str, str, str], Record] = {}
    recent: list[Record] = []
    days: set[str] = set()
    policies: dict[str, list[Record]] = defaultdict(list)
    for key, summary, status, outcome, follow in db.execute(
        "SELECT id,summary,status,outcome,follow FROM decisions ORDER BY decided_at DESC,rowid DESC"
    ):
        row, fill = json.loads(summary), json.loads(outcome) if outcome else {}
        totals["decisions"] += 1
        totals[status] += 1
        totals["stocks"] += int(row["stock_count"] > 0)
        totals["signals"] += int(status != "wait")
        totals["blocked"] += int(row["eligible"] is False)
        totals["linked_fills"] += int(key in ids)
        days.add(row["day"])
        if len(recent) < 24:
            recent.append({**row, "status": status, "net_usd": fill.get("net_usd"),
                           "tight_net_usd": fill.get("tight_net_usd"), "exit_kind": fill.get("exit_kind"),
                           "invalid_reason": fill.get("reason"), "linked_fill": key in ids,
                           "follow": json.loads(follow) if follow else None})
        if status != "closed":
            continue
        group_key = row["setup"], row["side"], row["model"]
        if row["eligible"]:
            policies[row["day"]].append({**row, **fill})
            group = groups.setdefault(group_key, {"setup": row["setup"], "model": row["model"],
                                      "side": row["side"], "trades": 0, "wins": 0, "net_usd": 0.0})
        else:
            group = rejected
        group["trades"] += 1
        group["wins"] += int(fill["net_usd"] > 0)
        group["net_usd"] = round(group["net_usd"] + fill["net_usd"], 2)
    totals["days"] = len(days)
    # Each decision keeps the policy known at that moment, even after a promotion or rollback.
    simulated_net = fixed_net = 0.0
    for daily in policies.values():
        daily.reverse()
        choices = {name: learning_rules.simulate(daily, name) for name in {r["policy"] for r in daily}}
        for row in daily:
            fixed_net += row["net_usd"]
            simulated_net += choices[row["policy"]].get(row["decision_id"], float(row["net_usd"]))
    return {"totals": totals, "recent": recent, "groups": list(groups.values()), "rejected": rejected,
            "forward": {"baseline_usd": round(fixed_net, 2), "adaptive_usd": round(simulated_net, 2),
                        "difference_usd": round(simulated_net - fixed_net, 2)}}
