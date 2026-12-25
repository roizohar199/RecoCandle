"""Simulated Chromium ticket and order table. No browser, broker or network."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_broker_ticket import broker_desk
from test_tradingview_ticket import EMPTY_ORDERS, FakeDesk, Node

from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import OrderPanel, OrderPanelUnavailable, OrderRow, TicketHandle
from aht.tradingview_ticket import finish_ticket


def desktop(by_id=False, quantity=1):
    d = broker_desk(quantity) if by_id else FakeDesk(quantity)
    d.auto.ControlType = SimpleNamespace(**vars(d.auto.ControlType), DocumentControl=7, WindowControl=8,
                                        RadioButtonControl=9, TableControl=10, DataGridControl=11)
    d.panel = EMPTY_ORDERS
    d.buy.Name = "Buy 27,000.00"
    d.sell.Name = "Sell 26,999.75"
    d.document.ControlType = 7
    d.document.GetParentControl = lambda: None
    d.document.children.append(Node(1, "Close"))  # An unrelated position action.
    d.pane = Node(0, "Pane")
    d.header = Node(6, "NQH2027")
    d.header.BoundingRectangle = SimpleNamespace(left=101, right=150, top=4, bottom=27)
    d.close = Node(1, "Close button")
    d.close.BoundingRectangle = SimpleNamespace(left=175, right=198, top=3, bottom=29)
    d.pane.children = [d.header, d.close, Node(9, "Order"), Node(9, "DOM"), d.ticket]
    d.ticket.GetParentControl = lambda: d.pane
    d.submit.GetParentControl = lambda: d.ticket
    d.pane.GetParentControl = lambda: d.document
    d.ticket.GetRuntimeId = lambda: (7, 42)
    d.trade.action = lambda: d.document.children.append(d.pane)

    def dismiss():
        d.events.append("dismiss")
        d.document.children.remove(d.pane)

    d.close.action = dismiss
    return d


def idle(d):
    d.hit = d.close
    d.submit.Name = "Start creating order"


def filled(by_id, closed=False):
    symbol = "NQH7" if by_id else "CME_MINI:NQH2027"
    stamp = "" if by_id else "2026-12-16 16:49:49"
    parent = OrderRow(symbol, "Buy", "Market", "1", "Filled", "101", stamp, 27000, 27007.5,
                      26992.5, filled_quantity="1", remaining_quantity="0")
    stop = OrderRow(symbol, "Sell", "Stop Loss", "1", "Working", "102", stamp, stop_trigger=26992.5)
    target = OrderRow(symbol, "Sell", "Take Profit", "1", "Working", "103", stamp, limit_price=27007.5)
    if closed:
        stop = replace(stop, status="Cancelled")
        target = replace(target, status="Filled", fill_price=27007.5, filled_quantity="1", remaining_quantity="0")
    return OrderPanel(int(not closed), (parent, stop, target), protection_columns=not by_id, id_columns=by_id)


async def submit(tmp_path, by_id=False):
    d = desktop(by_id)
    c = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", c, entry_review_path=tmp_path / "journal.db")
    bot = LeanDesk(settings, object(), d)
    bot.set_mode("desktop_continuous")
    bot.binding = d.binding
    now = datetime.now(UTC)
    tick = Tick(timestamp=now, last=27000, bid=26999.75, ask=27000, volume=1)
    bot.accept(TickBatch(contract=c, ticks=[tick]), Source.NINJATRADER, "test", now)
    await bot._click_desktop(d, d.binding, Signal(action="BUY", setup="other"), now, "test", None)
    await bot.dispatch_writer
    assert bot.pending_entry.ticket_handle.runtime_id == (7, 42)
    assert d.events[-1] == "dispatch"
    return bot, d


@pytest.mark.parametrize("by_id", [False, True])
@pytest.mark.parametrize("fast_exit", [False, True])
async def test_verified_fill_dismisses_once_and_requires_fresh_orders(tmp_path, by_id, fast_exit):
    bot, d = await submit(tmp_path, by_id)
    idle(d)
    # A submitted click or reset form is not evidence of a fill.
    assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert "dismiss" not in d.events
    d.panel = filled(by_id, fast_exit)
    assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert d.events.count("dismiss") == 1
    if fast_exit:
        assert bot.pending_entry is None
    else:
        assert bot.pending_entry.saved
    assert bot.status == ("desktop_waiting_for_ticket" if fast_exit else "desktop_waiting_for_flat")
    if not fast_exit:
        assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    d.panel = filled(by_id, True)
    original = d._complete_order_panel
    restored = []

    def switched(*args):
        raise OrderPanelUnavailable("Select the Orders tab.")

    d._complete_order_panel = switched
    d._restore_order_panel = lambda doc, binding, live: restored.append(live())
    assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert restored == [True] and bot.status == "desktop_waiting_for_orders_panel"
    d._complete_order_panel = original
    assert await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert bot.mode == "desktop_continuous" and bot.pending_entry is None and bot._return_ticket is None
    assert bot._last_ticket_return["close_requested"] and bot._last_ticket_return["order_id"] == "101"
    assert bot._last_ticket_return["orders_verified_at"]
    assert d.events.count("dispatch") == d.events.count("dismiss") == 1
    [row] = bot.entry_review.page(1)["entries"]
    assert row["closed"] and row["exit_order_id"] == "103"


@pytest.mark.parametrize("fault", ["missing_stop", "rejected", "no_dispatch"])
async def test_no_dismissal_without_verified_protected_fill(tmp_path, fault):
    bot, d = await submit(tmp_path)
    idle(d)
    panel = filled(False)
    if fault == "missing_stop":
        panel = replace(panel, orders=panel.orders[::2])
    elif fault == "rejected":
        panel = replace(panel, positions=0, orders=(replace(panel.orders[0], status="Rejected"),))
    else:
        bot.pending_entry = replace(bot.pending_entry, dispatch_id=None)
    d.panel = panel
    await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert "dismiss" not in d.events
    if fault == "missing_stop":
        assert bot.status == "adaptive_protection"


@pytest.mark.parametrize("case", [
    "active", "decoy", "wrong_control", "multiple", "hidden", "different_symbol", "outside",
    "replaced", "no_identity", "menu", "other_chart", "cancel", "duplicate_root", "disabled",
])
def test_never_touch_a_manual_ticket_or_unrelated_close(case):
    d = desktop()
    d.trade.action()
    idle(d)
    if case == "active":
        d.submit.Name = "Sell 1 NQH2027 MARKET"
    elif case == "decoy":
        d.ticket.children.append(Node(1, "Buy 1 NQH2027 LIMIT"))
    elif case == "wrong_control":
        d.close.Name = "Close"
    elif case == "multiple":
        d.pane.children.append(Node(1, "Close button"))
    elif case == "hidden":
        d.close.IsOffscreen = True
    elif case == "different_symbol":
        d.header.Name = "MNQH2027"
    elif case == "outside":
        d.pane.children.remove(d.close)
        d.document.children.append(d.close)
    elif case == "replaced":
        d.ticket.GetRuntimeId = lambda: (4, 20)
    elif case == "no_identity":
        d.ticket.GetRuntimeId = lambda: ()
    elif case == "menu":
        d.hit = d.submit
    elif case == "other_chart":
        d.foreground = False
    elif case == "duplicate_root":
        d.document.children.append(Node(0, "Order ticket"))
    elif case == "disabled":
        d.close.IsEnabled = False
    handle = TicketHandle((7, 42))
    try:
        assert not finish_ticket(d, d.binding, handle, lambda: case != "cancel")
    except ValueError:
        assert case in {"other_chart", "menu"}
    assert not handle.close_requested and not d.events


async def test_delayed_idle_and_ambiguous_invoke_never_repeat_or_lose_exit(tmp_path):
    bot, d = await submit(tmp_path)
    d.panel = filled(False)
    assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert d.events[-1] == "dispatch"
    idle(d)

    def provider_error():
        d.events.append("attempt")
        raise OSError("provider lost the reply")

    d.close.action = provider_error
    d.panel = filled(False, True)
    for _ in range(3):
        assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert d.events.count("attempt") == 1 and bot.pending_entry is None
    assert bot.entry_review.page(1)["entries"][0]["closed"]
    d.document.children.remove(d.pane)
    assert await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert d.events.count("dispatch") == 1 and bot._return_ticket is None


async def test_four_nq_30_30_from_open_through_protection_ticket_close_and_resumption(tmp_path):
    d = desktop(True, 4)
    d.nq_fixed_30 = True
    d.header.Name = "NQH7"
    c = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", c, entry_review_path=tmp_path / "journal.db",
                            nq_fixed_30=True)
    bot = LeanDesk(settings, object(), d)
    bot.set_mode("desktop_continuous")
    bot.binding = d.binding
    now = datetime.now(UTC)
    tick = Tick(timestamp=now, last=27000, bid=26999.75, ask=27000, volume=1)
    bot.accept(TickBatch(contract=c, ticks=[tick]), Source.NINJATRADER, "test", now)
    await bot._click_desktop(d, d.binding, Signal(action="BUY", setup="other"), now, "test", None)
    await bot.dispatch_writer
    assert d.stop[2].Value == d.target[2].Value == "30"
    assert bot.pending_entry.ticket_handle.native_attempted
    idle(d)
    for closed in (False, True):
        panel = filled(True, closed)
        orders = tuple(replace(row, quantity="4", filled_quantity="4" if row.status == "Filled" else "")
                       for row in panel.orders)
        d.panel = replace(panel, orders=orders)
        assert await bot._ready_for_entry(d, d.binding, bot.epoch) == closed
        assert d.events.count("dispatch") == d.events.count("dismiss") == 1
    assert bot._last_ticket_return["order_id"] == "101" and bot._last_ticket_return["close_requested"]
    assert bot._last_draft_return is None and bot.mode == "desktop_continuous"
    [row] = bot.entry_review.page(1)["entries"]
    assert row["closed"] and row["quantity"] == 4 and row["gross_pnl_usd"] == 600
    assert row["execution_observation"]["risk_fill"]["planned_risk_usd"] == 632.40


@pytest.mark.parametrize("case", ["locked_exit", "fast", "manual", "unlinked", "stopped", "changed", "no_native"])
async def test_shifted_29_31_broker_pair_requires_verified_flat_and_idle_pane(tmp_path, case):
    d = desktop(True, 4)
    d.nq_fixed_30 = True
    d.header.Name = "NQH7"
    c = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", c, entry_review_path=tmp_path / "journal.db",
                            nq_fixed_30=True)
    bot = LeanDesk(settings, object(), d)
    bot.set_mode("desktop_continuous")
    bot.binding = d.binding
    now = datetime.now(UTC)
    d.buy.Name = "Buy 26,282.25"
    tick = Tick(timestamp=now, last=26282, bid=26281.50, ask=26282.25, volume=1)
    bot.accept(TickBatch(contract=c, ticks=[tick]), Source.NINJATRADER, "test", now)
    await bot._click_desktop(d, d.binding, Signal(action="BUY", setup="other"), now, "test", None)
    await bot.dispatch_writer
    if case == "no_native":
        bot.pending_entry.ticket_handle.native_attempted = False
    idle(d)
    parent, stop, target = filled(True).orders
    parent = replace(parent, quantity="4", filled_quantity="4", fill_price=26281.75,
                     stop_loss=26274.50, take_profit=26289.50)
    stop = replace(stop, quantity="4", stop_trigger=26274.50)
    target = replace(target, quantity="4", limit_price=26289.50)
    d.panel = replace(filled(True), orders=(parent, stop, target))
    if case != "fast":
        assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
        assert bot.desktop_detail == "price_mismatch" and bot.desktop_cancel.is_set()
        await bot.observe()
        assert "dismiss" not in d.events
    closed = replace(parent, stop_loss=None, take_profit=None)
    stop = replace(stop, status="Filled", filled_quantity="4", remaining_quantity="0", fill_price=26274.50)
    target = replace(target, status="Cancelled")
    d.panel = replace(d.panel, positions=0, orders=(closed, stop, target))
    if case == "manual":
        d.submit.Name = "Buy 4 NQH7 MARKET"
    if case == "unlinked":
        d.panel = replace(d.panel, orders=(closed, stop, replace(target, order_id="999")))
    if case == "changed":
        d._order_panel = lambda doc: replace(d.panel, positions=1)
    if case == "stopped":
        bot.set_mode("stopped")
    if case == "fast":
        assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    await bot.observe()
    await bot.observe()
    recovered = case in {"fast", "locked_exit"}
    assert d.events.count("dispatch") == 1 and bot.desktop_cancel.is_set() != recovered
    assert d.events.count("dismiss") == int(recovered)
    if not recovered and case != "stopped":
        assert bot.desktop_detail == "price_mismatch" and bot.status == "adaptive_protection"
    if recovered:
        assert bot.desktop_result is None and bot.mode == "desktop_continuous"
        assert bot._last_ticket_return["recovered_from"] == "price_mismatch"
        assert bot._last_ticket_return["order_id"] == "101"
        assert bot.pending_entry is None
        [row] = bot.entry_review.page(1)["entries"]
        assert row["closed"] and row["gross_pnl_usd"] == -580
