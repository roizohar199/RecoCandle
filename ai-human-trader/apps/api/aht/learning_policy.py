"""Read a dated research publication and independently verify the supported decision filters."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path

from . import (
    learning,
    learning_brackets,
    learning_ideas,
    learning_paper,
    learning_promotion,
    learning_router,
    learning_rules,
)
from .learning import NY, Record

FILTERS = frozenset({"drift", "breadth", "pullback_repeat"})
_READ_ERRORS = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, AttributeError,
                RecursionError, IndexError)


@dataclass(frozen=True)
class Policy:
    day: str = ""
    published: str = ""
    models: dict[str, str] = field(default_factory=dict)
    rule: str = "baseline"
    version: int = 1
    status: str = "gathering"
    simulation_rule: str = "baseline"
    ideas: list[Record] = field(default_factory=list)
    brackets: Record = field(default_factory=dict)


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)


def _benchmarks(db: sqlite3.Connection, through: str) -> list[Record]:
    # Read the same closed decisions and bounded peer sample as the publisher. Never trust
    # an answer embedded in a summary or parse the compressed prompt and chart archive.
    rows = learning._closed(db, through)
    peers = {key[5:]: json.loads(result).get("value") for key, result in db.execute(
        "SELECT id,result FROM lab_calls WHERE id LIKE 'pair:%' AND report_day<=? AND result IS NOT NULL",
        (through,))}
    for row in rows:
        row.pop("challenger", None)
        if answer := peers.get(row["decision_id"]):
            row["challenger"] = answer
    return rows


def _verify(day: str, published: str, report: Record, policy: dict[str, str], rows: list[Record]) -> Policy:
    if report["day"] != day or report["generated_at"] != published:
        raise ValueError("Research publication mismatch")
    selection = learning_router.evaluate(rows, through_day=day)
    # Only a validated pair result can choose a model. Never promote a screening candidate.
    if selection["policy"] != policy:
        raise ValueError("Model selection does not reproduce")
    published_scores = report["router"]
    if len(published_scores) != len(selection["per_setup"]):
        raise ValueError("Unexpected model comparison count")
    for recorded, computed in zip(published_scores, selection["per_setup"], strict=True):
        if any(recorded[k] != v for k, v in computed.items() if k not in {"reason", "reason_en"}):
            raise ValueError("Model comparison does not reproduce")
        if computed["model"] and computed["status"] != "active":
            raise ValueError("Unconfirmed model selection")
    result = learning_rules.evaluate(rows, through_day=day)
    active, version = result["active"], result["version"]
    if report["rules"] != {"active": active, "version": version}:
        raise ValueError("Filter selection does not reproduce")
    if active != "baseline":
        latest = result["events"][-1]
        if latest["action"] != "promote" or latest["rule"] != active or latest["version"] != version:
            raise ValueError("Missing filter promotion")
    # The structural-exit experiment depends on post-fill prices and cannot be an entry gate.
    rule = active if active in FILTERS else "baseline"
    enabled = bool(policy) or rule != "baseline"
    if enabled and (report.get("provisional") is not False or report.get("source") != "simulation"):
        raise ValueError("Preliminary report cannot change decisions")
    return Policy(day=day, published=published, models=selection["policy"], rule=rule, version=version,
                  status="active" if enabled else "gathering", simulation_rule=active)


def read(path: Path, as_of: datetime) -> Policy:
    """Use a single consistent prior-day publication. Never fall back to an older winner on errors."""
    try:
        if as_of.utcoffset() is None:
            raise ValueError("Naive decision time")
        with closing(_connect(path)) as db:
            db.execute("BEGIN")
            # Compare aware timestamps directly so UTC offsets and subsecond precision are preserved.
            for day, published in db.execute("SELECT day,published FROM lab_days WHERE day<? ORDER BY day DESC",
                                             (as_of.astimezone(NY).date().isoformat(),)):
                stamp = datetime.fromisoformat(published)
                if stamp >= as_of:
                    continue
                if date.fromisoformat(day) >= stamp.astimezone(NY).date():
                    raise ValueError("Incomplete research day")
                raw, policy, ideas = db.execute("SELECT report,policy,ideas FROM lab_days WHERE day=?", (day,)).fetchone()
                rows = _benchmarks(db, day)
                report = json.loads(raw)
                base = _verify(day, published, report, json.loads(policy), rows)
                if report.get("provisional") is not False or report.get("source") != "simulation":
                    return replace(base, brackets=learning_brackets.evaluate([], through_day=day))
                items = [item for item in json.loads(ideas) if "native" in item]
                validated = learning_promotion.evaluate(db, day, items)
                if [idea["id"] for idea in validated] != report.get("promoted_ids", []):
                    validated = []
                brackets: Record = {}
                if "brackets" in report:
                    scores = learning_brackets.evaluate(learning_paper.bracket_rows(db, day), through_day=day)
                    if report["brackets"] == scores:
                        brackets = scores
                enabled = bool(validated or brackets.get("active"))
                return replace(base, ideas=validated, brackets=brackets, status="active" if enabled else base.status)
            return Policy()
    except _READ_ERRORS:
        return Policy(status="unavailable")


def refresh(path: Path, current: Policy, as_of: datetime) -> Policy:
    """Avoid rebuilding the whole study each minute. A new publication must pass read() again."""
    if current.published and current.status in {"active", "gathering"}:
        try:
            with closing(_connect(path)) as db:
                latest = db.execute("SELECT day,published FROM lab_days WHERE day<? ORDER BY day DESC LIMIT 1",
                                    (as_of.astimezone(NY).date().isoformat(),)).fetchone()
            if latest == (current.day, current.published) and datetime.fromisoformat(current.published) < as_of:
                return current
        except _READ_ERRORS:
            return Policy(status="unavailable")
    return read(path, as_of)


def triggers(policy: Policy, quote: Record, trace: Record, at: datetime) -> list[Record]:
    """Evaluate only frozen, validated predicates using the same projection as the paper sampler."""
    summary = dict(learning._features(quote, {}, "WAIT"), decided_at=at.isoformat())
    data = learning_ideas.features(summary, {"quote": quote, "model_input": trace})
    result = []
    for rule in policy.ideas:
        if learning_ideas.matches(rule, data):
            result.append(dict(rule=rule, bar=data["frames"][rule["timeframe"]]["time"],
                               description=learning_ideas.describe(rule)))
    return sorted(result, key=lambda row: row["rule"]["id"])


def blocked(rule: str, *, side: str, setup: str, quote: Record, book: Record, repeat: bool) -> bool:
    """Apply the same predicates as learning_rules._day at the original decision timestamp."""
    if rule not in FILTERS or side not in ("BUY", "SELL"):
        return False
    if rule == "pullback_repeat":
        return side == "SELL" and setup == "pullback" and repeat is True
    try:
        features = learning._features(quote, book, side)
        if rule == "drift":
            drift = learning_rules._number(features["adverse_points"])
            return drift is not None and drift > 1
        breadth = learning_rules._number(features["stock_breadth"])
        return (breadth is not None and 0 <= breadth <= 1
                and (breadth <= .25 if side == "BUY" else breadth >= .75))
    except (ValueError, AttributeError, TypeError, KeyError, ArithmeticError):
        return False


def has_previous_pullback(path: Path, at: datetime) -> bool:
    """Include eligible earlier decisions even if their replay is pending or interrupted."""
    try:
        if at.utcoffset() is None:
            return False
        end = at.astimezone(UTC)
        start = end.replace(minute=end.minute // 5 * 5, second=0, microsecond=0)
        with closing(_connect(path)) as db:
            matches = db.execute("""
                SELECT decided_at FROM decisions
                WHERE day=? AND decided_at>=? AND json_extract(summary,'$.eligible')=1
                    AND json_extract(summary,'$.setup')='pullback' AND json_extract(summary,'$.side')='SELL'
            """, (at.astimezone(NY).date().isoformat(), start.isoformat()[:19]))
            return any(start <= datetime.fromisoformat(stamp) < end for stamp, in matches)
    except _READ_ERRORS:
        return False

