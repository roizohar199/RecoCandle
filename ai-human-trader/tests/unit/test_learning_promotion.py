"""Independent setup screening and paper validation, no broker or external feeds."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aht import learning_archive, learning_ideas, learning_paper
from aht import learning_promotion as promotion

Row = dict[str, Any]
START = datetime(2026, 11, 2, 15, tzinfo=UTC)
RULE = learning_ideas.local_ideas([])[0]


def _day(offset: int) -> str:
    return (START + timedelta(days=offset)).date().isoformat()


def _sample(day: int, minute: int, picked: bool) -> Row:
    at = START + timedelta(days=day, minutes=minute)
    features = {"frames": {"1m": {"time": int(at.timestamp())-60, "SELL": ["sweep"], "activity": ["range"]}}}
    trade = dict(status="closed", closed_at=(at+timedelta(seconds=2)).isoformat(), exit_kind="TP", net_usd=146.9)
    return dict(day=_day(day), decided_at=at.isoformat(), expiry="2026-12", features=features,
                picks=[RULE["id"]] if picked else [], SELL=trade)


def _insert(db: sqlite3.Connection, row: Row) -> None:
    db.execute("INSERT INTO lab_tape VALUES(?,?,?,?,?,?,?,?,?)",
               (row["decided_at"], row["day"], row["decided_at"], row["expiry"], json.dumps(row["features"]),
                json.dumps(row["picks"]), None, "{}", json.dumps(row["SELL"])))


def _publish(db: sqlite3.Connection, d: int, item: Row) -> None:
    stamp = START + timedelta(days=d+1, hours=-7)
    db.execute("INSERT OR REPLACE INTO lab_days VALUES(?,?,?,?,?)",
               (_day(d), stamp.isoformat(), "{}", "{}", json.dumps([item])))


@pytest.fixture
def sample(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sqlite3.Connection, Row]]:
    with closing(sqlite3.connect(":memory:")) as db:
        learning_paper.initialize(db)
        archive = [_sample(d, i, False) for d in range(5) for i in range(3)]
        history = archive[:-3] + [_sample(4, i, False) for i in (6,7,8)]
        # Day 4 is duplicated in the archive and recorded tape. The tape must win.
        for row in history[-3:]:
            _insert(db, row)
        monkeypatch.setattr(learning_archive, "load", lambda day: archive)
        item: Row = dict(rule=RULE, created_day=_day(4), source="local", status="testing", active=True,
                         backtest=learning_paper.score(RULE, history, forward=False), paper=learning_paper.metrics([]))
        _publish(db, 4, item)
        # A retrospectively matching snapshot is deliberately absent from the frozen picks.
        _insert(db, _sample(5, 30, False))
        for d in range(5,10):
            for minute in range(3):
                _insert(db, _sample(d, minute, True))
            item["paper"] = learning_paper.score(RULE, learning_paper.tape(db, _day(d)), forward=True)
            item["status"] = learning_paper.phase(item["backtest"], item["paper"], item["status"])
            _publish(db, d, item)
        assert item["backtest"]["trades"] == item["paper"]["trades"] == 15
        assert item["status"] == "passed"
        yield db, item


def test_publication_and_nonoverlapping_samples_reproduce_without_writes(
    sample: tuple[sqlite3.Connection, Row],
) -> None:
    db, item = sample
    _insert(db, _sample(10, 1, True))
    db.execute("PRAGMA query_only=1")
    assert promotion.evaluate(db, _day(9), [item]) == [RULE]
    assert promotion.evaluate(db, _day(8), [item]) == []
    assert promotion.evaluate(db, _day(9), [item, item]) == []


@pytest.mark.parametrize("override", [
    {"trades": 14}, {"days": 4}, {"positive_days": 2}, {"net_usd": 0}, {"excluding_best_usd": 0},
    {"missing": 2}, {"missing": -1}, {"positive_days": True}, {"net_usd": float("nan")},
])
def test_trade_count_breadth_and_robust_result(override: Row) -> None:
    base = dict(trades=15, days=5, positive_days=3, net_usd=10, excluding_best_usd=0.01, missing=1)
    assert promotion.eligible(base)
    assert not promotion.eligible(base | override)
    assert not promotion.eligible({})


def test_decline_failed_paused_or_unqualified_ideas_before_archive_io(
    sample: tuple[sqlite3.Connection, Row], monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, item = sample
    monkeypatch.setattr(learning_archive, "load", lambda day: pytest.fail("unnecessary archive access"))
    monkeypatch.setattr(learning_paper, "tape", lambda *args: pytest.fail("unnecessary tape access"))
    changes: list[Row] = [dict(active=False), dict(status="paused"), dict(status="rejected"), dict(status="testing"),
                          dict(paper={}), dict(backtest=dict(item["backtest"], excluding_best_usd=-5)),
                          dict(rule=dict(RULE, side="BUY")), dict(rule=dict(RULE, code="untrusted"))]
    for changed in changes:
        assert not promotion.evaluate(db, _day(9), [item | changed])


@pytest.mark.parametrize("change", [
    "history", "forward", "late", "rejected", "missing_pick", "mutated_rule", "missing_birth", "forged_net",
    "future_fill", "invalid_picks",
])
def test_discrepancies_block_promotion(sample: tuple[sqlite3.Connection, Row], change: str) -> None:
    db, item = sample
    if change in ("history", "forward"):
        day = _day(4 if change == "history" else 9)
        db.execute("UPDATE lab_tape SET sell=json_set(sell, '$.net_usd', -158.1) WHERE day=?", (day,))
    if change == "late":
        db.execute("UPDATE lab_days SET published=? WHERE day=?", ((START+timedelta(days=6)).isoformat(),_day(4)))
    if change == "rejected":
        _publish(db, 6, dict(item, active=False, status="rejected"))
    if change == "missing_pick":
        db.execute("UPDATE lab_tape SET picks='[]' WHERE day=?", (_day(8),))
    if change == "invalid_picks":
        db.execute("UPDATE lab_tape SET picks=? WHERE day=?", (json.dumps(RULE["id"]), _day(9)))
    if change == "future_fill":
        db.execute("UPDATE lab_tape SET sell=json_set(sell,'$.closed_at',?) WHERE day=?",
                   ((START+timedelta(days=6)).isoformat(), _day(4)))
    if change == "mutated_rule":
        _publish(db, 5, dict(item, rule=dict(RULE, trend="5m")))
    if change == "missing_birth":
        db.execute("DELETE FROM lab_days WHERE day=?", (_day(4),))
    if change == "forged_net":
        item = deepcopy(item)
        item["paper"]["net_usd"] += 0.01
        _publish(db, 9, item)
    assert promotion.evaluate(db, _day(9), [item]) == []


def test_rollback_after_later_losses(sample: tuple[sqlite3.Connection, Row]) -> None:
    db, item = sample
    assert promotion.evaluate(db, _day(9), [item]) == [RULE]
    for minute in range(16):
        loss = _sample(10, minute, True)
        loss["SELL"].update(net_usd=-158.1, exit_kind="SL")
        _insert(db, loss)
    metrics = learning_paper.score(RULE, learning_paper.tape(db, _day(10)), forward=True)
    assert learning_paper.phase(item["backtest"], metrics, "passed") == "paused"
    prior = dict(item, active=False, paper=metrics, status="paused")
    _publish(db, 10, prior)
    assert promotion.evaluate(db, _day(10), [prior]) == []
    assert promotion.evaluate(db, _day(10), [item]) == []
