"""Policy verification against synthetic settled sessions in an isolated SQLite store."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aht import learning, learning_paper, learning_policy, learning_router, learning_rules
from aht.budgeted_openai import ASTRA_MODEL, MINI_MODEL
from aht.learning import Record

START = datetime(2026, 11, 2, 15, tzinfo=UTC)


def _populate(path: Path, *, tight: bool = False, peers: bool = True, rollback: bool = False) -> datetime:
    """Build independent screen, confirm and (optionally) deteriorating monitoring blocks."""
    rows: list[Record] = []
    with closing(sqlite3.connect(path)) as db, db:
        learning._init(db)
        learning_paper.initialize(db)
        for d in range(15 if rollback else 10):
            for i in range(6):
                key = f"sample-{d}-{i}"
                at = START + timedelta(days=d, minutes=i)
                day = at.date().isoformat()
                published = (at + timedelta(days=1)).isoformat()
                low = i < 2
                summary: Record = dict(
                    decision_id=key,
                    day=day,
                    decided_at=at.isoformat(),
                    setup="breakout",
                    side="BUY",
                    eligible=True,
                    model=MINI_MODEL if low else ASTRA_MODEL,
                    adverse_points=None if tight else 1.25 if low else 0,
                )
                net = -158.1 if (low == (d < 10)) else 146.9
                outcome = dict(
                    closed_at=(at + timedelta(seconds=2)).isoformat(),
                    net_usd=net,
                    status="closed",
                    tight_net_usd=146.9 if tight else None,
                )
                db.execute(
                    "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)",
                    (
                        key,
                        day,
                        at.isoformat(),
                        json.dumps(summary),
                        b"never decompress",
                        "closed",
                        json.dumps(outcome),
                        None,
                    ),
                )
                row: Record = dict(summary, **outcome)
                if peers:
                    answer = dict(
                        model=learning_router.OTHER[summary["model"]],
                        action="WAIT",
                        setup=None,
                        reason=None,
                        elapsed_ms=600,
                    )
                    db.execute(
                        "INSERT INTO lab_calls VALUES(?,?,?,?,?)",
                        (f"pair:{key}", day, day, 0, json.dumps({"value": answer})),
                    )
                    row["challenger"] = answer
                rows.append(row)
            selected = learning_router.evaluate(rows, through_day=day)
            evaluation = learning_rules.evaluate(rows, through_day=day)
            report = dict(
                day=day,
                generated_at=published,
                router=selected["per_setup"],
                source="simulation",
                provisional=False,
                rules={k: evaluation[k] for k in ("active", "version")},
            )
            db.execute(
                "INSERT INTO lab_days VALUES(?,?,?,?,?)",
                (day, published, json.dumps(report), json.dumps(selected["policy"]), "[]"),
            )
        return datetime.fromisoformat(published)


def test_verify_previously_published_policy_and_rollback(tmp_path: Path) -> None:
    path = tmp_path / "research.db"
    final = _populate(path, rollback=True)
    confirmed = START + timedelta(days=10, minutes=5)
    assert learning_policy.read(path, START + timedelta(days=1)) == learning_policy.Policy()
    assert learning_policy.read(path, START + timedelta(days=5, minutes=8)).models == {}
    # Publication exactly at the decision is not usable for that decision.
    prior = learning_policy.read(path, confirmed)
    assert prior.version == 1 and prior.rule == "baseline" and prior.models == {"breakout": ASTRA_MODEL}
    after = learning_policy.read(path, confirmed + timedelta(microseconds=1))
    assert after.models == {"breakout": ASTRA_MODEL}
    assert after.status == "active" and after.rule == "drift" and after.version == 2
    assert after.published == confirmed.isoformat()
    reverted = learning_policy.read(path, final + timedelta(minutes=1))
    assert reverted.status == "gathering" and reverted.version == 3
    assert reverted.models == {} and reverted.rule == reverted.simulation_rule == "baseline"


def test_structural_exits_do_not_promote_entry_filter(tmp_path: Path) -> None:
    path = tmp_path / "research.db"
    at = _populate(path, tight=True, peers=False)
    policy = learning_policy.read(path, at + timedelta(seconds=1))
    assert policy.simulation_rule == "tight" and policy.version == 2
    assert policy.rule == "baseline" and policy.status == "gathering"
    assert not policy.models


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE lab_days SET policy='{}'",
        "UPDATE lab_days SET report=json_set(report,'$.rules.version',3)",
        "UPDATE lab_days SET report=json_set(report,'$.router[0].status','gathering')",
        "UPDATE lab_days SET report=json_set(report,'$.provisional',json('true'))",
        "UPDATE lab_days SET report='broken'",
        "UPDATE lab_calls SET report_day='2099-01-01'",
        "UPDATE lab_calls SET result=json_set(result,'$.value.elapsed_ms',9001)",
        "UPDATE decisions SET status='pending'",
        "UPDATE decisions SET summary=json_set(summary,'$.adverse_points',0)",
    ],
)
def test_mismatched_evidence_cannot_activate_policy(tmp_path: Path, change: str) -> None:
    path = tmp_path / "research.db"
    at = _populate(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(change)
    assert learning_policy.read(path, at + timedelta(hours=1)) == learning_policy.Policy(status="unavailable")


def test_missing_database_never_created(tmp_path: Path) -> None:
    path = tmp_path / "missing.db"
    assert not learning_policy.has_previous_pullback(path, START)
    assert learning_policy.read(path, START).status == "unavailable"
    assert not path.exists()


@pytest.mark.parametrize(
    "side,book,expected",
    [
        ("BUY", {"ask": 101}, False),
        ("BUY", {"ask": 101.25}, True),
        ("BUY", {"bid": 103}, False),
        ("SELL", {"bid": 99}, False),
        ("SELL", {"bid": 98.75}, True),
        ("SELL", {"bid": 104}, False),
    ],
)
def test_adverse_leg_at_decision(side: str, book: Record, expected: bool) -> None:
    assert (
        learning_policy.blocked(
            "drift", side=side, setup="range", quote={"bid": 100, "ask": 100}, book=book, repeat=False
        )
        is expected
    )


@pytest.mark.parametrize(
    "side,available,advancing,expected",
    [
        ("BUY", 8, 2, True),
        ("BUY", 8, 3, False),
        ("SELL", 8, 6, True),
        ("SELL", 8, 5, False),
        ("SELL", 5, 5, False),
        ("BUY", 5, 0, False),
        ("SELL", 6, 7, False),
    ],
)
def test_breadth_coverage_and_thresholds(side: str, available: int, advancing: int, expected: bool) -> None:
    quote = {"nasdaq_equities": {"basket": {"15s": {"available": available, "advancing": advancing}}}}
    assert (
        learning_policy.blocked("breadth", side=side, setup="range", quote=quote, book={}, repeat=True)
        is expected
    )


def test_previous_pullback_includes_restarted_pending_decisions_only_in_same_interval(tmp_path: Path) -> None:
    path = tmp_path / "lab.db"
    with closing(sqlite3.connect(path)) as db, db:
        desk = learning._Study(db)
        for key, minutes, side, eligible in [
            ("too old", -1, "SELL", True),
            ("unapproved", 0, "SELL", False),
            ("long", 0, "BUY", True),
            ("first", 1, "SELL", True),
        ]:
            at = START + timedelta(minutes=minutes)
            desk.start(
                dict(
                    decision_id=key,
                    day=at.date().isoformat(),
                    decided_at=at.isoformat(),
                    setup="pullback",
                    side=side,
                    eligible=eligible,
                ),
                {},
            )
        assert not learning_policy.has_previous_pullback(path, at)
        assert learning_policy.has_previous_pullback(path, at + timedelta(microseconds=1))
        # A restart marks an unfinished replay invalid. The earlier decision still counts.
        learning._Study(db)
    assert learning_policy.has_previous_pullback(path, START + timedelta(minutes=4))
    assert not learning_policy.has_previous_pullback(path, START + timedelta(minutes=5))
    for side, setup, repeat, expected in [
        ("BUY", "pullback", True, False),
        ("SELL", "pullback", True, True),
        ("SELL", "pullback", False, False),
        ("SELL", "reversal", True, False),
    ]:
        assert (
            learning_policy.blocked(
                "pullback_repeat", side=side, setup=setup, quote={}, book={}, repeat=repeat
            )
            is expected
        )
