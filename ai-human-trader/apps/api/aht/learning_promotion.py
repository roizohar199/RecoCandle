"""Read-only promotion of immutable setup rules after two disjoint checks."""

import json
import sqlite3
from collections import Counter
from datetime import date, datetime
from typing import Any
from zipfile import BadZipFile

from . import learning_archive, learning_ideas, learning_paper

Record = dict[str, Any]
_INVALID = (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError, RecursionError)


def eligible(metrics: Record) -> bool:
    """The same minimum evidence is required independently in each sample."""
    try:
        trades, days, positive, missing = (metrics[k] for k in ("trades", "days", "positive_days", "missing"))
        net, robust = metrics["net_usd"], metrics["excluding_best_usd"]
        return (all(type(x) is int for x in (trades, days, positive, missing))
                and trades >= 15 and 5 <= days <= trades and 3 <= positive <= days
                and 0 <= missing * 10 <= trades
                and type(net) in (float, int) and type(robust) in (float, int)
                and 0 < robust < net < float("inf"))
    except _INVALID:
        return False


def _candidate(item: Record, through: str) -> bool:
    try:
        rule = item["rule"]
        return (item["active"] is True and item["status"] == "passed"
                and eligible(item["backtest"]) and eligible(item["paper"])
                and date.fromisoformat(item["created_day"]) < date.fromisoformat(through)
                and all(isinstance(rule[k], str) and rule[k].strip() for k in ("title", "rationale"))
                and learning_ideas.idea_id(rule) == rule["id"])
    except _INVALID:
        return False


def _origin(item: Record, publications: list[tuple[str, datetime, list[Record]]]) -> datetime | None:
    """Reject changed definitions, resurrections, or claims of an earlier launch."""
    first = None
    saved: Record | None = None
    for day, at, batch in publications:
        rows = [r for r in batch if r["rule"]["id"] == item["rule"]["id"]]
        if not rows and day < item["created_day"]:
            continue
        if len(rows) != 1:
            return None
        saved = rows[0]
        if (saved["active"] is not True or saved["status"] not in {"collecting", "testing", "passed"}
                or any(saved[k] != item[k] for k in ("rule", "created_day", "backtest", "source"))):
            return None
        if first is None:
            if day != item["created_day"] or saved["status"] == "passed":
                return None
            first = at
    return first if first is not None and saved == item else None


def _available(row: Record, side: str, until: datetime, after: datetime | None = None) -> bool:
    at = datetime.fromisoformat(row["decided_at"])
    if at.utcoffset() is None or at >= until or (after is not None and at <= after):
        return False
    if at.astimezone(learning_ideas.NY).date().isoformat() != row["day"]:
        return False
    fill = row[side]
    return fill.get("status") != "closed" or at < datetime.fromisoformat(fill["closed_at"]) <= until


def _verified(item: Record, first: datetime, end: datetime, tape: list[Record], archive: list[Record]) -> bool:
    created, rule = item["created_day"], item["rule"]
    historical = [r for r in tape if r["day"] <= created]
    live_days = {r["day"] for r in historical}
    historical.extend(r for r in archive if r["day"] <= created and r["day"] not in live_days)
    historical.sort(key=lambda row: row["decided_at"])
    if not all(_available(row, rule["side"], first) for row in historical):
        return False
    if learning_paper.score(rule, historical, forward=False) != item["backtest"]:
        return False

    # Never manufacture a forward pick by matching a newly discovered condition on old features.
    future = []
    for row in tape:
        if not isinstance(row["picks"], list):
            return False
        if rule["id"] not in row["picks"]:
            continue
        if row["day"] <= created or not _available(row, rule["side"], end, first):
            return False
        future.append(row)
    return bool(learning_paper.score(rule, future, forward=True) == item["paper"])


def evaluate(db: sqlite3.Connection, through: str, items: list[Record], *, draft_at: datetime | None = None) -> list[Record]:
    """Reproduce the published results on the caller's existing read-only snapshot."""
    candidates = [i for i in items if _candidate(i, through)]
    if not candidates:
        return []
    try:
        publications = [(day, datetime.fromisoformat(stamp), json.loads(batch))
                        for day, stamp, batch in db.execute(
                            "SELECT day,published,ideas FROM lab_days WHERE day<=? ORDER BY day", (through,))]
        if draft_at is not None:
            if publications and publications[-1][0] >= through:
                return []
            publications.append((through, draft_at, items))
        if not publications or publications[-1][0] != through:
            return []
        for day, at, _ in publications:
            if at.utcoffset() is None or at.astimezone(learning_ideas.NY).date() <= date.fromisoformat(day):
                return []
        counts = Counter(item["rule"]["id"] for item in candidates)
        frozen = [(item, first) for item in candidates if counts[item["rule"]["id"]] == 1
                  and (first := _origin(item, publications)) is not None]
        if not frozen:
            return []
        tape = learning_paper.tape(db, through)
        archive = learning_archive.load(max(item["created_day"] for item, _ in frozen))
        return [dict(item["rule"]) for item, first in frozen
                if _verified(item, first, publications[-1][1], tape, archive)
                and ("native" not in item or (eligible(item["native"])
                     and learning_paper.native_score(db, through, item["rule"]) == item["native"]))]
    except (*_INVALID, sqlite3.Error, OSError, EOFError, BadZipFile):
        return []
