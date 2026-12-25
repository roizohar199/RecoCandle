"""Replays using fake TradingView controls, a temporary journal and no external orders."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_fill_alignment import simulate_editor
from test_shifted_exit import close, submit

from aht import lean, tradingview_ticket
from aht.tradingview_desktop import ChartNotForeground


async def test_flat_after_shifted_tp_reordered_grid_resumes_once(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    prior, entry, stop, target = d.panel.orders
    history = tuple(replace(prior, order_id=str(i)) for i in range(51))
    entry = replace(entry, order_id="3955939159", fill_price=27601.50, take_profit=27608, stop_loss=27593)
    stop = replace(stop, order_id="3955939160", stop_trigger=27593)
    target = replace(target, order_id="3955939161", limit_price=27608)
    four = replace(d.panel, orders=(prior, entry, stop, target))
    d.panel = replace(four, orders=(*history, entry, stop, target))
    bot.pending_entry = replace(bot.pending_entry, before_panel=replace(four, positions=0, orders=history),
                                prior_orders=frozenset(row.order_id for row in history))
    bot.market.apply(bot.market.tick.model_copy(update={"last": 27601.50, "bid": 27601.25, "ask": 27601.75}))
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    terminal = close(four, "TP")
    d.panel = replace(terminal, orders=(*history, *terminal.orders[1:]))
    d._order_panel = lambda _: replace(d.panel, orders=d.panel.orders[::-1])
    await bot.observe()
    recovery = bot.state()["shift_recovery"]
    assert recovery["phase"] == "resumed" and recovery["verified_closed"]
    assert recovery["order_id"] == entry.order_id
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert d.events.count("dismiss") == d.events.count("dispatch") == 1
    [saved] = bot.entry_review.page(1)["entries"]
    assert saved["gross_pnl_usd"] == 130 and saved["closed"]
    evidence = saved["execution_observation"]
    assert evidence["shifted_exit"]["verified_flat_reads"] == 2
    assert evidence["fill_alignment"]["exact_at_close"] is False
    assert (evidence["risk_fill"]["stop_ticks"], evidence["risk_fill"]["target_ticks"]) == (34, 26)


@pytest.mark.parametrize("case", ["ok", "input", "draft", "new_ticket", "position", "unknown", "ineffective",
                                  "exception", "input_during_close", "stopped"])
async def test_idle_header_retry_after_flat_is_bounded_and_guarded(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    await bot.observe()
    d.panel = close(d.panel, "TP")
    original = d.close.action
    stamp = [None if case == "unknown" else 147]
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: stamp[0])

    def ineffective():
        d.events.append("attempt")
        if case == "exception":
            raise RuntimeError("provider timed out")
        if case == "input_during_close":
            stamp[0] = 148

    d.close.action = ineffective
    await bot.observe()
    assert bot.state()["shift_recovery"]["phase"] == "closed"
    assert d.events.count("attempt") == 1 and bot.desktop_cancel.is_set()
    handle = bot.pending_entry.ticket_handle
    if case in {"exception", "unknown", "input_during_close"}:
        assert handle.idle_close_after is None
    else:
        assert handle.idle_close_after is not None
        handle.idle_close_after = 0
    if case == "input":
        stamp[0] = 148
    if case == "draft":
        d.submit.Name = "Sell 1 NQH2027 MARKET"
    if case == "new_ticket":
        d.ticket.GetRuntimeId = lambda: (7, 77)
    if case == "position":
        d.panel = replace(d.panel, positions=1)
    if case == "stopped":
        bot.set_mode("stopped")
    if case != "ineffective":
        d.close.action = original
    await bot.observe()
    if case == "ok":
        assert bot.state()["shift_recovery"]["phase"] == "resumed"
        assert bot.state()["shift_recovery"]["last_issue"] == "ticket_open"
        assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    elif case != "stopped":
        await bot.observe()
        assert bot.pending_entry and bot.desktop_cancel.is_set()
        assert bot.state()["shift_recovery"]["verified_closed"] == (case != "position")
    assert d.events.count("dismiss") == int(case == "ok")
    assert d.events.count("attempt") == (2 if case == "ineffective" else 1)
    assert d.events.count("dispatch") == 1
    assert len(bot.entry_review.page(1)["entries"]) == 1


async def test_changed_ledger_stays_urgent_through_unavailable_chart(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch)
    await bot.observe()
    d.panel = close(d.panel)
    original, direct = d.order_panel, d._order_panel
    d._order_panel = lambda _: replace(d.panel, orders=(*d.panel.orders[1:], replace(d.panel.orders[0], fill_price=1)))
    await bot.observe()
    assert bot.state()["shift_recovery"]["reason"] == "orders_changed"

    def unavailable(*args):
        raise ChartNotForeground("chart hidden")

    d.order_panel = unavailable
    await bot.observe()
    assert bot.state()["shift_recovery"]["verified_closed"] is False
    assert bot.desktop_cancel.is_set() and "dismiss" not in d.events
    d.order_panel, d._order_panel = original, direct
    await bot.observe()
    assert not bot.desktop_cancel.is_set() and bot.pending_entry is None
    assert d.events.count("dismiss") == 1


async def test_new_quantity_only_after_ticket_disappears_and_orders_flat(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    await bot.observe()
    d.panel = close(d.panel)
    original = d.close.action

    def dismissed():
        original()
        d.binding = replace(d.binding, quantity="2")

    d.close.action = dismissed
    await bot.observe()
    assert bot.binding == d.binding and bot.binding.quantity == "2"
    assert not bot.desktop_cancel.is_set() and bot.pending_entry is None
    assert d.events.count("dispatch") == 1


@pytest.mark.parametrize("before,after,allowed", [(2.387, 2.1, True), (4.1, 0, False), (1, 4.1, False)])
async def test_first_read_and_editor_each_have_a_fixed_deadline(tmp_path, monkeypatch, before, after, allowed):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    simulate_editor(monkeypatch, bot, d)
    now = [bot.pending_entry.dispatched_at + before]
    monkeypatch.setattr(lean, "time", SimpleNamespace(monotonic=lambda: now[0]))
    align = lean.fill_alignment.align

    def delayed(*args):
        now[0] += after
        return align(*args)

    monkeypatch.setattr(lean.fill_alignment, "align", delayed)
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit["first_fill_ms"] == round(before * 1000, 1)
    if allowed:
        assert audit["status"] == "verified" and audit["verified_working_reads"] == 2
    else:
        assert audit["reason"] == "time_limit" and bot.desktop_cancel.is_set()
    assert d.events.count("amend") == int(allowed) and d.events.count("dispatch") == 1
