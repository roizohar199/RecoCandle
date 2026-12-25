"""Completed Time Machine session reports, published atomically by the replay runner."""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

SESSION_REPORTS = Path("var/time-machine/sessions")


def report_view(directory: Path, day: date | None = None) -> dict[str, Any]:
    days = sorted((path.stem for path in directory.glob("*.json")
                   if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", path.stem)), reverse=True)
    selected = day.isoformat() if day else next(iter(days), None)
    report = None
    if selected in days:
        report = json.loads((directory / f"{selected}.json").read_text(encoding="utf-8"))
        if report["session_day"] != selected or not isinstance(report["rows"], list):
            raise ValueError("Unexpected Time Machine session report")
    return {"days": days, "report": report}
