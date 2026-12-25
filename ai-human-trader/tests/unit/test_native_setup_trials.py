"""A fixed chart-like bracket is a separate validation sample, never a 180-second replay."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aht import learning_ideas as ideas
from aht import learning_paper as paper
from aht.contracts import Tick

Record = dict[str, Any]
AT = datetime(2026, 12, 9, 15, tzinfo=UTC)
DAY = AT.date().isoformat()
RULE = ideas.local_ideas([])[0]
SECOND = dict(RULE, session="cash")
SECOND.update(id=ideas.idea_id(SECOND))


def _book(db: sqlite3.Connection) -> paper.PaperBook:
    book = paper.PaperBook(db)
    items = [{"rule": r, "active": True} for r in (RULE, SECOND)]
    db.execute(
        "INSERT INTO lab_days VALUES(?,?,?,?,?)",
        ("2026-12-08", (AT - timedelta(minutes=10)).isoformat(), "{}", "{}", json.dumps(items)),
    )
    return book


def _start(
    book: paper.PaperBook,
    key: str,
    seconds: int = 0,
    *,
    update: Record | None = None,
    book_change: Record | None = None,
    absorption: bool = False,
    gate: str | None = None,
) -> None:
    stamp = (AT + timedelta(seconds=seconds)).isoformat()
    bars = [
        dict(time=int(AT.timestamp()) - i * 60, open=26001, high=26002, low=26000, close=26001, volume=1)
        for i in (4, 3, 2)
    ]
    bars.append(dict(time=int(AT.timestamp()) - 60, open=26001, high=26003, low=25999, close=26000, volume=2))
    summary = dict(
        decision_id=key,
        decided_at=stamp,
        day=DAY,
        side="WAIT",
        setup="wait",
        eligible=None,
        expiry="2026-12",
        mode="observe",
    )
    summary.update(update or {})
    decision = dict(bid=26000, ask=26000.25, timestamp=stamp)
    decision.update(book_change or {})
    evidence: Record = {
        "quote": {"timestamp": stamp},
        "book_at_decision": decision,
        "model_input": {"chart": {"frames": {"1m": bars}}},
    }
    if absorption:
        evidence["quote"]["absorption_setup"] = {"side": "SELL"}
    if gate:
        evidence["context"] = {"entry_blocks": {"SELL": {"reversal": gate}}}
    book.start(summary, evidence)


def test_unconfirmed_short_is_not_evidence_for_a_native_setup():
    with closing(sqlite3.connect(":memory:")) as db:
        book = _book(db)
        _start(book, "no", gate="short_reversal_confirmation")
        assert not book.setup_trials
        _start(book, "yes", seconds=1)
        assert set(book.setup_trials) == {("yes", "SELL")}


def _tick(seconds: int, bid: float = 26000) -> Tick:
    return Tick(timestamp=AT + timedelta(seconds=seconds), bid=bid, ask=bid + 0.25, last=bid, volume=1)


def test_realistic_bracket_independent_until_quote_hits_even_after_shadow_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        assert paper.native_score(db, DAY, RULE) == paper.metrics([])
        book = _book(db)
        _start(book, "x")
        assert set(book.setup_trials) == {("x", "SELL")}
        assert paper.native_score(db, DAY, RULE) == paper.metrics([])
        book.feed([_tick(i) for i in range(1, 220, 3)])
        assert not book.pending and book.setup_trials
        assert paper.tape(db, DAY)[0]["SELL"]["exit_kind"] == "time_exit"
        book.feed([_tick(220, 25992)])
        assert not book.setup_trials
        monkeypatch.setattr(ideas, "matches", lambda *_: pytest.fail("retrospective rematch"))
        assert paper.native_score(db, "2026-12-08", RULE) == paper.metrics([])
        score = paper.native_score(db, DAY, RULE)
        assert score == paper.native_score(db, DAY, SECOND)
        assert score["trades"] == score["tp"] == 1 and score["net_usd"] == 146.9
        assert paper.native_score(db, DAY, dict(RULE, id="never-picked")) == paper.metrics([])
        db.execute("UPDATE lab_setup_trials SET day='2026-12-08'")
        assert paper.native_score(db, DAY, RULE) == paper.metrics([])


@pytest.mark.parametrize(
    "update",
    [
        {"eligible": False},
        {"side": "BUY", "eligible": True, "setup": "range"},
        {"setup": "absorption"},
        {"block": "prior_high_priority"},
    ],
)
def test_no_new_entry_on_non_wait_or_blocked_signals(update: Record) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        book = _book(db)
        _start(book, "x", update=update)
        _start(book, "y", absorption=True)
        _start(book, "z", book_change={"timestamp": (AT - timedelta(seconds=5)).isoformat()})
        _start(book, "w", book_change={"bid": None})
        _start(book, "wide", book_change={"ask": 26007.25})
        assert not book.setup_trials
        assert not db.execute("SELECT 1 FROM lab_setup_trials").fetchone()


def test_no_double_counting_same_trigger_and_recovery_preserves_closed_result() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        book = _book(db)
        _start(book, "a", update={"mode": "desktop_continuous"})
        _start(book, "b", seconds=1)
        book.feed([_tick(2), _tick(3, 26008)])
        result = paper.native_score(db, DAY, RULE)
        assert result["sl"] == result["trades"] == 1 and result["net_usd"] == -178.10
        assert paper.native_score(paper.PaperBook(db).db, DAY, RULE) == result


@pytest.mark.parametrize("reason", ["restart", "feed_gap"])
def test_interrupted_trials_are_missing_and_cannot_be_promoted(reason: str) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        book = _book(db)
        _start(book, "x")
        if reason == "restart":
            book = paper.PaperBook(db)
        else:
            book.interrupt("feed_gap")
        book.feed([_tick(1), _tick(2, 25992)])
        assert not book.setup_trials
        assert paper.native_score(db, DAY, RULE) == paper.metrics([], missing=1)
        assert json.loads(db.execute("SELECT result FROM lab_setup_trials").fetchone()[0])["reason"] == reason
