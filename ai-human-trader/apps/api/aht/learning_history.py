"""Reconciled NQ journal. Only aggregate discovery inputs may leave this research archive."""

import hashlib
import json
import logging
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

Record = dict[str, Any]
IL = ZoneInfo("Asia/Jerusalem")
NY = ZoneInfo("America/New_York")
LOG = logging.getLogger(__name__)


def archive_path(lab: Path) -> Path:
    return lab.with_name(lab.stem + "-history.sqlite3")


def canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def digest(rows: list[Record]) -> str:
    return hashlib.sha256(canonical(rows).encode("utf8")).hexdigest()


def dimensions(row: Record) -> dict[str, str]:
    stamp = datetime.fromisoformat(row["decided_at"])
    if stamp.utcoffset() is None:
        raise ValueError("Missing snapshot timezone")
    il, ny = stamp.astimezone(IL), stamp.astimezone(NY)
    minute = ny.hour * 60 + ny.minute
    session = "overnight"
    if 570 <= minute < 960:
        session = "open" if minute < 630 else "midday" if minute < 900 else "close"
    context = row["market"]["shifted"]
    confirmed = context["confirmed_15s"]
    change = context["change_5m"]
    trend = (
        "missing"
        if change is None
        else "flat"
        if change == 0
        else ("aligned" if (change > 0) == (row["side"] == "BUY") else "opposed")
    )
    return dict(
        setup=row["setup"],
        side=row["side"],
        setup_side=row["setup"] + "/" + row["side"],
        model=row["model"] or "unknown",
        day=il.date().isoformat(),
        hour=il.strftime("%H:00"),
        session=session,
        confirmation={True: "confirmed", False: "unconfirmed", None: "missing"}[confirmed],
        trend=trend,
    )


def statistics(rows: list[Record]) -> Record:
    outcomes = [r["gross_cents"] for r in rows if r["closed"]]
    net = [r["net_cents"] for r in rows if r["net_cents"] is not None]
    return dict(
        entries=len(rows),
        closed=len(outcomes),
        wins=sum(x > 0 for x in outcomes),
        losses=sum(x < 0 for x in outcomes),
        flat=outcomes.count(0),
        gross_usd=sum(outcomes) / 100,
        net_count=len(net),
        net_usd=sum(net) / 100 if net else None,
    )


def summarize(rows: list[Record]) -> Record:
    """Never impute a missing side, model, close, fee or stock direction."""
    groups: dict[str, dict[str, list[Record]]] = defaultdict(lambda: defaultdict(list))
    cohorts: dict[tuple[str, str, str], list[Record]] = defaultdict(list)
    for row in rows:
        dims = dimensions(row)
        for category, label in dims.items():
            groups[category][label].append(row)
        if row["closed"]:
            cohorts[row["setup"], row["side"], dims["model"]].append(row)
    days = sorted(groups["day"])
    snapshots = [r["market"]["shifted"] for r in rows]
    clocks = [(r["market"]["shifted"]["confirmed_15s"], r["market"]["raw"]["confirmed_15s"]) for r in rows]
    comparable = [(a, b) for a, b in clocks if a is not None and b is not None]
    problems = []
    for (setup, side, model), group in cohorts.items():
        counts = statistics(group)
        if counts["closed"] < 3 or counts["gross_usd"] >= 0:
            continue
        flags = [r["market"]["shifted"]["confirmed_15s"] for r in group]
        problems.append(
            dict(
                basis="historical_gross",
                setup=setup,
                side=side,
                model=model,
                trades=counts["closed"],
                losses=counts["losses"],
                gross_usd=counts["gross_usd"],
                confirmed_15s=flags.count(True),
                covered_15s=len(flags) - flags.count(None),
            )
        )
    problems.sort(key=lambda r: (r["gross_usd"], r["setup"], r["side"], r["model"]))
    return dict(
        version=1,
        start=days[0],
        end=days[-1],
        **statistics(rows),
        last_ny_day=max(
            datetime.fromisoformat(r["decided_at"]).astimezone(NY).date().isoformat() for r in rows
        ),
        unknown=sum(not r["closed"] for r in rows),
        known_model=sum(bool(r["model"]) for r in rows),
        reconciled=sum(r["closed"] and not r["journal_closed"] for r in rows),
        fee_observed=sum(r["fee_basis"] == "observed" for r in rows),
        coverage_15s=sum(s["confirmed_15s"] is not None for s in snapshots),
        coverage_1m=sum(s["range_1m"] is not None for s in snapshots),
        coverage_5m=sum(s["change_5m"] is not None for s in snapshots),
        price_matches=sum(s["price_match"] is True for s in snapshots),
        price_comparable=sum(r["snapshot_price"] is not None for r in rows),
        clock_sensitive=sum(a != b for a, b in comparable),
        clock_comparable=len(comparable),
        weaknesses=problems,
        groups={
            key: [dict(key=label, **statistics(group)) for label, group in sorted(by_label.items())]
            for key, by_label in groups.items()
        },
    )


@lru_cache(maxsize=4)
def _read(path: Path, mtime: int, size: int) -> Record:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("BEGIN")
        version, count, checksum, as_of = db.execute(
            "SELECT version, entries, sha256, as_of FROM manifest WHERE version=1"
        ).fetchone()
        rows = [json.loads(r[0]) for r in db.execute("SELECT payload FROM archived_entries ORDER BY id")]
        if version != 1 or not rows or len(rows) != count or digest(rows) != checksum:
            raise ValueError("Damaged historical entry sample")
        return dict(summarize(rows), sha256=checksum, as_of=as_of)


def report(lab: Path) -> Record | None:
    path = archive_path(lab)
    try:
        stat = path.stat()
        return _read(path, stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return None
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        LOG.warning("Skipped unreadable historical NQ study")
        return None


def discovery(lab: Path, day: str, forward_days: set[str]) -> list[Record]:
    """Offer one rotating research question for at most 20 new observed days. No simulated labels."""
    study = report(lab)
    if not study or day <= study["last_ny_day"] or day < study["as_of"]:
        return []
    prior = sum(study["last_ny_day"] < d < day for d in forward_days)
    questions = study["weaknesses"]
    if prior >= 20 or not questions:
        return []
    return [dict(questions[prior % len(questions)])]
