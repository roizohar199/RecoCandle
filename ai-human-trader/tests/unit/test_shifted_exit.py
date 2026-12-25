"""Real ticket/desk logic, simulated UI and quotes. No broker, browser or model calls."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_filled_ticket import desktop, idle
from test_tradingview_ticket import Node

from aht import lean
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import OrderPanel, OrderRow


class Clock(datetime):
    instant = datetime(2026, 12, 17, 6, 29, 21, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


def quote(bot, nonce, sell=False):
    bid = 26854.25 if sell else 26853
    tick = Tick(timestamp=Clock.instant, last=26854.25, bid=bid, ask=bid + 1.25, volume=1)
    prior = tick.model_copy(update={"timestamp": Clock.instant - timedelta(minutes=1)})
    batch = TickBatch(contract=bot.settings.contract, ticks=[prior, tick] if nonce == "first" else [tick])
    bot.accept(batch, Source.NINJATRADER, nonce, Clock.instant)


async def submit(tmp_path, monkeypatch, *, by_id=False, sell=False, qty=4):
    monkeypatch.setattr(Clock, "instant", datetime(2026, 12, 17, 6, 29, 21, tzinfo=UTC))
    monkeypatch.setattr(lean, "datetime", Clock)
    d = desktop(by_id, qty)
    d.nq_fixed_30 = True
    if by_id:
        d.header.Name = "NQH7"
    else:
        d.tick.Name = f"{qty * 5}.00"
        d.ticket.children.insert(d.ticket.children.index(d.tick) + 1, Node(6, "USD"))
    d.buy.Name, d.sell.Name = "Buy 26,854.00", "Sell 26,854.50"
    if sell:
        d.submit.Name = d.submit.Name.replace("Buy", "Sell")
    c = paper_contract("NQ", "2027-03")
    observer = SimpleNamespace(decide=AsyncMock(return_value=Signal(action="SELL" if sell else "BUY", setup="other")))
    bot = LeanDesk(LeanSettings("x" * 40, "http://127.0.0.1", c, entry_review_path=tmp_path / "journal.db",
                                nq_fixed_30=True), observer, d)
    bot.set_mode("desktop_continuous")
    bot.binding = d.binding
    # Include prior fills. Only the following three rows may belong to the new trade.
    old = OrderRow("CME_MINI:NQH2027", "Sell", "Market", "4", "Filled", "old", fill_price=26766.25)
    d.panel = OrderPanel(0, (old,), protection_columns=not by_id, id_columns=by_id)
    quote(bot, "first", sell)
    await bot.observe()
    assert d.events.count("dispatch") == 1, bot.last_ticket_skip
    await bot.dispatch_writer
    assert d.stop[2].Value == d.target[2].Value == "30"
    idle(d)
    symbol, stamp = ("NQH7", "") if by_id else ("CME_MINI:NQH2027", "2026-12-17 08:29:22")
    side, opposite = ("Sell", "Buy") if sell else ("Buy", "Sell")
    sl, tp = (26862.75, 26847.75) if sell else (26845.75, 26860.75)
    qty = str(qty)
    parent = OrderRow(symbol, side, "Market", qty, "Filled", "101", stamp, 26854.25, tp, sl,
                      filled_quantity=qty if by_id else "", remaining_quantity="0" if by_id else "")
    stop = OrderRow(symbol, opposite, "Stop Loss", qty, "Working", "102", stamp, stop_trigger=sl)
    target = OrderRow(symbol, opposite, "Take Profit", qty, "Working", "103", stamp, limit_price=tp)
    d.panel = replace(d.panel, positions=1, orders=(old, parent, stop, target))
    return bot, d


def close(panel, kind="SL"):
    old, entry, sl, tp = panel.orders
    filled = dict(status="Filled", filled_quantity=entry.filled_quantity, remaining_quantity=entry.remaining_quantity)
    slip = -1.25 if entry.side == "Buy" else 1.25
    exits = [replace(sl, status="Cancelled"), replace(tp, status="Cancelled")]
    if kind == "SL":
        exits[0] = replace(sl, fill_price=sl.stop_trigger + slip, **filled)
    elif kind == "TP":
        exits[1] = replace(tp, fill_price=tp.limit_price, **filled)
    else:
        exits.append(replace(sl, kind="Market", order_id="104", stop_trigger=None,
                             placed_at="" if panel.id_columns else "2026-12-17 08:30:00", fill_price=26854, **filled))
    return replace(panel, positions=0, orders=(old, entry, *exits))


@pytest.mark.parametrize("by_id", [False, True])
@pytest.mark.parametrize("sell", [False, True])
@pytest.mark.parametrize("kind,fast", [("SL", False), ("TP", False), ("SL", True), ("TP", True), ("Manual", False)])
async def test_shifted_pair_resumes_on_a_fresh_decision_only(tmp_path, monkeypatch, by_id, sell, kind, fast):
    bot, d = await submit(tmp_path, monkeypatch, by_id=by_id, sell=sell)
    old_cancel = bot.desktop_cancel
    if not fast:
        for _ in range(2):
            await bot.observe()
            assert bot.desktop_detail == "risk_limit" and old_cancel.is_set()
            assert bot.state()["ticket_cleanup"]["shift_recovery_pending"]
            assert "dismiss" not in d.events and d.events.count("dispatch") == 1
    d.panel = close(d.panel, kind)
    await bot.observe()
    assert bot.pending_entry is None and old_cancel.is_set() and not bot.desktop_cancel.is_set()
    assert bot.mode == "desktop_continuous" and bot.desktop_result is None
    assert bot._last_ticket_return["recovered_from"] == "risk_limit"
    assert d.events.count("dismiss") == 1 and d.pane not in d.document.children
    [row] = bot.entry_review.page(1)["entries"]
    check = row["execution_observation"]["risk_fill"]
    assert (check["stop_ticks"], check["target_ticks"], check["planned_risk_usd"]) == (34, 26, 712.40)
    assert check["bracket_center_price"] == (26855.25 if sell else 26853.25)
    assert row["closed"] and row["execution_observation"]["shifted_exit"]["verified_flat_reads"] == 2
    assert row["gross_pnl_usd"] == {"SL": -780, "TP": 520, "Manual": 20 if sell else -20}[kind]
    if kind == "SL":
        assert row["stop_slippage_usd"] == 100 and bot.chart_stop_streaks[row["side"]].count == 1
    await bot.observe()
    assert bot.status == "desktop_waiting_for_next_candle"
    assert d.events.count("dispatch") == bot.observer.decide.await_count == 1
    Clock.instant += timedelta(minutes=1)
    d.hit = d.submit
    d.submit.Name = f"{'Sell' if sell else 'Buy'} 4 {d.header.Name} MARKET"
    quote(bot, "next", sell)
    await bot.observe()
    assert d.events.count("dispatch") == bot.observer.decide.await_count == 2
    await bot.dispatch_writer
    assert d.events.count("dismiss") == 1


@pytest.mark.parametrize("qty", [2, 3])
async def test_other_scaled_quantities_resume_after_stop(tmp_path, monkeypatch, qty):
    bot, d = await submit(tmp_path, monkeypatch, qty=qty)
    await bot.observe()
    assert bot.desktop_detail == "risk_limit"
    d.panel = close(d.panel)
    await bot.observe()
    assert bot.desktop_result is None and d.events.count("dismiss") == 1
    assert bot.entry_review.page(1)["entries"][0]["gross_pnl_usd"] == -195 * qty


@pytest.mark.parametrize("failure", [
    "active", "position", "cancelled_both", "extra", "different_id", "old_row", "changed_time",
    "different_price", "changed_qty", "lost_panel", "schema", "manual_draft", "other_ticket", "stopped",
    "stop_during_read", "late_activity", "after_dismiss", "new_chart", "write_failed", "feed_reset",
    "new_root_during_check", "close_not_confirmed", "wrong_width", "unlinked_dispatch", "partial",
])
async def test_never_resume_on_uncertain_closure(tmp_path, monkeypatch, failure):
    bot, d = await submit(tmp_path, monkeypatch)
    if failure == "unlinked_dispatch":
        bot.pending_entry = replace(bot.pending_entry, dispatch_id=None)
    if failure == "wrong_width":
        old, entry, sl, tp = d.panel.orders
        d.panel = replace(d.panel, orders=(old, replace(entry, take_profit=26861), sl, replace(tp, limit_price=26861)))
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    d.panel = close(d.panel)
    old, entry, sl, tp = d.panel.orders
    if failure == "active":
        d.panel = replace(d.panel, orders=(old, entry, sl, replace(tp, status="Working")))
    elif failure == "position":
        d.panel = replace(d.panel, positions=1)
    elif failure == "cancelled_both":
        d.panel = replace(d.panel, orders=(old, entry, replace(sl, status="Cancelled", fill_price=None), tp))
    elif failure == "extra":
        d.panel = replace(d.panel, orders=(*d.panel.orders, replace(old, order_id="other")))
    elif failure == "different_id":
        d.panel = replace(d.panel, orders=(old, entry, sl, replace(tp, order_id="999")))
    elif failure == "old_row":
        d.panel = replace(d.panel, orders=(entry, sl, tp))
    elif failure == "changed_time":
        d.panel = replace(d.panel, orders=(old, entry, sl, replace(tp, placed_at="different")))
    elif failure == "different_price":
        d.panel = replace(d.panel, orders=(old, entry, replace(sl, stop_trigger=26845), tp))
    elif failure == "changed_qty":
        d.panel = replace(d.panel, orders=(old, entry, replace(sl, quantity="1"), tp))
    elif failure == "partial":
        d.panel = replace(d.panel, orders=(old, entry, replace(sl, filled_quantity="2"), tp))
    elif failure == "lost_panel":
        d.panel = OrderPanel(0, ())
    elif failure == "schema":
        d.panel = replace(d.panel, protection_columns=False, id_columns=True)
    elif failure == "manual_draft":
        d.submit.Name = "Buy 4 NQH2027 MARKET"
    elif failure == "other_ticket":
        d.ticket.GetRuntimeId = lambda: (7, 99)
    elif failure == "stopped":
        bot.set_mode("stopped")
    elif failure in ("stop_during_read", "late_activity"):
        def read(*args):
            nonlocal reads
            reads += 1
            if reads == 2:
                if failure == "stop_during_read":
                    bot.set_mode("stopped")
                else:
                    d.panel = replace(d.panel, positions=1)
            return d.panel
        reads = 0
        d.order_panel = read
    elif failure == "after_dismiss":
        dismiss = d.close.action

        def changed():
            dismiss()
            d.panel = replace(d.panel, positions=1)
        d.close.action = changed
    elif failure == "new_chart":
        d.binding = replace(d.binding, page="different")
    elif failure == "write_failed":
        def fail(*args):
            raise OSError("Simulated disk issue")
        bot.entry_review.save = fail
    elif failure == "feed_reset":
        bot.epoch += 1
    elif failure == "new_root_during_check":
        def swap(doc):
            d.ticket.GetRuntimeId = lambda: (8, 55)
            return d.panel
        d._order_panel = swap
    elif failure == "close_not_confirmed":
        d.close.action = lambda: d.events.append("attempt")
    await bot.observe()
    await bot.observe()
    assert bot.desktop_cancel.is_set() and d.events.count("dispatch") == 1
    assert d.events.count("dismiss") == int(failure == "after_dismiss")
    assert d.events.count("attempt") == int(failure == "close_not_confirmed")
    assert bot.mode == ("stopped" if failure in ("stop_during_read", "stopped") else "desktop_continuous")
