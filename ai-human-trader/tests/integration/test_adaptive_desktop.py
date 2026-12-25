"""End-to-end checks using synthetic ticks, stubbed model I/O and a local order panel."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aht import (
    lean,
    learning,
    learning_calls,
    learning_ideas,
    learning_paper,
    learning_policy,
    learning_router,
)
from aht.budgeted_openai import ASTRA_MODEL as ASTRA
from aht.budgeted_openai import MINI_MODEL as MINI
from aht.budgeted_openai import AnalysisDeferred
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import HybridObserver, LeanDesk, LeanSettings, Signal
from aht.ninja_execution import NinjaExecution
from aht.openai_budget import BudgetGuard
from aht.tradingview_desktop import BracketUnavailable, ChartBinding, OrderPanel, OrderRow


class FakeChart:
    """The chart has no account properties. The caller can only inspect the orders panel."""

    def __init__(self):
        self.clicks = []
        self.view = OrderPanel(0, ())
        self.before_dispatch = None

    def chart_in_foreground(self, binding):
        return True

    def order_panel(self, binding, restore):
        return self.view

    def click_when_flat(self, binding, side, current):
        if self.before_dispatch:
            self.before_dispatch()
        if not current():
            return None
        assert self.view.flat
        current.before_dispatch()
        self.clicks.append(side)
        return self.view


def _quote(now, price=26800):
    return Tick(timestamp=now, bid=price, ask=price + 0.25, last=price, volume=1)


def _desk(
    tmp_path,
    monkeypatch,
    *,
    model=MINI,
    selected=ASTRA,
    setup="range",
    action="BUY",
    mode="desktop_continuous",
    rule="baseline",
):
    settings = LeanSettings(
        "x" * 40,
        "http://127.0.0.1:8765",
        paper_contract("NQ", "2027-03"),
        entry_review_path=tmp_path / "entries.sqlite3",
        learning_path=tmp_path / "lab.sqlite3",
    )
    clock = datetime.now(UTC)
    budget = BudgetGuard.initialize(
        tmp_path / "budget.db",
        monthly_limit_micros=100_000_000,
        renewal_anchor=clock - timedelta(hours=1),
        opening_spent_micros=0,
    )
    monkeypatch.setattr(lean, "AsyncOpenAI", Mock(return_value=SimpleNamespace()))
    provider = HybridObserver("unused", budget, "no-network")
    chart = FakeChart()
    desk = LeanDesk(settings, provider, chart)
    desk.set_mode(mode)
    if mode != "observe":
        desk.binding = ChartBinding(1, "/chart/test", "NQH2027", "1", "fixture")
    desk.lab = learning.LearningLab(settings.learning_path, settings.entry_review_path)
    desk.lab.start()
    assert desk.lab._ready.wait(3)
    desk.adaptive = learning_policy.Policy(
        status="active",
        day="2020-01-01",
        published="2020-01-02T09:00:00+00:00",
        rule=rule,
        version=2,
        models={setup: selected} if selected else {},
    )
    batch = TickBatch(
        contract=settings.contract, ticks=[_quote(clock - timedelta(seconds=64)), _quote(clock)]
    )
    desk.accept(batch, Source.NINJATRADER, "fake", clock)

    async def propose(charts, quote):
        learning.capture_input(model, "fixture", {"quote": quote}, charts, b"chart", None, 220)
        provider.last_model = model
        if rule == "breadth":
            quote["nasdaq_equities"] = {"basket": {"15s": {"available": 8, "advancing": 2}}}
        if rule == "drift":
            desk.market.apply(_quote(datetime.now(UTC), 26802))
        return Signal(action=action, setup=setup, reason="primary")

    monkeypatch.setattr(provider, "decide", propose)
    answer = dict(model=selected, action=action, setup=setup, reason="confirmed", elapsed_ms=13)
    review = AsyncMock(return_value=answer)
    monkeypatch.setattr(learning_router, "challenge", review)
    return desk, chart, review


@pytest.mark.parametrize("case", ["protected", "missing", "wrong", "draft", "drift", "disabled",
                                   "protected_four", "structure_over_limit"])
async def test_dynamic_ticket_dispatch_guard_and_protection(tmp_path, monkeypatch, case):
    desk, chart, _ = _desk(tmp_path, monkeypatch, selected=None)
    quantity = "4" if case in {"protected_four", "structure_over_limit"} else "1"
    desk.binding = replace(desk.binding, quantity=quantity)
    desk.adaptive = replace(desk.adaptive, brackets={"active": case != "disabled", "version": 2})
    base = 26800 * 4
    def anchors(market):
        return dict(version=1, quantity=1, instrument="NQ", expiry="2027-03",
                    cutoff_s=int(datetime.now(UTC).timestamp()) // 15 * 15, high_ticks=base+12,
                    low_ticks=base-(8 if case == "structure_over_limit" else 4),
                    pivot_high_ticks=[base+20, base+32], pivot_low_ticks=[base-36, base-28])
    monkeypatch.setattr(lean.exit_shadow, "snapshot", anchors)
    def ticket(binding, side, current, sl, tp):
        assert (side, sl, tp) == ("BUY", 7, 18)
        if case == "draft":
            raise BracketUnavailable("draft")
        if case == "drift":
            desk.market.apply(_quote(datetime.now(UTC), 26802))
        return chart.click_when_flat(binding, side, current)
    chart.click_with_brackets = Mock(side_effect=ticket)
    try:
        await desk.observe()
        if case == "disabled":
            assert chart.clicks == ["BUY"] and not chart.click_with_brackets.called
            return
        if case == "structure_over_limit":
            assert not chart.clicks and not chart.click_with_brackets.called
            assert desk.status == "risk_limit"
            return
        assert chart.click_with_brackets.call_count == 1
        if case in {"draft", "drift"}:
            assert not chart.clicks and desk.status == "adaptive_bracket"
            return
        assert chart.clicks == ["BUY"]
        if case == "protected_four":
            assert desk.pending_entry.execution_observation["risk_plan"]["planned_risk_usd"] == 172.4
        orders = [OrderRow("NQH2027", "Buy", "Market", quantity, "Filled", "1", "16:00",
                           26800, 26804.5, 26798.25 if case != "wrong" else 26797)]
        if case != "missing":
            orders += [OrderRow("NQH2027", "Sell", kind, quantity, "Working", kind, "16:00",
                                stop_trigger=26798.25 if kind == "Stop loss" else None,
                                limit_price=26804.5 if kind == "Take profit" else None)
                       for kind in ("Stop loss", "Take profit")]
        chart.view = OrderPanel(1, tuple(orders))
        await desk.observe()
        await desk.observe()
        protected = case in {"protected", "protected_four"}
        assert desk.status == ("desktop_waiting_for_flat" if protected else "adaptive_protection")
        assert desk.desktop_cancel.is_set() == (not protected)
        assert chart.clicks == ["BUY"]
        assert desk.entry_review.page(1)["entries"][0]["execution_observation"]["bracket_plan"]["stop_ticks"] == 7
    finally:
        desk.lab.stop()


@pytest.mark.parametrize("case", ["promoted", "promoted_four", "conflict", "unproven", "observe", "draft"])
async def test_new_setup_from_real_closed_bar_projection(tmp_path, monkeypatch, case):
    desk, chart, reviewer = _desk(tmp_path, monkeypatch, action="WAIT", setup=None,
                                   mode="observe" if case == "observe" else "desktop_continuous")
    if case == "promoted_four":
        desk.binding = replace(desk.binding, quantity="4")
    long = learning_ideas.local_ideas([dict(side="BUY", net_usd=-100, losses=4, trades=4, setup="range", model=MINI)])[0]
    short = learning_ideas.local_ideas([])[0]
    rules = [long, short] if case == "conflict" else [long]
    if case == "conflict":
        monkeypatch.setattr(lean, "short_reversal_confirmed", lambda *args: True)
    desk.adaptive = replace(desk.adaptive, ideas=[] if case == "unproven" else rules)
    stamp = int(desk.market.tick.timestamp.timestamp()) // 60 * 60
    bars = [dict(time=stamp-i*60, open=26800, close=26800, high=26801, low=26799) for i in range(4,0,-1)]
    bars[-1].update(low=26797, high=26803)
    async def wait(charts, quote):
        frozen = lean.ChartInput({"1m": bars}, "NQ 2027-03", {}, stamp - 300)
        learning.capture_input(MINI, "test", {}, frozen, b"chart", None, 220)
        return Signal(action="WAIT")
    monkeypatch.setattr(desk.observer, "decide", wait)
    def fixed(binding, side, current, sl, tp):
        assert (sl,tp) == ((10,30) if case == "promoted_four" else (30,30))
        if case == "draft":
            raise BracketUnavailable("draft")
        return chart.click_when_flat(binding, side, current)
    chart.click_with_brackets = Mock(side_effect=fixed)
    try:
        await desk.observe()
        assert not reviewer.called
        if case in {"promoted", "promoted_four"}:
            assert chart.clicks == ["BUY"] and desk.pending_entry.decision_model == "validated_setup"
            assert long["title"] in desk.pending_entry.signal.reason
            key = desk.pending_entry.execution_observation["promoted_idea"]["rule"]["id"]
            assert not desk.entry_review.claim_setup("NQH2027", {key:stamp-60}, datetime.now(UTC))
        else:
            assert not chart.clicks
            if case == "conflict":
                assert desk.status == "adaptive_conflict"
            if case == "draft":
                await desk.observe()
                assert chart.click_with_brackets.call_count == 1
    finally:
        desk.lab.stop()


@pytest.mark.parametrize("case", ["sim101", "another_account", "tradingview", "observe", "expired", "session_end"])
async def test_sim101_sweep_trial_matches_closed_bars_only_on_selected_account(tmp_path, monkeypatch, case):
    desk, _, _ = _desk(tmp_path, monkeypatch, action="WAIT", setup=None, selected=None,
                       mode="observe" if case == "observe" else "desktop_continuous")
    desk.settings = replace(desk.settings, nq_fixed_30=True)
    desk.adaptive = learning_policy.Policy()
    if case != "tradingview":
        desk.desktop = NinjaExecution(desk.settings.contract)
    binding = ChartBinding(0, "ninjatrader://execution/test", "NQH2027", "2",
                           "Another account" if case == "another_account" else "Sim101")
    at = datetime(2026, 12, 22, 15, 0, 1, tzinfo=UTC)
    if case == "expired":
        at += timedelta(days=1)
    if case == "session_end":
        at += timedelta(minutes=30)
    stamp = int(at.timestamp()) // 60 * 60
    trend_stamp = stamp // 900 * 900
    bars = [dict(time=stamp-i*60, open=26800, close=26800, high=26801, low=26799) for i in range(4, 0, -1)]
    bars[-1].update(high=26804, close=26799.75)
    trend = [dict(time=trend_stamp-i*900, open=26800, high=26802, low=26798, close=26800+i)
             for i in (2, 1)]
    trace = {"chart": {"frames": {"1m": bars, "15m": trend}, "coverage_started_at": trend_stamp-2700}}
    quote = {"timestamp": at.isoformat()}
    monkeypatch.setattr(desk, "fresh", lambda: True)
    monkeypatch.setattr(desk, "_setup_blocks", lambda *args: {"SELL": {"reversal": None}})
    try:
        assert lean.SIM101_SWEEP_RULE["id"] == learning_ideas.idea_id(lean.SIM101_SWEEP_RULE)
        book = {}
        signal = await desk._new_setup(binding, desk.adaptive, at, quote, trace, book, desk.epoch,
                                       sim101_sweep=True)
        if case == "sim101":
            assert signal and (signal.action, signal.setup) == ("SELL", "reversal")
            assert book["promoted_idea"]["activation"] == lean.SIM101_SWEEP_MODEL
            assert "bracket_plan" not in book  # NinjaTrader uses its native 30/30 protection.
            assert await desk._new_setup(binding, desk.adaptive, at, quote, trace, {}, desk.epoch,
                                         sim101_sweep=True) is None
        else:
            assert signal is None and not book
    finally:
        desk.lab.stop()


@pytest.mark.parametrize(("model", "selected"), [(MINI, ASTRA), (ASTRA, MINI)])
@pytest.mark.parametrize("mode", ["desktop", "desktop_continuous"])
async def test_only_selected_peer_confirms_and_is_credited(tmp_path, monkeypatch, model, selected, mode):
    desk, chart, review = _desk(tmp_path, monkeypatch, model=model, selected=selected, mode=mode)
    try:
        await desk.observe()
        assert chart.clicks == ["BUY"]
        assert (
            desk.pending_entry.decision_model == selected and desk.pending_entry.signal.reason == "confirmed"
        )
        assert desk.last_analysis["adaptive"]["proposed_by"] == model
        assert desk.state()["adaptive"]["models"] == {"range": selected}
        assert review.await_count == 1
        args = review.await_args
        assert args.args[2]["model_input"]["model"] == model
        assert args.kwargs["deadline"] == desk.market.tick.timestamp + timedelta(seconds=7.5)
        key = desk.pending_entry.entry_id
        chart.view = OrderPanel(
            1, (OrderRow("NQH2027", "Buy", "Market", "1", "Filled", "entry", "16:00", 26800),)
        )
        await desk.observe()
        saved = desk.entry_review.page(1)["entries"][0]
        assert saved["decision_model"] == selected and saved["reason"] == "confirmed"
        assert saved["execution_observation"]["adaptive"]["proposed_by"] == model
        assert chart.clicks == ["BUY"]
    finally:
        desk.lab.stop()
    with closing(sqlite3.connect(desk.lab.path)) as db:
        summary = json.loads(db.execute("SELECT summary FROM decisions WHERE id=?", (key,)).fetchone()[0])
        assert summary["model"] == model
        assert db.execute("SELECT count(*) FROM lab_confirmations").fetchone() == (1,)
        daily = learning_calls.Reviews(desk.lab.path, summary["day"], None, None)
        await daily.pair([summary])
        assert review.await_count == 1
        (result,) = db.execute("SELECT result FROM lab_calls WHERE id=?", ("pair:" + key,)).fetchone()
        assert json.loads(result)["value"]["model"] == selected
        assert learning_calls.cost(db, summary["day"], None)["attempts"] == 0


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("opposite", "adaptive_veto"),
        ("setup", "adaptive_veto"),
        ("wait", "adaptive_veto"),
        ("slow", "budget_deadline"),
        ("budget", "budget_limit"),
        ("failure", "adaptive_unavailable"),
        ("stopped", "stopped"),
        ("cooldown", "adaptive_pacing"),
        ("limit", "adaptive_pacing"),
        ("rollback", "waiting_for_quotes"),
    ],
)
async def test_rejections_cannot_create_reverse_or_delay_orders(tmp_path, monkeypatch, outcome, status):
    desk, chart, review = _desk(tmp_path, monkeypatch)
    if outcome == "opposite":
        review.return_value["action"] = "SELL"
    elif outcome == "setup":
        review.return_value["setup"] = "pullback"
    elif outcome == "wait":
        review.return_value["action"] = "WAIT"
    elif outcome == "slow":
        review.side_effect = TimeoutError()
    elif outcome == "budget":
        review.side_effect = AnalysisDeferred("budget_limit")
    elif outcome == "failure":
        review.side_effect = ValueError("invalid")
    elif outcome == "cooldown":
        desk.observer.next_astra = float("inf")
    elif outcome == "limit":
        now = datetime.now(UTC)
        ledger = desk.observer.budget
        ledger.tighten_remaining(now, 1)
        assert ledger.astra_capacity(now).block(lean.astra_pacing.Request()) == "budget_limit"
    else:

        async def change(*args, **kwargs):
            if outcome == "stopped":
                desk.set_mode("stopped")
            else:
                desk.adaptive = learning_policy.Policy()
            return review.return_value

        review.side_effect = change
    try:
        await desk.observe()
        assert desk.status == status
        assert desk.mode == ("stopped" if outcome == "stopped" else "desktop_continuous")
        assert not chart.clicks and desk.pending_entry is None
    finally:
        desk.lab.stop()


@pytest.mark.parametrize(
    ("mode", "selected", "action", "clicks"),
    [
        ("desktop_continuous", MINI, "BUY", ["BUY"]),
        ("desktop_continuous", None, "BUY", ["BUY"]),
        ("desktop_continuous", ASTRA, "WAIT", []),
        ("observe", ASTRA, "BUY", []),
    ],
)
async def test_no_extra_calls_for_existing_approval_or_no_proposal(
    tmp_path, monkeypatch, mode, selected, action, clicks
):
    desk, chart, review = _desk(tmp_path, monkeypatch, mode=mode, selected=selected, action=action)
    try:
        await desk.observe()
        assert chart.clicks == clicks
        review.assert_not_awaited()
    finally:
        desk.lab.stop()


@pytest.mark.parametrize("rule", ["drift", "breadth", "pullback_repeat"])
async def test_validated_filter_blocks_before_peer_but_original_stays_eligible(tmp_path, monkeypatch, rule):
    desk, chart, review = _desk(
        tmp_path,
        monkeypatch,
        rule=rule,
        setup="pullback",
        action="SELL" if rule == "pullback_repeat" else "BUY",
    )
    if rule == "pullback_repeat":
        desk.last_pullback_bucket = int(datetime.now(UTC).timestamp()) // 300
    try:
        await desk.observe()
        assert not chart.clicks and desk.status == "adaptive_filter"
        review.assert_not_awaited()
    finally:
        desk.lab.stop()
    with closing(sqlite3.connect(desk.lab.path)) as db:
        row = json.loads(db.execute("SELECT summary FROM decisions").fetchone()[0])
        assert row["eligible"] and row["block"] is None


async def test_new_lab_is_not_armed_by_policy_refresh(tmp_path):
    path = tmp_path / "lab.db"
    settings = LeanSettings(
        "x" * 40,
        "http://127.0.0.1:8765",
        paper_contract("NQ", "2027-03"),
        entry_review_path=tmp_path / "entries.db",
        learning_path=path,
    )
    with closing(sqlite3.connect(path)) as db:
        learning_paper.initialize(db)
    desk = LeanDesk(settings, desktop=FakeChart())
    app = lean.create_app(settings, desk)
    async with app.router.lifespan_context(app):
        assert desk.state()["adaptive"]["status"] == "gathering"
        assert desk.mode == "stopped"


async def test_policy_replacement_while_reading_the_order_panel_discards_old_entry(tmp_path, monkeypatch):
    desk, chart, review = _desk(tmp_path, monkeypatch, selected=MINI)
    chart.before_dispatch = lambda: setattr(desk, "adaptive", learning_policy.Policy())
    try:
        await desk.observe()
        assert not chart.clicks and desk.status == "adaptive_unavailable"
        assert desk.mode == "desktop_continuous" and desk.pending_entry is None
        review.assert_not_awaited()
    finally:
        desk.lab.stop()


async def test_expired_original_window_cannot_be_restarted_by_second_model(tmp_path, monkeypatch):
    desk, chart, review = _desk(tmp_path, monkeypatch)
    try:
        old = datetime.now(UTC) - timedelta(seconds=8)
        with pytest.raises(AnalysisDeferred, match="budget_deadline"):
            await desk.observer.confirm(ASTRA, {"model": MINI}, old)
        assert not chart.clicks
        review.assert_not_awaited()
    finally:
        desk.lab.stop()
