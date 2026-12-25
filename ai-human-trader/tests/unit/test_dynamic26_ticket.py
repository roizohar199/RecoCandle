"""Run the desktop order path on a synthetic TradingView tree. No live account or model."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_filled_ticket import Node, desktop, idle
from test_shifted_exit import Clock

from aht import lean, learning_router
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.history import ClosedMinute, HistoryBatch
from aht.tradingview_desktop import OrderPanel, OrderRow


@pytest.mark.parametrize("qty", [1, 2, 3, 4])
@pytest.mark.parametrize("stall", [False, True])
async def test_dynamic_26_ticket_with_parallel_scanners(tmp_path, monkeypatch, qty, stall):
    start = datetime(2026, 12, 17, 15, tzinfo=UTC)
    monkeypatch.setattr(Clock, "instant", start)
    monkeypatch.setattr(lean, "datetime", Clock)
    d = desktop(False, qty)
    d.nq_fixed_30 = True
    d.tick.Name = f"{qty*5}.00"
    d.ticket.children.insert(d.ticket.children.index(d.tick)+1, Node(6, "USD"))
    d.sell.Name, d.buy.Name = "Sell 19,997.75", "Buy 19,998.25"

    async def decide(chart, quote):
        assert quote["formula26"]["turn"]["peak"] == 20005
        return learning_router.FormulaSignal(action="SELL", setup="reversal", reason="2.6 test", formula26=True)

    contract = paper_contract("NQ", "2027-03")
    desk = lean.LeanDesk(lean.LeanSettings("x"*40, "http://127.0.0.1", contract,
                         entry_review_path=tmp_path/"journal.db", entry_strategy="both", nq_fixed_30=True,
                         formula26_mode="dynamic_ticks"), SimpleNamespace(decide=decide), d)
    desk.set_mode("desktop_continuous")
    desk.binding = d.binding

    def trade(t, price):
        Clock.instant = start+timedelta(seconds=t)
        tick = Tick(timestamp=Clock.instant, last=price, bid=price-.25, ask=price+.25, volume=1)
        desk.accept(TickBatch(contract=contract, ticks=[tick]), Source.NINJATRADER, str(t), Clock.instant)

    trade(0, 20004.5)
    end = int(start.timestamp())
    bars = [ClosedMinute(time=t, open=19999, high=20001, low=19997, close=19999, volume=10)
            for t in range(end-9*900, end-900, 60)]
    for i in range(15):
        p = 20000 - i*.75
        bars.append(ClosedMinute(time=end-900+i*60, open=p, high=p, low=19987 if i == 14 else p-.75,
                                 close=p-.75, volume=20))
    desk.history.accept(HistoryBatch(contract=contract, request_id=desk.history.request_id(desk.market),
                                     minutes=bars), desk.market, start)
    for sec, price in [(7, 20005), (15, 20004.75), (29, 20004), (30, 19998)]:
        trade(sec, price)
    if stall:
        # The bid is still in range, but the decline stopped while preparing the ticket.
        write = d.target[2].action

        def stall_while_editing():
            write()
            trade(31.25, 19998)

        d.target[2].action = stall_while_editing
    await desk.observe()
    assert desk.last_analysis["formula26_approved"] and desk.absorption is not None
    if stall:
        assert desk.pending_entry is None and "dispatch" not in d.events
        assert desk.last_analysis["execution_block"] == "formula26_expired"
        return
    assert d.events.count("dispatch") == 1, (desk.status, desk.last_ticket_skip, d.events)
    assert d.stop[2].Value == d.target[2].Value == "30" and d.quantity.Value == str(qty)
    await desk.dispatch_writer
    idle(d)
    symbol, stamp, size = "CME_MINI:NQH2027", "2026-12-17 17:00:30", str(qty)
    parent = OrderRow(symbol, "Sell", "Market", size, "Filled", "101", stamp, 19997.75, 19990.25, 20005.25)
    sl = OrderRow(symbol, "Buy", "Stop Loss", size, "Working", "102", stamp, stop_trigger=20005.25)
    tp = OrderRow(symbol, "Buy", "Take Profit", size, "Working", "103", stamp, limit_price=19990.25)
    d.panel = OrderPanel(1, (parent, sl, tp))
    await desk.observe()
    d.panel = OrderPanel(0, (parent, replace(sl, status="Cancelled"), replace(tp, status="Filled", fill_price=19990.25)))
    await desk.observe()
    [saved] = desk.entry_review.page(1)["entries"]
    assert saved["closed"] and saved["gross_pnl_usd"] == 150*qty
    assert saved["formula26_confirmation"]["turn"]["trigger_bid"] == 19997.75
    assert desk.pending_entry is None and not desk.desktop_cancel.is_set()
    assert d.events.count("dispatch") == 1
