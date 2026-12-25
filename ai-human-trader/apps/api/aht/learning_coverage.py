"""Reconcile NQ executions with their independent paper measurements.

Only a discovery summary leaves this module. Broker fills cannot replace a
missing quote path, validate a rule or decide which model won a comparison.
"""

import json
import logging
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .entry_review import execution_venue
from .learning_history import NY

Record = dict[str, Any]
LOG = logging.getLogger(__name__)
_MONTH = {"H": "03", "M": "06", "U": "09", "Z": "12"}


def _entries(path: Path, day: str) -> list[Record]:
    if not path.is_file():
        return []
    start = datetime.fromisoformat(day).replace(tzinfo=NY)
    end = start + timedelta(days=1)
    # The journal's decided_at is the snapshot, a few seconds before the decision.
    # Allow a boundary crossing, then use the actual decision stamp when available.
    lower = (start - timedelta(minutes=1)).astimezone(UTC).isoformat()
    upper = end.astimezone(UTC).isoformat()
    rows = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
            return []
        for key, raw in db.execute("SELECT id,payload FROM entries WHERE decided_at>=? AND decided_at<?",
                                   (lower, upper)):
            item = json.loads(raw)
            gross = item.get("gross_pnl_usd")
            symbol = re.fullmatch(r"NQ([HMUZ])(\d{4})", str(item.get("symbol", "")).split(":")[-1])
            if (not symbol or item.get("closed") is not True or item.get("side") not in ("BUY", "SELL")
                    or type(gross) not in (int, float) or not math.isfinite(gross)):
                continue
            observation = (item.get("execution_observation") or {}).get("decision") or {}
            stamp = datetime.fromisoformat(observation.get("observed_at") or item["decided_at"])
            if stamp.utcoffset() is None or not start <= stamp < end:
                continue
            setup = "absorption" if item.get("absorption_confirmation") else item.get("setup") or "other"
            rows.append(dict(key=key, setup=setup, side=item["side"], model=item.get("decision_model") or "unknown",
                             expiry=f"{symbol[2]}-{_MONTH[symbol[1]]}", cents=round(gross * 100),
                             venue=execution_venue(item) or "unrecorded",
                             identity=bool(key and item.get("id", key) == key and item.get("dispatch_id", key) == key),
                             observed=observation.get("observed_at"), quantity=item.get("quantity"),
                             exit_at=item.get("exit_observed_at")))
    return rows


def _stats(cents: list[int]) -> Record:
    return dict(trades=len(cents), wins=sum(x > 0 for x in cents), losses=sum(x < 0 for x in cents),
                gross_usd=sum(cents) / 100)


def _coverage(db: sqlite3.Connection, day: str, entries: list[Record]) -> Record:
    decisions = {key: (json.loads(summary), status, json.loads(result or "{}"))
                 for key, summary, status, result in db.execute(
                     "SELECT id,summary,status,outcome FROM decisions WHERE day=? AND status!='wait'", (day,))}
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    venues: dict[str, list[int]] = defaultdict(list)
    cohorts: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    reasons: Counter[str] = Counter()
    valid: list[str] = []
    last_invalid: str | None = None
    pending = unmatched = 0
    for entry in entries:
        setup, side, key = entry["setup"], entry["side"], entry["key"]
        groups[setup, side].append(entry["cents"])
        venues[entry["venue"]].append(entry["cents"])
        row, status, result = decisions.get(key, ({}, "", {}))
        if (not entry["identity"] or row.get("decision_id") != key or row.get("eligible") is not True
                or (row.get("setup"), row.get("side"), row.get("expiry")) != (setup, side, entry["expiry"])
                or (entry["observed"] and entry["observed"] != row.get("decided_at"))):
            unmatched += 1
            continue
        stamp = str(row["decided_at"])
        if status == "closed" and type(result.get("net_usd")) in (int, float):
            valid.append(stamp)
        elif status == "pending":
            pending += 1
        else:
            reasons[result.get("reason") or "unknown"] += 1
            last_invalid = max(last_invalid or "", stamp)
        # Discovery is based on the executing model, not a hypothetical challenger.
        # Exclude unknown sizes and exits not observed by the end of the NY day.
        if type(entry["quantity"]) is int and entry["quantity"] > 0 and entry["exit_at"]:
            exit_at = datetime.fromisoformat(entry["exit_at"])
            if (exit_at.utcoffset() is not None and exit_at >= datetime.fromisoformat(stamp)
                    and exit_at.astimezone(NY).date().isoformat() == day):
                cohorts[setup, side, entry["model"]].append(entry["cents"])
    breakdown = [dict(setup=k, side=s, **_stats(values)) for (k, s), values in groups.items()]
    weaknesses = [dict(basis="journal_gross", setup=k, side=s, model=m, **_stats(values))
                  for (k, s, m), values in cohorts.items() if len(values) >= 3 and sum(values) < 0]
    return dict(day=day, closed=len(entries), matched=len(entries) - unmatched, unmatched=unmatched,
                comparable=len(valid), pending=pending, invalid=sum(reasons.values()), reasons=dict(reasons),
                last_invalid_at=last_invalid, comparable_since_invalid=sum(t > (last_invalid or "") for t in valid),
                gross_usd=sum(e["cents"] for e in entries) / 100,
                execution_venues={venue: _stats(values) for venue, values in sorted(venues.items())},
                groups=sorted(breakdown, key=lambda g: (g["gross_usd"], g["setup"], g["side"])),
                weaknesses=sorted(weaknesses, key=lambda g: (g["gross_usd"], g["setup"], g["side"], g["model"])))


def coverage(db: sqlite3.Connection, path: Path, day: str) -> Record | None:
    """Read existing journals on demand, including trades from before this upgrade."""
    try:
        return _coverage(db, day, _entries(path, day))
    except (sqlite3.Error, OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        LOG.warning("Could not reconcile NQ journal for %s", day)
        return None
