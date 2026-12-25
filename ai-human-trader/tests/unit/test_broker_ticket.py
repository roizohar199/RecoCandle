"""A short broker symbol, two dollar displays and no live UI controls."""

from dataclasses import replace

import pytest
from test_tradingview_ticket import EMPTY_ORDERS, ID_ORDERS, FakeDesk, Node, fixed_guard

from aht.tradingview_desktop import BracketUnavailable, OrderPanel
from aht.tradingview_ticket import inspect_draft


def broker_desk(qty=2, panel=EMPTY_ORDERS):
    desk = FakeDesk(qty)
    desk.panel = panel
    desk.submit.Name = f"Buy {qty} NQH7 LIMIT"
    desk.tick.Name = f"{5 * qty}.00"
    desk.ticket.children.insert(desk.ticket.children.index(desk.tick) + 1, Node(6, "USD"))
    for leg in (desk.stop, desk.target):
        field, cost = leg[2], leg[4]
        cost.Name = f"{int(field.Value) * 5 * qty}.00 $"

        def change(field=field, cost=cost):
            desk.events.append("write " + field.Value)
            cost.Name = f"{int(field.Value) * 5 * qty}.00 $"

        field.action = change
    return desk


@pytest.mark.parametrize("panel", [EMPTY_ORDERS, ID_ORDERS])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("qty,sl", [(1, 30), (2, 23), (3, 15), (4, 10)])
def test_abbreviated_broker_scales_each_tick_once(panel, side, qty, sl):
    d = broker_desk(qty, panel)
    assert d.click_when_flat(d.binding, side, fixed_guard(d, side)) == panel
    assert d.events.count("dispatch") == 1
    assert d.events[-2:] == ["observation", "dispatch"]
    assert "quantity edit" not in d.events
    assert " ".join(d.submit.Name.split()) == f"{side.capitalize()} {qty} NQH7 MARKET"
    assert (d.stop[2].Value, d.stop[4].Name) == (str(sl), f"{5 * qty * sl}.00 $")
    assert (d.target[2].Value, d.target[4].Name) == ("30", f"{150 * qty}.00 $")
    d.events.clear()
    assert inspect_draft(d, d.binding)["verified"]
    assert d.events == []


@pytest.mark.parametrize("bad", ["NQH8", "MNQH7", "NQZ7", "NQH27", "NQ1!", "NQH2017", "ESM7"])
def test_ticker_must_be_the_alias_for_the_fully_bound_contract(bad):
    d = broker_desk()
    d.submit.Name = f"Buy 2 {bad} LIMIT"
    with pytest.raises(BracketUnavailable):
        d.click_when_flat(d.binding, "BUY", fixed_guard(d, "BUY"))
    assert d.events == ["open", "market"]


@pytest.mark.parametrize("case", [
    "classic_panel", "duplicate", "short_chart", "quantity", "per_contract", "extra_value",
    "wrong_amount", "currency", "wrong_stop", "moved_quote", "renamed", "changed_last", "disabled",
])
def test_changed_or_mixed_broker_controls_block_without_retry(case):
    d = broker_desk()
    guard = fixed_guard(d, "BUY")
    if case == "classic_panel":
        d.panel = OrderPanel(0, ())
    elif case == "duplicate":
        d.ticket.children.append(Node(1, "Buy 2 NQH2027 MARKET"))
    elif case == "short_chart":
        d.binding = replace(d.binding, symbol="NQH7")
    elif case == "quantity":
        d.quantity.Value = "1"
    elif case == "per_contract":
        d.tick.Name = "5.00"
    elif case == "extra_value":
        d.ticket.children.append(Node(6, "Tick value 5.00 USD"))
    elif case == "wrong_amount":
        d.on_recheck = lambda: setattr(d.stop[4], "Name", "460.00 $")
    elif case == "currency":
        d.on_recheck = lambda: setattr(d.target[4], "Name", "300.00 EUR")
    elif case == "wrong_stop":
        d.on_recheck = lambda: setattr(d.stop[2], "Value", "25")
    elif case == "moved_quote":
        d.on_recheck = lambda: setattr(d.buy, "Name", "Buy 26,750.25")
    elif case == "renamed":
        d.on_recheck = lambda: setattr(d.submit, "Name", "Buy 2 NQH2027 MARKET")
    elif case == "changed_last":
        guard = replace(guard, before_dispatch=lambda: setattr(d.submit, "Name", "Buy 2 NQH2027 MARKET"))
    elif case == "disabled":
        d.submit.IsEnabled = False
    with pytest.raises(BracketUnavailable):
        d.click_when_flat(d.binding, "BUY", guard)
    assert "dispatch" not in d.events and "quantity edit" not in d.events
    if case == "changed_last":
        assert d.events.count("revoked") == 1
    if case == "moved_quote":
        assert guard.risk_plan["stress_risk_usd"] == 256.2
