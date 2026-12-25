"""Causal tests for the isolated paper journal. No broker or external models involved."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aht import learning_ideas as ideas
from aht import learning_paper as paper
from aht.budgeted_openai import ASTRA_MODEL
from aht.contracts import Tick

Row = dict[str, Any]
NOW = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
DAY = NOW.date().isoformat()
RULE = ideas.local_ideas([])[0]


def _snapshot(key: str, seconds: int = 0) -> tuple[Row, Row]:
    at = (NOW + timedelta(seconds=seconds)).isoformat()
    end = int(NOW.timestamp())
    bars = [dict(time=end - i * 60, open=26001, high=26002, low=26000, close=26001)
            for i in (4, 3, 2)]
    bars.append(dict(time=end - 60, open=26001, high=26003, low=25999, close=26000))
    summary = dict(decision_id=key, decided_at=at, day=DAY, side="WAIT", setup="wait",
                   eligible=None, expiry="2026-12")
    evidence = dict(quote={"timestamp": at}, model_input={"chart": {"frames": {"1m": bars}}})
    return summary, evidence


def _publish(db: sqlite3.Connection, day: str, seconds: int, active: bool = True) -> None:
    entries = [{"rule": RULE, "active": active}]
    db.execute("INSERT INTO lab_days(day,published,report,policy,ideas) VALUES(?,?,?,?,?)",
               (day, (NOW + timedelta(seconds=seconds)).isoformat(), "{}",
                json.dumps({"breakout": ASTRA_MODEL}), json.dumps(entries)))


def _tick(seconds: int, bid: float) -> Tick:
    return Tick(timestamp=NOW + timedelta(seconds=seconds), last=bid, bid=bid, ask=bid + 0.25, volume=1)


def test_book_freezes_picks_before_virtual_fills_and_ignores_late_or_same_day_report() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        book = paper.PaperBook(db)
        _publish(db, "2026-12-07", -10, active=False)
        _publish(db, "2026-12-08", 0)
        _publish(db, DAY, -10, active=False)
        # The prior day's catch-up publication is not available at exactly the decision time.
        book.start(*_snapshot("before"))
        book.start(*_snapshot("after", 1))
        rows = paper.tape(db, DAY)
        assert [r["picks"] for r in rows] == [[], [RULE["id"]]]
        assert all(not r["SELL"] and not r["BUY"] for r in rows)
        assert paper.tape(db, "2026-12-08") == []
        book.rules.clear()
        book.feed([_tick(2, 26000), _tick(3, 25992)])
        assert not book.pending
        rows = paper.tape(db, DAY)
        assert [r["picks"] for r in rows] == [[], [RULE["id"]]]
        long, short = rows[1]["BUY"], rows[1]["SELL"]
        assert long["entry_price"] == 26000.50
        assert long["exit_kind"] == "SL" and long["net_usd"] == -178.10
        assert short["entry_price"] == 25999.75
        assert short["exit_kind"] == "TP" and short["net_usd"] == 146.90
        assert paper.score(RULE, rows, forward=True)["net_usd"] == 146.90


def test_policy_frozen_only_for_eligible_setups_and_missing_snapshot_not_filled() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        book = paper.PaperBook(db)
        _publish(db, "2026-12-08", -1)
        for key, eligible in (("allowed", True), ("blocked", False)):
            summary, evidence = _snapshot(key)
            book.start(dict(summary, side="SELL", setup="breakout", eligible=eligible), evidence)
        selected = dict(db.execute("SELECT id,selected FROM lab_tape"))
        assert selected == {"allowed": ASTRA_MODEL, "blocked": None}
        book.interrupt("feed_gap")
        assert not book.pending
        book.start(_snapshot("absent", 1)[0], {})
        assert not book.pending
        rows = paper.tape(db, DAY)
        assert rows[0]["SELL"]["reason"] == rows[1]["BUY"]["reason"] == "feed_gap"
        assert rows[2]["picks"] == []
        assert rows[2]["BUY"]["reason"] == rows[2]["SELL"]["reason"] == "no_features"


def test_restart_invalidates_only_unresolved_leg() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        book = paper.PaperBook(db)
        _publish(db, "2026-12-08", -1)
        book.start(*_snapshot("open"))
        book.feed([_tick(1, 26000), _tick(2, 26007.25)])
        assert set(book.pending) == {("open", "BUY")}
        restarted = paper.PaperBook(db)
        assert not restarted.pending
        restarted.feed([_tick(3, 26008)])
        row = paper.tape(db, DAY)[0]
        assert row["BUY"] == {"status": "invalid", "reason": "restart"}
        assert row["SELL"]["status"] == "closed"
        assert row["SELL"]["exit_kind"] == "SL"
        assert row["SELL"]["net_usd"] == -163.10
        assert row["picks"] == [RULE["id"]]


def _row(t: int, net: float | None, hold: int = 1) -> Row:
    at = NOW + timedelta(seconds=t)
    data = ideas.features(*_snapshot("unused"))
    data["frames"]["1m"]["time"] += t // 60 * 60
    result = dict(status="closed" if net is not None else "invalid", net_usd=net,
                  closed_at=(at + timedelta(seconds=hold)).isoformat())
    return dict(day=DAY, expiry="2026-12", decided_at=at.isoformat(), features=data,
                picks=[RULE["id"]], SELL=result)


def test_forward_uses_persisted_picks_only_and_backtest_uses_features(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [dict(_row(0, 10), picks=[]), _row(60, -8)]
    assert paper.score(RULE, rows, forward=False)["net_usd"] == 2
    monkeypatch.setattr(ideas, "matches", lambda *_: pytest.fail("recomputed a forward pick"))
    result = paper.score(RULE, rows, forward=True)
    assert result["net_usd"] == -8 and result["trades"] == 1


@pytest.mark.parametrize("forward", [False, True])
def test_no_duplicate_bar_overlap_or_optimistic_reentry_after_feed_gap(forward: bool) -> None:
    rows = [
        _row(0, 10), _row(5, 500),  # Same bar after exit.
        _row(60, -20, hold=90), _row(120, 500),  # Position still open.
        _row(180, None), _row(360, 500),  # Unresolved means reserve 184s.
        _row(364, 5),
    ]
    result = paper.score(RULE, rows, forward=forward)
    assert result["trades"] == 3 and result["missing"] == 1
    assert result["net_usd"] == -5 and result["drawdown_usd"] == 20


def test_metrics_in_cents_counts_time_exits_and_excludes_best_whole_day() -> None:
    result = paper.metrics([
        dict(day="a", net_usd=20.10, exit_kind="TP"),
        dict(day="a", net_usd=-8.20, exit_kind="SL"),
        dict(day="b", net_usd=-2.30, exit_kind="time_exit"),
        dict(day="c", net_usd=3.40, exit_kind="time_exit"),
    ], missing=1)
    assert result == dict(trades=4, days=3, wins=2, net_usd=13, drawdown_usd=10.50, missing=1,
                          positive_days=2, excluding_best_usd=1.10, tp=1, sl=1)


def test_phase_requires_independent_forward_evidence_and_freezes_failed_candidates() -> None:
    empty = paper.metrics([])
    good = paper.metrics([dict(day=str(i // 3), net_usd=10) for i in range(15)], missing=1)
    assert paper.phase(empty, empty, "") == "collecting"
    assert paper.phase(good, empty, "") == "testing"
    assert paper.phase(good, dict(good, trades=14), "testing") == "testing"
    assert paper.phase(good, dict(good, days=4), "testing") == "testing"
    assert paper.phase(good, good, "testing") == "passed"
    for change in ({"excluding_best_usd": 0}, {"positive_days": 2}, {"missing": 2}):
        weak = {**good, **change}
        assert paper.phase(good, weak, "testing") == "rejected"
        assert paper.phase(good, weak, "passed") == "paused"
    for final in ("paused", "rejected"):
        assert paper.phase(good, good, final) == final
