"""Replay the clipped single-row Orders viewport with synthetic UIA controls."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_separate_exits import separate
from test_shifted_exit import close, submit

from aht import fill_alignment


async def one_row(tmp_path, monkeypatch, *, sell=True, qty=4, method="button", fault="", prices=None):
    bot, desk = await submit(tmp_path, monkeypatch, by_id=True, qty=qty, sell=sell)
    old, entry, stop, target = desk.panel.orders
    fill, sl, tp = (27515.25, 27523., 27508.) if sell else (27515., 27507., 27522.)
    if prices:
        fill, sl, tp = prices
    desk.panel = replace(desk.panel, orders=(
        old, replace(entry, fill_price=fill, stop_loss=sl, take_profit=tp),
        replace(stop, stop_trigger=sl), replace(target, limit_price=tp)))
    bot.market.apply(bot.market.tick.model_copy(update={"last": fill, "bid": fill-.25, "ask": fill+.25}))
    separate(monkeypatch, bot, desk)
    table = desk._named(desk.document, "Orders")[0]
    _, stop_row, target_row = table.children
    stop_edit, target_edit = stop_row.children[1], target_row.children[1]
    shown = [target_edit]
    hit = desk._hit_control
    desk._hit_control = lambda button, x, y: (shown[0] is button if button in (stop_edit, target_edit)
                                              else hit(button, x, y))
    desk.auto.PatternId = SimpleNamespace(ScrollItemPattern=8, ScrollPattern=9)

    def reveal(button, waitTime):
        assert waitTime == 0
        desk.events.append("scroll stop" if button is stop_edit else "scroll target")
        if fault == "covered":
            return
        if fault in ("manual", "manual_draft") and button is target_edit:
            desk.panel = close(desk.panel, "Manual")
            desk.hit = desk.close
            if fault == "manual_draft":
                desk.submit.Name = "Buy 2 NQH7 MARKET"
        if fault == "replace":
            desk.panel = replace(desk.panel, orders=(*desk.panel.orders[:3], replace(target, order_id="900")))
        if fault == "input":
            monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 999)
        if fault == "switch":
            desk.foreground = False
        if fault == "redraw":
            stop_row.children[0].Name = "900"
        shown[0] = button
        button.IsOffscreen = False

    def hook(row, button):
        item = SimpleNamespace(ScrollIntoView=lambda waitTime: reveal(button, waitTime))
        if method == "button":
            button.GetPattern = lambda pid: item if pid == 8 else None
        elif method == "row":
            row.GetScrollItemPattern = lambda: item
        elif method == "id":
            row.children[0].GetScrollItemPattern = lambda: item
        elif method == "fallback":
            button.GetScrollItemPattern = lambda: SimpleNamespace(ScrollIntoView=lambda waitTime: True)
            row.GetScrollItemPattern = lambda: item
        elif method == "offscreen":
            button.IsOffscreen = True
            button.GetScrollItemPattern = lambda: item

    hook(stop_row, stop_edit)
    hook(target_row, target_edit)
    if fault == "disabled":
        stop_edit.IsEnabled = False
    if method == "grid":
        desk.auto.ScrollAmount = SimpleNamespace(NoAmount=2, SmallIncrement=4, SmallDecrement=1)
        stop_edit.BoundingRectangle = SimpleNamespace(left=10, right=20, top=85, bottom=115)
        target_edit.BoundingRectangle = SimpleNamespace(left=10, right=20, top=5, bottom=35)

        def scroll(horizontal, vertical, waitTime):
            assert horizontal == 2
            button = stop_edit if vertical == 4 else target_edit
            button.BoundingRectangle = SimpleNamespace(left=10, right=20, top=50, bottom=70)
            reveal(button, waitTime)

        table.GetScrollPattern = lambda: SimpleNamespace(VerticallyScrollable=True, Scroll=scroll)
    return bot, desk


@pytest.mark.parametrize("method", ["button", "row", "id", "offscreen", "fallback", "grid"])
@pytest.mark.parametrize("sell", [True, False])
@pytest.mark.parametrize("qty", [1, 4, 5])
async def test_both_clipped_edit_buttons_reached_once(tmp_path, monkeypatch, method, sell, qty):
    bot, desk = await one_row(tmp_path, monkeypatch, sell=sell, qty=qty, method=method)
    assert bot.state()["ticket_cleanup"]["orders_scroll_on_blocked_edit"]
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit.get("verified_working_reads") == 2, (audit, desk.events)
    assert audit["edit_scroll_requested"] and audit["target_scroll_requested"]
    assert [ev for ev in desk.events if ev.startswith(("scroll", "confirm"))] == [
        "scroll stop", "confirm Stop", "scroll target", "confirm Limit"]
    _, entry, sl, tp = desk.panel.orders
    step = -7.5 if sell else 7.5
    assert (sl.stop_trigger, tp.limit_price) == (entry.fill_price-step, entry.fill_price+step)
    desk.panel = close(desk.panel, "TP")
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["closed"] and trade["gross_pnl_usd"] == 150*qty
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert desk.events.count("dispatch") == desk.events.count("dismiss") == 1


@pytest.mark.parametrize("fault", ["covered", "disabled", "replace", "input", "switch", "redraw"])
async def test_scroll_never_authorizes_a_click(tmp_path, monkeypatch, fault):
    bot, desk = await one_row(tmp_path, monkeypatch, fault=fault)
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    assert not any(event.startswith(("open Stop", "open Limit", "confirm")) for event in desk.events)
    assert desk.events.count("scroll stop") == int(fault != "disabled")


async def test_manual_close_during_target_scroll(tmp_path, monkeypatch):
    bot, desk = await one_row(tmp_path, monkeypatch, fault="manual")
    await bot.observe()
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["exit_kind"] == "Manual" and trade["closed"] and trade["gross_pnl_usd"] is not None
    assert desk.events.count("confirm Stop") == 1 and "open Limit" not in desk.events
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert trade["execution_observation"]["manual_exit"]["ticket_return"]["close_requested"]


async def test_user_dismissal_after_market_exit_during_stop_only_change(tmp_path, monkeypatch):
    bot, desk = await one_row(tmp_path, monkeypatch, qty=2, fault="manual_draft")
    await bot.observe()
    await bot.observe()
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["exit_kind"] == "Manual" and trade["closed"]
    obs = trade["execution_observation"]
    assert obs["fill_alignment"]["stop_only_at_close"]
    assert "ticket_return" not in obs["manual_exit"] and "dismiss" not in desk.events
    assert bot.desktop_cancel.is_set()
    desk.pane.children = []
    await bot.observe()
    [after] = bot.entry_review.page(1)["entries"]
    assert after["exit_order_id"] == trade["exit_order_id"]
    assert after["gross_pnl_usd"] == trade["gross_pnl_usd"]
    assert after["execution_observation"]["manual_exit"]["ticket_return"]["close_requested"] is False
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert "dismiss" not in desk.events and desk.events.count("dispatch") == 1
