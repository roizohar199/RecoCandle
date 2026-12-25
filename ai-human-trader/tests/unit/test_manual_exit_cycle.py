"""Continuous mode on a simulated ID-only TradingView grid, with a separate closing fill."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_filled_ticket import desktop, idle

from aht import lean
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import OrderPanel, OrderRow


async def enter(tmp_path, monkeypatch, side="SELL", quantity=1, *, observe_fill=True):
    class Clock(datetime):
        instant = datetime(2026, 12, 16, 21, 18, 47, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)
    chart = desktop(by_id=True, quantity=quantity)
    chart.nq_fixed_30 = True
    chart.header.Name = "NQH7"
    chart.sell.Name, chart.buy.Name = "Sell 26,526.00", "Buy 26,526.25"
    contract = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", contract, nq_fixed_30=True,
                            entry_review_path=tmp_path / "journal.db")
    observer = SimpleNamespace(decide=AsyncMock(return_value=Signal(action=side, setup="other")))
    bot = LeanDesk(settings, observer, chart)
    bot.set_mode("desktop_continuous")
    bot.binding = chart.binding
    qty = str(quantity)
    opposite = "Buy" if side == "SELL" else "Sell"
    price, distance = (26526, 7.5) if side == "SELL" else (26526.25, -7.5)
    close = OrderRow("NQH7", opposite, "Market", qty, "Filled", "1898", fill_price=26523.75,
                     filled_quantity=qty, remaining_quantity="0")
    # A previous order, even one that looks exactly like our exit, cannot count as the close.
    old = replace(close, order_id="1800")
    chart.panel = OrderPanel(0, (old,), protection_columns=False, id_columns=True)
    tick = Tick(timestamp=Clock.instant, last=26526, bid=26526, ask=26526.25, volume=1)
    prior = tick.model_copy(update={"timestamp": Clock.instant - timedelta(minutes=1)})
    bot.accept(TickBatch(contract=contract, ticks=[prior, tick]), Source.NINJATRADER, "first", Clock.instant)
    await bot.observe()
    assert chart.events.count("dispatch") == 1, bot.last_ticket_skip
    await bot.dispatch_writer
    idle(chart)
    entry = replace(close, order_id="1870", side=side.title(), fill_price=price)
    stop = OrderRow("NQH7", opposite, "Stop Loss", qty, "Working", "1878", stop_trigger=price + distance)
    target = OrderRow("NQH7", opposite, "Take Profit", qty, "Working", "1876", limit_price=price - distance)
    parent = replace(entry, stop_loss=stop.stop_trigger, take_profit=target.limit_price)
    chart.panel = replace(chart.panel, positions=1, orders=(stop, target, parent, old))
    if observe_fill:
        await bot.observe()
        await bot.observe()
        assert bot.pending_entry.id_bracket.ids == ("1870", "1878", "1876")
        assert not bot.pending_entry.execution_observation["risk_fill"]["issue"]
        assert chart.events.count("dismiss") == 1
    # On manual close the parent loses both prices, and both children are cancelled.
    closed = (replace(stop, status="Cancelled"), replace(target, status="Canceled"), close, entry, old)
    chart.panel = replace(chart.panel, positions=0, orders=closed)
    return bot, chart, observer, Clock, tick


@pytest.mark.parametrize("side,per_contract", [("SELL", 45), ("BUY", -50)])
@pytest.mark.parametrize("quantity", [1, 4])
async def test_manual_close_saves_one_result_and_resumes_on_fresh_decision(
        tmp_path, monkeypatch, side, per_contract, quantity):
    bot, chart, observer, clock, tick = await enter(tmp_path, monkeypatch, side, quantity)
    [original] = bot.entry_review.page(1)["entries"]
    assert not original["closed"]
    chart.order_panel = Mock(wraps=chart.order_panel)
    await bot.observe()
    assert chart.order_panel.call_count >= 2
    assert chart.order_panel.call_args_list[1].args == (chart.binding, None)
    assert bot.pending_entry is None and bot.status == "desktop_waiting_for_next_candle"
    assert bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set()
    assert chart.events.count("dispatch") == observer.decide.await_count == 1
    [record] = bot.entry_review.page(1)["entries"]
    assert record["id"] == original["id"] and record["order_id"] == "1870"
    assert record["closed"] and record["exit_kind"] == "Manual" and record["exit_order_id"] == "1898"
    assert record["exit_fill_price"] == 26523.75 and record["exit_observed_at"]
    assert record["gross_pnl_usd"] == per_contract * quantity
    assert record["exit_stop_trigger"] is record["stop_slippage_usd"] is None
    assert (record["stop_price"], record["target_price"]) == (original["stop_price"], original["target_price"])
    assert record["execution_observation"]["risk_fill"]["stop_order_id"] == "1878"
    assert record["execution_observation"]["risk_fill"]["target_order_id"] == "1876"
    assert side not in bot.chart_stop_streaks

    clock.instant += timedelta(minutes=1)
    chart.hit = chart.submit
    chart.submit.Name = f"{side.title()} {quantity} NQH7 MARKET"
    next_tick = tick.model_copy(update={"timestamp": clock.instant})
    bot.accept(TickBatch(contract=bot.settings.contract, ticks=[next_tick]), Source.NINJATRADER, "next", clock.instant)
    await bot.observe()
    await bot.dispatch_writer
    assert bot.pending_entry.prior_orders == {"1800", "1870", "1876", "1878", "1898"}
    assert chart.events.count("dispatch") == observer.decide.await_count == 2


@pytest.mark.parametrize("fault", [
    "never_verified", "position", "working", "partial", "extra", "stale", "replaced", "wrong_side",
    "wrong_symbol", "changed_fill", "different_on_confirmation", "quantity", "active_order",
])
async def test_uncertain_manual_close_never_resumes(tmp_path, monkeypatch, fault):
    bot, chart, observer, _, _ = await enter(tmp_path, monkeypatch, observe_fill=fault != "never_verified")
    stop, target, close, entry, old = chart.panel.orders
    orders = [stop, target, close, entry, old]
    if fault == "position":
        chart.panel = replace(chart.panel, positions=1)
    elif fault == "working":
        orders[0] = replace(stop, status="Working")
    elif fault == "partial":
        orders[2] = replace(close, filled_quantity="0", remaining_quantity="1")
    elif fault == "extra":
        orders.append(replace(close, order_id="1899"))
    elif fault == "stale":
        orders.remove(close)
    elif fault == "replaced":
        orders[1] = replace(target, order_id="1900")
    elif fault == "wrong_side":
        orders[2] = replace(close, side=entry.side)
    elif fault == "wrong_symbol":
        orders[2] = replace(close, symbol="MNQH7")
    elif fault == "quantity":
        orders[2] = replace(close, quantity="2", filled_quantity="2")
    elif fault == "active_order":
        orders.append(replace(target, order_id="1899", status="Working"))
    elif fault == "changed_fill":
        orders[3] = replace(entry, fill_price=26526.25)
    elif fault == "different_on_confirmation":
        chart._order_panel = lambda document: replace(chart.panel, positions=1)
    chart.panel = replace(chart.panel, orders=tuple(orders))
    await bot.observe()
    assert bot.pending_entry is not None or bot.desktop_cancel.is_set()
    assert chart.events.count("dispatch") == observer.decide.await_count == 1
    assert not any(record["closed"] for record in bot.entry_review.page(1)["entries"])


async def test_operator_stop_during_manual_confirmation_takes_priority(tmp_path, monkeypatch):
    bot, chart, observer, _, _ = await enter(tmp_path, monkeypatch)

    def stop_during_read(document):
        bot.set_mode("stopped")
        return chart.panel

    chart._order_panel = stop_during_read
    await bot.observe()
    await bot.observe()
    assert bot.mode == bot.status == "stopped" and bot.desktop_cancel.is_set()
    assert chart.events.count("dispatch") == observer.decide.await_count == 1
