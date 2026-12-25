"""Offline Orders snapshots. Never send a second click when an exit row is in transition."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from test_desktop_risk import CHART, enter, workstation
from test_order_id_protection import FOUR, broker_panel, closed_orders, dispatch, working_orders

from aht.contracts import Source, Tick, TickBatch
from aht.lean import Signal
from aht.tradingview_desktop import OrderPanel, OrderRow


def sequence(table, first, second):
    reads = []

    def read(binding, restore):
        reads.append(restore)
        if len(reads) == 1:
            return first
        assert len(reads) == 2 and restore is None
        return second

    table.order_panel = read
    return reads


@pytest.mark.parametrize("phase", ["partial", "pending", "blank_price", "closing", "position_lag",
                                   "late_fill_price", "fast"])
async def test_replay_dec16_short_with_incomplete_grid(tmp_path, phase):
    bot, table, _ = workstation(tmp_path)
    now = datetime.now(UTC)
    quote = Tick(timestamp=now, bid=26293.25, ask=26294, last=26293.75, volume=1)
    bot.accept(TickBatch(contract=bot.settings.contract, ticks=[quote]), Source.NINJATRADER, "short", now)

    def sell(binding, side, guard):
        assert side == "SELL" and guard()
        guard.risk_plan["ticket_reference_price"] = 26293.75
        assert guard() and guard.risk_plan["reference_price"] == 26293.25
        guard.before_dispatch()
        table.clicks.append(side)
        return table.view

    table.click_when_flat = sell
    await bot._click_desktop(table, CHART, Signal(action="SELL", setup="other"), now, "test", None)
    await bot.dispatch_writer
    stamp = "2026-12-16 20:21:37"
    symbol = "CME_MINI:NQH2027"
    entry = OrderRow(symbol, "Sell", "Market", "1", "Filled", "3950254324", stamp,
                     26292.75, 26286.25, 26301.25)
    stop = OrderRow(symbol, "Buy", "Stop Loss", "1", "Working", "3950254325", stamp, stop_trigger=26301.25)
    tp = OrderRow(symbol, "Buy", "Take Profit", "1", "Working", "3950254326", stamp, limit_price=26286.25)
    filled = replace(stop, status="Filled", fill_price=26302.50)
    cancelled = replace(tp, status="Cancelled")
    live = OrderPanel(1, (entry, stop, tp))
    closed = OrderPanel(0, (entry, filled, cancelled))
    first = {
        "partial": OrderPanel(1, (entry, stop)),
        "pending": OrderPanel(1, (entry, stop, replace(tp, status="Inactive"))),
        "blank_price": OrderPanel(1, (entry, stop, replace(tp, limit_price=None))),
        "closing": OrderPanel(0, (entry, filled, tp)),
        "position_lag": OrderPanel(1, closed.orders),
        "late_fill_price": OrderPanel(0, (entry, replace(filled, fill_price=None), cancelled)),
        "fast": OrderPanel(1, (entry, stop)),
    }[phase]
    if phase in {"closing", "position_lag"}:
        table.view = live
        assert not await bot._ready_for_entry(table, CHART, bot.epoch)
    resolved = closed if phase in {"closing", "position_lag", "late_fill_price", "fast"} else live
    reads = sequence(table, first, resolved)
    assert await bot._ready_for_entry(table, CHART, bot.epoch) == resolved.flat
    assert len(reads) == 2 and not bot.desktop_cancel.is_set()
    if not resolved.flat:
        table.order_panel = lambda *_: closed
        assert await bot._ready_for_entry(table, CHART, bot.epoch)
    [record] = bot.entry_review.page(1)["entries"]
    evidence = record["execution_observation"]
    assert evidence["risk_fill"]["issue"] is None and evidence["bracket_recheck"]["new_rows"] == 3
    assert record["exit_kind"] == "Stop Loss" and record["gross_pnl_usd"] == -195
    assert bot.mode == "desktop_continuous" and not bot.pending_entry and table.clicks == ["SELL"]


@pytest.mark.parametrize("fault", [
    "missing", "id", "quantity", "price", "stamp", "premature", "extra", "no_fill", "bad_limit", "stop",
])
async def test_partial_table_never_authorizes_a_different_or_unverified_pair(tmp_path, fault):
    bot, table, now = workstation(tmp_path)
    entry, stop, target = await enter(bot, table, now)
    partial = OrderPanel(1, (entry, stop))
    full = OrderPanel(1, (entry, stop, target))
    if fault == "missing":
        full = partial
    if fault == "id":
        full = OrderPanel(1, (entry, replace(stop, order_id="replaced"), target))
    if fault == "quantity":
        full = OrderPanel(1, (entry, stop, replace(target, quantity="4")))
    if fault == "price":
        full = OrderPanel(1, (entry, replace(stop, stop_trigger=26992.75), target))
    if fault == "stamp":
        full = OrderPanel(1, tuple(replace(row, placed_at="other") for row in full.orders))
    if fault == "premature":
        full = OrderPanel(0, full.orders)
    if fault == "extra":
        full = OrderPanel(1, (*full.orders, replace(stop, order_id="extra")))
    if fault in {"no_fill", "bad_limit"}:
        filled = replace(target, status="Filled", fill_price=None if fault == "no_fill" else 27007)
        full = OrderPanel(0, (entry, replace(stop, status="Cancelled"), filled))
    if fault == "stop":
        def halt(binding, restore):
            if restore is None:
                bot.set_mode("stopped")
                return full
            return partial
        table.order_panel = halt
    else:
        sequence(table, partial, full)
    assert not await bot._ready_for_entry(table, CHART, bot.epoch)
    assert bot.status == ("stopped" if fault == "stop" else "adaptive_protection")
    assert table.clicks == ["BUY"]


@pytest.mark.parametrize("stopped", [False, True])
async def test_id_panel_exit_refresh_pins_both_children(tmp_path, stopped):
    bot, table, previous = await dispatch(tmp_path)
    table.view = broker_panel(1, *previous, *working_orders())
    await bot.observe()
    parent, sl, tp = closed_orders(stopped)
    live = working_orders()
    waiting = (sl, live[2]) if stopped else (live[1], tp)
    first = broker_panel(1, *previous, parent, *waiting)
    final = broker_panel(0, *previous, tp, sl, parent)
    reads = sequence(table, first, final)
    assert await bot._ready_for_entry(table, FOUR, bot.epoch)
    assert len(reads) == 2 and table.clicks == ["BUY"] and not bot.desktop_cancel.is_set()


@pytest.mark.parametrize("fault", ["replace", "stamp"])
async def test_already_pinned_time_grid_cannot_switch_identity_on_exit(tmp_path, fault):
    bot, table, now = workstation(tmp_path)
    entry, stop, target = await enter(bot, table, now)
    table.view = OrderPanel(1, (entry, stop, target))
    await bot.observe()
    if fault == "replace":
        stop = replace(stop, order_id="other")
    else:
        entry, stop, target = (replace(row, placed_at="other") for row in table.view.orders)
    table.view = OrderPanel(0, (entry, replace(stop, status="Cancelled"),
                                replace(target, status="Filled", fill_price=27007.5)))
    assert not await bot._ready_for_entry(table, CHART, bot.epoch)
    assert bot.status == "adaptive_protection" and bot.desktop_detail == "bracket_link"
