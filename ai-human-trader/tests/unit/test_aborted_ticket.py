"""Simulated pre-submit vetoes. No Windows UI or network access."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_filled_ticket import Node, desktop, filled
from test_tradingview_ticket import ID_ORDERS, fixed_guard

from aht import tradingview_ticket as tickets
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import BracketUnavailable, OrderPanelUnavailable


@pytest.fixture(autouse=True)
def no_user_input(monkeypatch):
    monkeypatch.setattr(tickets, "_input_stamp", lambda: 42)


def broker():
    d = desktop(True, 4)
    d.panel = ID_ORDERS
    d.header.Name = "NQH7"
    d.select_market()
    d.events.clear()
    d.auto.GetFocusedControl = lambda: d.document
    d.auto.GetForegroundWindow = lambda: d.binding.window
    d.auto.Keys = SimpleNamespace(VK_CONTROL=17, VK_SHIFT=16, VK_MENU=18, VK_LWIN=91, VK_RWIN=92, VK_ESCAPE=27)
    d.auto.IsKeyPressed = lambda key: False
    d.keys = []
    d.auto.SendKey = lambda key, waitTime: d.keys.append(key)
    return d


@pytest.mark.parametrize("case", ["slow_orders", "canvas", "chart", "other_image", "dialog", "timeout",
                                  "menu", "reopened", "switched", "other_focus", "position"])
def test_cleanup_after_long_grid_refresh(monkeypatch, case):
    d = broker()
    d.hit = d.close
    clock = [10.]
    monkeypatch.setattr(tickets, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    original = d.close.action
    chart = Node(16, "Chart #1")
    canvas = Node(15, "Chart for CME_MINI:NQH2027, 1 minute")
    chart.children = [canvas]
    d.auto.ControlType.ImageControl = 15
    d.auto.ControlType.GroupControl = 16
    d._chart = lambda *_: chart

    def close():
        original()

        def read(_):
            clock[0] += 3.1 if case == "timeout" else 1.1
            if case == "reopened":
                d.trade.action()
            if case == "switched":
                d.foreground = False
            return filled(True) if case == "position" else d.panel

        d._order_panel = read
        if case in ("canvas", "chart", "other_image"):
            focus = {"canvas": canvas, "chart": chart, "other_image": Node(15, canvas.Name)}[case]
            d.auto.GetFocusedControl = lambda: focus
        if case == "dialog":
            d.document.children.append(Node(1, "Confirm"))
        if case == "menu":
            d.auto.IsKeyPressed = lambda *_: True
        if case == "other_focus":
            seq = iter([d.document, d.quantity])
            d.auto.GetFocusedControl = lambda: next(seq)

    d.close.action = close
    guard = replace(fixed_guard(d, "SELL"), current=lambda: d.pane not in d.document.children,
                    cleanup_current=lambda: True)
    with pytest.raises(BracketUnavailable):
        d.click_when_flat(d.binding, "SELL", guard)
    assert d.events == ["dismiss"]
    assert d.keys == ([27] if case in ("canvas", "chart", "slow_orders") else [])
    assert guard.ticket.projection_status


@pytest.mark.parametrize("stage", ["opened", "editing", "price_gap", "dispatch", "veto", "covered"])
@pytest.mark.parametrize("scaled", [False, True])
async def test_aborted_draft_then_new_orders_read_then_ready(tmp_path, monkeypatch, stage, scaled):
    d = broker()
    d.nq_fixed_30 = scaled
    c = paper_contract("NQ", "2027-03")
    settings = LeanSettings("x" * 40, "http://127.0.0.1", c, entry_review_path=tmp_path / "journal.db",
                            nq_fixed_30=scaled)
    bot = LeanDesk(settings, object(), d)
    bot.set_mode("desktop_continuous")
    bot.binding = d.binding
    now = datetime.now(UTC)
    tick = Tick(timestamp=now, last=27000, bid=26999.75, ask=27000, volume=1)
    bot.accept(TickBatch(contract=c, ticks=[tick]), Source.NINJATRADER, "test", now)
    d.hit = d.close
    expired = False
    original_hit = d._hit_control
    hits = 0

    def hit(control, x, y):
        nonlocal hits, expired
        if control is d.submit:
            hits += 1
            if stage == "covered":
                return False
            expired = stage == "dispatch" or (stage == "veto" and hits == 2)
            return True
        return original_hit(control, x, y)

    def entry(*args):
        if expired or (stage == "opened" and d.pane in d.document.children) or (
            stage == "editing" and d.stop[2].Value == ("30" if scaled else "10")
        ):
            return "breakout_extension", None
        return None, None

    d._hit_control = hit
    monkeypatch.setattr(bot, "_entry_gate", entry)
    if stage == "price_gap":
        d.sell.Name = "Sell 26,999.25" if scaled else "Sell 26,999.50"
    await bot._click_desktop(d, d.binding, Signal(action="SELL", setup="other"), now, "test", None)
    assert d.events.count("dismiss") == 1 and "dispatch" not in d.events
    assert bot._return_ticket.draft_aborted and bot._return_ticket.close_requested
    assert d.keys == [27] and bot._return_ticket.projection_escape_sent
    assert not bot._return_ticket.native_attempted and bot._last_draft_return is None
    assert bot.pending_entry is None and not bot.unwritten_dispatches
    reason = {"price_gap": "risk_limit", "covered": "desktop_blocked"}.get(stage, "breakout_extension")
    assert bot.last_execution_skip["reason"] == reason
    if stage == "price_gap" and scaled:
        assert bot.last_ticket_skip["quote_gap_ticks"] == 2
        assert bot.last_ticket_skip["stress_risk_usd"] == 672.40
        assert bot.last_ticket_skip["limit_usd"] == 652.40
    if stage == "opened":
        assert d.submit.Name.startswith("Buy") and d.events == ["dismiss"]
    if stage == "veto":
        assert hits == 2
    original = d._complete_order_panel

    def unavailable(*args):
        raise OrderPanelUnavailable("Orders not visible")

    d._complete_order_panel = unavailable
    d._restore_order_panel = lambda *args: None
    assert not await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert bot._last_draft_return is None
    d._complete_order_panel = original
    assert await bot._ready_for_entry(d, d.binding, bot.epoch)
    assert bot._last_draft_return["orders_verified_at"] and bot._last_draft_return["close_requested"]
    assert bot._last_draft_return["projection_escape_sent"] and d.keys == [27]
    assert bot._return_ticket is None and bot._last_ticket_return is None
    assert bot.mode == "desktop_continuous" and d.events.count("dismiss") == 1


@pytest.mark.parametrize("case", [
    "manual", "user_input", "unknown_input", "replaced", "no_identity", "position", "new_row",
    "edited", "changed_label", "other_chart", "stopped", "wrong_quantity", "wrong_contract",
    "covered", "ambiguous_invoke", "no_permission", "changed_during_preflight", "later_input",
])
def test_uncertainty_prevents_cleanup_and_does_not_leave_permission_to_retry(monkeypatch, case):
    d = broker()
    d.hit = d.close
    if case == "manual":
        d.trade.action()
    if case == "unknown_input":
        monkeypatch.setattr(tickets, "_input_stamp", lambda: None)
    if case == "no_identity":
        d.ticket.GetRuntimeId = lambda: ()

    def expire():
        if case == "manual" or d.pane not in d.document.children:
            return True
        if case == "user_input":
            monkeypatch.setattr(tickets, "_input_stamp", lambda: 43)
        if case == "replaced":
            d.ticket.GetRuntimeId = lambda: (1, 7)
        if case == "position":
            d.panel = filled(True)
        if case == "new_row":
            d.panel = filled(True, True)
        if case == "other_chart":
            d.foreground = False
        if case == "wrong_quantity":
            d.quantity.Value = "1"
        if case == "wrong_contract":
            d.submit.Name = "Buy 4 NQZ7 MARKET"
        if case == "covered":
            d.hit = d.submit
        return False

    def reread(*args):
        if case == "edited":
            d.stop[2].Value = "42"
        if case == "changed_label":
            d.select_sell()
        if case == "later_input":
            monkeypatch.setattr(tickets, "_input_stamp", lambda: 45)
        return d.panel

    def ambiguous():
        d.events.append("attempt")
        raise OSError("no reply")

    d._order_panel = reread
    if case == "ambiguous_invoke":
        d.close.action = ambiguous
    if case == "changed_during_preflight":
        lookup = d._named

        def lookup_with_manual_open(node, *names):
            if names == ("Trade",):
                d.trade.action()
            return lookup(node, *names)

        d._named = lookup_with_manual_open
    allowed = None if case == "no_permission" else lambda: case != "stopped"
    g = replace(fixed_guard(d, "SELL"), current=expire, cleanup_current=allowed)
    with pytest.raises(BracketUnavailable) as exc:
        d.click_when_flat(d.binding, "SELL", g)
    assert exc.value.issue == ("draft_open" if case in {"manual", "changed_during_preflight"} else "expired")
    assert "dispatch" not in d.events and "dismiss" not in d.events
    assert d.pane in d.document.children
    if g.ticket.draft_aborted:
        d.foreground = True
        d.hit = d.close
        d.submit.Name = "Start creating order"
        assert not tickets.finish_ticket(d, d.binding, g.ticket, lambda: True)
    assert d.events.count("attempt") == int(case == "ambiguous_invoke")
    assert "dismiss" not in d.events and not d.keys


def test_exception_after_native_attempt_is_never_handled_as_a_draft():
    d = broker()
    g = replace(fixed_guard(d, "SELL"), current=lambda: True, cleanup_current=lambda: True)

    def uncertain(*args, **kwargs):
        d.events.append("attempt")
        raise OSError("lost native click result")

    d.auto.Click = uncertain
    with pytest.raises(OSError):
        d.click_when_flat(d.binding, "SELL", g)
    d.hit = d.close
    tickets.discard_draft(d, d.binding, g, d.panel)
    assert g.ticket.native_attempted and not g.ticket.draft_aborted
    assert d.events.count("attempt") == 1 and "dismiss" not in d.events and not d.keys


@pytest.mark.parametrize("change", [
    "foreground", "keyboard", "edit", "pending", "another_ticket", "manual_input", "user_stop",
    "unknown_input", "uncertain_close", "unavailable", "another_document", "interrupted",
])
def test_escape_never_leaks_to_a_new_control_or_a_later_poll(monkeypatch, change):
    d = broker()
    d.hit = d.close
    original = d.close.action
    live = True

    def close():
        nonlocal live
        original()
        if change == "foreground":
            d.auto.GetForegroundWindow = lambda: 12
        if change == "keyboard":
            d.auto.IsKeyPressed = lambda key: key == 17
        if change == "edit":
            d.auto.GetFocusedControl = lambda: d.quantity
        if change == "pending":
            d.panel = filled(True)
        if change == "another_ticket":
            d.ticket.GetRuntimeId = lambda: (7, 43)
            d.trade.action()
        if change == "manual_input":
            monkeypatch.setattr(tickets, "_input_stamp", lambda: 57)
        if change == "user_stop":
            live = False
        if change == "unknown_input":
            monkeypatch.setattr(tickets, "_input_stamp", lambda: None)
        if change == "uncertain_close":
            raise OSError("lost response")
        if change == "unavailable":
            d.auto.GetFocusedControl = lambda: None
        if change == "another_document":
            d._document = lambda *args: d.pane
        if change == "interrupted":
            d.foreground = False

    d.close.action = close
    g = replace(fixed_guard(d, "SELL"), current=lambda: d.pane not in d.document.children,
                cleanup_current=lambda: live)
    with pytest.raises(BracketUnavailable) as error:
        d.click_when_flat(d.binding, "SELL", g)
    assert error.value.issue == "expired" and g.ticket.close_requested
    assert d.events == ["dismiss"] and not d.keys and not g.ticket.projection_escape_sent
    live, d.foreground = True, True
    tickets.discard_draft(d, d.binding, g, ID_ORDERS)
    assert not d.keys
