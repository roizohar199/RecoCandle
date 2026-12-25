"""Exercise consecutive four-contract NQ decisions on both simulated TradingView grids."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_aborted_ticket import broker
from test_filled_ticket import desktop, filled, idle
from test_tradingview_ticket import Node

from aht import desktop_risk, lean, tradingview_ticket
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import BracketUnavailable, ObservedClick


@pytest.mark.parametrize("fill,sl,tp", [(27000, 30, 30), (26999.75, 29, 31), (27000.25, 31, 29)])
@pytest.mark.parametrize("stopped", [False, True], ids=["TP", "SL"])
@pytest.mark.parametrize("by_id", [True, False], ids=["NQH7-id", "NQH2027-time"])
async def test_four_nq_resumes_only_on_fresh_decision(tmp_path, monkeypatch, fill, sl, tp, stopped, by_id):
    class Clock(datetime):
        instant = datetime(2026, 12, 16, 16, 40, 5, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)
    chart = desktop(by_id=by_id, quantity=4)
    chart.nq_fixed_30 = True
    if by_id:
        chart.header.Name = "NQH7"
    else:
        # The full-symbol ticket shows the position tick value and currency in separate controls.
        chart.tick.Name = "20.00"
        chart.ticket.children.insert(chart.ticket.children.index(chart.tick) + 1, Node(6, "USD"))
    contract = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", contract, nq_fixed_30=True,
                            entry_review_path=tmp_path / "journal.db")
    observer = SimpleNamespace(decide=AsyncMock(return_value=Signal(action="BUY", setup="other")))
    bot = LeanDesk(settings, observer, chart)
    bot.set_mode("desktop_continuous")
    bot.binding = chart.binding
    tick = Tick(timestamp=Clock.instant, last=27000, bid=26999.75, ask=27000, volume=1)
    prior = tick.model_copy(update={"timestamp": Clock.instant - timedelta(minutes=1)})
    bot.accept(TickBatch(contract=contract, ticks=[prior, tick]), Source.NINJATRADER, "first", Clock.instant)
    await bot.observe()
    assert chart.events.count("dispatch") == 1, bot.last_ticket_skip
    await bot.dispatch_writer
    plan = bot.pending_entry.execution_observation["risk_plan"]
    assert plan["ticket_reference_price"] == plan["reference_price"] == 27000
    assert chart.stop[2].Value == chart.target[2].Value == "30"
    assert chart.stop[4].Name == chart.target[4].Name == ("600.00 $" if by_id else "600.00 USD")

    idle(chart)
    panel = filled(by_id=by_id)
    parent, stop, target = (replace(row, quantity="4") for row in panel.orders)
    parent = replace(parent, fill_price=fill, filled_quantity="4")
    chart.panel = replace(panel, orders=(parent, stop, target))
    # This fixture has no paired editor. A one-tick difference is permitted
    # for preflight only. Pin the exits until verified flat in that case.
    shifted = fill != 27000
    for _ in range(3):
        await bot.observe()
        assert bot.status == ("adaptive_protection" if shifted else "desktop_waiting_for_flat")
    risk = bot.pending_entry.execution_observation["risk_fill"]
    if shifted:
        assert risk["issue"] == "price_mismatch" and bot.desktop_cancel.is_set()
        assert bot.pending_entry.shifted_pair and "dismiss" not in chart.events
    else:
        assert risk["issue"] is None and risk["anchor_price"] == 27000
        assert chart.events.count("dismiss") == 1 and chart.pane not in chart.document.children
    assert (risk["stop_ticks"], risk["target_ticks"]) == (sl, tp)

    exit_row, other = (stop, target) if stopped else (target, stop)
    exit_row = replace(exit_row, status="Filled", filled_quantity="4", remaining_quantity="0",
                       fill_price=stop.stop_trigger if stopped else target.limit_price)
    chart.panel = replace(panel, positions=0, orders=(exit_row, parent, replace(other, status="Cancelled")))
    await bot.observe()
    if shifted:
        assert bot.status == "desktop_armed" and not bot.desktop_cancel.is_set()
        await bot.observe()
    assert chart.events.count("dismiss") == 1 and chart.pane not in chart.document.children
    assert bot._last_ticket_return["order_id"] == parent.order_id and bot._last_ticket_return["orders_verified_at"]
    assert bot.pending_entry is None and bot.status == "desktop_waiting_for_next_candle"
    assert bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set()
    assert chart.events.count("dispatch") == observer.decide.await_count == 1
    [record] = bot.entry_review.page(1)["entries"]
    assert record["closed"] and record["exit_order_id"] == exit_row.order_id
    assert record["gross_pnl_usd"] == (-sl if stopped else tp) * 20

    Clock.instant += timedelta(minutes=1)
    chart.hit = chart.submit
    chart.submit.Name = f"Buy 4 {chart.header.Name} MARKET"
    next_tick = tick.model_copy(update={"timestamp": Clock.instant})
    bot.accept(TickBatch(contract=contract, ticks=[next_tick]), Source.NINJATRADER, "next", Clock.instant)
    await bot.observe()
    await bot.dispatch_writer
    await bot.observe()
    assert bot.status == "desktop_waiting_for_order"
    assert bot.pending_entry.prior_orders == {parent.order_id, stop.order_id, target.order_id}
    assert chart.events.count("dispatch") == observer.decide.await_count == 2


@pytest.mark.parametrize("change", ["aligned", "one_tick", "two_ticks", "lost"])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("quantity,base,cap", [
    (2, 316.20, 326.20), (3, 474.30, 489.30), (4, 632.40, 652.40),
])
def test_final_ticket_quote_is_rechecked_before_native_dispatch(change, side, quantity, base, cap):
    desk = desktop(by_id=True, quantity=quantity)
    desk.nq_fixed_30 = True
    contract = paper_contract("NQ", "2027-03")
    risk = desktop_risk.plan(contract, str(quantity), None, nq_fixed_30=True)
    quote, original = (desk.buy, 27000) if side == "BUY" else (desk.sell, 26999.75)
    final = original - (.50 if change == "two_ticks" else .25)
    risk["reference_price"] = original
    guard = ObservedClick(lambda: desktop_risk.quotes_within_limit(contract, risk, nq_fixed_30=True),
                          lambda: desk.events.append("capture"), risk_plan=risk)
    point = desk._button_point

    def update(binding, button):
        xy = point(binding, button)
        quote.Name = side.title() if change == "lost" else f"{side.title()} {final:,.2f}"
        if change == "aligned":
            risk["reference_price"] = final
        return xy

    desk._button_point = update
    if change in {"aligned", "one_tick"}:
        desk.click_when_flat(desk.binding, side, guard)
        assert desk.events[-2:] == ["capture", "dispatch"]
        assert desk.events.count("dispatch") == 1 and "quantity edit" not in desk.events
        assert desk.stop[2].Value == desk.target[2].Value == "30"
        assert risk["initial_ticket_price"] == original and risk["ticket_reference_price"] == final
        assert risk["planned_risk_usd"] == base and risk["limit_usd"] == cap
        assert risk["stress_risk_usd"] == (base if change == "aligned" else cap)
    else:
        with pytest.raises(BracketUnavailable):
            desk.click_when_flat(desk.binding, side, guard)
        assert "dispatch" not in desk.events and "capture" not in desk.events
        if change == "two_ticks":
            assert risk["quote_gap_ticks"] == 2 and risk["stress_risk_usd"] > cap


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("change", ["aligned", "four_ticks", "missing"])
def test_quote_changes_during_submit_hit_test(side, change):
    desk = desktop(by_id=True, quantity=4)
    desk.nq_fixed_30 = True
    contract = paper_contract("NQ", "2027-03")
    risk = desktop_risk.plan(contract, "4", None, nq_fixed_30=True)
    quote, original, step = (desk.buy, 26854.25, -.25) if side == "BUY" else (desk.sell, 26853.00, .25)
    risk["reference_price"] = original
    quote.Name = f"{side.title()} {original:,.2f}"
    guard = ObservedClick(lambda: desktop_risk.quotes_within_limit(contract, risk, nq_fixed_30=True),
                          lambda: desk.events.append("capture"), lambda: desk.events.append("veto"), risk)
    hit = desk._hit_control
    hits = 0

    def change_on_hit(control, x, y):
        nonlocal hits
        hits += 1
        if hits == 1:
            quote.Name = f"{side.title()} {original + step:,.2f}"
        elif hits == 2:
            assert desk.events[-1] == "capture"
            final = original + (4 * step if change == "four_ticks" else 0)
            quote.Name = side.title() if change == "missing" else f"{side.title()} {final:,.2f}"
        return hit(control, x, y)

    desk._hit_control = change_on_hit
    if change == "aligned":
        desk.click_when_flat(desk.binding, side, guard)
        assert desk.events[-2:] == ["capture", "dispatch"] and guard.ticket.native_attempted
        assert risk["ticket_reference_price"] == original and risk["quote_gap_ticks"] == 0
    else:
        with pytest.raises(BracketUnavailable) as error:
            desk.click_when_flat(desk.binding, side, guard)
        assert error.value.issue == ("ticket_quote" if change == "missing" else "dispatch_guard")
        assert desk.events[-2:] == ["capture", "veto"]
        assert not guard.ticket.native_attempted and "dispatch" not in desk.events
        if change == "four_ticks":
            assert risk["ticket_reference_price"] == original + 4 * step
            assert risk["quote_gap_ticks"] == 4 and risk["stress_risk_usd"] == 712.40
    assert risk["initial_ticket_price"] == original and risk["limit_usd"] == 652.40
    assert desk.stop[2].Value == desk.target[2].Value == "30"


def test_submit_control_covered_during_last_quote_read_vetoes_dispatch(monkeypatch):
    desk = desktop(by_id=True, quantity=4)
    desk.nq_fixed_30 = True
    contract = paper_contract("NQ", "2027-03")
    risk = desktop_risk.plan(contract, "4", None, nq_fixed_30=True)
    risk["reference_price"] = 27000
    guard = ObservedClick(lambda: desktop_risk.quotes_within_limit(contract, risk, nq_fixed_30=True),
                          lambda: desk.events.append("capture"), lambda: desk.events.append("veto"), risk)
    read = tradingview_ticket._Ticket.quoted_price

    def cover_after_capture(ticket, root):
        price = read(ticket, root)
        if "capture" in desk.events:
            desk.hit = desk.pane
        return price

    monkeypatch.setattr(tradingview_ticket._Ticket, "quoted_price", cover_after_capture)
    with pytest.raises(BracketUnavailable) as error:
        desk.click_when_flat(desk.binding, "BUY", guard)
    assert error.value.issue == "dispatch_guard"
    assert desk.events[-2:] == ["capture", "veto"]
    assert not guard.ticket.native_attempted and "dispatch" not in desk.events


@pytest.mark.parametrize("lost", [False, True], ids=["over_limit", "unreadable"])
async def test_late_quote_veto_never_records_a_dispatch(tmp_path, monkeypatch, lost):
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 42)
    desk = broker()
    desk.nq_fixed_30 = True
    contract = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", contract, nq_fixed_30=True,
                            entry_review_path=tmp_path / "journal.db")
    bot = LeanDesk(settings, object(), desk)
    bot.set_mode("desktop_continuous")
    bot.binding = desk.binding
    now = datetime.now(UTC)
    tick = Tick(timestamp=now, last=27000, bid=26999.75, ask=27000, volume=1)
    bot.accept(TickBatch(contract=contract, ticks=[tick]), Source.NINJATRADER, "first", now)
    hit = desk._hit_control
    hits = 0

    def change_on_hit(control, x, y):
        nonlocal hits
        if control is desk.submit:
            hits += 1
            if hits == 2:
                desk.buy.Name = "Buy" if lost else "Buy 26,999.00"
                desk.hit = desk.close
            return True
        return hit(control, x, y)

    desk._hit_control = change_on_hit
    await bot._click_desktop(desk, desk.binding, Signal(action="BUY", setup="other"), now, "test", None)
    assert hits == 2 and "dispatch" not in desk.events
    assert not bot.unwritten_dispatches and bot.dispatch_writer is None and bot.pending_entry is None
    skip = bot.last_ticket_skip
    if lost:
        # An unverifiable ticket stays open for inspection.
        assert skip["ticket_issue"] == "ticket_quote" and "dismiss" not in desk.events
        assert desk.pane in desk.document.children
    else:
        assert skip["reason"] == "risk_limit" and skip["quote_gap_ticks"] == 4
        assert skip["stress_risk_usd"] == 712.40 and skip["limit_usd"] == 652.40
        assert desk.events.count("dismiss") == 1 and bot._return_ticket.draft_aborted
        assert not bot._return_ticket.native_attempted and desk.pane not in desk.document.children
