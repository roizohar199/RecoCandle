"""Exercise publication and desktop validation on a real isolated journal and synthetic ticks."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Self

import pytest

from aht import learning, learning_archive, learning_daily, learning_ideas, learning_policy
from aht.contracts import Tick

Record = dict[str, Any]
RULE = learning_ideas.local_ideas([])[0]


def _sample(study: learning._Study, at: datetime, *, wait: bool, reverse: bool) -> None:
    bid = 26000 if wait else 100
    book = dict(bid=bid, ask=bid + 0.25, timestamp=at.isoformat())
    evidence: Record = dict(quote=book, book_at_decision=book)
    if wait:
        bars = [
            dict(time=int(at.timestamp()) - i * 60, open=26001, high=26002, low=26000, close=26001, volume=1)
            for i in (4, 3, 2)
        ]
        bars.append(
            dict(time=int(at.timestamp()) - 60, open=26001, high=26003, low=25999, close=26000, volume=2)
        )
        evidence["model_input"] = {"chart": {"frames": {"1m": bars}}}
        prices = [26000.0, 26050.0 if reverse else 25992.0]
    else:
        evidence["anchors"] = dict(
            version=1,
            quantity=1,
            instrument="NQ",
            expiry="2027-03",
            cutoff_s=int(at.timestamp()),
            high_ticks=412,
            low_ticks=396,
            pivot_high_ticks=[420, 432],
            pivot_low_ticks=[364, 372],
        )
        prices = [100.0, 98.50, 109.0] if reverse else [100.0, 105.50, 92.50]
    summary = dict(
        decision_id=at.isoformat(),
        day=at.date().isoformat(),
        decided_at=at.isoformat(),
        side="WAIT" if wait else "BUY",
        setup="wait" if wait else "range",
        eligible=None if wait else True,
        model="fixture",
        expiry="2027-03",
        mode="observe",
        block=None,
    )
    study.start(summary, evidence)
    study.feed(
        [
            Tick(timestamp=at + timedelta(seconds=i), last=p, bid=p, ask=p + 0.25, volume=1)
            for i, p in enumerate(prices, 1)
        ]
    )


def _day(
    path: Path, study: learning._Study, i: int, wait: bool, monkeypatch: pytest.MonkeyPatch
) -> tuple[datetime, Record]:
    at = datetime(2026, 10, 5, 15, tzinfo=UTC) + timedelta(days=i + 2 * (i // 5))
    day = at.date().isoformat()
    for j in range(3 if wait else 6):
        _sample(study, at + timedelta(minutes=j), wait=wait, reverse=i >= 10)
    published = at + timedelta(hours=16)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(published.timestamp(), tz)

    with monkeypatch.context() as patch:
        patch.setattr(learning_daily, "datetime", Clock)
        data = learning_daily._read(path, day, [])
        learning_daily._publish(path, day, data, False, "local", [RULE] if wait and i == 4 else [], None)
    (raw,) = study.db.execute("SELECT report FROM lab_days WHERE day=?", (day,)).fetchone()
    return published, json.loads(raw)


def test_paired_brackets_validate_then_roll_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "learning.sqlite"
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        for i in range(15):
            stamp, report = _day(path, study, i, False, monkeypatch)
            score = report["brackets"]
            assert score["pairs"] == 6 * (i + 1)
            policy = learning_policy.read(path, stamp + timedelta(seconds=1))
            assert policy.brackets == score
            assert policy.brackets["active"] is (9 <= i < 14)
            if i == 4:
                assert score["status"] == "validating"
            if i == 9:
                assert not learning_policy.read(path, stamp).brackets["active"]
                assert policy.status == "active"
                key, raw = db.execute("SELECT id,result FROM lab_brackets LIMIT 1").fetchone()
                with db:
                    db.execute("UPDATE lab_brackets SET result=NULL WHERE id=?", (key,))
                assert not learning_policy.read(path, stamp + timedelta(seconds=1)).brackets
                with db:
                    db.execute("UPDATE lab_brackets SET result=? WHERE id=?", (raw, key))
            if i == 14:
                assert score["status"] == "rolled_back"


def test_frozen_native_approvals_and_withdrawal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(learning_archive, "load", lambda through: [])
    path = tmp_path / "learning.sqlite"
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        for i in range(11):
            stamp, report = _day(path, study, i, True, monkeypatch)
            after = stamp + timedelta(seconds=1)
            policy = learning_policy.read(path, after)
            assert report["promoted_ids"] == ([RULE["id"]] if i == 9 else [])
            assert policy.ideas == ([RULE] if i == 9 else [])
            if i == 9:
                assert not learning_policy.read(path, stamp).ideas
                assert policy.status == "active"
                item = report["ideas"][0]
                for source in ("backtest", "paper", "native"):
                    assert item[source]["trades"] == 15
                key, raw = db.execute("SELECT id,result FROM lab_setup_trials LIMIT 1").fetchone()
                for bad in (None, "{}", json.dumps(dict(json.loads(raw), net_usd=-120))):
                    with db:
                        db.execute("UPDATE lab_setup_trials SET result=? WHERE id=?", (bad, key))
                    assert not learning_policy.read(path, after).ideas
                with db:
                    db.execute("UPDATE lab_setup_trials SET result=? WHERE id=?", (raw, key))
                assert learning_policy.read(path, after).ideas == [RULE]
            if i == 10:
                assert report["ideas"][0]["status"] == "paused"
