"""Run the workstation against a synthetic chart and broker ledger, without Windows UIA or model I/O."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_desktop_risk import CHART, CONTRACT, EMPTY_ORDERS
from test_order_id_protection import broker_panel

from aht import lean
from aht.contracts import Source, Tick, TickBatch
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import (
    BracketUnavailable,
    ChartNotForeground,
    OrderPanelUnavailable,
    OrderRow,
    OrdersInProgress,
    TradingViewDesktop,
)

NOW = datetime(2026, 12, 16, 16, 40, 5, tzinfo=UTC)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


class Chart(TradingViewDesktop):
    """Keep the actual click_when_flat calculation. Replace only the panel and final dispatch."""

    def __init__(self, *, nq_fixed_30=False):
        self.nq_fixed_30 = nq_fixed_30
        self.selected = replace(CHART, quantity="4")
        self.panel = EMPTY_ORDERS
        self.gap = 0
        self.tickets = []
        self.sent = []

    def bind(self, contract):
        return self.selected

    def chart_in_foreground(self, binding):
        return True

    def order_panel(self, binding, restore):
        return self.panel

    def click_with_brackets(self, binding, side, guard, stop_ticks, target_ticks):
        assert self.panel.flat and binding == self.selected and guard()
        self.tickets.append((side, binding.quantity, stop_ticks, target_ticks))
        guard.risk_plan["ticket_reference_price"] = guard.risk_plan["reference_price"] + self.gap
        if not guard():
            raise BracketUnavailable("Price moved", "expired")
        guard.before_dispatch()
        self.sent.append(side)
        return self.panel


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(lean, "TradingViewDesktop", Chart)
    monkeypatch.setattr(lean, "datetime", Clock)
    settings = LeanSettings("x" * 40, "http://127.0.0.1", CONTRACT, desktop_enabled=True,
                            entry_review_path=tmp_path / "journal.db", nq_fixed_30=True)
    observer = SimpleNamespace(decide=AsyncMock(return_value=Signal(action="BUY", setup="range", reason="turn")))
    bot = LeanDesk(settings, observer)
    bot.set_mode("desktop_continuous")
    bot.binding = CHART
    ticks = [Tick(timestamp=NOW - timedelta(seconds=offset), last=27000, bid=26999.75, ask=27000, volume=1)
             for offset in (64, 0)]
    bot.accept(TickBatch(contract=CONTRACT, ticks=ticks), Source.NINJATRADER, "test", NOW)
    return bot


def structural(desk, monkeypatch, stop):
    desk.lab = Mock(healthy=True, decision=Mock(return_value="study"))
    desk.adaptive = replace(desk.adaptive, status="active", published="2026-12-15T20:00:00+00:00",
                            brackets={"active": True, "version": 2})
    # Long reference is ask + 1 tick. The stop sits one tick beyond the low.
    reference = 27000 * 4 + 1
    anchors = dict(version=1, instrument="NQ", expiry="2027-03", quantity=1,
                   cutoff_s=int(NOW.timestamp()) // 15 * 15, low_ticks=reference + 1 - stop,
                   high_ticks=reference + 10, pivot_high_ticks=[reference + 40], pivot_low_ticks=[])
    monkeypatch.setattr(lean.exit_shadow, "snapshot", lambda market: anchors)


def working(sl=26992.5, tp=27007.5, fill=27000):
    entry = OrderRow("NQH7", "Buy", "Market", "4", "Filled", "101", fill_price=fill,
                     stop_loss=sl, take_profit=tp, filled_quantity="4", remaining_quantity="0")
    stop = OrderRow("NQH7", "Sell", "Stop Loss", "4", "Working", "102", stop_trigger=sl)
    target = OrderRow("NQH7", "Sell", "Take Profit", "4", "Working", "103", limit_price=tp)
    return entry, stop, target


@pytest.mark.parametrize("dynamic", [False, True])
@pytest.mark.parametrize("stopped", [False, True])
async def test_decision_to_protected_exit_and_next_chart_quantity(desk, monkeypatch, dynamic, stopped):
    chart = desk.desktop
    assert chart.nq_fixed_30 and desk.state()["risk_limit_usd"] == 250
    if dynamic:
        structural(desk, monkeypatch, 20)
    sl, tp, cost = (20, 40, 432.40) if dynamic else (30, 30, 632.40)
    await desk.observe()
    assert chart.tickets == [("BUY", "4", sl, tp)] and chart.sent == ["BUY"]
    await desk.dispatch_writer
    view = desk.state()
    assert (view["chart_quantity"], view["fixed_stop_ticks"], view["fixed_target_ticks"],
            view["fixed_planned_risk_usd"], view["risk_limit_usd"]) == (4, 30, 30, 632.40, 652.40)
    plan = desk.pending_entry.execution_observation["risk_plan"]
    assert plan["source"] == ("structure" if dynamic else "fixed")
    assert plan["planned_risk_usd"] == plan["stress_risk_usd"] == cost
    assert plan["limit_usd"] == (632.40 if dynamic else 652.40)

    # A new chart quantity must not resize a pending trade or change its risk check.
    chart.selected = replace(CHART, quantity="2")
    entry, stop, target = working(27000 - sl / 4, 27000 + tp / 4)
    chart.panel = broker_panel(1, entry, stop, target)
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat" and desk.binding.quantity == "4"
    check = desk.pending_entry.execution_observation["risk_fill"]
    assert check["issue"] is None and check["planned_risk_usd"] == cost
    assert (check["stop_ticks"], check["target_ticks"], check["link_method"]) == (sl, tp, "order_ids")

    winner, cancelled = (stop, target) if stopped else (target, stop)
    price = stop.stop_trigger if stopped else target.limit_price
    filled = replace(winner, status="Filled", fill_price=price, filled_quantity="4", remaining_quantity="0")
    chart.panel = broker_panel(0, replace(cancelled, status="Cancelled"), filled, entry)
    await desk.observe()
    assert desk.pending_entry is None and desk.mode == "desktop_continuous" and not desk.desktop_cancel.is_set()
    assert chart.sent == ["BUY"] and desk.observer.decide.await_count == 1
    assert desk.binding.quantity == "2" and desk.state()["risk_limit_usd"] == 326.20
    [record] = desk.entry_review.page(1)["entries"]
    assert record["closed"] and record["quantity"] == 4 and record["exit_order_id"] == winner.order_id
    assert record["gross_pnl_usd"] == (-sl if stopped else tp) * 20


@pytest.mark.parametrize("quantity,base,cap", [
    ("2", 316.20, 326.20), ("3", 474.30, 489.30), ("4", 632.40, 652.40), ("5", 790.50, 815.50),
])
@pytest.mark.parametrize("gap", [-.50, -.25, .25, .50])
async def test_quote_gap_budget_never_changes_the_requested_pair(desk, quantity, base, cap, gap):
    chart = desk.desktop
    chart.selected = replace(CHART, quantity=quantity)
    chart.gap = gap
    await desk.observe()
    assert chart.tickets == [("BUY", quantity, 30, 30)]
    assert desk.state()["risk_limit_usd"] == cap
    if abs(gap) == .25:
        assert chart.sent == ["BUY"]
        await desk.dispatch_writer
        plan = desk.pending_entry.execution_observation["risk_plan"]
        assert plan["quote_gap_ticks"] == 1 and plan["planned_risk_usd"] == base
        assert plan["limit_usd"] == plan["stress_risk_usd"] == cap
    else:
        assert desk.status == "risk_limit" and not chart.sent and desk.pending_entry is None
        assert desk.last_execution_skip["stage"] == "pre_click" and desk.dispatch_writer is None


@pytest.mark.parametrize("qty,other", [("1", "4"), ("2", "3"), ("3", "2"), ("4", "1")])
@pytest.mark.parametrize("disruption", [None, ChartNotForeground, OrderPanelUnavailable, OrdersInProgress])
async def test_stale_draft_cannot_resize_next_attempt(desk, monkeypatch, qty, other, disruption):
    chart = desk.desktop
    original = replace(CHART, quantity=qty)
    chart.selected = original
    closed = False

    def mismatch(binding, side, guard, stop_ticks, target_ticks):
        assert binding == original
        guard.ticket.runtime_id = (7, 8)
        chart.selected = replace(binding, quantity=other)
        if disruption:
            guard.ticket.quantity_conflict = True
            raise disruption()
        raise BracketUnavailable("Stale ticket", "quantity")

    monkeypatch.setattr(chart, "click_with_brackets", mismatch)
    monkeypatch.setattr(lean, "finish_ticket", lambda *args: closed)
    await desk.observe()
    assert desk.state()["quantity_conflict"] and desk.state()["chart_quantity"] == int(qty)
    if not disruption:
        assert desk.last_execution_skip["ticket_issue"] == "quantity"
    await desk.observe()
    assert desk.status == "desktop_waiting_for_ticket" and desk.binding == original
    closed = True
    await desk.observe()
    assert desk.status == "desktop_waiting_for_quantity" and desk.binding == original
    assert not chart.sent and desk.observer.decide.await_count == 1
    desk.observer.decide.return_value = Signal(action="WAIT", reason="no fresh entry")
    chart.selected = original
    await desk.observe()
    assert not desk.state()["quantity_conflict"] and not desk._return_ticket
    assert desk.mode == "desktop_continuous" and not chart.sent
    assert desk.binding == original and desk.observer.decide.await_count == 2
    chart.selected = replace(original, quantity=other)
    await desk.observe()
    assert desk.state()["chart_quantity"] == int(other) and not desk.pending_entry


async def test_new_selection_after_ticket_conflict_without_rearm(desk, monkeypatch):
    chart = desk.desktop
    desk.binding = replace(CHART, quantity="2")
    desk._quantity_conflict = True
    stamp = 13
    monkeypatch.setattr(lean, "_input_stamp", lambda: stamp)
    await desk.observe()
    assert desk.status == "desktop_waiting_for_quantity" and not chart.tickets
    stamp += 1  # input alone must not legitimize the stale four
    await desk.observe()
    assert not chart.tickets
    chart.selected = replace(CHART, quantity="3")  # redraw without user input
    await desk.observe()
    assert not chart.tickets
    stamp += 1
    chart.selected = replace(CHART, quantity="5")
    await desk.observe()
    assert desk.mode == "desktop_continuous" and not desk.state()["quantity_conflict"]
    assert chart.tickets == [("BUY", "5", 30, 30)] and chart.sent == ["BUY"]
    await desk.dispatch_writer


async def test_reselect_after_invalid_quantity_without_rearm(desk):
    chart = desk.desktop
    for invalid in ("6", "05", "0", "-1", "1.5"):
        chart.selected = replace(CHART, quantity=invalid)
        await desk.observe()
        assert desk.status == "desktop_waiting_for_quantity" and not chart.tickets
    chart.selected = replace(CHART, quantity="5")
    await desk.observe()
    assert chart.tickets == [("BUY", "5", 30, 30)]
    assert desk.state()["chart_quantity_max"] == 5
    await desk.dispatch_writer


async def test_oversized_structural_stop_is_not_replaced_with_fixed(desk, monkeypatch):
    structural(desk, monkeypatch, 31)
    await desk.observe()
    assert desk.status == "risk_limit" and not desk.desktop.tickets and not desk.desktop.sent
    assert desk.pending_entry is None and desk.dispatch_writer is None


async def test_promoted_setup_retains_its_validated_30_30_pair(desk, monkeypatch):
    structural(desk, monkeypatch, 20)
    desk.desktop.gap = -.25
    desk.observer.decide.return_value = Signal(action="WAIT")
    rule = dict(pattern="vwap_cross", side="BUY", id="example", title="test")
    desk.adaptive = replace(desk.adaptive, ideas=[rule])
    trigger = dict(rule=rule, bar=int(NOW.timestamp()) // 60 * 60 - 60, description="cross")
    monkeypatch.setattr(lean.learning_policy, "triggers", lambda *args: [trigger])
    await desk.observe()
    assert desk.desktop.tickets == [("BUY", "4", 30, 30)] and desk.desktop.sent == ["BUY"]
    await desk.dispatch_writer
    plan = desk.pending_entry.execution_observation["risk_plan"]
    assert plan["source"] == "validated_setup" and plan["planned_risk_usd"] == 632.40
    assert plan["quote_gap_ticks"] == 1 and plan["stress_risk_usd"] == plan["limit_usd"] == 652.40
    # The 30/30 prices came from the displayed ticket. The fill came at the feed quote.
    desk.desktop.panel = broker_panel(1, *working(sl=26992.25, tp=27007.25, fill=27000))
    await desk.observe()
    assert desk.status == "adaptive_protection" and desk.desktop_cancel.is_set()
    check = desk.pending_entry.execution_observation["risk_fill"]
    assert check["issue"] == "price_mismatch" and plan["ticket_reference_price"] == 26999.75
    assert (check["stop_ticks"], check["target_ticks"], check["planned_risk_usd"]) == (31, 29, 652.40)


@pytest.mark.parametrize("anchor", [27000, 26999.75])
async def test_shifted_pair_cannot_use_a_previously_observed_quote_as_its_fill(desk, anchor):
    desk.desktop.gap = .25
    await desk.observe()
    await desk.dispatch_writer
    plan = desk.pending_entry.execution_observation["risk_plan"]
    assert (plan["reference_price"], plan["ticket_reference_price"]) == (27000, 27000.25)
    desk.desktop.panel = broker_panel(1, *working(sl=anchor - 7.5, tp=anchor + 7.5, fill=anchor + .25))
    await desk.observe()
    [row] = desk.entry_review.page(1)["entries"]
    risk = row["execution_observation"]["risk_fill"]
    assert (risk["stop_ticks"], risk["target_ticks"], risk["planned_risk_usd"]) == (31, 29, 652.40)
    assert risk["issue"] == "price_mismatch"
    assert desk.status == "adaptive_protection" and desk.desktop_cancel.is_set()


async def test_fill_beyond_scaled_cap_locks_further_entries(desk):
    desk.desktop.gap = .25
    await desk.observe()
    await desk.dispatch_writer
    desk.desktop.panel = broker_panel(1, *working(fill=27000.50))
    await desk.observe()
    assert desk.status == "adaptive_protection" and desk.desktop_detail == "risk_limit"
    assert desk.desktop_cancel.is_set() and desk.desktop.sent == ["BUY"]
    [row] = desk.entry_review.page(1)["entries"]
    assert row["execution_observation"]["risk_fill"]["planned_risk_usd"] == 672.40
