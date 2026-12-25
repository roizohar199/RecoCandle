"""Closing fill after a broker rejected a separate reverse order, using only fake controls."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_manual_exit_cycle import enter
from test_shifted_exit import submit

from aht.tradingview_desktop import OrderRow


async def shifted_close(tmp_path, monkeypatch):
    bot, chart = await submit(tmp_path, monkeypatch, by_id=True, qty=4)
    old, entry, sl, tp = chart.panel.orders
    entry = replace(entry, order_id="766946410494", fill_price=27597., take_profit=27604., stop_loss=27589.)
    sl = replace(sl, order_id="766946410508", stop_trigger=27589.)
    tp = replace(tp, order_id="766946410506", limit_price=27604.)
    chart.panel = replace(chart.panel, orders=(old, entry, sl, tp))
    await bot.observe()
    assert bot.desktop_detail == "risk_limit"
    rejected = OrderRow("NQH7", "Sell", "Market", "8", "Rejected", "766946410522")
    close = replace(entry, side="Sell", order_id="766946410530", fill_price=27599.25,
                    take_profit=None, stop_loss=None)
    chart.panel = replace(chart.panel, positions=0, orders=(
        close, replace(sl, status="Cancelled"), replace(tp, status="Cancelled"),
        rejected, replace(entry, take_profit=None, stop_loss=None), old))
    return bot, chart


async def test_rejected_reverse_then_confirmed_manual_close(tmp_path, monkeypatch):
    bot, chart = await shifted_close(tmp_path, monkeypatch)
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["closed"] and trade["exit_kind"] == "Manual"
    assert trade["exit_order_id"] == "766946410530" and trade["gross_pnl_usd"] == 180
    obs = trade["execution_observation"]
    assert (obs["risk_fill"]["stop_ticks"], obs["risk_fill"]["target_ticks"]) == (32, 28)
    assert obs["manual_exit"]["rejected_order_id"] == "766946410522"
    assert obs["manual_exit"]["verified_flat_reads"] == 2
    assert bot.state()["shift_recovery"]["phase"] == "resumed"
    assert chart.events.count("dispatch") == chart.events.count("dismiss") == 1


@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_normal_bracket_rejected_reverse(tmp_path, monkeypatch, side):
    bot, chart, *_ = await enter(tmp_path, monkeypatch, side, 4)
    close = chart.panel.orders[2]
    rejected = replace(close, status="Rejected", order_id="1897", quantity="8",
                       filled_quantity="0", fill_price=None, remaining_quantity="")
    chart.panel = replace(chart.panel, orders=(rejected, *chart.panel.orders))
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["closed"] and trade["exit_order_id"] == close.order_id
    assert trade["execution_observation"]["manual_exit"]["rejected_order_id"] == "1897"
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert chart.events.count("dispatch") == 1


@pytest.mark.parametrize("fault", [
    "missing_fill", "second_read", "second_rejection", "position", "partial", "bad_stop",
    {"status": "Working"}, {"status": "Cancelled"}, {"status": "Filled"},
    {"filled_quantity": "1"}, {"fill_price": 27599.25}, {"fill_time": "14:05:04"},
    {"remaining_quantity": "3"}, {"kind": "Limit"}, {"symbol": "MNQH7"}, {"side": "Buy"},
    {"stop_loss": 27598.}, {"limit_price": 27598.}, {"order_id": "766946410530"},
    {"quantity": ""}, {"order_id": ""},
])
async def test_ambiguous_exit_stays_locked(tmp_path, monkeypatch, fault):
    bot, chart = await shifted_close(tmp_path, monkeypatch)
    close, sl, tp, rejected, parent, old = chart.panel.orders
    if isinstance(fault, dict):
        rejected = replace(rejected, **fault)
    rows = [close, sl, tp, rejected, parent, old]
    if fault == "missing_fill":
        rows.pop(0)
    elif fault == "partial":
        rows[0] = replace(close, filled_quantity="3", remaining_quantity="1")
    elif fault == "bad_stop":
        rows[1] = replace(sl, order_id="999")
    elif fault == "second_rejection":
        rows.append(replace(rejected, order_id="998"))
    elif fault == "second_read":
        changed = replace(chart.panel, orders=tuple(r for r in rows if r != rejected))
        chart.order_panel = Mock(side_effect=[chart.panel, changed])
    chart.panel = replace(chart.panel, orders=tuple(rows), positions=int(fault == "position"))
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert not trade["closed"] and bot.desktop_cancel.is_set()
    assert bot.pending_entry is not None and chart.events.count("dispatch") == 1
