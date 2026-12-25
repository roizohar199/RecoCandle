"""Offline broker ID grid and one-price editors. Never send an actual order."""
from dataclasses import replace

import pytest
from test_fill_alignment import recenter, simulate_editor
from test_filled_ticket import Node
from test_shifted_exit import close, submit

from aht import fill_alignment, tradingview_ticket


def separate(monkeypatch, bot, d, fault=""):
    _, _, row, *_ = simulate_editor(monkeypatch, bot, d)
    table = row.GetParentControl()
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 441)
    d.pane.Name = "Trading panel"
    d.pane.GetRuntimeId = lambda: (200, 20)
    old = d.pane.children
    expected = recenter(d.panel)
    tp_edit = Node(1, "Modify Order…")
    tp_row = Node(12, "Working")
    tp_row.children = [Node(0, "103"), tp_edit]
    tp_row.GetChildren = lambda: tp_row.children
    tp_row.GetParentControl = lambda: table
    tp_row.children[0].GetParentControl = lambda: tp_row
    table.children.append(tp_row)
    entry = d.panel.orders[1]

    def show(which):
        leg = d.panel.orders[which]
        label = "Stop" if which == 2 else "Limit"
        d.events.append("open " + label)
        price = leg.stop_trigger if which == 2 else leg.limit_price
        title = Node(6, f"{leg.side} {label} {leg.quantity} @ {price:,.2f}")
        editor = Node(0, "Order ticket")
        editor.GetRuntimeId = lambda: (200, which)
        field = Node(2, "", value=f"{price:.2f}")
        quantity = Node(2, "Units", "quantity-field", leg.quantity)
        confirm = Node(1, "Confirm")
        confirm.IsEnabled = False
        tick = Node(6, f"{int(leg.quantity)*5:.2f}")
        editor.children = [Node(6, "Price"), field, Node(6, "Units"), quantity,
                           Node(6, "Tick value"), tick, Node(6, "USD"), confirm, Node(1, "Discard")]
        d.pane.children = [d.header, d.close, title, editor]
        d.hit = confirm
        if fault == "wrong_quantity":
            quantity.Value = "9"
        if fault == "wrong_price":
            field.Value = "1.00"
        if fault == "wrong_tick":
            tick.Name = "10.00"
        if fault == "symbol":
            d.header.Name = "MNQH7"
        if fault == "wrong_side":
            title.Name = "Buy Stop 4 @ 26,845.75"
        if fault == "wrong_target" and which == 3:
            title.Name = "Sell Stop 4 @ 26,860.75"
        if fault == "enabled":
            confirm.IsEnabled = True
        if fault == "duplicate":
            editor.children.append(Node(1, "Confirm"))
        if fault == "other_pane":
            d.pane.GetRuntimeId = lambda: (333, 1)

        def edited():
            d.events.append("edit " + label)
            assert field.Value == f"{(expected.orders[1].stop_loss if which == 2 else expected.orders[1].take_profit):.2f}"
            confirm.IsEnabled = True
            if fault == "input":
                monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 442)
            if fault == "price_reverted":
                field.Value = f"{price:.2f}"
            if fault == "closed_during_edit":
                d.panel = close(d.panel, "Manual")
                d.pane.children = old
                d.hit = d.close

        def apply():
            d.events.append("confirm " + label)
            rows = list(d.panel.orders)
            rows[which] = expected.orders[which]
            if fault == "replace_id":
                rows[which] = replace(rows[which], order_id="other")
            if fault != "stale_parent":
                rows[1] = replace(entry, stop_loss=rows[2].stop_trigger, take_profit=rows[3].limit_price)
            if fault != "no_readback":
                d.panel = replace(d.panel, orders=tuple(rows))
            d.pane.children = old
            d.hit = tp_edit if which == 2 else d.close
            if fault == "input_after_stop":
                monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 442)
            if fault in {"Manual", "SL", "TP"}:
                d.panel = close(d.panel, fault)
                d.hit = d.close
                if fault == "Manual":
                    monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 449)
                    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 449)
            if fault == "ambiguous":
                raise OSError("lost response")

        field.action, confirm.action = edited, apply

    row.children[1].action = lambda: show(2)
    tp_edit.action = lambda: show(3)


@pytest.mark.parametrize("qty", [1, 2, 3, 4])
@pytest.mark.parametrize("sell", [False, True])
@pytest.mark.parametrize("case", ["", "stale_parent"])
async def test_independent_exit_editors(tmp_path, monkeypatch, qty, sell, case):
    bot, d = await submit(tmp_path, monkeypatch, by_id=True, qty=qty, sell=sell)
    separate(monkeypatch, bot, d, case)
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit.get("method") == "separate_editors", (audit, d.events)
    assert audit["stop_verified"] and audit["verified_working_reads"] == 2
    assert d.events.count("confirm Stop") == d.events.count("confirm Limit") == 1
    assert d.events.index("confirm Stop") < d.events.index("open Limit")
    await bot.observe()
    assert not bot.desktop_cancel.is_set()
    d.panel = close(d.panel, "Manual" if qty % 2 == 0 else "TP")
    await bot.observe()
    [t] = bot.entry_review.page(1)["entries"]
    assert t["closed"] and (t["exit_kind"] == "Manual") == (qty % 2 == 0)
    assert t["gross_pnl_usd"] == (150 * qty if qty % 2 else (5 if sell else -5) * qty)
    assert abs(t["entry_fill_price"] - t["stop_price"]) == abs(t["entry_fill_price"] - t["target_price"]) == 7.5
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert d.events.count("dispatch") == d.events.count("dismiss") == 1


async def test_observed_four_contract_long(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, by_id=True)
    cleanup = bot.state()["ticket_cleanup"]
    assert cleanup["separate_exit_editors"] and cleanup["projection_timeout_ms"] == 3000
    old, entry, sl, tp = d.panel.orders
    entry = replace(entry, fill_price=27597., take_profit=27604., stop_loss=27589.)
    d.panel = replace(d.panel, orders=(old, entry, replace(sl, stop_trigger=27589.),
                                       replace(tp, limit_price=27604.)))
    bot.market.apply(bot.market.tick.model_copy(update={"last": 27597., "bid": 27596.5, "ask": 27597.5}))
    separate(monkeypatch, bot, d)
    await bot.observe()
    assert d.panel.orders[2].stop_trigger == 27589.50
    assert d.panel.orders[3].limit_price == 27604.50
    assert bot.state()["fill_alignment"]["verified_working_reads"] == 2
    d.panel = close(d.panel, "Manual")
    *rest, out = d.panel.orders
    d.panel = replace(d.panel, orders=(*rest, replace(out, fill_price=27599.25)))
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["closed"] and trade["exit_kind"] == "Manual" and trade["gross_pnl_usd"] == 180.
    assert not bot.desktop_cancel.is_set() and bot.pending_entry is None
    assert d.events.count("dispatch") == d.events.count("dismiss") == 1


@pytest.mark.parametrize("case", ["closed_during_edit", "Manual", "SL", "TP"])
async def test_close_preempts_next_edit(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, by_id=True)
    separate(monkeypatch, bot, d, case)
    await bot.observe()
    await bot.observe()
    [t] = bot.entry_review.page(1)["entries"]
    assert t["closed"] and t["gross_pnl_usd"] is not None
    assert ("confirm Stop" in d.events) == (case != "closed_during_edit")
    assert "open Limit" not in d.events and "confirm Limit" not in d.events
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert d.events.count("dispatch") == 1


@pytest.mark.parametrize("case", ["wrong_quantity", "wrong_price", "wrong_tick", "wrong_side", "enabled",
                                  "duplicate", "other_pane", "input", "price_reverted", "symbol",
                                  "wrong_target", "replace_id", "ambiguous", "no_readback", "input_after_stop"])
async def test_unsafe_editor_never_retried(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, by_id=True)
    separate(monkeypatch, bot, d, case)
    for _ in range(2):
        await bot.observe()
    assert bot.desktop_cancel.is_set() and bot.pending_entry is not None
    assert d.events.count("confirm Stop") == int(case in {
        "wrong_target", "replace_id", "ambiguous", "no_readback", "input_after_stop"})
    assert "confirm Limit" not in d.events and d.events.count("dispatch") == 1
