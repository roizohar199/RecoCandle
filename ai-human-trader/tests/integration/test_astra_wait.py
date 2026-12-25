"""Run the complete Mini -> Astra path with fake provider and desktop, including ledger and trace."""
import json
import sqlite3
import zlib
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aht import budgeted_openai, lean, learning
from aht.budgeted_openai import ASTRA_MODEL, MINI_MODEL
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import HybridObserver, LeanDesk, LeanSettings, Signal
from aht.openai_budget import BudgetGuard
from aht.tradingview_desktop import ChartBinding, OrderPanel

START = datetime(2026, 12, 14, 12, tzinfo=UTC)
AT = START + timedelta(minutes=11)


@pytest.mark.parametrize("case", [
    "accept", "short", "wait", "other", "opposite", "late", "error", "spent", "price",
    "stop", "click_price", "click_new_bar", "policy", "no_quality", "missing_usage",
    "early", "impulse", "impulse_no_quality",
])
async def test_second_opinion_from_the_same_frozen_chart(tmp_path, monkeypatch, case):
    class Clock(datetime):
        at = AT

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    for module in (lean, budgeted_openai):
        monkeypatch.setattr(module, "datetime", Clock)
    models, orders, requests = [], [], []
    side = "SELL" if case == "short" else "BUY"

    def tick(seconds, price):
        last = price if side == "BUY" else 200 - price
        return Tick(timestamp=START + timedelta(seconds=seconds), last=last,
                    bid=last-.25, ask=last+.25, volume=1)

    def move():
        desk.market.apply(tick(660, 109))
        desk.short_breakout_context = desk.market.tick, desk.short_breakout_context[1]

    async def generate(**kw):
        models.append(kw["model"])
        requests.append(json.loads(kw["input"][0]["content"][0]["text"]))
        if kw["model"] == MINI_MODEL:
            answer = Signal(action="WAIT", reason="Mini wait")
            if case == "price":
                move()
            if case == "stop":
                desk.set_mode("stopped")
        else:
            if case == "late":
                Clock.at += timedelta(seconds=7.6)
            if case == "error":
                raise TimeoutError
            answer = Signal(action="SELL" if case == "opposite" else side,
                            setup="retest" if case == "other" else "breakout", reason="Astra breakout")
            if case in {"wait", "early", "impulse"}:
                answer = Signal(action="WAIT", reason="Astra wait")
        return SimpleNamespace(status="completed", output_text=answer.model_dump_json(),
                               usage=None if case == "missing_usage" else SimpleNamespace(
                                   input_tokens=1000, output_tokens=30,
                                   input_tokens_details=SimpleNamespace(cache_write_tokens=0)))

    class Desktop:
        def chart_in_foreground(self, binding):
            return True

        def order_panel(self, binding, restore):
            return OrderPanel(0, ())

        def click_when_flat(self, binding, direction, current):
            if case == "click_price":
                move()
            if case == "click_new_bar":
                evt = desk.short_breakout_context[1][direction]
                desk.short_breakout_context = desk.market.tick, {
                    direction: replace(evt, bar_closed_at=evt.bar_closed_at+15)}
            if current():
                orders.append(direction)
                return OrderPanel(0, ())
            return None

    client = SimpleNamespace(close=AsyncMock(), responses=SimpleNamespace(create=generate,
                             input_tokens=SimpleNamespace(count=AsyncMock(return_value=SimpleNamespace(input_tokens=1000)))))
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **kwargs: client)
    path = tmp_path / "budget.db"
    guard = BudgetGuard.initialize(path, monthly_limit_micros=100_000_000,
                                   renewal_anchor=START, opening_spent_micros=99_990_000 if case == "spent" else 0)
    if case == "early":
        assert guard.reserve(33_000, AT - timedelta(seconds=95), astra=lean.astra_pacing.Request("impulse"))
        assert not guard.astra_capacity(AT).available and guard.astra_capacity(AT).review_available
    if case in {"early", "impulse", "impulse_no_quality"}:
        monkeypatch.setattr(lean, "strong_setup_activity", lambda chart: True)
    if case == "impulse_no_quality":
        assert guard.reserve(33_000, AT - timedelta(seconds=95), astra=lean.astra_pacing.Request("impulse"))
    router = HybridObserver("unused", guard, "none")
    settings = LeanSettings("x"*40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"), budget_path=path)
    desk = LeanDesk(settings, router, Desktop())
    desk.set_mode("desktop_continuous")
    desk.binding = ChartBinding(1, "/chart/test", "NQH2027", "1", "fixture")
    lab = learning.LearningLab(tmp_path/"lab.db", tmp_path/"history.db")
    desk.lab = lab
    lab.start()
    assert lab._ready.wait(3)
    if case == "policy":
        desk.adaptive = replace(desk.adaptive, status="active", models={"breakout": MINI_MODEL})
    prices = [(0, 100), (10, 102), (30, 100), (300, 99 if case.endswith("no_quality") else 100.25),
              (600, 99.5), (615, 100), (630, 99), (645, 101), (660, 101)]
    try:
        desk.accept(TickBatch(contract=settings.contract, ticks=[tick(s, p) for s, p in prices]),
                    Source.NINJATRADER, "sample", AT)
        await desk.observe()
        state = desk.state()
        route = state["model_routing"]
    finally:
        lab.stop()
        await router.close()
    skip = case in {"price", "stop", "policy", "spent", "no_quality", "impulse_no_quality"}
    assert models == ([MINI_MODEL] if skip else [MINI_MODEL, ASTRA_MODEL]), (case, route)
    assert orders == ([side] if case in {"accept", "short", "missing_usage"} else [])
    prior = int(case in {"early", "impulse_no_quality"})
    assert BudgetGuard(path).astra_capacity(AT).used == prior + int(not skip)
    assert route["used"] == prior + int(not skip)
    assert route["review_count"] == int(not skip)
    if case == "early":
        assert route["early_review"] and route["review_next_at"] and route["review_available"] == 0
    if case == "impulse":
        assert route["primary_route"] == "mini_first" and not route["early_review"]
    if case == "impulse_no_quality":
        assert route["primary_route"] == "paced" and route["reason"] == "no_quality"
        assert route["review_available"] == 1 and route["review_priority"] and route["available"] == 0
    assert state["analysis_budget"]["remaining_usd"] >= 0
    facts = requests[0]["quote"]["scanner_context"]
    assert (facts["side"], facts["frame"], facts["setup"]) == (side, "15s", "breakout")
    assert facts["bar_state"] == "closed" and facts["level"] == 100
    assert facts["trigger_close"] == facts["last_closed_15s"] == (99 if side == "SELL" else 101)
    assert "detected_at" not in facts and "reason" not in facts
    if not skip:
        assert requests[0]["quote"] == requests[1]["quote"]
        assert tuple(requests[1]["bar_columns"]) == lean.CANDLE_COLUMNS
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT purpose FROM astra_requests ORDER BY requested_at DESC").fetchone()[0] == "wait_breakout"
    if case == "spent":
        assert route["reason"] == "budget_limit"
    if case == "error":
        assert route["reason"] == "review_timeout"
    if case in {"other", "opposite"}:
        assert route["reason"] == "review_mismatch" and state["signal"] == "WAIT"
    if case in {"wait", "impulse", "early"}:
        assert route["reason"] == "review_wait" and route["final"] == ASTRA_MODEL
    if case == "late":
        assert route["reason"] == "stale"
    if orders:
        assert route["reason"] == "review_accepted" and route["final"] == ASTRA_MODEL
        assert desk.pending_entry.decision_model == ASTRA_MODEL
        with closing(sqlite3.connect(lab.path)) as db:
            (row,) = db.execute("SELECT summary,evidence FROM decisions").fetchall()
            report = json.loads(zlib.decompress(row[1]))
            paired = report["context"]["model_routing"]
            assert paired["primary_reason"] == "Mini wait" and paired["other_input"]["model"] == MINI_MODEL
            assert report["model_input"]["model"] == json.loads(row[0])["model"] == ASTRA_MODEL
            assert paired["other_input"]["image_sha256"] == report["model_input"]["image_sha256"]
            for trace in (paired["other_input"], report["model_input"]):
                raw = lean.learning_router._input(trace)[0]["content"][0]["text"]
                assert json.loads(raw)["quote"]["scanner_context"] == facts

