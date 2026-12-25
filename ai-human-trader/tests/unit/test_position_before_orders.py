"""Simulated Orders snapshots based on the 20:14:50 two-contract fill."""
import json
import sqlite3
from dataclasses import replace

import pytest
from test_shifted_exit import close, submit

from aht.tradingview_desktop import OrderPanelUnavailable


async def replay(tmp_path, monkeypatch):
    bot, desk = await submit(tmp_path, monkeypatch, by_id=True, qty=2)
    old, entry, stop, target = desk.panel.orders
    entry = replace(entry, order_id="766946410956", fill_price=28013.25,
                    stop_loss=28005.25, take_profit=28020.25)
    stop = replace(stop, order_id="766946410964", stop_trigger=28005.25)
    target = replace(target, order_id="766946410962", limit_price=28020.25)
    live = replace(desk.panel, orders=(old, entry, stop, target))
    done = close(live)
    flat = replace(done, orders=(old, replace(entry, stop_loss=None, take_profit=None),
                                 replace(done.orders[2], fill_price=28005.), done.orders[3]))
    desk.panel = replace(live, orders=(old,))
    return bot, desk, live, flat


@pytest.mark.parametrize("arrival", ["working", "closed", "rebuilding", "inactive"])
async def test_position_ahead_of_broker_rows(tmp_path, monkeypatch, arrival):
    bot, desk, live, flat = await replay(tmp_path, monkeypatch)
    original = desk.order_panel
    reads = []

    def read(*args):
        reads.append(1)
        if len(reads) == 2 and arrival == "rebuilding":
            raise OrderPanelUnavailable("refresh")
        if len(reads) == 2 and arrival == "inactive":
            desk.panel = replace(live, orders=(*live.orders[:2], *(
                replace(r, status="Inactive") for r in live.orders[2:])))
        if len(reads) == 3:
            desk.panel = flat if arrival == "closed" else live
        return original(*args)

    desk.order_panel = read
    await bot.observe()
    [row] = bot.entry_review.page(1)["entries"]
    assert row["order_id"] == "766946410956" and row["quantity"] == 2
    assert row["execution_observation"]["initial_link"]["position_before_rows"]
    if arrival != "closed":
        assert not row["closed"] and not bot.entry_review.page(1).get("unconfirmed_dispatches")
        desk.panel = flat
        await bot.observe()
    [row] = bot.entry_review.page(1)["entries"]
    assert row["exit_order_id"] == "766946410964" and row["exit_kind"] == "Stop Loss"
    assert row["gross_pnl_usd"] == -330 and row["stop_slippage_usd"] == 10
    assert row["execution_observation"]["risk_fill"]["stop_ticks"] == 32
    assert row["execution_observation"]["risk_fill"]["target_ticks"] == 28
    assert desk.events.count("dispatch") == desk.events.count("dismiss") == 1
    assert not bot.desktop_cancel.is_set() and bot.pending_entry is None


async def test_journal_is_durable_before_editing(tmp_path, monkeypatch):
    bot, desk, live, _ = await replay(tmp_path, monkeypatch)
    desk.panel = live

    async def interrupt(*args):
        [row] = bot.entry_review.page(1)["entries"]
        assert row["entry_fill_price"] == 28013.25 and not row["closed"]
        assert row["gross_pnl_usd"] is None and row["exit_kind"] is None
        assert row["execution_observation"]["risk_fill"]["stop_order_id"] == "766946410964"
        bot.set_mode("stopped")

    bot._align_fill = interrupt
    await bot.observe()
    assert bot.mode == "stopped" and desk.events.count("dispatch") == 1
    assert len(bot.entry_review.page(1)["entries"]) == 1


@pytest.mark.parametrize("fault", ["timeout", "extra", "wrong_quantity", "history", "stopped", "gone"])
async def test_position_alone_never_claims_a_trade(tmp_path, monkeypatch, fault):
    bot, desk, live, flat = await replay(tmp_path, monkeypatch)
    old, entry, stop, target = live.orders
    read_panel = desk.order_panel
    calls = []

    def read(*args):
        calls.append(1)
        if len(calls) == 2:
            if fault == "stopped":
                bot.set_mode("stopped")
                desk.panel = live
            elif fault == "gone":
                desk.panel = replace(live, positions=0, orders=(old,))
            elif fault == "extra":
                desk.panel = replace(live, orders=(*live.orders, replace(entry, order_id="different")))
            elif fault == "wrong_quantity":
                desk.panel = replace(live, orders=(old, replace(entry, quantity="1"), stop, target))
            elif fault == "history":
                desk.panel = replace(live, orders=(replace(old, quantity="7"), entry, stop, target))
        return read_panel(*args)

    desk.order_panel = read
    if fault == "timeout":
        bot.pending_entry = replace(bot.pending_entry, dispatched_at=bot.pending_entry.dispatched_at - 5)
    await bot.observe()
    desk.panel = flat
    await bot.observe()
    assert bot.mode == "stopped" or bot.desktop_cancel.is_set()
    assert not bot.entry_review.page(1)["entries"]
    assert len(bot.entry_review.page(1)["unconfirmed_dispatches"]) == 1
    assert "dismiss" not in desk.events and desk.events.count("dispatch") == 1
    if fault in ("timeout", "gone"):
        with sqlite3.connect(bot.entry_review.path) as db:
            trace = json.loads(db.execute("select payload from order_link_checks").fetchone()[0])
        assert trace["reason"] == "position_without_orders"
        assert trace["reads"] == []


async def test_manual_after_delayed_rows_keeps_single_journal_entry(tmp_path, monkeypatch):
    bot, desk, live, _ = await replay(tmp_path, monkeypatch)
    original = desk.order_panel
    calls = []

    def read(*args):
        calls.append(1)
        if len(calls) == 2:
            desk.panel = live
        return original(*args)

    desk.order_panel = read
    await bot.observe()
    [opened] = bot.entry_review.page(1)["entries"]
    desk.panel = close(live, "Manual")
    desk.panel = replace(desk.panel, orders=(*desk.panel.orders[:-1],
                                             replace(desk.panel.orders[-1], fill_price=28014.25)))
    await bot.observe()
    [closed] = bot.entry_review.page(1)["entries"]
    assert opened["id"] == closed["id"] and closed["exit_kind"] == "Manual"
    assert closed["gross_pnl_usd"] == 40
    manual = closed["execution_observation"]["manual_exit"]
    assert manual["verified_flat_reads"] == 2 and manual["ticket_return"]["close_requested"]
    assert not bot.desktop_cancel.is_set() and bot.pending_entry is None
    assert desk.events.count("dispatch") == desk.events.count("dismiss") == 1
