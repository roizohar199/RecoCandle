"""Simulated provider and editor only. No UIA backend, market connection or real order."""

from dataclasses import replace

import pytest
from test_filled_ticket import Node
from test_shifted_exit import close, submit

from aht import desktop_risk, fill_alignment
from aht.contracts import paper_contract
from aht.tradingview_desktop import OrderRow

NQ = paper_contract("NQ", "2027-03")


@pytest.mark.parametrize("side,fill,stop,target,sl,tp", [
    ("BUY", 27381.25, 27374, 27389, 27373.75, 27388.75),
    ("SELL", 27327, 27334.75, 27319.75, 27334.50, 27319.50),
])
@pytest.mark.parametrize("qty", ["1", "2", "3", "4"])
def test_observed_december_fills_even_when_quote_matches(side, fill, stop, target, sl, tp, qty):
    plan = desktop_risk.plan(NQ, qty, None, nq_fixed_30=True)
    plan.update(reference_price=(stop + target) / 2, ticket_reference_price=(stop + target) / 2)
    order = OrderRow("NQH2027", side, "Market", qty, "Filled", "1", "t", fill, target, stop)
    result = desktop_risk.measure(NQ, side, order, plan, nq_fixed_30=True)
    assert result["issue"] == "price_mismatch"
    assert (result["expected_stop_price"], result["expected_target_price"]) == (sl, tp)
    result = desktop_risk.measure(NQ, side, replace(order, stop_loss=sl, take_profit=tp), plan, nq_fixed_30=True)
    assert result["issue"] is None and result["stop_ticks"] == result["target_ticks"] == 30
    mixed = replace(order, fill_price=fill + .125)
    assert desktop_risk.measure(NQ, side, mixed, plan, nq_fixed_30=True)["issue"] == "unverified_order"


def recenter(panel):
    old, entry, sl, tp = panel.orders
    step = 7.5 if entry.side == "Buy" else -7.5
    new = replace(entry, stop_loss=entry.fill_price - step, take_profit=entry.fill_price + step)
    return replace(panel, orders=(old, new, replace(sl, stop_trigger=new.stop_loss),
                                  replace(tp, limit_price=new.take_profit)))


def simulate_editor(monkeypatch, bot, d):
    monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 441)
    bot.pending_entry.ticket_handle.input_stamp = 441
    d.auto.ControlType.DataItemControl = 12
    table = Node(10, "Orders")
    header, row = Node(12, "header"), Node(12, "Working")
    edit = Node(1, "Modify Order…")
    header.GetChildren = lambda: [Node(0, "id", "id")]
    row.children = [Node(0, "102"), edit]
    row.GetChildren = lambda: row.children
    table.GetChildren = lambda: [header, row]
    table.children = [header, row]
    row.children[0].GetParentControl = lambda: row
    row.GetParentControl = lambda: table
    d.document.children.append(table)
    d.hit = edit
    editor = Node(0, "Position ticket")
    editor.GetRuntimeId = lambda: (70, 24)
    confirm = Node(1, "Modify position")
    qty = int(d.binding.quantity)
    side = "Long" if d.panel.orders[1].side == "Buy" else "Short"
    target, stop = d.leg("Take profit ticks", "26"), d.leg("Stop loss ticks", "34")
    for leg in (stop, target):
        leg[0].ToggleState = 1
        leg[2].IsReadOnly = False
    labels = [d.binding.symbol, side, "Units", str(qty), "Entry price", "26,854.25",
              "Tick value", f"{qty * 5}.00", "USD"]
    editor.children = [*(Node(6, text) for text in labels), Node(1, "Exits"), *target, *stop, confirm]

    def open_form():
        d.events.append("open position")
        d.document.children.append(editor)
        d.hit = confirm

    def modify():
        assert stop[2].Value == target[2].Value == "30"
        d.events.append("amend")
        d.panel = recenter(d.panel)
        d.document.children.remove(editor)
        d.hit = d.close

    edit.action, confirm.action = open_form, modify
    return editor, confirm, row, stop, target


@pytest.mark.parametrize("qty", [1, 2, 3, 4])
@pytest.mark.parametrize("sell", [True, False])
async def test_one_pair_change_then_verify_orders_and_resume(tmp_path, monkeypatch, qty, sell):
    bot, d = await submit(tmp_path, monkeypatch, qty=qty, sell=sell)
    simulate_editor(monkeypatch, bot, d)
    await bot.observe()
    evidence = bot.pending_entry.execution_observation
    audit = evidence["fill_alignment"]
    assert audit["status"] == "verified" and audit["verified_working_reads"] == 2
    assert audit["method"] == "paired_editor" and audit["actual_stop_price"] != audit["stop_price"]
    check = evidence["risk_fill"]
    assert check["stop_ticks"] == check["target_ticks"] == 30 and not check["issue"]
    assert check["stop_order_id"] == "102" and check["target_order_id"] == "103"
    assert bot.state()["fill_anchored_nq"] and bot.state()["fill_alignment"] == audit
    assert not bot.desktop_cancel.is_set() and bot.status == "desktop_waiting_for_flat"
    d.panel = close(d.panel, "TP")
    await bot.observe()
    assert bot.pending_entry is None and bot.state()["fill_alignment"] is None
    assert d.events.count("amend") == d.events.count("dispatch") == 1
    [row] = bot.entry_review.page(1)["entries"]
    assert row["closed"] and row["gross_pnl_usd"] == qty * 150
    assert row["execution_observation"]["fill_alignment"] == audit


@pytest.mark.parametrize("by_id", [True, False])
async def test_provider_recenters_both_exits_before_any_action(tmp_path, monkeypatch, by_id):
    bot, d = await submit(tmp_path, monkeypatch, by_id=by_id)
    initial = d.panel
    d.panel = recenter(initial)
    reads = iter([initial, d.panel, d.panel])
    d.order_panel = lambda *_: next(reads)
    await bot.observe()
    assert bot.state()["fill_alignment"]["method"] == "provider_refresh"
    assert not bot.desktop_cancel.is_set() and d.events.count("dispatch") == 1


@pytest.mark.parametrize("failure", [
    "stamp", "symbol", "side", "quantity", "avg", "new_id", "price_units", "wrong_amount", "inactive",
    "wrong_control", "manual_change", "stale", "late", "wrong_chart", "missing_readback",
    "partial_readback", "exception", "moving_price", "duplicate_editor", "late_cancel",
])
async def test_no_blind_amendment_or_second_attempt(tmp_path, monkeypatch, failure):
    bot, d = await submit(tmp_path, monkeypatch)
    editor, confirm, row, stop, target = simulate_editor(monkeypatch, bot, d)
    if failure in {"symbol", "side", "quantity", "avg"}:
        editor.children[{"symbol": 0, "side": 1, "quantity": 3, "avg": 5}[failure]].Name = "unexpected"
    elif failure == "new_id":
        row.children[0].Name = "105"
    elif failure == "stamp":
        bot.pending_entry.ticket_handle.input_stamp = 4
    elif failure == "wrong_chart":
        d.binding = replace(d.binding, preset="different")
    elif failure == "price_units":
        stop[1].Name = "Stop loss price"
    elif failure == "wrong_amount":
        target[4].Name = "20.00 USD"
    elif failure == "inactive":
        target[0].ToggleState = 0
    elif failure == "wrong_control":
        confirm.Name = "Buy 4 NQH2027 MARKET"
    elif failure == "duplicate_editor":
        d.document.children.append(editor)
    elif failure == "stale":
        bot.fresh = lambda: False
    elif failure == "late":
        bot.pending_entry = replace(bot.pending_entry, dispatched_at=bot.pending_entry.dispatched_at - 5)
    elif failure in {"manual_change", "moving_price", "late_cancel"}:
        original = target[2].action

        def change():
            original()
            if failure == "manual_change":
                monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 548)
            elif failure == "moving_price":
                bot.market.book = bot.market.book.model_copy(update={"bid": 26840})
            else:
                bot.desktop_cancel.set()

        target[2].action = change
    else:
        def unreliable():
            d.events.append("amend")
            if failure == "exception":
                raise TimeoutError()
            if failure == "partial_readback":
                old, entry, sl, tp = d.panel.orders
                d.panel = replace(d.panel, orders=(old, entry, replace(sl, stop_trigger=26846.75), tp))

        confirm.action = unreliable
    await bot.observe()
    assert bot.desktop_cancel.is_set() and d.events.count("dispatch") == 1
    assert d.events.count("amend") == int(failure in {"missing_readback", "partial_readback", "exception"})
    if failure != "late_cancel":
        await bot.observe()
        assert bot.state()["fill_alignment"]["status"] != "verified"
        assert d.events.count("open position") <= 1 and d.events.count("amend") <= 1


@pytest.mark.parametrize("kind", ["SL", "TP", "Manual"])
async def test_delayed_exact_update_at_close_cannot_undo_a_lock_with_open_editor(tmp_path, monkeypatch, kind):
    bot, d = await submit(tmp_path, monkeypatch)
    editor, confirm, *_ = simulate_editor(monkeypatch, bot, d)
    confirm.action = lambda: d.events.append("amend")
    await bot.observe()
    assert bot.desktop_cancel.is_set() and d.events.count("amend") == 1
    d.panel = close(recenter(d.panel), kind)
    await bot.observe()
    assert bot.desktop_cancel.is_set() and bot.pending_entry.shifted_closed
    [row] = bot.entry_review.page(1)["entries"]
    assert row["closed"] and row["execution_observation"]["fill_alignment"]["exact_at_close"]
    assert row["execution_observation"]["fill_alignment"]["status"] == "closed"
    d.document.children.remove(editor)
    d.hit = d.close
    await bot.observe()
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert d.events.count("amend") == d.events.count("dispatch") == 1
