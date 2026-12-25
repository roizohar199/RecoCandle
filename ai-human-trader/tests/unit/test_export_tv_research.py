import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from scripts import export_tv_research as cli

from aht import learning_ideas, learning_pine

NOW = datetime(2026, 12, 12, 4, 59, tzinfo=UTC)  # still December 11 in New York


def idea(frame: str = "1m", *, breadth: str = "any", active: bool = True) -> dict[str, Any]:
    rule = dict(side="SELL", pattern="sweep", timeframe=frame, trend="15m",
                breadth=breadth, activity="volume", session="cash", title="פריצת שווא")
    return {"rule": {**rule, "id": learning_ideas.idea_id(rule)}, "active": active}


def publish(path: Path, *days: tuple[str, list[dict[str, Any]]]) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE lab_days(day TEXT PRIMARY KEY,ideas TEXT)")
        db.executemany("INSERT INTO lab_days VALUES(?,?)",
                       [(day, json.dumps(ideas, ensure_ascii=False)) for day, ideas in days])


def test_only_latest_active_ideas_and_reproducible_source(tmp_path: Path) -> None:
    path = tmp_path / "lab #1.sqlite"
    suggestions = [idea("1m"), idea("5m"), idea("15s")]
    unsupported = idea(breadth="aligned")
    publish(path, ("2026-12-10", [*suggestions, unsupported, idea(active=False)]),
            ("2026-12-09", [idea("15s")]))
    before = path.read_bytes()
    data = cli.export(path, tmp_path / "reports", pending=True, now=NOW)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert data["day"] == "2026-12-10"
    assert data["skipped"] == [{"id": unsupported["rule"]["id"], "reason": "unsupported_stock_breadth"}]
    for record, proposal in zip(data["items"], suggestions, strict=True):
        rule = proposal["rule"]
        code = learning_pine.generate(rule)
        assert record == {
            "id": rule["id"], "frame": rule["timeframe"], "code": code,
            "sha256": hashlib.sha256(code.encode()).hexdigest(),
            "from_day": "2025-12-11" if rule["timeframe"] == "15s" else "2023-12-11",
            "to_day": "2026-12-10",
        }


def test_pending_requires_true_and_matching_sha256(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    publish(path, ("2024-02-28", [idea()]))
    now = datetime(2024, 2, 29, 12, tzinfo=UTC)
    data = cli.export(path, tmp_path, pending=True, now=now)
    item, = data["items"]
    assert item["from_day"] == "2021-02-28" and item["to_day"] == "2024-02-28"
    report = tmp_path / (item["id"] + ".json")
    verified = {"verified": True, "sha256": item["sha256"]}
    for invalid in ("{", "null", json.dumps({**verified, "verified": 1}),
                    json.dumps({**verified, "verified": False}), json.dumps({**verified, "sha256": "0" * 64})):
        report.write_text(invalid, encoding="utf-8")
        assert cli.export(path, tmp_path, pending=True, now=now) == data
    report.write_text(json.dumps(verified), encoding="utf-8-sig")
    assert cli.export(path, tmp_path, pending=True, now=now) == {
        "day": "2024-02-28", "items": [], "skipped": [{"id": item["id"], "reason": "already_verified"}],
    }
    assert cli.export(path, tmp_path, pending=False, now=now) == data


def test_invalid_rules_do_not_hide_valid_exports(tmp_path: Path) -> None:
    path = tmp_path / "lab.sqlite"
    modified = idea()
    modified["rule"]["side"] = "BUY"
    publish(path, ("2026-12-10", [modified, {"active": True}, idea(), idea()]))
    data = cli.export(path, tmp_path, pending=True, now=NOW)
    assert [i["id"] for i in data["items"]] == [idea()["rule"]["id"]]
    assert [i["reason"] for i in data["skipped"]] == ["invalid_rule", "invalid_rule", "duplicate"]


def test_empty_publication(tmp_path: Path) -> None:
    path = tmp_path / "lab.sqlite"
    publish(path)
    assert cli.export(path, tmp_path, pending=True, now=NOW) == {"day": None, "items": [], "skipped": []}


@pytest.mark.parametrize("missing", [True, False])
def test_cli_ascii_output_and_missing_database(tmp_path: Path, missing: bool) -> None:
    path = tmp_path / "lab.sqlite"
    if not missing:
        publish(path, ("2026-12-10", [idea()]))
    result = subprocess.run([sys.executable, "-B", cli.__file__, "--pending", "--db", path,
                             "--reports", tmp_path], cwd=tmp_path, capture_output=True, timeout=30)
    assert result.returncode == int(missing)
    data = json.loads(result.stdout.decode("ascii"))
    if missing:
        assert "error" in data and not path.exists()
    else:
        assert data["items"][0]["code"] == learning_pine.generate(idea()["rule"])
