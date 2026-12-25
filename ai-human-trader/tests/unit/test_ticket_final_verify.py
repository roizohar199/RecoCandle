"""Adversarial changes between pre-click observation and dispatch, synthetic controls only."""

import pytest
from test_tradingview_ticket import ID_ORDERS, FakeDesk, Node, T

from aht import desktop_risk
from aht.contracts import paper_contract
from aht.tradingview_desktop import (
    BracketUnavailable,
    ObservedClick,
    OrderPanel,
    OrderRow,
    OrdersInProgress,
)


def mutate(desk, qty, side, change):
    # The callback is invoked after the first successful verification. No preflight
    # state can prove that the current controls still show that same bracket.
    if change in ("stop", "target"):
        leg = getattr(desk, change)
        ticks = int(leg[2].Value) - 1
        leg[2].Value = str(ticks)
        leg[4].Name = f"{ticks * qty * 5}.00 USD"
    elif change in ("stop_amount", "target_amount"):
        getattr(desk, change.split("_")[0])[4].Name = "1.00 USD"
    elif change in ("stop_disabled", "target_disabled"):
        getattr(desk, change.split("_")[0])[0].ToggleState = 0
    elif change == "quantity":
        desk.quantity.Value = "2" if qty == 1 else "1"
    elif change == "market":
        desk.market.IsSelected = False
    elif change == "tick_value":
        desk.tick.Name = "999.00 USD"
    elif change == "quote":
        quote = desk.sell if side == "SELL" else desk.buy
        quote.Name = f"{side.title()} 26,700.00"
    elif change == "button_name":
        desk.submit.Name = f"{side.title()} {qty} NQZ2026 MARKET"
    elif change == "cloned_button":
        # The original button passes its own name and hit checks, but no longer
        # belongs to the live ticket. An identically labelled sibling must fail.
        idx = desk.ticket.children.index(desk.submit)
        desk.ticket.children[idx] = Node(T.ButtonControl, desk.submit.Name)
    elif change == "cloned_ticket":
        fresh = Node(0, "Order ticket")
        fresh.children = list(desk.ticket.children)
        desk.document.children[desk.document.children.index(desk.ticket)] = fresh
    elif change == "extra_exit":
        desk.ticket.children.append(Node(T.CheckBoxControl, ""))
    elif change == "replacement_field":
        idx = desk.ticket.children.index(desk.stop[2])
        desk.ticket.children[idx] = Node(T.EditControl, "", value="0")


@pytest.mark.parametrize("qty,custom", [(1, False), (2, False), (3, False), (4, False), (1, True), (4, True)])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize(
    "change,issue",
    [
        ("unchanged", None),
        ("stop", "stop_verify"),
        ("target", "target_verify"),
        ("stop_amount", "stop_verify"),
        ("target_amount", "target_verify"),
        ("stop_disabled", "stop_verify"),
        ("target_disabled", "target_verify"),
        ("quantity", "quantity"),
        ("market", "market_tab"),
        ("tick_value", "tick_value"),
        ("quote", "dispatch_guard"),
        ("button_name", "dispatch_guard"),
        ("cloned_button", "submit_button"),
        ("cloned_ticket", "ticket_changed"),
        ("extra_exit", "exit_switches"),
        ("replacement_field", "stop_verify"),
    ],
)
def test_ticket_is_read_again_after_capture(qty, custom, side, change, issue):
    desk = FakeDesk(qty)
    desk.panel = ID_ORDERS
    desk.nq_fixed_30 = True
    contract = paper_contract("NQ", "2027-03")
    ticket = (
        {"source": "structure", "quantity": qty, "stop_ticks": 19, "target_ticks": 36} if custom else None
    )
    plan = desktop_risk.plan(contract, str(qty), ticket, nq_fixed_30=True)
    assert plan is not None
    plan["reference_price"] = 26600 if side == "SELL" else 26750
    frozen = []

    def capture():
        frozen.append((desk.stop[2].Value, desk.target[2].Value, tuple(desk.events)))
        desk.events.append("observed")
        mutate(desk, qty, side, change)

    guard = ObservedClick(
        lambda: desktop_risk.quotes_within_limit(contract, plan, nq_fixed_30=True),
        capture,
        lambda: desk.events.append("revoked"),
        plan,
    )

    def submit():
        if custom:
            return desk.click_with_brackets(
                desk.binding, side, guard, plan["stop_ticks"], plan["target_ticks"]
            )
        return desk.click_when_flat(desk.binding, side, guard)

    if issue is None:
        assert submit() == desk.panel
    else:
        with pytest.raises(BracketUnavailable) as exc:
            submit()
        assert exc.value.issue == issue
    [(sl, tp, before)] = frozen
    assert (sl, tp) == (("19", "36") if custom else ("30", "30"))
    assert guard.ticket.native_attempted is (issue is None)
    # No action to re-edit an invalid ticket, no duplicate, no fallback click.
    assert desk.events == [*before, "observed", "dispatch" if issue is None else "revoked"]


@pytest.mark.parametrize("status", ["Working", "Filled"])
def test_changed_orders_during_preparation_cancel_before_capture(status):
    desk = FakeDesk()
    late = OrderRow("NQH2027", "Sell", "Market", "1", status, "new")
    desk.on_recheck = lambda: setattr(desk, "panel", OrderPanel(0, (late,)))
    guard = ObservedClick(
        lambda: True, lambda: desk.events.append("observed"), lambda: desk.events.append("revoked")
    )
    expected = OrdersInProgress if status == "Working" else BracketUnavailable
    with pytest.raises(expected) as exc:
        desk.click_when_flat(desk.binding, "BUY", guard)
    if status == "Filled":
        assert exc.value.issue == "panel_changed"
    assert not guard.ticket.native_attempted
    assert set(desk.events).isdisjoint({"observed", "revoked", "dispatch"})
    assert desk.events.count("open") == 1
