"""Print a read-only JSON worklist for supplemental TradingView research.

Use each item's inclusive New York dates in the Strategy Tester. The interval
ends yesterday and spans three years on minute charts. A 15-second chart uses
one year to keep the bar count manageable in a single run per setup.

For --pending, a completed report is <id>.json with verified set to true and
sha256 matching the UTF-8 Pine source, including the final newline. Changing
the study code reopens its review. Advancing the date alone does not.
"""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from aht import learning_pine

ROOT = Path(__file__).resolve().parents[1]
NY = ZoneInfo("America/New_York")


def _verified(path: Path, digest: str) -> bool:
    try:
        report = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(report, dict) and report.get("verified") is True and report.get("sha256") == digest


def _start(today: date, frame: str) -> date:
    year = today.year - (1 if frame == "15s" else 3)
    try:
        return today.replace(year=year)
    except ValueError:  # February 29 in the current year
        return date(year, 2, 28)


def export(db_path: Path, reports: Path, *, pending: bool, now: datetime) -> dict[str, Any]:
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT day, ideas FROM lab_days ORDER BY day DESC LIMIT 1").fetchone()
    day, ideas = (row[0], json.loads(row[1])) if row else (None, [])
    if not isinstance(ideas, list):
        raise ValueError("Expected an array of lab ideas")

    today = now.astimezone(NY).date()
    items: list[dict[str, str]] = []
    skipped: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for item in ideas:
        if not isinstance(item, dict) or item.get("active") is not True:
            continue
        rule = item.get("rule")
        if not isinstance(rule, dict) or not isinstance(rule.get("id"), str):
            skipped.append({"id": None, "reason": "invalid_rule"})
            continue
        key = rule["id"]
        # generate validates the rule ID against its predicates before any report path is used.
        try:
            code = learning_pine.generate(rule)
        except ValueError:
            reason = "unsupported_stock_breadth" if rule.get("breadth") == "aligned" else "invalid_rule"
            skipped.append({"id": key, "reason": reason})
            continue
        if key in seen:
            skipped.append({"id": key, "reason": "duplicate"})
            continue
        seen.add(key)
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if pending and _verified(reports / f"{key}.json", digest):
            skipped.append({"id": key, "reason": "already_verified"})
            continue
        frame = rule["timeframe"]
        items.append({"id": key, "frame": frame, "code": code, "sha256": digest,
                      "from_day": _start(today, frame).isoformat(),
                      "to_day": (today - timedelta(days=1)).isoformat()})
    return {"day": day, "items": items, "skipped": skipped}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pending", action="store_true", help="Omit verified reports matching the exact source")
    parser.add_argument("--db", type=Path, default=ROOT / "var" / "learning.sqlite3")
    parser.add_argument("--reports", type=Path, default=ROOT / "research" / "tradingview-extended")
    args = parser.parse_args()
    try:
        result = export(args.db, args.reports, pending=args.pending, now=datetime.now(NY))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        print(json.dumps({"error": "Could not read the latest lab_days publication"}))
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
