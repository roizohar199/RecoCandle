"""Executed outcomes are a separate discovery source, never labels for a replay."""
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from aht import learning, learning_archive, learning_calls, learning_coverage, learning_daily, learning_ideas
from aht.budgeted_openai import MINI_MODEL
from aht.contracts import BookQuote
from aht.entry_review import EntryReview

START = datetime(2026, 12, 14, 9, tzinfo=UTC)
DAY = "2026-12-14"


def entry(key, at, gross, **kwargs):
    value = dict(id=key, dispatch_id=key, decided_at=(at-timedelta(seconds=2)).isoformat(),
                 execution_observation={"decision": {"observed_at": at.isoformat()}},
                 closed=True, quantity=1, exit_observed_at=(at+timedelta(seconds=30)).isoformat(),
                 entry_fill_price=101, symbol="CME_MINI:NQH2027", order_id="PRIVATE",
                 side="BUY", setup="reversal", decision_model=MINI_MODEL, gross_pnl_usd=gross)
    value.update(kwargs)
    return value


def decide(study, key, at, setup="reversal"):
    study.start(dict(decision_id=key, day=DAY, decided_at=at.isoformat(), expiry="2027-03", eligible=True,
                     model=MINI_MODEL, side="BUY", setup=setup, stock_count=0),
                {"quote": {"timestamp": at.isoformat()}, "model_input": {}})


def quote(at, price=100):
    return BookQuote(timestamp=at, quote_only=True, bid=price, ask=price+.25)


def test_exec_journal_survives_gap_and_valid_book_updates_restore_comparisons(tmp_path):
    path, journal = tmp_path/"learning.db", tmp_path/"review.db"
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        saved = {}
        for i, reason in enumerate(("feed_gap", "feed_timeout", "entry_timeout")):
            at = START + timedelta(minutes=i)
            decide(study, str(i), at)
            if i == 0:
                study.feed([quote(at+timedelta(seconds=1)), quote(at+timedelta(seconds=6))])
            elif i == 1:
                study.interrupt(reason)
            else:
                study.feed([quote(at+timedelta(seconds=5))])
            saved[str(i)] = entry(str(i), at, -100)
        at = START + timedelta(minutes=3)
        decide(study, "valid", at)
        study.feed([quote(at+timedelta(seconds=i)) for i in (1, 3, 5, 7)] +
                   [quote(at+timedelta(seconds=8), 108)])
        saved["valid"] = entry("valid", at, 50, execution_venue="ninjatrader", execution_account="PRIVATE_ACCOUNT")
        decide(study, "pending", at+timedelta(minutes=1), "absorption")
        saved["pending"] = entry("pending", at+timedelta(minutes=1), 5, setup="retest", absorption_confirmation={"a": 1},
                                 execution_venue="tradingview")
        EntryReview(journal).save(saved)
        report = learning_coverage.coverage(db, journal, DAY)
        assert report["matched"] == report["closed"] == 5 and report["gross_usd"] == -245
        assert report["pending"] == 1 and report["invalid"] == 3
        assert report["reasons"] == {"feed_gap": 1, "feed_timeout": 1, "entry_timeout": 1}
        assert report["comparable"] == report["comparable_since_invalid"] == 1
        assert report["last_invalid_at"] == (START+timedelta(minutes=2)).isoformat()
        assert report["groups"][1]["setup"] == "absorption"
        assert report["execution_venues"] == {
            "ninjatrader": {"trades": 1, "wins": 1, "losses": 0, "gross_usd": 50},
            "tradingview": {"trades": 1, "wins": 1, "losses": 0, "gross_usd": 5},
            "unrecorded": {"trades": 3, "wins": 0, "losses": 3, "gross_usd": -300},
        }
        weak, = report["weaknesses"]
        assert weak["gross_usd"] == -250 and weak["trades"] == 4 and weak["losses"] == 3
        assert "PRIVATE" not in json.dumps(report)
        assert learning_coverage.coverage(db, journal, DAY) == report
        closed, = learning._closed(db, DAY)
        assert closed["decision_id"] == "valid" and closed["net_usd"] == 146.90
        assert not learning_ideas.weaknesses([closed])


def test_id_contract_time_and_day_prevent_spurious_linkage(tmp_path):
    journal = tmp_path/"journal.db"
    at = START.replace(hour=5, second=1)  # Snapshot just before midnight New York.
    with closing(sqlite3.connect(":memory:")) as db:
        study = learning._Study(db)
        saved = {}
        for key, changes in (
            ("ok", {}), ("prior", {"execution_observation": None}), ("missing", {}),
            ("wrong", {"symbol": "NQZ2026"}), ("different_id", {"dispatch_id": "duplicate"}),
            ("wrong_time", {"execution_observation": {"decision": {"observed_at": START.isoformat()}}}),
            ("wrong_setup", {"setup": "range"}), ("wrong_side", {"side": "SELL"}),
            ("micro", {"symbol": "MNQH2027"}), ("open", {"closed": False}), ("no_pnl", {"gross_pnl_usd": None}),
        ):
            if key != "missing":
                decide(study, key, at)
            saved[key] = entry(key, at, -10, **changes)
        study.interrupt("restart")
        EntryReview(journal).save(saved)
        result = learning_coverage.coverage(db, journal, DAY)
        assert result["matched"] == result["invalid"] == 1
        assert result["unmatched"] == 6 and result["closed"] == 7
        assert not result["weaknesses"] and result["gross_usd"] == -70
        assert learning_coverage.coverage(db, journal, "2026-12-13")["closed"] == 1
        assert learning_coverage.coverage(db, journal, "2026-12-15")["closed"] == 0


async def test_discovery_with_no_valid_replay_uses_existing_daily_slot_only(tmp_path, monkeypatch):
    path, journal = tmp_path/"lab.db", tmp_path/"journal.db"
    captured = []

    async def capture(self, groups):
        captured.append(groups)
        return "local", []

    monkeypatch.setattr(learning_calls.Reviews, "propose", capture)
    monkeypatch.setattr(learning_archive, "load", lambda day: [])
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        for key in ("one", "two", "three"):
            decide(study, key, START)
            study.interrupt("feed_gap")
            EntryReview(journal).save({key: entry(key, START, -60)})
    tomorrow = START + timedelta(days=1)
    assert await learning_daily.catch_up(path, journal, None, None, tomorrow) == 1
    assert await learning_daily.catch_up(path, journal, None, None, tomorrow) == 0
    (groups,) = captured
    problem, = groups
    assert problem["basis"] == "journal_gross" and problem["gross_usd"] == -180
    assert "net_usd" not in problem and "PRIVATE" not in json.dumps(problem)
    assert "ביומן הביצועים" in learning_ideas.local_ideas(groups)[0]["rationale"]
    report = learning_daily.reports(path)["report"]
    assert report["coverage"]["invalid"] == 3 and report["closed"] == 0
    assert not report["weaknesses"] and report["rules"]["active"] == "baseline"
    assert report["cost"]["attempts"] == 0 and not report["promoted_ids"]
    assert report["routed"]["trades"] == report["brackets"]["pairs"] == 0


def test_daily_questions_are_bounded_and_do_not_pool_or_leak_journal_data():
    actual = dict(basis="journal_gross", setup="breakout", side="SELL", model=MINI_MODEL,
                  gross_usd=-275, order_id="PRIVATE", trades=4, losses=3, net_usd=-1000)
    items = [dict(actual, setup=k) for k in ("breakout", "reversal", "retest", "range", "other")]
    assert not learning_ideas._aggregate([dict(actual, gross_usd=0), dict(actual, trades=2)])
    questions = learning_daily._questions(dict(coverage={"weaknesses": items},
                                              groups=[dict(actual, basis="simulation")], historical=[]))
    assert len(questions) == 4 and len({r["setup"] for r in questions}) == 4
    assert questions[0]["gross_usd"] == -275 and "PRIVATE" not in json.dumps(questions)
    assert all("net_usd" not in r for r in questions)
