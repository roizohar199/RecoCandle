"""Local-only full scan, decision journal, budget and restart regression."""
import json
import sqlite3
import zlib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from aht import lean, learning, learning_router
from aht.budgeted_openai import MINI_MODEL, AnalysisDeferred
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import HybridObserver, LeanDesk, LeanSettings, Signal
from aht.openai_budget import BudgetGuard
from aht.opportunity_scan import Opportunity
from aht.vision import ChartInput

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
REASON = "בגרף 15 שניות המחיר חזר אל רמת הפריצה."


def setup_router(monkeypatch, tmp_path):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return (BASE + timedelta(seconds=60)).astimezone(tz)
    monkeypatch.setattr(lean, "datetime", Frozen)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **kwargs: SimpleNamespace(close=AsyncMock()))
    guard = BudgetGuard.initialize(tmp_path / "budget.db", monthly_limit_micros=100_000_000,
                                   renewal_anchor=BASE-timedelta(hours=1), opening_spent_micros=0)
    return HybridObserver("unused", guard, "unused")


async def test_trigger_wakes_once_logs_wait_and_restores_after_restart(tmp_path, monkeypatch):
    router = setup_router(monkeypatch, tmp_path)
    router.next_astra = float("inf")
    router.next_scan = lean.time.monotonic()+25
    response = SimpleNamespace(status="completed", output_text=Signal(action="WAIT", reason=REASON).model_dump_json())
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(lean, "limited_response", request)
    settings = LeanSettings("a"*40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"))
    desk = LeanDesk(settings, observer=router)
    lab = learning.LearningLab(tmp_path/"lab.db", tmp_path/"history.db")
    desk.lab = lab
    lab.start()
    assert lab._ready.wait(3)
    try:
        desk.set_mode("observe")
        def trade(sec, last):
            return Tick(timestamp=BASE+timedelta(seconds=sec), last=last, bid=last-.25,
                        ask=last+.25, volume=1)
        def push(ticks):
            desk.accept(TickBatch(contract=settings.contract, ticks=ticks), Source.NINJATRADER,
                        uuid4().hex, ticks[-1].timestamp)
        push([trade(i*15,p) for i,p in enumerate([99.5,100,99,101,101])])
        assert desk.prior_high_wakeup.is_set()
        assert desk.state()["local_scan"]["matches"] == 1
        desk.prior_high_wakeup.clear()
        await desk.observe()
        assert request.await_count == 1
        args = request.await_args.args
        assert args[2] == MINI_MODEL and learning_router.WAIT_INSTRUCTION in args[4]
        assert args[5]["format"]["schema"]["properties"]["reason"]["type"] == "string"
        assert desk.last_analysis["action"] == "WAIT" and desk.last_analysis["reason"] == REASON
        assert desk.last_analysis["local_trigger"]["frame"] == "15s"
        push([trade(60, 101)])
        await desk.observe()
        assert not desk.prior_high_wakeup.is_set() and request.await_count == 1
        assert desk.pending_entry is None and desk.state()["recent_waits"][0]["reason"] == REASON
    finally:
        lab.stop()
        await router.close()
    assert learning.recent_waits(lab.path, "2027-03") == list(desk.wait_log)
    assert learning.recent_waits(lab.path, "2026-12") == []
    with closing(sqlite3.connect(lab.path)) as db:
        (row,) = db.execute("SELECT summary, evidence FROM decisions").fetchall()
        assert json.loads(row[0])["reason"] == REASON
        evidence = json.loads(zlib.decompress(row[1]))
        assert evidence["context"]["local_trigger"]["side"] == "BUY"
        assert evidence["output"]["reason"] == REASON
        assert "local_trigger" not in evidence["model_input"]["data"]["quote"]
        trace = evidence["model_input"]
        facts = trace["data"]["quote"]["scanner_context"]
        assert facts["level"] == 100 and facts["side"] == "BUY" and facts["trigger_close"] == 101
        assert facts["ask_minus_level_points"] == 1.25
        assert learning_router._input(trace)[0]["content"][0]["text"] == args[3][0]["content"][0]["text"]
        facts["trigger_close"] = 222
        with pytest.raises(ValueError, match="Scanner context"):
            learning_router._input(trace)


async def test_at_most_one_future_slot_even_on_distinct_triggers(tmp_path, monkeypatch):
    router = setup_router(monkeypatch, tmp_path)
    router.mini.decide = AsyncMock(return_value=Signal(action="WAIT", reason=REASON))
    router.next_astra = float("inf")
    q = {"timestamp": (BASE+timedelta(seconds=60)).isoformat()}
    opportunity = Opportunity("breakout", "1m", "BUY", 0, 100.0, q["timestamp"])
    charts = ChartInput({}, "NQ", {})
    router.next_scan = lean.time.monotonic()+25
    original = router.next_scan
    await router.decide(charts, q, opportunity=opportunity)
    expected = router.budget.astra_capacity(BASE + timedelta(seconds=60)).forecast.mini_seconds
    assert router.next_scan == original+expected
    router.next_early_scan = 0
    with pytest.raises(AnalysisDeferred, match="budget_pacing"):
        await router.decide(charts, q, opportunity=opportunity)
    assert router.mini.decide.await_count == 1
    await router.close()


def test_ceiling_even_if_old_ledger_contains_a_higher_limit(tmp_path):
    path = tmp_path / "guard.db"
    with pytest.raises(ValueError):
        BudgetGuard.initialize(path, monthly_limit_micros=100_000_001, renewal_anchor=BASE, opening_spent_micros=0)
    BudgetGuard.initialize(path, monthly_limit_micros=100_000_000, renewal_anchor=BASE, opening_spent_micros=99_999_999)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE configuration SET monthly_limit_micros=250000000")
    guard = BudgetGuard(path)
    assert guard.snapshot(BASE).remaining_micros == 1
    assert guard.reserve(2, BASE) is None
    assert guard.reserve(1, BASE)
    assert BudgetGuard(path).reserve(1, BASE) is None
