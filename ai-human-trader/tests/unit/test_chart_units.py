"""TradingView layout/Units conflicts. No browser, live trades or native actions."""

from dataclasses import replace
from itertools import permutations

import pytest
from test_nq_fixed_30 import full_symbol_position_ticket
from test_tradingview_ticket import EMPTY_ORDERS, Node

from aht.tradingview_desktop import BracketUnavailable


def stale_ticket(monkeypatch, wanted=1, old=4, side="BUY"):
    desk, guard = full_symbol_position_ticket(wanted, side, EMPTY_ORDERS)
    desk.stamp = 133
    monkeypatch.setattr("aht.tradingview_ticket._input_stamp", lambda: desk.stamp)
    desk.ticket.GetRuntimeId = lambda: [40, 30, 7]
    desk.market.IsSelected = True
    desk.quantity.Value = str(old)
    desk.submit.Name = f"Buy {old} NQH2027 MARKET"
    desk.tick.Name = f"{old*5}.00"

    def change():
        desk.events.append("units")
        desk.submit.Name = f"Buy {desk.quantity.Value} NQH2027 MARKET"
        desk.tick.Name = f"{int(desk.quantity.Value)*5}.00"

    desk.quantity.action = change
    return desk, replace(guard, cleanup_current=lambda: False)


@pytest.mark.parametrize("wanted,old", list(permutations(range(1, 6), 2)))
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_only_new_owned_draft_can_be_aligned(monkeypatch, wanted, old, side):
    desk, guard = stale_ticket(monkeypatch, wanted, old, side)
    assert desk.click_when_flat(desk.binding, side, guard) == EMPTY_ORDERS
    assert desk.quantity.Value == desk.binding.quantity == str(wanted)
    assert desk.submit.Name == f"{side.title()} {wanted} NQH2027 MARKET"
    assert guard.risk_plan["quantity"] == wanted
    assert guard.risk_plan["planned_risk_usd"] == round(158.1 * wanted, 2)
    assert not guard.ticket.quantity_conflict
    assert desk.events.count("units") == desk.events.count("dispatch") == 1
    for leg in (desk.stop, desk.target):
        assert leg[2].Value == "30" and leg[4].Name == f"{150*wanted}.00 USD"


@pytest.mark.parametrize("change", [
    "manual", "input", "chart", "symbol", "preset", "duplicate", "label", "currency", "readonly",
    "disabled", "old_size", "unknown_stamp", "missing_id", "replaced", "changed_orders", "second_submit",
])
def test_ambiguous_draft_is_never_edited(monkeypatch, change):
    desk, guard = stale_ticket(monkeypatch)
    if change == "manual":
        desk.document.children.append(desk.ticket)
    if change == "unknown_stamp":
        desk.stamp = None
    if change == "missing_id":
        desk.ticket.GetRuntimeId = lambda: []

    def open_stale_draft():
        desk.open_ticket()
        if change == "input":
            desk.stamp += 1
        if change == "chart":
            desk.binding = replace(desk.binding, quantity="4")
            desk.stamp += 1
        if change == "preset":
            desk.binding = replace(desk.binding, preset="different")
        if change == "label":
            desk.submit.Name = "Buy 3 NQH2027 MARKET"
        if change == "symbol":
            desk.submit.Name = "Buy 4 NQZ2026 MARKET"
        if change == "currency":
            desk.quantity.Name = "USD"
        if change == "readonly":
            desk.quantity.IsReadOnly = True
        if change == "disabled":
            desk.quantity.IsEnabled = False
        if change == "duplicate":
            desk.ticket.children.append(Node(2, "Units", "quantity-field", "4"))
        if change == "second_submit":
            desk.ticket.children.append(Node(1, "Sell 4 NQH2027 MARKET"))
        if change == "old_size":
            desk.quantity.Value = "6"
        if change == "replaced":
            desk.on_recheck = lambda: setattr(desk.ticket, "GetRuntimeId", lambda: [111])
        if change == "changed_orders":
            desk.on_recheck = lambda: setattr(desk, "panel", replace(EMPTY_ORDERS, empty_placeholder=False))

    desk.trade.action = open_stale_draft
    with pytest.raises(BracketUnavailable):
        desk.click_when_flat(desk.binding, "BUY", guard)
    assert "units" not in desk.events and "dispatch" not in desk.events


@pytest.mark.parametrize("change", ["chart", "switched", "tick", "quote", "late_input", "late_chart",
                                    "input_at_capture", "replaced_at_capture"])
def test_after_one_write_no_retry_or_submit_on_conflict(monkeypatch, change):
    desk, guard = stale_ticket(monkeypatch)
    original = desk.quantity.action

    def flip():
        desk.binding = replace(desk.binding, quantity="3")

    def write():
        original()
        if change == "chart":
            flip()
        if change == "switched":
            desk.quantity.Value = "2"
        if change == "tick":
            desk.tick.Name = "20.00"
        if change == "quote":
            desk.buy.Name = "Buy 26,780.00"
        if change == "late_input":
            desk.stamp += 1

    if change == "late_chart":
        guard = replace(guard, before_dispatch=flip)
    if change == "input_at_capture":
        guard = replace(guard, before_dispatch=lambda: setattr(desk, "stamp", desk.stamp + 1))
    if change == "replaced_at_capture":
        guard = replace(guard, before_dispatch=lambda: setattr(desk.ticket, "GetRuntimeId", lambda: [12]))
    desk.quantity.action = write
    with pytest.raises(BracketUnavailable):
        desk.click_when_flat(desk.binding, "BUY", guard)
    assert desk.events.count("units") == 1 and "dispatch" not in desk.events
    assert not guard.ticket.native_attempted


@pytest.mark.parametrize("qty", [1, 2, 3, 4, 5])
def test_chart_only_change_after_capture_prevents_click(qty):
    desk, guard = full_symbol_position_ticket(qty, "BUY", EMPTY_ORDERS)

    def switch_size():
        desk.binding = replace(desk.binding, quantity="1" if qty == 4 else "4")

    guard = replace(guard, before_dispatch=switch_size, on_veto=lambda: desk.events.append("veto"))
    with pytest.raises(BracketUnavailable) as caught:
        desk.click_when_flat(desk.binding, "BUY", guard)
    assert caught.value.issue == "quantity"
    assert desk.events.count("veto") == 1 and "dispatch" not in desk.events
    assert "quantity edit" not in desk.events


@pytest.mark.parametrize("wanted,old", list(permutations(range(1, 6), 2)))
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_ticket_echo_is_repaired_without_adopting_the_default(monkeypatch, wanted, old, side):
    desk, guard = stale_ticket(monkeypatch, wanted, old, side)
    selected = desk.binding
    update = desk.quantity.action

    def mirror():
        desk.open_ticket()
        desk.binding = replace(selected, quantity=str(old))

    def restore():
        update()
        desk.binding = replace(selected, quantity=desk.quantity.Value)

    desk.trade.action, desk.quantity.action = mirror, restore
    assert desk.click_when_flat(selected, side, guard) == EMPTY_ORDERS
    assert desk.binding == selected and desk.quantity.Value == str(wanted)
    assert guard.risk_plan["quantity"] == wanted and guard.risk_plan["draft_default_quantity"] == old
    assert desk.events.count("units") == desk.events.count("dispatch") == 1
    assert desk.target[2].Value == desk.stop[2].Value == "30"


@pytest.mark.parametrize("case", ["third_size", "manual", "preset", "not_restored", "before_open"])
def test_reject_unproven_chart_echo(monkeypatch, case):
    desk, guard = stale_ticket(monkeypatch, 2, 4)
    selected = desk.binding

    def mirror():
        desk.open_ticket()
        desk.binding = replace(selected, quantity="3" if case == "third_size" else "4")
        if case == "manual":
            desk.stamp += 1
        if case == "preset":
            desk.binding = replace(desk.binding, preset="other")

    if case == "before_open":
        desk.binding = replace(selected, quantity="4")
    desk.trade.action = mirror
    with pytest.raises(BracketUnavailable):
        desk.click_when_flat(selected, "BUY", guard)
    assert "dispatch" not in desk.events and not guard.ticket.native_attempted
    assert desk.events.count("units") == int(case == "not_restored")
    if case == "before_open":
        assert "open" not in desk.events and not guard.ticket.quantity_conflict
