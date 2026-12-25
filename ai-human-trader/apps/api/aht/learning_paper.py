"""Frozen setup definitions and two independent virtual fills per decision, never broker orders."""
import json
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from . import learning_brackets
from . import learning_ideas as ideas
from .contracts import BookQuote, Tick
from .learning_replay import Replay

Record = dict[str, Any]
SETUP_FAMILY = {"breakout": "breakout", "sweep": "reversal", "engulfing": "reversal", "vwap_cross": "other"}


def initialize(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS lab_days (
            day TEXT PRIMARY KEY, published TEXT NOT NULL, report TEXT NOT NULL,
            policy TEXT NOT NULL, ideas TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS lab_tape (
            id TEXT PRIMARY KEY, day TEXT NOT NULL, decided_at TEXT NOT NULL, expiry TEXT NOT NULL,
            features TEXT NOT NULL, picks TEXT NOT NULL, selected TEXT, buy TEXT, sell TEXT);
        CREATE INDEX IF NOT EXISTS lab_tape_day ON lab_tape(day,decided_at);
        CREATE TABLE IF NOT EXISTS lab_calls (
            id TEXT PRIMARY KEY, run_day TEXT NOT NULL, report_day TEXT NOT NULL,
            reserved INTEGER NOT NULL DEFAULT 0, result TEXT);
        CREATE TABLE IF NOT EXISTS lab_confirmations (id TEXT PRIMARY KEY, answer TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS lab_brackets (
            id TEXT PRIMARY KEY, day TEXT NOT NULL, plan TEXT NOT NULL, result TEXT);
        CREATE INDEX IF NOT EXISTS lab_brackets_pending ON lab_brackets(day) WHERE result IS NULL;
        CREATE TABLE IF NOT EXISTS lab_setup_trials (
            id TEXT NOT NULL, day TEXT NOT NULL, side TEXT NOT NULL,
            result TEXT, PRIMARY KEY(id,side));
        CREATE INDEX IF NOT EXISTS lab_setup_pending ON lab_setup_trials(day) WHERE result IS NULL;
    """)


def _native_trial(summary: Record, evidence: Record, at: datetime, side: str) -> learning_brackets.Pair | None:
    """Only chart WAIT opportunities can produce an additional entry. Never borrow a later quote."""
    if (summary.get("side") != "WAIT" or summary.get("setup") != "wait"
            or summary.get("eligible") is not None or summary.get("block") is not None
            or evidence.get("quote", {}).get("absorption_setup") is not None
            or evidence.get("context", {}).get("prior_high") is not None):
        return None
    book = evidence.get("book_at_decision")
    if not isinstance(book, dict):
        return None
    try:
        if "timestamp" in book and not 0 <= (at - datetime.fromisoformat(book["timestamp"])).total_seconds() <= 4:
            return None
        bid, ask = book["bid"], book["ask"]
        if (not learning_brackets._price(bid) or not learning_brackets._price(ask)
                or bid > ask or ask - bid + 0.25 >= 30 * 0.25):
            return None
        ticket = {"instrument": "NQ", "quantity": 1, "expiry": summary["expiry"], "side": side,
                  "entry_reference": ask + 0.25 if side == "BUY" else bid - 0.25,
                  "cutoff_s": int(at.timestamp()) // 15 * 15, "stop_ticks": 30, "target_ticks": 30}
        return learning_brackets.Pair(at, side, ticket)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


class PaperBook:
    """Created on the market journal thread. Freeze picks before the first future tick."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        initialize(db)
        self.pending: dict[tuple[str, str], Replay] = {}
        self.brackets: dict[str, learning_brackets.Pair] = {}
        self.setup_trials: dict[tuple[str, str], learning_brackets.Pair] = {}
        self.version = ""
        self.rules: list[Record] = []
        self.policy: dict[str, str] = {}
        with db:
            invalid = json.dumps({"status": "invalid", "reason": "restart"})
            db.execute("UPDATE lab_tape SET buy=coalesce(buy,?), sell=coalesce(sell,?) "
                       "WHERE buy IS NULL OR sell IS NULL", (invalid, invalid))
            db.execute("UPDATE lab_brackets SET result=? WHERE result IS NULL", (invalid,))
            db.execute("UPDATE lab_setup_trials SET result=? WHERE result IS NULL", (invalid,))

    def start(self, summary: Record, evidence: Record) -> None:
        key, at, day = summary["decision_id"], summary["decided_at"], summary["day"]
        # A catch-up run can publish after the first decisions of a new day.
        record = self.db.execute("SELECT day FROM lab_days WHERE day<? AND published<? "
                                 "ORDER BY day DESC LIMIT 1", (day, at)).fetchone()
        version = record[0] if record else ""
        if self.version != version:
            data = self.db.execute("SELECT policy,ideas FROM lab_days WHERE day=?", (version,)).fetchone()
            self.policy = json.loads(data[0]) if data else {}
            self.rules = [item["rule"] for item in json.loads(data[1]) if item["active"]] if data else []
            self.version = version
        snapshot = ideas.features(summary, evidence)
        picks = [rule["id"] for rule in self.rules if snapshot and ideas.matches(rule, snapshot)]
        selected = self.policy.get(summary["setup"]) if summary["eligible"] else None
        invalid = None if snapshot else json.dumps({"status": "invalid", "reason": "no_features"})
        decided = datetime.fromisoformat(at)
        # A shared fill for two ideas can still have different entry restrictions.
        blocked = evidence.get("context", {}).get("entry_blocks", {})
        if snapshot and blocked:
            snapshot["entry_blocks"] = blocked
        sides = {rule["side"] for rule in self.rules if rule["id"] in picks
                 and not blocked.get(rule["side"], {}).get(SETUP_FAMILY[rule["pattern"]])}
        trials = {(key, side): pair for side in sides
                  if (pair := _native_trial(summary, evidence, decided, side)) is not None}
        anchors, book = evidence.get("anchors"), evidence.get("book_at_decision")
        ticket = None
        if (summary["eligible"] is True and summary.get("side") in ("BUY", "SELL")
                and isinstance(anchors, dict) and isinstance(book, dict)):
            ticket = learning_brackets.plan(anchors, summary["side"], book.get("bid", 0), book.get("ask", 0),
                                            summary.get("expiry", ""), decided)
        with self.db:
            self.db.execute("INSERT INTO lab_tape VALUES(?,?,?,?,?,?,?,?,?)",
                            (key, day, at, summary.get("expiry", ""), json.dumps(snapshot),
                             json.dumps(picks), selected, invalid, invalid))
            if ticket is not None:
                self.db.execute("INSERT INTO lab_brackets(id,day,plan) VALUES(?,?,?)",
                                (key, day, json.dumps(ticket, allow_nan=False)))
            for _, side in trials:
                self.db.execute("INSERT INTO lab_setup_trials(id,day,side) VALUES(?,?,?)", (key, day, side))
        self.setup_trials.update(trials)
        if ticket is not None:
            self.brackets[key] = learning_brackets.Pair(decided, summary["side"], ticket)
        if snapshot:
            for side in ("BUY", "SELL"):
                self.pending[key, side] = Replay(side, decided, None)

    def _finish(self, key: str, side: str, result: Record) -> None:
        column = "buy" if side == "BUY" else "sell"
        saved = {k: result.get(k) for k in ("status", "reason", "net_usd", "entry_at", "entry_price",
                                             "closed_at", "exit_kind")}
        with self.db:
            self.db.execute(f"UPDATE lab_tape SET {column}=? WHERE id=?", (json.dumps(saved), key))
        del self.pending[key, side]

    def _finish_pair(self, key: str, result: Record) -> None:
        with self.db:
            self.db.execute("UPDATE lab_brackets SET result=? WHERE id=? AND result IS NULL",
                            (json.dumps(result, allow_nan=False), key))
        del self.brackets[key]

    def _finish_native(self, key: tuple[str, str], result: Record) -> None:
        compact = {k: result.get(k) for k in ("status", "reason", "net_usd", "entry_at", "entry_price",
                                             "closed_at", "exit_kind")}
        with self.db:
            self.db.execute("UPDATE lab_setup_trials SET result=? WHERE id=? AND side=? AND result IS NULL",
                            (json.dumps(compact, allow_nan=False), *key))
        del self.setup_trials[key]

    def interrupt(self, reason: str) -> None:
        for (key, side), replay in list(self.pending.items()):
            self._finish(key, side, replay.interrupt(reason))
        for key, pair in list(self.brackets.items()):
            self._finish_pair(key, pair.interrupt(reason))
        for item, pair in list(self.setup_trials.items()):
            self._finish_native(item, pair.interrupt(reason))

    def feed(self, ticks: Sequence[Tick | BookQuote]) -> None:
        for tick in ticks:
            if not self.pending and not self.brackets and not self.setup_trials:
                return
            for (key, side), replay in list(self.pending.items()):
                if (result := replay.update(tick)) is not None:
                    self._finish(key, side, result)
            for key, pair in list(self.brackets.items()):
                if (result := pair.update(tick)) is not None:
                    self._finish_pair(key, result)
            for item, pair in list(self.setup_trials.items()):
                if (result := pair.update(tick)) is not None:
                    self._finish_native(item, result)


def native_score(db: sqlite3.Connection, through: str, rule: Record) -> Record:
    """Score only independently frozen WAIT trials. Never infer an entry from retrospective features."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lab_setup_trials'").fetchone():
        return metrics([])
    rows = []
    for day, stamp, expiry, features, picks, result in db.execute("""
        SELECT t.day,t.decided_at,t.expiry,t.features,t.picks,n.result
        FROM lab_setup_trials n JOIN lab_tape t ON t.id=n.id AND t.day=n.day
        WHERE n.day<=? AND n.side=? AND n.result IS NOT NULL ORDER BY t.decided_at,t.id
    """, (through, rule["side"])):
        frozen = json.loads(picks)
        if rule["id"] not in frozen:
            continue
        snapshot = json.loads(features)
        if snapshot.get("entry_blocks", {}).get(rule["side"], {}).get(SETUP_FAMILY[rule["pattern"]]):
            continue
        outcome = json.loads(result)
        if outcome.get("status") == "closed":
            closed = datetime.fromisoformat(outcome["closed_at"])
            if closed.astimezone(ideas.NY).date().isoformat() > through:
                continue
            if closed <= datetime.fromisoformat(stamp) or outcome.get("exit_kind") not in ("TP", "SL"):
                raise ValueError("Invalid native setup fill")
        rows.append({"day": day, "decided_at": stamp, "expiry": expiry, "features": snapshot,
                     "picks": frozen, rule["side"]: outcome})
    return score(rule, rows, forward=True)


def bracket_rows(db: sqlite3.Connection, through: str) -> list[Record]:
    """Read completed trials. Identity and eligibility belong to the original decision."""
    rows = []
    for key, day, stamp, raw, frozen, result in db.execute("""
        SELECT d.id,d.day,d.decided_at,d.summary,b.plan,b.result FROM decisions d
        JOIN lab_brackets b ON b.id=d.id AND b.day=d.day
        WHERE d.day<=? AND b.result IS NOT NULL ORDER BY d.decided_at,d.id
    """, (through,)):
        summary, ticket, outcome = json.loads(raw), json.loads(frozen), json.loads(result)
        if (summary["decision_id"] != key or summary["day"] != day or summary["decided_at"] != stamp
                or ticket["side"] != summary["side"] or ticket["expiry"] != summary["expiry"]
                or (outcome.get("status") == "closed" and outcome.get("plan") != ticket)):
            raise ValueError("Inconsistent bracket evidence")
        rows.append({**outcome, "decision_id": key, "day": day, "decided_at": stamp, "plan": ticket,
                     "eligible": summary["eligible"], "side": summary["side"]})
    return rows


def tape(db: sqlite3.Connection, through: str) -> list[Record]:
    return [{"day": day, "decided_at": stamp, "expiry": expiry, "features": json.loads(features),
             "picks": json.loads(picks), "BUY": json.loads(buy or "{}"), "SELL": json.loads(sell or "{}")}
            for day, stamp, expiry, features, picks, buy, sell in db.execute(
                "SELECT day,decided_at,expiry,features,picks,buy,sell FROM lab_tape WHERE day<=? "
                "ORDER BY decided_at,id", (through,))]


def metrics(trades: list[Record], missing: int = 0) -> Record:
    by_day: dict[str, int] = defaultdict(int)
    balance = high = drawdown = wins = 0
    for trade in trades:
        cents = round(trade["net_usd"] * 100)
        by_day[trade["day"]] += cents
        wins += int(cents > 0)
        balance += cents
        high = max(high, balance)
        drawdown = max(drawdown, high - balance)
    return dict(trades=len(trades), days=len(by_day), wins=wins, net_usd=balance / 100,
                drawdown_usd=drawdown / 100, missing=missing, positive_days=sum(x > 0 for x in by_day.values()),
                excluding_best_usd=(balance - max(by_day.values(), default=0)) / 100,
                tp=sum(t.get("exit_kind") == "TP" for t in trades),
                sl=sum(t.get("exit_kind") == "SL" for t in trades))


def score(rule: Record, rows: list[Record], *, forward: bool) -> Record:
    """Rows are chronological. Reject overlapping trades and repeated triggers on the same bar."""
    trades: list[Record] = []
    missing = 0
    until = 0.0
    seen: set[tuple[str, int]] = set()
    for row in rows:
        data = row["features"]
        if forward:
            if rule["id"] not in row["picks"]:
                continue
        elif not ideas.matches(rule, data):
            continue
        bar = (row["expiry"], data["frames"][rule["timeframe"]]["time"])
        at = datetime.fromisoformat(row["decided_at"]).timestamp()
        if bar in seen or at < until:
            continue
        seen.add(bar)
        result = row[rule["side"]]
        if result.get("status") != "closed" or result.get("net_usd") is None:
            missing += 1
            until = at + 184
            continue
        trades.append({**result, "day": row["day"]})
        until = datetime.fromisoformat(result["closed_at"]).timestamp()
    return metrics(trades, missing)


def phase(test: Record, forward: Record, previous: str) -> str:
    if previous in {"paused", "rejected"}:
        return previous
    if forward["trades"] < 15 or forward["days"] < 5:
        return "testing" if test["trades"] or forward["trades"] else "collecting"
    ok = (forward["positive_days"] >= 3 and forward["excluding_best_usd"] > 0
          and forward["missing"] * 10 <= forward["trades"])
    if ok:
        return "passed"
    return "paused" if previous == "passed" else "rejected"

