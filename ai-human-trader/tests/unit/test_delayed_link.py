"""Synthetic broker replay. Never touches an actual desktop or trading account."""
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from test_shifted_exit import Clock, quote, submit

from aht.tradingview_desktop import OrderPanelUnavailable


async def replay(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, by_id=True, qty=4)
    old, entry, stop, target = d.panel.orders
    history = tuple(replace(old, order_id=str(i)) for i in range(48))
    entry = replace(entry, order_id="766946410458", fill_price=27538.5, stop_loss=27531, take_profit=27546)
    stop = replace(stop, order_id="766946410469", stop_trigger=27531)
    target = replace(target, order_id="766946410467", limit_price=27546)
    live = replace(d.panel, orders=(*history, entry, stop, target))
    flat = replace(live, positions=0, orders=(
        replace(target, status="Filled", filled_quantity="4", remaining_quantity="0", fill_price=27546),
        replace(stop, status="Cancelled"), replace(entry, take_profit=None, stop_loss=None), *history))
    bot.pending_entry = replace(bot.pending_entry, before_panel=replace(live, positions=0, orders=history),
                                prior_orders=frozenset(r.order_id for r in history))
    d.panel = replace(live, orders=(*history, entry))
    return bot, d, live, flat


def verify(bot, d):
    assert not bot.entry_review.page(1).get("unconfirmed_dispatches")
    [record] = bot.entry_review.page(1)["entries"]
    assert record["order_id"] == "766946410458" and record["exit_order_id"] == "766946410467"
    assert record["gross_pnl_usd"] == 600 and record["exit_kind"] == "Take Profit"
    risk = record["execution_observation"]["risk_fill"]
    assert risk["stop_ticks"] == risk["target_ticks"] == 30 and risk["issue"] is None
    assert bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set() and bot.pending_entry is None
    assert d.events.count("dispatch") == d.events.count("dismiss") == 1


@pytest.mark.parametrize("late", ["live", "closed", "during_refresh", "no_panel", "partial", "children_first"])
async def test_late_bracket_does_not_lose_journal_or_require_rearm(tmp_path, monkeypatch, late):
    bot, d, live, flat = await replay(tmp_path, monkeypatch)
    if late == "partial":
        d.panel = replace(d.panel, orders=(*live.orders[:-3], replace(live.orders[-3], status="Partially Filled",
                           filled_quantity="1", remaining_quantity="3", fill_price=27538.25)))
    if late == "children_first":
        d.panel = replace(live, orders=(*live.orders[:-3], *live.orders[-2:]))
    original = d.order_panel
    calls = []

    def read(*args):
        calls.append(1)
        if len(calls) == 2 and late == "no_panel":
            raise OrderPanelUnavailable("rebuilding")
        if late == "during_refresh":
            if len(calls) == 2:
                d.panel = replace(live, orders=live.orders[:-1])
            if len(calls) == 3:
                d.panel = live
        return original(*args)

    d.order_panel = read
    await bot.observe()
    if late != "during_refresh":
        assert bot.desktop_cancel.is_set() and bot.desktop_detail == "bracket_link"
        assert "dismiss" not in d.events
        records = bot.entry_review.page(1)["entries"]
        if late not in ("children_first", "partial"):
            assert len(records) == 1 and records[0]["entry_fill_price"] == 27538.5
            assert not records[0]["closed"] and records[0]["stop_price"] is None
            assert records[0]["execution_observation"]["risk_fill"]["issue"] == "bracket_link"
        else:
            assert not records
        with sqlite3.connect(bot.entry_review.path) as conn:
            trace = json.loads(conn.execute("select payload from order_link_checks").fetchone()[0])
        assert len(trace["reads"][0]["rows"]) in (1, 2)
        if late != "closed":
            d.panel = live
            await bot.observe()
            assert bot.desktop_cancel.is_set() and "dismiss" not in d.events
    d.panel = flat
    await bot.observe()
    verify(bot, d)
    await bot.observe()
    assert bot.status == "desktop_waiting_for_next_candle"
    Clock.instant += timedelta(minutes=1)
    d.hit = d.submit
    d.submit.Name = "Buy 4 NQH7 MARKET"
    quote(bot, "next")
    await bot.observe()
    assert d.events.count("dispatch") == bot.observer.decide.await_count == 2
    await bot.dispatch_writer


@pytest.mark.parametrize("case", ["replacement", "partial", "other_symbol", "position", "extra",
                                  "changed_history", "stopped", "changed_price", "unrelated", "wrong_side"])
async def test_lock_does_not_accept_an_unrelated_grid(tmp_path, monkeypatch, case):
    bot, d, live, flat = await replay(tmp_path, monkeypatch)
    d.panel = replace(live, orders=live.orders[:-1])
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    target, stop, entry, *old = flat.orders
    if case == "replacement":
        stop = replace(stop, order_id="changed")
    elif case == "partial":
        target = replace(target, filled_quantity="2", remaining_quantity="2")
    elif case == "other_symbol":
        entry = replace(entry, symbol="NQH8")
    elif case == "position":
        flat = replace(flat, positions=1)
    elif case == "extra":
        old.append(replace(entry, order_id="extra"))
    elif case == "changed_history":
        old[2] = replace(old[2], fill_price=100)
    elif case == "stopped":
        bot.set_mode("stopped")
    elif case == "changed_price":
        stop = replace(stop, stop_trigger=27530)
    elif case == "unrelated":
        entry = replace(entry, order_id="other")
    elif case == "wrong_side":
        target = replace(target, side="Buy")
    d.panel = replace(flat, orders=(target, stop, entry, *old))
    await bot.observe()
    assert "dismiss" not in d.events and d.events.count("dispatch") == 1
    [entry] = bot.entry_review.page(1)["entries"]
    assert not entry["closed"] and entry["gross_pnl_usd"] is None
    assert bot.desktop_cancel.is_set()


async def test_no_fill_from_a_click_or_an_empty_broker_grid(tmp_path, monkeypatch):
    bot, d, live, flat = await replay(tmp_path, monkeypatch)
    d.panel = bot.pending_entry.before_panel
    await bot.observe()
    assert not bot.entry_review.page(1)["entries"]
    assert d.events.count("dispatch") == 1 and bot.pending_entry
    [attempt] = bot.entry_review.page(1)["unconfirmed_dispatches"]
    assert attempt["dispatch_id"] == bot.pending_entry.entry_id and "gross_pnl_usd" not in attempt
    bot.set_mode("stopped")
    assert bot.entry_review.page(1)["unconfirmed_dispatches"] == [attempt]


@pytest.mark.parametrize("conflict", ["child", "quantity", "extra", "prior"])
async def test_record_only_the_unambiguous_fill_on_conflict(tmp_path, monkeypatch, conflict):
    bot, d, live, flat = await replay(tmp_path, monkeypatch)
    *old, entry, stop, target = live.orders
    stop = replace(stop, quantity="2")
    if conflict == "quantity":
        entry = replace(entry, quantity="3")
    elif conflict == "extra":
        old.append(replace(entry, order_id="second"))
    elif conflict == "prior":
        old.pop()
    d.panel = replace(live, orders=(*old, entry, stop, target))
    await bot.observe()
    assert bot.desktop_cancel.is_set() and not bot.pending_entry.link_rows
    records = bot.entry_review.page(1)["entries"]
    assert len(records) == int(conflict == "child")
    if records:
        assert records[0]["order_id"] == entry.order_id and not records[0]["closed"]
        assert records[0]["stop_price"] is None and records[0]["target_price"] is None
    d.panel = flat
    await bot.observe()
    assert bot.desktop_cancel.is_set() and "dismiss" not in d.events
