"""Optional pre-click diagnostics are isolated from replay and trading eligibility."""

import json
import sqlite3
import zlib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aht.contracts import BookQuote, Tick, paper_contract
from aht.learning import LearningLab
from aht.market import Market

AT = datetime(2026, 12, 14, 11, 39, 55, tzinfo=UTC)


def _tick(seconds: int, bid: float) -> Tick:
    return Tick(timestamp=AT + timedelta(seconds=seconds), last=bid, bid=bid, ask=bid + 0.25, volume=1)


def _record(lab: LearningLab) -> str:
    market = Market(paper_contract("NQ", "2027-03"))
    snapshot = _tick(-3, 99)
    market.apply(snapshot)
    market.apply_quote(BookQuote(quote_only=True, timestamp=AT, bid=100, ask=100.25))
    key = lab.decision(at=AT, market=market, side="BUY", setup="reversal", model="fixture", reason="",
                       quote=snapshot.model_dump(mode="json"), trace={}, block=None, raw={},
                       elapsed_ms=1700, anchors=None, mode="desktop_continuous", context={})
    assert key is not None
    return key


def test_skip_is_durable_without_altering_decision_or_replay(tmp_path: Path) -> None:
    lab = LearningLab(tmp_path / "lab.sqlite", tmp_path / "history.sqlite")
    lab.start()
    try:
        key = _record(lab)
        detail = {"status": "stale_quote", "side": "BUY", "quote_age_ms": 4200}
        lab.record_execution_skip(key, detail)
        detail["status"] = "changed"
        lab.record_execution_skip(key, {"status": "duplicate"})
        lab.record_execution_skip("unknown", {"status": "missing"})
        lab.feed([_tick(1, 100), _tick(2, 109)], reset=False)
    finally:
        lab.stop()
    assert lab.error is None
    with closing(sqlite3.connect(lab.path)) as db:
        (row,) = db.execute("SELECT decision_id,detail FROM execution_skips")
        assert row[0] == key
        assert json.loads(row[1]) == {"status": "stale_quote", "side": "BUY", "quote_age_ms": 4200}
        status, summary, evidence = db.execute("SELECT status,summary,evidence FROM decisions").fetchone()
        assert status == "closed"
        assert json.loads(summary)["eligible"] is True
        assert json.loads(summary)["block"] is None
        assert json.loads(zlib.decompress(evidence))["book_at_decision"]["bid"] == 100


def test_bad_skip_or_diagnostic_database_error_does_not_fail_worker(tmp_path: Path) -> None:
    lab = LearningLab(tmp_path / "lab.sqlite", tmp_path / "history.sqlite")
    with closing(sqlite3.connect(lab.path)) as db:
        db.execute("CREATE TABLE execution_skips (wrong_column TEXT)")
    lab.start()
    try:
        key = _record(lab)
        lab.record_execution_skip(key, {"quote_age_ms": float("nan")})
        lab.record_execution_skip(key, {"status": "stale_quote"})
        lab.feed([_tick(1, 100), _tick(2, 109)], reset=False)
    finally:
        lab.stop()
    assert lab.error is None
    with closing(sqlite3.connect(lab.path)) as db:
        assert db.execute("SELECT status FROM decisions").fetchone() == ("closed",)


def test_skip_backlog_does_not_mark_feed_discontinuity(tmp_path: Path) -> None:
    lab = LearningLab(tmp_path / "lab.sqlite", tmp_path / "history.sqlite")
    for _ in range(lab._queue.maxsize - 1):
        lab.feed([], reset=False)
    lab.record_execution_skip("busy", {"status": "stale_quote"})
    lab.feed([], reset=False)
    lab.record_execution_skip("full", {"status": "stale_quote"})
    assert lab.error is None
    assert lab._generation == 0
