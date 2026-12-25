from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest
from test_filled_ticket import filled, idle, submit
from test_manual_exit_cycle import enter

from aht.tradingview_desktop import OrderPanelUnavailable, OrderRow


@pytest.mark.parametrize("transition", ["blank_fill", "cancelled", "pending_cancel", "working", "position"])
async def test_manual_close_waits_for_orders_and_two_flat_reads(tmp_path, monkeypatch, transition):
    bot, chart, _, _, _ = await enter(tmp_path, monkeypatch)
    final = chart.panel
    stop, target, close, entry, old = final.orders
    if transition == "blank_fill":
        rows = (stop, target, replace(close, fill_price=None), entry, old)
    elif transition == "cancelled":
        rows = (stop, target, entry, old)
    else:
        status = "Pending Cancel" if transition == "pending_cancel" else "Working"
        parent = replace(entry, stop_loss=stop.stop_trigger, take_profit=target.limit_price)
        rows = (replace(stop, status=status), replace(target, status=status), parent, old)
    if transition == "position":
        chart.panel = replace(final, positions=1)
        await bot.observe()
        assert bot.pending_entry and not bot.desktop_cancel.is_set()
        assert not bot.entry_review.page(1)["entries"][0]["closed"]
        chart.panel = final
    else:
        chart.panel = replace(final, orders=rows)
        chart._order_panel = Mock(side_effect=[final, replace(final, orders=tuple(reversed(final.orders)))])
    await bot.observe()
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert bot.entry_review.page(1)["entries"][0]["gross_pnl_usd"] == 45


@pytest.mark.parametrize("changed", [False, True])
async def test_manual_close_retries_same_payload_after_write_error(tmp_path, monkeypatch, changed):
    bot, chart, _, clock, _ = await enter(tmp_path, monkeypatch)
    save = bot.entry_review.save
    bot.entry_review.save = Mock(side_effect=OSError("journal busy"))
    await bot.observe()
    assert bot.pending_entry and bot.entry_review_error
    assert not bot.entry_review.page(1)["entries"][0]["closed"]
    bot.entry_review.save = save
    observed_at = clock.instant.isoformat()
    clock.instant += timedelta(seconds=1)
    if changed:
        rows = list(chart.panel.orders)
        rows[2] = replace(rows[2], order_id="different", fill_price=26000)
        chart.panel = replace(chart.panel, orders=tuple(rows))
    await bot.observe()
    assert not bot.entry_review_error and bool(bot.desktop_cancel.is_set()) == changed
    assert bool(bot.pending_entry) == changed
    [record] = bot.entry_review.page(1)["entries"]
    assert record["exit_order_id"] == "1898" and record["exit_observed_at"] == observed_at
    assert record["gross_pnl_usd"] == 45


async def test_paged_manual_close_requires_next_complete_poll(tmp_path, monkeypatch):
    bot, chart, _, _, _ = await enter(tmp_path, monkeypatch)
    chart._order_panel = Mock(side_effect=OrderPanelUnavailable("paged"))
    await bot.observe()
    assert bot.pending_entry and not bot.entry_review.page(1)["entries"][0]["closed"]
    await bot.observe()
    assert not bot.pending_entry and not bot.desktop_cancel.is_set()
    assert bot.entry_review.page(1)["entries"][0]["exit_kind"] == "Manual"


@pytest.mark.parametrize("fault", ["", "earlier", "changed_id", "changed_stop", "partial", "mixed_grid"])
async def test_timestamp_grid_requires_matching_protected_orders_and_new_market_fill(tmp_path, fault):
    bot, chart = await submit(tmp_path)
    idle(chart)
    chart.panel = filled(False)
    await bot.observe()
    await bot.observe()
    entry, stop, target = chart.panel.orders
    close = OrderRow(entry.symbol, "Sell", "Market", "1", "Filled", "104", "2026-12-16 16:50:10", 27002)
    if fault == "earlier":
        close = replace(close, placed_at="2026-12-16 16:47:00")
    elif fault == "changed_id":
        stop = replace(stop, order_id="105")
    elif fault == "changed_stop":
        stop = replace(stop, stop_trigger=26993)
    elif fault == "partial":
        close = replace(close, remaining_quantity="1")
    elif fault == "mixed_grid":
        chart.panel = replace(chart.panel, protection_columns=False, id_columns=True)
    chart.panel = replace(chart.panel, positions=0, orders=(
        replace(entry, take_profit=None, stop_loss=None, filled_quantity="", remaining_quantity=""),
        replace(stop, status="Cancelled"), replace(target, status="Cancelled"), close))
    await bot._ready_for_entry(chart, chart.binding, bot.epoch)
    [record] = bot.entry_review.page(1)["entries"]
    if fault:
        assert bot.desktop_cancel.is_set() and not record["closed"]
    else:
        assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
        assert record["exit_kind"] == "Manual" and record["gross_pnl_usd"] == 40
        assert record["stop_price"] == 26992.5 and record["target_price"] == 27007.5
