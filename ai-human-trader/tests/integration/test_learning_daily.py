"""No broker, market connection or OpenAI network in these daily cycle checks."""
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from aht import learning, learning_archive, learning_calls, learning_daily, learning_ideas, learning_paper
from aht.budgeted_openai import ASTRA_MODEL, MINI_MODEL, AnalysisDeferred
from aht.contracts import Tick, paper_contract
from aht.lean import LeanSettings, create_app
from aht.openai_budget import BudgetGuard

START = datetime(2026, 12, 14, 15, tzinfo=UTC)


def init(path):
    with closing(sqlite3.connect(path)) as db:
        learning._Study(db)


def decision(study, at, key, model=MINI_MODEL, waiting=False):
    bars = [{"time": int(at.timestamp()) - 60 * (4-i), "low": 100, "high": 101,
             "open": 100, "close": 100.5, "volume": 4} for i in range(4)]
    bars[-1].update(high=103, close=100.25)
    stamp = at.isoformat()
    study.start({"decision_id": key, "day": stamp[:10], "decided_at": stamp,
                 "side": "WAIT" if waiting else "SELL", "eligible": None if waiting else True,
                 "setup": "wait" if waiting else "pullback", "model": model, "expiry": "2027-03"},
                {"quote": {"timestamp": stamp}, "model_input": {"model": model, "chart": {"frames": {"1m": bars}}}})
    study.feed([Tick(timestamp=at + timedelta(seconds=i), bid=p, ask=p+.25, last=p, volume=1)
                for i, p in enumerate([100, 110], 1)])


async def test_catchup_offline_wait_forward_only_and_http(tmp_path, monkeypatch):
    path, journal = tmp_path/"lab.db", tmp_path/"journal.db"
    archives = []
    monkeypatch.setattr(learning_archive, "load", lambda d: archives.append(d) or [])
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        for i in range(3):
            decision(study, START + timedelta(minutes=i), str(i))
        assert await learning_daily.catch_up(path, journal, None, None, START) == 0
        assert not learning_daily.reports(path)["days"]
        assert await learning_daily.catch_up(path, journal, None, None, START + timedelta(days=1)) == 1
        first = learning_daily.reports(path)["report"]
        assert first["source"] == "simulation" and first["closed"] == 3
        assert first["weaknesses"][0]["losses"] == 3
        assert first["cost"]["reason"] == "unavailable"
        sweep = next(i for i in first["ideas"] if "prior 3-bar high" in i["description_en"])
        assert sweep["backtest"]["trades"] == 3 and not sweep["paper"]["trades"]
        # Advance the clock beyond publication for this synthetic next-day decision.
        db.execute("UPDATE lab_days SET published=?", (START.isoformat(),))
        db.commit()
        decision(study, START + timedelta(days=1), "w", waiting=True)
        decision(study, START + timedelta(days=2), "w2", waiting=True)
    now = START + timedelta(days=4)
    assert await learning_daily.catch_up(path, journal, None, None, now) == 2
    assert await learning_daily.catch_up(path, journal, None, None, now) == 0
    assert archives == ["2026-12-14"]
    assert learning_daily.reports(path, first["day"])["report"] == first
    assert learning_daily.reports(path)["days"] == ["2026-12-16", "2026-12-15", "2026-12-14"]
    settings = LeanSettings("x"*40, "http://127.0.0.1:8765", paper_contract("NQ","2027-03"),
                            entry_review_path=journal, learning_path=path)
    url = "/api/lean/learning/daily"
    with TestClient(create_app(settings), base_url=settings.origin, client=("127.0.0.1", 2222)) as client:
        assert client.get(url, headers={"sec-fetch-site":"cross-site"}).status_code == 403
        assert client.get(url+"?day=oops").status_code == 422
        assert client.get(url+"?day="+first["day"]).json()["report"] == first
        latest = client.get(url).json()["report"]
        assert latest["closed"] == 0 and latest["decisions"] == 1
        saved = next(i for i in latest["ideas"] if i["id"] == sweep["id"])
        assert saved["paper"]["trades"] == 2 and saved["backtest"] == sweep["backtest"]
        assert client.get("/api/lean/state").json()["mode"] == "stopped"


@pytest.mark.parametrize("reason", ["daily_limit", "paced", "cooldown", "mini_reserve", "market_closed", "budget_limit"])
async def test_only_astra_pacing_allows_mini_research_fallback(tmp_path, monkeypatch, reason):
    path = tmp_path/"lab.db"
    init(path)
    now = datetime.now(UTC)
    guard = BudgetGuard.initialize(tmp_path/"budget.db", monthly_limit_micros=100_000_000,
                                   renewal_anchor=now-timedelta(hours=1), opening_spent_micros=0)
    calls = []

    async def unavailable(client, budget, model, groups):
        calls.append(model)
        raise AnalysisDeferred(reason)

    async def fallback(client, budget, model, groups):
        calls.append(model)
        budget.reserve(15_000, now)
        return learning_ideas.local_ideas(groups)[:1]

    monkeypatch.setattr(learning_ideas, "propose", unavailable)
    monkeypatch.setattr(learning_ideas, "price_idea", fallback)
    review = learning_calls.Reviews(path, "2026-12-12", object(), guard)
    await review.propose([{"setup": "retest"}])
    assert calls == ([ASTRA_MODEL] if reason == "budget_limit" else [ASTRA_MODEL, MINI_MODEL])
    assert guard.snapshot(now).spent_micros == (0 if reason == "budget_limit" else 15_000)


async def test_primary_invalid_second_opinion_once_per_grant(tmp_path, monkeypatch):
    path = tmp_path/"lab.db"
    init(path)
    now = datetime.now(UTC)
    guard = BudgetGuard.initialize(tmp_path/"budget.db", monthly_limit_micros=100_000_000,
                                   renewal_anchor=now-timedelta(hours=1), opening_spent_micros=0)
    calls = []

    async def invalid(client, budget, model, groups):
        calls.append(model)
        raise ValueError

    async def alternative(client, budget, model, groups):
        calls.append(model)
        budget.reserve(15_000, now)
        return learning_ideas.local_ideas(groups)[:1]

    monkeypatch.setattr(learning_ideas, "propose", invalid)
    monkeypatch.setattr(learning_ideas, "price_idea", alternative)
    for _ in range(2):
        review = learning_calls.Reviews(path, "2026-12-11", object(), guard)
        model, rules = await review.propose([{"setup": "retest"}])
        assert model == ASTRA_MODEL and len(rules) == 1
    assert calls == [MINI_MODEL, ASTRA_MODEL]
    assert guard.snapshot(now).spent_micros == 15_000
    assert learning_calls._claim(path,"other","2026-12-11")[0]
    limit = learning_calls.CappedBudget(guard.path, path, "other")
    with pytest.raises(AnalysisDeferred, match="lab_limit"):
        limit.reserve(learning_calls.CAP-14_999,now)
    assert limit.reserve(learning_calls.CAP-15_000, now)
    assert guard.snapshot(now).spent_micros == learning_calls.CAP
    assert learning_calls._claim(path, "again", "2026-12-11") == (False, {"error":"limited"})


async def test_journal_bootstrap_filters_and_never_creates_pairs(tmp_path, monkeypatch):
    path, history = tmp_path/"lab.db", tmp_path/"journal.db"
    init(path)
    monkeypatch.setattr(learning_archive, "load", lambda day: [])
    base = dict(symbol="CME_MINI:NQZ2026", quantity=1, setup="retest", side="SELL", decision_model=MINI_MODEL,
                closed=True, gross_pnl_usd=-100, decided_at=START.isoformat(), order_id="PRIVATE")
    samples = [base, base, base, dict(base, quantity=None), dict(base, closed=False), dict(base, symbol="MNQH2027")]
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("CREATE TABLE entries(decided_at TEXT,payload TEXT)")
        db.executemany("INSERT INTO entries VALUES(?,?)", [(x["decided_at"],json.dumps(x)) for x in samples])
    assert await learning_daily.catch_up(path, history, None, None, START+timedelta(days=1)) == 1
    assert await learning_daily.catch_up(path, history, None, None, START+timedelta(days=2)) == 0
    report = learning_daily.reports(path)["report"]
    assert report["closed"] == 3 and report["provisional"] and report["source"] == "journal"
    assert report["weaknesses"][0]["net_usd"] == -309.3
    assert not any(i["pairs"] for i in report["router"])
    assert "PRIVATE" not in str(report)


def test_only_frozen_routing_choices_count():
    selected = dict(eligible=True, side="BUY", setup="breakout", day="2026-12-14", selected=ASTRA_MODEL,
                    model=MINI_MODEL, net_usd=146.9)
    yes = dict(model=ASTRA_MODEL, action="BUY", setup="breakout")
    rows = [selected, dict(selected, challenger=yes), dict(selected, model=ASTRA_MODEL),
            dict(selected, challenger=dict(yes, action="WAIT")), dict(selected, selected=None)]
    result = learning_daily._routed(rows)
    assert result["trades"] == 2 and result["net_usd"] == 293.8
    assert result["skipped"] == result["unavailable"] == 1


def test_monthly_guard_can_refuse_even_with_available_daily_credit(tmp_path):
    path = tmp_path/"lab.db"
    with closing(sqlite3.connect(path)) as db:
        learning_paper.initialize(db)
    now = datetime.now(UTC)
    guard = BudgetGuard.initialize(tmp_path/"budget.db", monthly_limit_micros=100_000_000,
                                   renewal_anchor=now-timedelta(hours=1), opening_spent_micros=99_999_500)
    assert learning_calls._claim(path, "i", "2026-12-12")[0]
    limit = learning_calls.CappedBudget(guard.path, path, "i")
    assert limit.reserve(501, now) is None
    assert guard.snapshot(now).remaining_micros == 500


async def test_six_days_validate_then_stale_paper_selection_rolls_back(tmp_path, monkeypatch):
    """Real worker, evidence query, selection, publication and subsequent use. Model I/O is stubbed."""
    path, journal = tmp_path/"lab.db", tmp_path/"journal.db"
    guard = BudgetGuard.initialize(tmp_path/"budget.db", monthly_limit_micros=100_000_000,
                                   renewal_anchor=datetime.now(UTC)-timedelta(hours=1), opening_spent_micros=0)
    from aht import learning_router

    async def review(client, budget, evidence, *, deadline):
        # The alternative vetoes on every benchmark opportunity regardless of the future outcome.
        assert set(evidence) == {"model_input"}
        return dict(model=learning_router.OTHER[evidence["model_input"]["model"]], action="WAIT",
                    setup=None, reason=None, elapsed_ms=700)

    async def skip_proposals(self, groups):
        return "local", []

    start = datetime(2090, 2, 1, 15, tzinfo=UTC)

    class LabClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return tick_day.astimezone(tz)

    monkeypatch.setattr(learning_calls, "datetime", LabClock)
    monkeypatch.setattr(learning_router, "challenge", review)
    monkeypatch.setattr(learning_calls.Reviews, "propose", skip_proposals)
    with closing(sqlite3.connect(path)) as db:
        study = learning._Study(db)
        for day in range(9):
            tick_day = start + timedelta(days=day)
            for index, model in enumerate((MINI_MODEL, ASTRA_MODEL, ASTRA_MODEL, MINI_MODEL)):
                at = tick_day + timedelta(minutes=index)
                study.start({"decision_id": f"{day}/{index}", "day": at.date().isoformat(),
                             "decided_at": at.isoformat(), "setup": "pullback", "model": model,
                             "side": "BUY", "eligible": True}, {"model_input": {"model": model}})
                win = (day < 6) == (model == ASTRA_MODEL)
                study.feed([Tick(timestamp=at + timedelta(seconds=i), bid=p, ask=p+.25, last=p, volume=1)
                            for i, p in enumerate([100, 110 if win else 90], 1)])
            assert await learning_daily.catch_up(path,journal,object(),guard,tick_day+timedelta(days=1)) == 1
            report = learning_daily.reports(path)["report"]
            item = next(r for r in report["router"] if r["setup"] == "pullback")
            assert item["pairs"] == (day+1)*4
            if day == 2:
                assert item["status"] == "validating" and item["model"] is None
            if day == 5:
                assert item["model"] == ASTRA_MODEL
                assert report["routed"]["trades"] == 0
            if day >= 6:
                assert report["routed"]["trades"] == report["routed"]["skipped"] == 2
                assert report["routed"]["net_usd"] < 0
        assert item["status"] == "rolled_back" and item["model"] is None
        decision(study, tick_day+timedelta(days=1), "rolled-back")
        assert db.execute("SELECT selected FROM lab_tape WHERE id='rolled-back'").fetchone() == (None,)

