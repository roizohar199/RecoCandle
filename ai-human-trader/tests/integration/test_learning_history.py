"""Research imports must never become eligible decisions or synthetic paper picks."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from scripts import import_historical_learning as importer

from aht import learning, learning_daily, learning_history, learning_ideas, learning_policy
from aht.budgeted_openai import MINI_MODEL


def _rows():
    result = []
    for i, gross in enumerate([-3000, -6000, -3000, 1500, None]):
        base = dict(confirmed_15s=False, change_5m=-1.5, range_1m=9.5, price_match=None)
        result.append(
            dict(
                id=str(i),
                order_id=str(400 + i),
                decided_at=f"2026-12-11T15:0{i}:01+00:00",
                model=MINI_MODEL,
                side="SELL",
                setup="pullback",
                closed=gross is not None,
                journal_closed=i in (0, 1, 3),
                gross_cents=gross,
                net_cents=-3310 if i == 2 else None,
                fee_basis="observed" if i == 2 else None,
                snapshot_price=None,
                reason="DO-NOT-SEND",
                market={"raw": dict(base, confirmed_15s=i == 0), "shifted": base},
            )
        )
    return result


def test_archived_counts_and_isolation_from_trading(tmp_path):
    path = tmp_path / "study.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        learning._Study(db)
    rows = _rows()
    summary = importer.install(path, rows)
    assert importer.install(path, rows) == summary
    assert (summary["entries"], summary["closed"], summary["reconciled"], summary["unknown"]) == (5, 4, 1, 1)
    assert (summary["gross_usd"], summary["net_count"], summary["net_usd"]) == (-105, 1, -33.1)
    assert summary["clock_sensitive"] == 1 and summary["coverage_15s"] == 5
    assert all(sum(x["entries"] for x in cohort) == 5 for cohort in summary["groups"].values())
    assert summary["groups"]["hour"][0]["key"] == "17:00"
    assert summary["groups"]["session"][0]["key"] == "open"
    assert summary["groups"]["trend"][0]["key"] == "aligned"
    assert "DO-NOT-SEND" not in str(summary)
    assert (
        learning_policy.read(path, datetime.fromisoformat("2098-01-01T12:00:00+00:00"))
        == learning_policy.Policy()
    )
    assert not learning_daily._next(path, tmp_path / "empty", "2098-01-01")
    data = learning_daily._read(path, "2098-01-01", [])
    assert not data["current"] and not data["rows"] and not data["groups"]
    assert data["rules"] == {"active": "baseline", "version": 1}
    assert data["historical"] == summary["weaknesses"]
    with closing(sqlite3.connect(path)) as db:
        for table in ("decisions", "lab_days", "lab_tape", "lab_brackets", "lab_setup_trials", "lab_calls"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    with pytest.raises(ValueError, match="No overwrite"):
        importer.install(path, rows[:-1])


def test_discovery_is_bounded_and_aggregate_only(tmp_path):
    path = tmp_path / "lab.db"
    summary = importer.install(path, _rows())
    assert learning_history.discovery(path, "2026-12-11", set()) == []
    start = datetime.fromisoformat("2098-01-01")
    earlier = {(start + timedelta(days=n)).date().isoformat() for n in range(20)}
    assert not learning_history.discovery(path, "2098-02-01", earlier)
    group = dict(summary["weaknesses"][0], reason="PRIVATE", order_id="SECRET", net_usd=-99999)
    clean = learning_ideas._aggregate([group])
    assert clean[0]["gross_usd"] == -105 and "net_usd" not in clean[0]
    assert "PRIVATE" not in str(clean) and "SECRET" not in str(clean)
    assert not learning_ideas._aggregate([dict(group, gross_usd=1)])
    assert "ההיסטורי" in learning_ideas.local_ideas(clean)[0]["rationale"]


def test_damaged_archive_and_duplicate_failure(tmp_path):
    path = tmp_path / "lab.sqlite3"
    assert learning_history.report(path) is None
    records = _rows()
    with pytest.raises(sqlite3.IntegrityError):
        importer.install(path, [*records, records[0]])
    assert not learning_history.archive_path(path).exists()
    importer.install(path, records)
    with closing(sqlite3.connect(learning_history.archive_path(path))) as db, db:
        db.execute("DELETE FROM archived_entries WHERE id='1'")
    learning_history._read.cache_clear()
    assert learning_history.report(path) is None
    assert learning_history.discovery(path, "2098-01-01", set()) == []


def test_import_rejects_missing_and_duplicate_entries(tmp_path: Path):
    (tmp_path / "fills.json").write_text('{"q":1,"q":2}')
    with pytest.raises(ValueError, match="Duplicate"):
        importer.load(tmp_path)
    (tmp_path / "fills.json").write_text(json.dumps({"entry": {}}))
    (tmp_path / "market.json").write_text("{}")
    (tmp_path / "sources").mkdir()
    with closing(sqlite3.connect(tmp_path / "sources" / "entry-review.sqlite3")) as db:
        db.execute("CREATE TABLE entries(id,payload)")
    with pytest.raises(ValueError, match="Incomplete"):
        importer.load(tmp_path)
