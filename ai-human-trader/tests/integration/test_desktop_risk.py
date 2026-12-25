"""No browser, credentials, service or broker. Replays a controlled order table."""

import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from aht import desktop_risk
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import BracketUnavailable, ChartBinding, OrderPanel, OrderRow, TradingViewDesktop

CONTRACT = paper_contract("NQ", "2027-03")
CHART = ChartBinding(42, "/chart/test", "NQH2027", "1", "Name says nothing about exits")
EMPTY_ORDERS = OrderPanel(0, (), protection_columns=False, empty_placeholder=True)


@pytest.mark.parametrize("sl,quantity,usd", [
    (30, "1", 158.1), (48, "1", 248.1), (49, "1", None), (1, "2", 26.20),
    (30, "2", None), (11, "4", None), (10, "4", 232.40), (1, "5", 65.50), (1, "6", None),
    (1, "02", None), (1, "0", None), (1, "２", None), (1, "4.0", None), (1, " 4", None),
    (True, "1", None), (30.0, "1", None), (0, "1", None), (-10, "1", None),
])
def test_risk_recomputed_in_cents_even_if_supplied_estimate_says_zero(sl, quantity, usd):
    plan = desktop_risk.plan(CONTRACT, quantity, dict(stop_ticks=sl, target_ticks=30, planned_risk_usd=0))
    assert (plan["planned_risk_usd"] if plan else None) == usd


def test_displayed_prices_disagree_about_pre_submit_risk():
    plan = desktop_risk.plan(CONTRACT, "1", None)
    plan.update(reference_price=27000, ticket_reference_price=27004.5)
    assert desktop_risk.quotes_within_limit(CONTRACT, plan)
    assert plan["stress_risk_usd"] == 248.1
    plan.update(ticket_reference_price=26995.25)
    assert not desktop_risk.quotes_within_limit(CONTRACT, plan)
    assert plan["stress_risk_usd"] == 253.1


@pytest.mark.parametrize("qty,stop,total", [("1", 30, 158.1), ("2", 23, 246.2), ("3", 15, 249.3), ("4", 10, 232.4)])
def test_default_distances_and_costs_use_the_entire_chart_quantity(qty, stop, total):
    plan = desktop_risk.plan(CONTRACT, qty, None)
    assert (plan["quantity"], plan["stop_ticks"], plan["target_ticks"]) == (int(qty), stop, 30)
    assert plan["planned_risk_usd"] == total and plan["fee_usd"] == round(int(qty) * 3.10, 2)
    plan.update(reference_price=27000, ticket_reference_price=27000)
    assert desktop_risk.quotes_within_limit(CONTRACT, plan)
    if qty != "1":
        plan.update(ticket_reference_price=27000.25)
        assert not desktop_risk.quotes_within_limit(CONTRACT, plan)
        assert plan["stress_risk_usd"] > 250
    assert desktop_risk.plan(CONTRACT, qty, {"quantity": 5, "stop_ticks": 1, "target_ticks": 30}) is None


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_only_a_verified_anchor_allows_shifted_fixed_leg_prices(side):
    sign = 1 if side == "BUY" else -1
    entry = OrderRow(CHART.symbol, side, "Market", "1", "Filled", "entry", "stamp", 27000 + sign,
                     27000 + 7.5 * sign, 27000 - 7.5 * sign)
    plan = desktop_risk.plan(CONTRACT, "1", None)
    assert desktop_risk.measure(CONTRACT, side, entry, plan)["issue"] == "price_mismatch"
    plan["reference_price"] = 27000
    fill = desktop_risk.measure(CONTRACT, side, entry, plan)
    assert fill["issue"] is None
    assert (fill["stop_ticks"], fill["target_ticks"], fill["shift_ticks"]) == (34, 26, 4)
    assert fill["planned_risk_usd"] == 178.1
    assert desktop_risk.measure(CONTRACT, side, entry, dict(plan, source="structure"))["issue"] == "price_mismatch"
    assert desktop_risk.measure(CONTRACT, side, replace(entry, quantity="1/2"), plan)["issue"] == "wrong_quantity"


def workstation(tmp_path, mode="desktop_continuous"):
    table = SimpleNamespace(view=OrderPanel(0, ()), clicks=[])

    def submit(binding, side, guard):
        assert table.view.flat and binding == CHART and guard()
        guard.before_dispatch()
        table.clicks.append(side)
        return table.view

    table.click_when_flat = submit
    table.chart_in_foreground = lambda *_: True
    table.order_panel = lambda *_: table.view
    cfg = LeanSettings("x" * 40, "http://127.0.0.1", CONTRACT, entry_review_path=tmp_path / "isolated.db")
    desk = LeanDesk(cfg, object(), table)
    desk.set_mode(mode)
    desk.binding = CHART
    now = datetime.now(UTC)
    tick = Tick(timestamp=now, last=27000, bid=26999.75, ask=27000, volume=1)
    desk.accept(TickBatch(contract=CONTRACT, ticks=[tick]), Source.NINJATRADER, "one", now)
    return desk, table, now


async def enter(desk, table, now):
    await desk._click_desktop(table, CHART, Signal(action="BUY", setup="other"), now, "test", None)
    await desk.dispatch_writer
    assert table.clicks == ["BUY"]
    return (
        OrderRow(CHART.symbol, "Buy", "Market", "1", "Filled", "entry", "stamp", 27000, 27007.5, 26992.5),
        OrderRow(CHART.symbol, "Sell", "Stop loss", "1", "Working", "sl", "stamp", stop_trigger=26992.5),
        OrderRow(CHART.symbol, "Sell", "Take profit", "1", "Working", "tp", "stamp", limit_price=27007.5),
    )


async def test_ticket_refusal_exposes_only_the_issue_and_survives_the_next_signal_skip(tmp_path):
    desk, table, now = workstation(tmp_path)
    signal = Signal(action="BUY", setup="other")

    def refuse(*args):
        raise BracketUnavailable("private UI detail", "exit_switches")

    table.click_when_flat = refuse
    await desk._click_desktop(table, CHART, signal, now, "test", None)
    assert not table.clicks and not desk.pending_entry and not desk.dispatch_writer
    skip = desk.state()["last_execution_skip"]
    assert skip["reason"] == "adaptive_bracket"
    assert skip["ticket_issue"] == "exit_switches"
    assert "private UI detail" not in str(skip)
    desk._note_skip(None, signal, now, "breakout_confirmation", time.perf_counter(), "entry")
    state = desk.state()
    assert state["last_ticket_skip"] == skip
    assert "ticket_issue" not in state["last_execution_skip"]


@pytest.mark.parametrize("case", ["quantity", "contract", "over_limit"])
async def test_pre_order_refusal_has_no_dispatch_or_unprotected_fallback(tmp_path, case):
    desk, table, now = workstation(tmp_path)
    binding = CHART
    evidence = {}
    if case == "quantity":
        binding = replace(CHART, quantity="6")
    elif case == "contract":
        binding = replace(CHART, symbol="NQZ2026")
    else:
        evidence["bracket_plan"] = dict(source="structure", side="BUY", quantity=1, expiry="2027-03",
                                         stop_ticks=49, target_ticks=30, published="test", planned_risk_usd=0)
    await desk._click_desktop(table, binding, Signal(action="BUY", setup="other"), now, "test", None,
                              execution_observation=evidence)
    assert desk.status == ("adaptive_bracket" if case == "contract" else "risk_limit")
    assert not table.clicks and not desk.pending_entry and not desk.dispatch_writer
    assert desk.last_execution_skip["reason"] == desk.status
    assert desk.state()["risk_limit_usd"] == 250


async def test_first_entry_waits_for_verified_fill_and_exits_before_resuming(tmp_path):
    desk, table, now = workstation(tmp_path)
    table.view = EMPTY_ORDERS
    assert await desk._ready_for_entry(table, CHART, desk.epoch)
    entry, stop, target = await enter(desk, table, now)
    assert not desk.pending_entry.prior_orders
    await desk.observe()
    assert desk.status == "desktop_waiting_for_order" and table.clicks == ["BUY"]

    table.view = OrderPanel(1, (entry, stop, target))
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat"
    risk = desk.pending_entry.execution_observation["risk_fill"]
    assert risk["issue"] is None and risk["planned_risk_usd"] == 158.1
    assert (risk["stop_ticks"], risk["target_ticks"]) == (30, 30)

    table.view = OrderPanel(0, (entry, replace(stop, status="Cancelled"),
                                replace(target, status="Filled", fill_price=27007.5)))
    assert await desk._ready_for_entry(table, CHART, desk.epoch)
    assert desk.mode == "desktop_continuous" and not desk.desktop_cancel.is_set()
    assert desk.pending_entry is None and table.clicks == ["BUY"]
    [record] = desk.entry_review.page(1)["entries"]
    assert record["closed"]


@pytest.mark.parametrize("case", ["protected", "oversized", "wrong_child", "wrong_fill", "partial"])
async def test_four_contract_fill_and_each_child_must_match_the_frozen_order(tmp_path, case):
    desk, table, now = workstation(tmp_path)
    binding = desk.binding = replace(CHART, quantity="4")
    view = desk.state()
    assert (view["chart_quantity"], view["fixed_stop_ticks"], view["fixed_target_ticks"],
            view["fixed_planned_risk_usd"]) == (4, 10, 30, 232.40)

    def submit(chart, side, guard):
        assert chart == binding and guard() and guard.risk_plan["quantity"] == 4
        guard.before_dispatch()
        table.clicks.append(side)
        return table.view

    table.click_when_flat = submit
    await desk._click_desktop(table, binding, Signal(action="BUY", setup="other"), now, "test", None)
    await desk.dispatch_writer
    assert table.clicks == ["BUY"]
    sl = 26997.25 if case == "oversized" else 26997.5
    entry = OrderRow(CHART.symbol, "Buy", "Market", "1" if case == "wrong_fill" else "4",
                     "Partially Filled" if case == "partial" else "Filled",
                     "entry", "stamp", 27000, 27007.5, sl)
    stop = OrderRow(CHART.symbol, "Sell", "Stop loss", "1" if case == "wrong_child" else "4",
                    "Working", "sl", "stamp", stop_trigger=sl)
    target = OrderRow(CHART.symbol, "Sell", "Take profit", "4", "Working", "tp", "stamp", limit_price=27007.5)
    table.view = OrderPanel(1, (entry, stop, target))
    await desk.observe()
    if case != "protected":
        assert desk.status == "adaptive_protection" and desk.desktop_cancel.is_set()
        assert desk.desktop_detail == {"oversized": "risk_limit", "wrong_child": "wrong_quantity",
                                        "wrong_fill": "wrong_quantity", "partial": "unverified_order"}[case]
        return
    assert desk.status == "desktop_waiting_for_flat"
    table.view = OrderPanel(0, (entry, replace(stop, status="Cancelled"),
                                 replace(target, status="Filled", fill_price=27007.5)))
    await desk.observe()
    [record] = desk.entry_review.page(1)["entries"]
    assert record["closed"] and record["quantity"] == 4 and record["gross_pnl_usd"] == 600
    assert record["execution_observation"]["risk_fill"]["planned_risk_usd"] == 232.4
    assert not desk.pending_entry and table.clicks == ["BUY"]


async def test_refresh_respects_user_quantity_without_rebinding_or_changing_a_pending_order(tmp_path):
    desk, table, now = workstation(tmp_path)
    driver = TradingViewDesktop.__new__(TradingViewDesktop)
    four = replace(CHART, quantity="4")
    driver.bind = lambda _: four
    assert await desk._refresh_chart_quantity(driver, CHART, desk.epoch) == four
    assert desk.binding == four
    driver.bind = lambda _: replace(CHART, page="/chart/other")
    assert await desk._refresh_chart_quantity(driver, four, desk.epoch) is None
    assert desk.binding == four
    desk.binding = CHART
    await enter(desk, table, now)
    driver.bind = lambda _: four
    assert await desk._refresh_chart_quantity(driver, CHART, desk.epoch) is None
    assert desk.binding == CHART


@pytest.mark.parametrize("mode,empty_start", [
    ("desktop", False), ("desktop_continuous", False),
    pytest.param("desktop_continuous", True, id="first_entry"),
])
@pytest.mark.parametrize("case,reason", [
    ("over", "risk_limit"), ("quick", "risk_limit"), ("quantity", "wrong_quantity"),
    ("missing", "missing_brackets"), ("working_price", "missing_brackets"),
    ("limit", "price_mismatch"), ("wrong_side", "missing_brackets"),
    ("wrong_time", "missing_brackets"), ("duplicate", "unverified_order"),
    ("ambiguous", "unverified_order"), ("partial", "unverified_order"),
    ("hidden", "panel_unavailable"), ("timeout", "unverified_order"),
    ("moved", "price_mismatch"), ("lost_stop", "missing_brackets"),
])
async def test_protection_failure_latches_until_user_stop(tmp_path, mode, empty_start, case, reason):
    desk, table, now = workstation(tmp_path, mode)
    if empty_start:
        table.view = EMPTY_ORDERS
    entry, stop, target = await enter(desk, table, now)
    if case in {"moved", "lost_stop"}:
        table.view = OrderPanel(1, (entry, stop, target))
        await desk.observe()
        assert desk.status == "desktop_waiting_for_flat"
    if case in {"over", "quick"}:
        entry = replace(entry, fill_price=27004.75)
        if case == "quick":
            stop = replace(stop, status="Filled", fill_price=26992.25)
            target = replace(target, status="Cancelled")
    if case == "quantity":
        entry = replace(entry, quantity="2")
    if case == "partial":
        entry = replace(entry, status="Partially Filled")
    if case == "wrong_side":
        stop = replace(stop, side="Buy")
    if case == "working_price":
        stop = replace(stop, stop_trigger=None)
    if case == "limit":
        target = replace(target, limit_price=27007)
    if case == "wrong_time":
        target = replace(target, placed_at="other")
    if case == "duplicate":
        target = replace(target, order_id="sl")
    if case == "moved":
        stop = replace(stop, stop_trigger=26991)
    rows = (entry, stop, target)
    if case in {"missing", "lost_stop"}:
        rows = (entry, target)
    if case == "ambiguous":
        rows += (replace(entry, order_id="extra"),)
    table.view = OrderPanel(int(case != "quick"), rows, case != "hidden")
    if case == "timeout":
        desk.pending_entry = replace(desk.pending_entry, dispatched_at=0)
        table.view = EMPTY_ORDERS if empty_start else OrderPanel(0, ())
    await desk.observe()
    assert desk.status == "adaptive_protection" and desk.desktop_detail == reason
    assert desk.desktop_cancel.is_set()
    if case in {"over", "quick"}:
        [record] = desk.entry_review.page(1)["entries"]
        assert record["closed"] == (case == "quick")
        assert record["execution_observation"]["risk_fill"]["planned_risk_usd"] == 253.1
    table.view = OrderPanel(0, (entry, replace(stop, status="Filled", fill_price=26992.25),
                                 replace(target, status="Cancelled")))
    await desk.observe()
    assert desk.status == "adaptive_protection" and table.clicks == ["BUY"]
    if case in {"over", "lost_stop"}:
        [record] = desk.entry_review.page(1)["entries"]
        assert record["closed"] and record["execution_observation"]["risk_fill"]["issue"] == reason
    desk.set_mode("stopped")
    assert desk.status == "stopped"
