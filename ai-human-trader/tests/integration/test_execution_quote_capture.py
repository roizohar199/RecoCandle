import asyncio
import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import ChartBinding, ObservedClick, OrderPanel, OrderRow, TradingViewDesktop


@pytest.mark.parametrize("outcome", ["filled", "uncertain", "guard_blocked", "retry_store", "shutdown"])
async def test_dispatch_quote_is_captured_only_at_verified_native_click(tmp_path, outcome, monkeypatch):
    database = tmp_path / "journal.sqlite3"
    contract = paper_contract("NQ", "2026-12")
    settings = LeanSettings("a" * 40, "http://127.0.0.1", contract, entry_review_path=database)
    binding = ChartBinding(1, "/chart/demo/", "NQZ2026", "1", "test")
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    panel = OrderPanel(0, ())
    gui_events = []
    clock = datetime.now(UTC) - timedelta(seconds=1)
    loop = asyncio.get_running_loop()
    click_started = asyncio.Event()
    finish_click = Event()

    def quote(offset, ask):
        return Tick(timestamp=clock + timedelta(seconds=offset), bid=ask - .25, ask=ask, last=ask, volume=1)

    def ingest(*ticks):
        batch = TickBatch(contract=contract, ticks=list(ticks))
        desk.accept(batch, Source.NINJATRADER, str(ticks[-1].ask), datetime.now(UTC))

    class Observer:
        async def decide(self, charts, model_quote):
            assert model_quote["ask"] == 20000
            ingest(quote(.25, 20000.5))
            return Signal(action="BUY", setup="retest", reason="test")

    def prepare_button(_binding, button):
        gui_events.append("button_verified")
        ingest(quote(.5, 20002))  # More than one adverse point must still permit the click.
        if outcome == "guard_blocked":
            desk.desktop_cancel.set()
        return (2, 3)

    def native_click(x, y, waitTime):
        assert (x, y, waitTime) == (2, 3, 0)
        assert get_ident() != main_thread
        gui_events.append("native_click")
        ingest(quote(.75, 20003))  # Quote at native call return is too late.
        if outcome == "shutdown":
            loop.call_soon_threadsafe(click_started.set)
            assert finish_click.wait(timeout=2)
        if outcome == "uncertain":
            raise OSError("simulated post-dispatch native error")

    desktop.auto = SimpleNamespace(UIAutomationInitializerInThread=nullcontext, Click=native_click)
    desktop.bind = lambda _: binding
    desktop.chart_in_foreground = lambda _: True
    desktop.order_panel = lambda *args: panel
    desktop._foreground = lambda: (1, None, None)
    desktop._page = lambda _: binding.page
    desktop._document = lambda *_: None
    desktop._complete_order_panel = lambda *_: panel
    desktop._bound_buttons = lambda _: {"BUY": object()}
    desktop._button_point = prepare_button
    desktop._chart_matches = lambda _: True
    desktop._hit_control = lambda *_: True
    def verified_ticket(adapter, selected, side, current, sl, tp):
        assert (adapter, selected, side, sl, tp) == (desktop, binding, "BUY", 30, 30)
        current.risk_plan["ticket_reference_price"] = 19999.5
        button = SimpleNamespace(IsEnabled=True, Name="Buy 1 NQZ2026 MARKET")
        return panel, button, button.Name, lambda: None, lambda: None
    monkeypatch.setattr("aht.tradingview_ticket.prepare", verified_ticket)
    desk = LeanDesk(settings, Observer(), desktop)
    main_thread = get_ident()
    ingest(quote(-62, 19998), quote(0, 20000))
    desk.set_mode("desktop_continuous")
    desk.binding = binding
    save_dispatches = desk.entry_review.save_dispatches
    if outcome == "retry_store":
        def store_busy(_):
            raise sqlite3.OperationalError("temporary contention")

        desk.entry_review.save_dispatches = store_busy
    if outcome == "shutdown":
        worker = asyncio.create_task(desk.observe())
        await asyncio.wait_for(click_started.wait(), timeout=2)
        worker.cancel()
        await asyncio.sleep(0)
        finish_click.set()
        with pytest.raises(asyncio.CancelledError):
            await worker
    else:
        await desk.observe()

    if outcome == "guard_blocked":
        assert gui_events == ["button_verified"] and desk.pending_entry is None
        assert desk.dispatch_writer is None and not database.exists()
        return
    assert gui_events == ["button_verified", "native_click"]
    await desk.dispatch_writer
    if outcome == "retry_store":
        assert desk.dispatch_review_error and desk.pending_entry is not None
        desk.entry_review.save_dispatches = save_dispatches
        await desk.observe()
        await desk.dispatch_writer
        assert not desk.dispatch_review_error

    with closing(sqlite3.connect(database)) as conn:
        [(dispatch_id, payload)] = conn.execute("SELECT id,payload FROM execution_dispatches").fetchall()
    dispatch = json.loads(payload)
    evidence = dispatch["execution_observation"]
    assert evidence["version"] == 1
    for stage, offset, ask in [("snapshot", 0, 20000), ("decision", .25, 20000.5), ("click", .5, 20002)]:
        book = evidence[stage]
        assert book["ask"] == ask and book["bid"] == ask - .25
        assert book["quote_at"] == (clock + timedelta(seconds=offset)).isoformat()
        assert (book["instrument"], book["expiry"], book["source"]) == ("NQ", "2026-12", "NinjaTrader 8")
    assert evidence["snapshot"]["observed_at"] <= evidence["decision"]["observed_at"] <= evidence["click"]["observed_at"]
    assert dispatch["dispatch_id"] == dispatch_id and dispatch["dispatch_returned"] == (outcome != "uncertain")
    assert desk.entry_review.page(1)["entries"] == []
    if outcome == "shutdown":
        assert desk.pending_entry is None and desk.desktop_cancel.is_set()
        return
    if outcome == "uncertain":
        assert desk.pending_entry is None and desk.status == "desktop_uncertain"
        return
    assert desk.pending_entry.entry_id == dispatch_id
    assert evidence["risk_plan"]["reference_price"] == 20002
    assert evidence["risk_plan"]["planned_risk_usd"] == 158.10
    entry = OrderRow(binding.symbol, "Buy", "Market", "1", "Filled", "e11", "stamp", 20003, 20007, 19992)
    panel = OrderPanel(1, (entry,
        OrderRow(binding.symbol, "Sell", "Stop Loss", "1", "Working", "s11", "stamp", stop_trigger=19992),
        OrderRow(binding.symbol, "Sell", "Take Profit", "1", "Working", "t11", "stamp", limit_price=20007)))
    await desk.observe()
    [opened] = desk.entry_review.page(1)["entries"]
    stop = OrderRow(binding.symbol, "Sell", "Stop Loss", "1", "Cancelled", "s11", "stamp")
    target = OrderRow(binding.symbol, "Sell", "Take Profit", "1", "Filled", "t11", "stamp", 20007)
    panel = OrderPanel(0, (entry, stop, target))
    await desk.observe()
    [closed] = desk.entry_review.page(1)["entries"]
    assert closed["closed"] and not opened["closed"] and closed["gross_pnl_usd"] == 80
    assert closed["dispatch_id"] == opened["dispatch_id"] == dispatch_id
    measured = opened["execution_observation"]["risk_fill"]
    assert measured["stop_ticks"] == 44 and measured["planned_risk_usd"] == 228.10
    assert closed["execution_observation"] == opened["execution_observation"] == dict(evidence, risk_fill=measured)


def test_capture_failure_does_not_change_authorized_native_dispatch():
    def unavailable():
        raise RuntimeError("telemetry unavailable")

    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    calls = []
    desktop.auto = SimpleNamespace(UIAutomationInitializerInThread=nullcontext,
                                   Click=lambda x, y, waitTime: calls.append((x, y)))
    desktop._bound_buttons = lambda _: {"SELL": object()}
    desktop._button_point = lambda *_: (8, 9)
    binding = ChartBinding(1, "/chart/test/", "NQZ2026", "1", "test")
    assert desktop._dispatch(binding, object(), ObservedClick(lambda: True, unavailable))
    assert calls == [(8, 9)]
