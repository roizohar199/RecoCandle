"""Independent relative-bracket storage and restart recovery on temporary journals."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from aht import learning, learning_brackets, learning_paper
from aht.contracts import Tick

AT = datetime(2026, 12, 15, 15, tzinfo=UTC)
DAY = AT.date().isoformat()
EXPIRY = "2027-03"
ANCHORS = dict(
    version=1,
    quantity=1,
    instrument="NQ",
    expiry=EXPIRY,
    cutoff_s=int(AT.timestamp()),
    high_ticks=412,
    low_ticks=396,
    pivot_high_ticks=[420, 432],
    pivot_low_ticks=[364, 372],
)


def _start(study: learning._Study, key: str, **changes: Any) -> None:
    summary = dict(
        decision_id=key,
        day=DAY,
        decided_at=AT.isoformat(),
        eligible=True,
        side="BUY",
        setup="range",
        expiry=EXPIRY,
        model="fixture",
    )
    summary.update(changes)
    study.start(
        summary,
        {
            "anchors": ANCHORS,
            "book_at_decision": {"bid": 100, "ask": 100.25},
            "quote": {"bid": 199, "ask": 199.25},
        },
    )


def _tick(seconds: int, bid: float) -> Tick:
    return Tick(timestamp=AT + timedelta(seconds=seconds), last=bid, bid=bid, ask=bid + 0.25, volume=1)


def test_independent_pairs_use_decision_book_and_immutable_offsets_even_without_charts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "learning.sqlite"
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        _start(study, "accepted")
        _start(study, "blocked", eligible=False)
        _start(study, "wait", eligible=None, side="WAIT")
        _start(study, "other", expiry="2026-12")
        assert not study.paper.pending and list(study.paper.brackets) == ["accepted"]
        assert not learning_paper.bracket_rows(db, DAY)
        frozen, result = db.execute("SELECT plan,result FROM lab_brackets").fetchone()
        assert result is None and json.loads(frozen)["entry_reference"] == 100.5
        study.feed([_tick(1, 101), _tick(2, 106)])
        assert "accepted" in study.paper.brackets
        study.feed([_tick(3, 109)])
        assert not study.paper.brackets
        assert not learning_paper.bracket_rows(db, "2026-12-14")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = learning_paper.bracket_rows(db, DAY)
        assert len(rows) == 1
        row = rows[0]
        assert row["eligible"] is True and row["decision_id"] == "accepted"
        assert row["entry_price"] == 101.5 and row["dynamic"]["target_price"] == 106
        assert row["net_usd"] == 146.9 and row["dynamic_net_usd"] == 86.9
        assert learning_brackets.evaluate(rows, through_day=DAY)["pairs"] == 1


def test_restart_and_explicit_gap_only_invalidate_open_pairs() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        study = learning._Study(db)
        _start(study, "a")
        study.feed([_tick(1, 100), _tick(2, 108)])
        _start(study, "b")
        study.interrupt("feed_gap")
        _start(study, "c")
        study.feed([_tick(1, 100)])
        restored = learning._Study(db)
        assert not restored.paper.brackets
        restored.feed([_tick(3, 108)])
        a, b, c = learning_paper.bracket_rows(db, DAY)
        assert a["status"] == "closed"
        assert b["status"] == "invalid" and b["reason"] == "feed_gap"
        assert c["status"] == "invalid" and c["reason"] == "restart"
        assert not db.execute("SELECT 1 FROM lab_brackets WHERE result IS NULL").fetchone()


def test_join_uses_actual_identity_and_verifies_frozen_intent() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        study = learning._Study(db)
        _start(study, "original")
        study.feed([_tick(1, 100), _tick(2, 108)])
        payload = json.loads(db.execute("SELECT result FROM lab_brackets").fetchone()[0])
        payload.update(decision_id="wrong", day="2025-12-05", decided_at="other", eligible=False, side="SELL")
        db.execute("UPDATE lab_brackets SET result=?", (json.dumps(payload),))
        (row,) = learning_paper.bracket_rows(db, DAY)
        assert row["decision_id"] == "original" and row["day"] == DAY and row["decided_at"] == AT.isoformat()
        assert row["eligible"] is True and row["side"] == "BUY"
        payload["plan"]["stop_ticks"] += 1
        db.execute("UPDATE lab_brackets SET result=?", (json.dumps(payload),))
        with pytest.raises(ValueError, match="Inconsistent bracket evidence"):
            learning_paper.bracket_rows(db, DAY)


def test_brackets_continue_after_older_timed_replay_ends() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        study = learning._Study(db)
        _start(study, "slow")
        study.feed([_tick(i, 100) for i in range(1, 220, 3)])
        assert not (study.pending or study.following or study.paper.pending)
        assert list(study.paper.brackets) == ["slow"]
        study.feed([_tick(220, 108)])
        (result,) = learning_paper.bracket_rows(db, DAY)
        assert result["status"] == "closed" and result["exit_kind"] == "TP"
        assert result["closed_at"] == (AT + timedelta(seconds=220)).isoformat()
