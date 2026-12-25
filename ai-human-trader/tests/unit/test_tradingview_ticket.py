"""Synthetic UIA tree only. Never imports a Windows automation backend or opens a browser."""

from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from aht import desktop_risk
from aht.contracts import paper_contract
from aht.tradingview_desktop import (
    BracketUnavailable,
    ChartBinding,
    ChartNotForeground,
    ObservedClick,
    OrderPanel,
    OrdersInProgress,
    Side,
    TradingViewDesktop,
)
from aht.tradingview_ticket import inspect_draft

BINDING = ChartBinding(1, "/chart/example", "NQH2027", "1", "Original")
EMPTY_ORDERS = OrderPanel(0, (), protection_columns=False, empty_placeholder=True)
ID_ORDERS = OrderPanel(0, (), protection_columns=False, id_columns=True)
T = SimpleNamespace(
    ButtonControl=1, EditControl=2, CheckBoxControl=3, TabControl=4, TabItemControl=5, TextControl=6
)


class Node:
    def __init__(self, kind: int, name: str, identifier: str = "", value: str = ""):
        self.ControlType, self.Name, self.AutomationId = kind, name, identifier
        self.IsOffscreen = self.IsReadOnly = self.IsSelected = False
        self.IsEnabled = True
        self.BoundingRectangle = SimpleNamespace(left=100, right=200, top=40, bottom=80)
        self.Value, self.ToggleState = value, 0
        self.children: list[Node] = []
        self.action: Callable[[], None] | None = None

    def descendants(self) -> Iterator["Node"]:
        for item in self.children:
            yield item
            yield from item.descendants()

    def pattern(self) -> "Node":
        return self

    GetInvokePattern = GetTogglePattern = GetValuePattern = GetSelectionItemPattern = pattern

    def Invoke(self, waitTime: int) -> bool:
        assert waitTime == 0 and self.action
        self.action()
        return True

    def SetValue(self, value: str, waitTime: int) -> bool:
        assert not self.IsReadOnly
        self.Value = value
        return self.Invoke(waitTime)

    Select = Toggle = Invoke


class FakeDesk(TradingViewDesktop):
    auto: Any

    def __init__(self, quantity: int = 1) -> None:
        self.events: list[str] = []
        self.binding = replace(BINDING, quantity=str(quantity))
        self.panel = OrderPanel(0, ())
        self.on_recheck: Callable[[], None] | None = None
        self.foreground = True
        self.trade = Node(1, "Trade")
        self.document = Node(0, "Document")
        self.document.children = [self.trade]
        self.ticket = Node(0, "Order ticket")
        self.trade.action = self.open_ticket
        self.market = Node(5, "Market")
        self.market.action = self.select_market
        tabs = Node(4, "", "order-type-tabs")
        tabs.children = [self.market, Node(5, "Limit"), Node(5, "Stop")]
        self.quantity = Node(2, "Units", "quantity-field", str(quantity))
        self.quantity.action = lambda: self.events.append("quantity edit")
        self.sell, self.buy = Node(1, "Sell 26,600.00"), Node(1, "Buy 26,750.00")
        self.sell.action = self.select_sell
        self.submit = Node(1, f"Buy {quantity} NQH2027 LIMIT")
        self.hit = self.submit
        self.tick = Node(6, "5.00 USD")
        self.target = self.leg("Take profit ticks", "75")
        self.stop = self.leg("Stop loss ticks", "25")
        self.ticket.children = [
            self.sell,
            self.buy,
            tabs,
            self.quantity,
            Node(6, "Tick value"),
            self.tick,
            Node(1, "Exits"),
            *self.target,
            *self.stop,
            self.submit,
        ]
        self.auto = SimpleNamespace(
            ControlType=T,
            PropertyId=SimpleNamespace(AutomationIdProperty=1),
            ControlsAreSame=lambda a, b: a is b,
            UIAutomationInitializerInThread=nullcontext,
            ControlFromPoint=lambda x, y: self.hit,
            Click=self.record,
        )

    def leg(self, name: str, initial: str) -> list[Node]:
        switch, label, field = Node(3, ""), Node(1, name), Node(2, "", value=initial)

        def dollars(ticks: str) -> str:
            return f"{int(ticks) * 5 * int(self.quantity.Value)}.00 USD"

        cost = Node(1, dollars(initial), "dropdownId")
        field.IsReadOnly = True

        def toggle() -> None:
            self.events.append("enable " + name)
            assert switch.ToggleState == 0
            switch.ToggleState = 1
            field.IsReadOnly = False

        def write() -> None:
            self.events.append(name + " " + field.Value)
            cost.Name = dollars(field.Value)

        field.action, switch.action = write, toggle
        return [switch, label, field, Node(1, ""), cost]

    def open_ticket(self) -> None:
        self.events.append("open")
        self.document.children.append(self.ticket)

    def select_market(self) -> None:
        self.events.append("market")
        self.market.IsSelected = True
        self.submit.Name = self.submit.Name.replace(" LIMIT", "\xa0MARKET")

    def select_sell(self) -> None:
        self.events.append("sell")
        self.submit.Name = self.submit.Name.replace("Buy", "Sell")

    def record(self, x: int, y: int, waitTime: int) -> None:
        assert (x, y, waitTime) == (150, 60, 0)
        self.events.append("dispatch")

    def _foreground(self) -> tuple[int, Any, Any]:
        return 1, self.document, BINDING.page

    @staticmethod
    def _page(address: Any) -> str:
        return str(address)

    def _document(self, window: Any, page: str) -> Any:
        return self.document

    def _read(self, symbol: str) -> tuple[ChartBinding, dict[Side, Any]]:
        return self.binding, {}

    def _chart_matches(self, binding: ChartBinding) -> bool:
        return self.foreground

    def _complete_order_panel(
        self, document: Any, binding: ChartBinding, current: Callable[[], bool]
    ) -> OrderPanel:
        if self.on_recheck and self.ticket in self.document.children:
            self.on_recheck()
        return self.panel

    def _order_panel(self, window: Any) -> OrderPanel:
        return self.panel

    def _named(self, root: Any, *names: str) -> list[Any]:
        return [n for n in root.descendants() if n.Name in names]

    def _typed(self, root: Any, *types: int) -> list[Any]:
        return [n for n in root.descendants() if n.ControlType in types]

    def _find(self, root: Any, property_id: int, *values: str | int) -> list[Any]:
        return [n for n in root.descendants() if n.AutomationId in values]


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("role", ["LocalizedControlType", "AriaRole"])
def test_chromium_exposes_explicit_switches_as_buttons(side: Side, role: str) -> None:
    desk = FakeDesk()
    for switch in (desk.stop[0], desk.target[0]):
        switch.ControlType = T.ButtonControl
        setattr(switch, role, "switch")
    assert desk.click_when_flat(BINDING, side, lambda: True) == desk.panel
    assert desk.stop[2].Value == desk.target[2].Value == "30"
    assert desk.stop[4].Name == desk.target[4].Name == "150.00 USD"
    assert desk.events.count("dispatch") == 1


@pytest.mark.parametrize("case", ["generic", "contradiction", "no_toggle", "third_switch"])
def test_ambiguous_exit_buttons_are_never_invoked(case: str) -> None:
    desk = FakeDesk()
    stop = desk.stop[0]
    stop.ControlType = T.ButtonControl
    if case != "generic":
        setattr(stop, "AriaRole", "switch")
    if case == "contradiction":
        setattr(stop, "AriaProperties", "checked=true")
    if case == "no_toggle":
        setattr(stop, "AriaProperties", "checked=false")
        setattr(stop, "GetTogglePattern", lambda: None)
    if case == "third_switch":
        desk.ticket.children.append(Node(T.CheckBoxControl, "Other"))
    with pytest.raises(BracketUnavailable) as exc:
        desk.click_when_flat(BINDING, "BUY", lambda: True)
    assert exc.value.issue == "exit_switches"
    assert desk.events == ["open", "market"]


@pytest.mark.parametrize("issue", [None, "target_verify", "stop_verify"])
def test_inspecting_draft_checks_both_exits_without_modifying_them(issue: str | None) -> None:
    desk = FakeDesk()
    desk.open_ticket()
    desk.select_market()
    for leg in (desk.stop, desk.target):
        leg[0].Toggle(waitTime=0)
        leg[2].SetValue("30", waitTime=0)
    if issue == "target_verify":
        desk.target[0].ToggleState = 0
    if issue == "stop_verify":
        desk.stop[4].Name = "149.00 USD"
    desk.events.clear()
    if issue is None:
        assert inspect_draft(desk, BINDING)["verified"] is True
    else:
        with pytest.raises(BracketUnavailable) as exc:
            inspect_draft(desk, BINDING)
        assert exc.value.issue == issue
    assert desk.events == []


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_verified_ticket_only_one_dispatch_and_observation(side: Side) -> None:
    desk = FakeDesk()
    guard = ObservedClick(lambda: True, lambda: desk.events.append("observation"))
    assert desk.click_with_brackets(BINDING, side, guard, 16, 37) == desk.panel
    assert desk.submit.Name.startswith(side.capitalize())
    assert desk.events == ["open", "market"] + (["sell"] if side == "SELL" else []) + [
        "enable Stop loss ticks",
        "Stop loss ticks 16",
        "enable Take profit ticks",
        "Take profit ticks 37",
        "observation",
        "dispatch",
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "existing",
        "wrong_qty",
        "wrong_symbol",
        "bad_tabs",
        "wrong_tick",
        "wrong_units",
        "bad_label",
        "hidden",
        "extra",
        "disabled",
        "wrong_button",
        "bad_switch",
        "missing",
        "changed_amount",
        "replaced",
        "changed_side",
        "changed_qty",
        "changed_units",
        "off",
    ],
)
def test_never_dispatch_unverified_ticket(failure: str) -> None:
    desk = FakeDesk()
    if failure == "existing":
        desk.document.children.append(desk.ticket)
    elif failure == "wrong_qty":
        desk.quantity.Value = "2"
    elif failure == "wrong_symbol":
        desk.submit.Name = "Buy 1 MNQH2027 LIMIT"
    elif failure == "bad_tabs":
        desk.market.Name = "Stop"
    elif failure == "wrong_tick":
        desk.tick.Name = "0.50 USD"
    elif failure == "wrong_units":
        desk.stop[1].Name = "Stop loss price"
    elif failure == "bad_label":
        desk.target[1].Name = "Stop loss ticks"
    elif failure == "hidden":
        desk.stop[2].IsOffscreen = True
    elif failure == "extra":
        desk.ticket.children.append(Node(2, ""))
    elif failure == "disabled":
        desk.submit.IsEnabled = False
    elif failure == "wrong_button":
        desk.sell.Name = "Sell 1 NQH2027 MARKET"
    elif failure == "bad_switch":
        desk.stop[0].ToggleState = 2
    elif failure == "missing":
        desk.document.children = []
    elif failure == "changed_amount":
        desk.on_recheck = lambda: setattr(desk.target[4], "Name", "0.00 USD")
    elif failure == "replaced":
        desk.on_recheck = lambda: setattr(desk.document, "children", [Node(0, "Order ticket")])
    elif failure == "changed_side":
        desk.on_recheck = lambda: setattr(desk.submit, "Name", "Buy 1 NQH2027 MARKET")
    elif failure == "changed_qty":
        desk.on_recheck = lambda: setattr(desk.quantity, "Value", "3")
    elif failure == "changed_units":
        desk.on_recheck = lambda: setattr(desk.target[2], "Value", "33")
    elif failure == "off":
        desk.on_recheck = lambda: setattr(desk.stop[0], "ToggleState", 0)
    with pytest.raises(BracketUnavailable):
        desk.click_with_brackets(BINDING, "SELL", lambda: True, 14, 34)
    assert "dispatch" not in desk.events
    if failure == "existing":
        assert not desk.events


@pytest.mark.parametrize("stop,target", [(0, 1), (49, 1), (1, 49), (2, True), (-3, 22)])
def test_invalid_distances_rejected_before_opening(stop: int, target: int) -> None:
    desk = FakeDesk()
    with pytest.raises(BracketUnavailable):
        desk.click_with_brackets(BINDING, "BUY", lambda: True, stop, target)
    assert not desk.events


def test_cancel_not_flat_focus_or_preset_change_prevent_submission() -> None:
    desk = FakeDesk()
    assert desk.click_with_brackets(BINDING, "BUY", lambda: False, 15, 32) is None
    with pytest.raises(BracketUnavailable):
        desk.click_with_brackets(replace(BINDING, preset="Changed"), "BUY", lambda: True, 15, 32)
    assert not desk.events
    desk.panel = OrderPanel(1, ())
    with pytest.raises(OrdersInProgress):
        desk.click_with_brackets(BINDING, "BUY", lambda: True, 15, 32)
    assert not desk.events
    desk.panel = OrderPanel(0, ())
    desk.on_recheck = lambda: setattr(desk, "panel", OrderPanel(1, ()))
    with pytest.raises(OrdersInProgress):
        desk.click_with_brackets(BINDING, "BUY", lambda: True, 15, 32)
    assert "dispatch" not in desk.events
    desk = FakeDesk()
    desk.on_recheck = lambda: setattr(desk, "foreground", False)
    with pytest.raises(ChartNotForeground):
        desk.click_with_brackets(BINDING, "BUY", lambda: True, 15, 32)
    assert "dispatch" not in desk.events


def test_never_retry_when_the_single_dispatch_has_an_uncertain_outcome() -> None:
    desk = FakeDesk()

    def uncertain(*args: Any, **kwargs: Any) -> None:
        desk.events.append("dispatch")
        raise RuntimeError("uncertain")

    desk.auto.Click = uncertain
    with pytest.raises(RuntimeError, match="uncertain"):
        desk.click_with_brackets(BINDING, "BUY", lambda: True, 18, 24)
    assert desk.events.count("dispatch") == 1


def test_fixed_route_validates_dollars_and_records_ticket_quote():
    desk = FakeDesk()
    plan = {}
    guard = ObservedClick(lambda: True, lambda: None, risk_plan=plan)
    assert desk.click_when_flat(BINDING, "SELL", guard) == desk.panel
    assert plan["ticket_reference_price"] == 26600
    assert desk.stop[2].Value == desk.target[2].Value == "30"
    assert desk.stop[4].Name == desk.target[4].Name == "150.00 USD"
    assert desk.events.count("dispatch") == 1


def fixed_guard(desk: FakeDesk, side: Side) -> ObservedClick:
    contract = paper_contract("NQ", "2027-03")
    risk = desktop_risk.plan(contract, desk.binding.quantity, None)
    assert risk is not None
    risk["reference_price"] = 26750 if side == "BUY" else 26600
    return ObservedClick(lambda: desktop_risk.quotes_within_limit(contract, risk),
                         lambda: desk.events.append("observation"),
                         lambda: desk.events.append("revoked"), risk)


@pytest.mark.parametrize("panel", [EMPTY_ORDERS, ID_ORDERS])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("qty,stop,risk_usd", [(1, 30, 158.10), (2, 23, 246.20), (3, 15, 249.30), (4, 10, 232.40)])
def test_fixed_ticket_uses_chart_quantity_and_position_dollars(panel: OrderPanel, side: Side, qty: int, stop: int,
                                                              risk_usd: float) -> None:
    desk = FakeDesk(qty)
    desk.panel = panel
    guard = fixed_guard(desk, side)
    assert desk.click_when_flat(desk.binding, side, guard) == panel
    assert guard.risk_plan is not None
    assert guard.risk_plan["planned_risk_usd"] == guard.risk_plan["stress_risk_usd"] == risk_usd
    assert desk.quantity.Value == str(qty)
    assert " ".join(desk.submit.Name.split()) == f"{side.capitalize()} {qty} NQH2027 MARKET"
    assert desk.tick.Name == "5.00 USD"
    assert (desk.stop[2].Value, desk.stop[4].Name) == (str(stop), f"{stop * 5 * qty}.00 USD")
    assert (desk.target[2].Value, desk.target[4].Name) == ("30", f"{150 * qty}.00 USD")
    assert desk.events.count("open") == desk.events.count("dispatch") == 1
    assert desk.events[-2:] == ["observation", "dispatch"]
    assert "quantity edit" not in desk.events


def test_inspect_four_contract_draft_verifies_scaled_dollars_read_only() -> None:
    desk = FakeDesk(4)
    desk.open_ticket()
    desk.select_market()
    for leg, ticks in [(desk.stop, "10"), (desk.target, "30")]:
        leg[0].Toggle(waitTime=0)
        leg[2].SetValue(ticks, waitTime=0)
    desk.events.clear()
    info = inspect_draft(desk, desk.binding)
    assert info["verified"] and (info["quantity"], info["stop_ticks"], info["target_ticks"]) == (4, 10, 30)
    assert not desk.events


@pytest.mark.parametrize("case,issue", [
    ("ticket", "quantity"), ("submit", "submit_button"), ("scaled_tick", "tick_value"),
    ("changed_qty", "quantity"), ("stop_per_contract", "stop_verify"), ("target_per_contract", "target_verify"),
    ("quote_missing", "ticket_quote"), ("quote_gap", "expired"), ("submit_after_capture", "dispatch_guard"),
])
def test_four_contract_changes_veto_dispatch_without_editing_quantity_or_retry(case: str, issue: str) -> None:
    desk = FakeDesk(4)
    guard = fixed_guard(desk, "BUY")
    if case == "ticket":
        desk.quantity.Value = "1"
    elif case == "submit":
        desk.submit.Name = "Buy 1 NQH2027 LIMIT"
    elif case == "scaled_tick":
        desk.tick.Name = "20.00 USD"
    elif case == "changed_qty":
        desk.on_recheck = lambda: setattr(desk.quantity, "Value", "3")
    elif case == "stop_per_contract":
        desk.on_recheck = lambda: setattr(desk.stop[4], "Name", "50.00 USD")
    elif case == "target_per_contract":
        desk.on_recheck = lambda: setattr(desk.target[4], "Name", "150.00 USD")
    elif case == "quote_missing":
        desk.on_recheck = lambda: setattr(desk.buy, "Name", "Buy")
    elif case == "quote_gap":
        desk.on_recheck = lambda: setattr(desk.buy, "Name", "Buy 26,750.25")
    elif case == "submit_after_capture":
        guard = replace(guard, before_dispatch=lambda: setattr(desk.submit, "Name", "Buy 2 NQH2027 MARKET"))
    with pytest.raises(BracketUnavailable) as exc:
        desk.click_when_flat(desk.binding, "BUY", guard)
    assert exc.value.issue == issue
    assert desk.events.count("open") == 1
    assert "dispatch" not in desk.events and "quantity edit" not in desk.events
    if case == "quote_gap":
        assert guard.risk_plan is not None and guard.risk_plan["stress_risk_usd"] == 252.40
    if case == "submit_after_capture":
        assert desk.events.count("revoked") == 1


def test_chart_quantity_changed_while_preparing_does_not_resize_or_dispatch() -> None:
    desk = FakeDesk(4)
    original = desk.binding
    guard = fixed_guard(desk, "BUY")

    def open_then_resize_chart() -> None:
        desk.open_ticket()
        desk.binding = replace(original, quantity="2")

    desk.trade.action = open_then_resize_chart
    with pytest.raises(BracketUnavailable):
        desk.click_when_flat(original, "BUY", guard)
    assert desk.quantity.Value == "4" and desk.binding.quantity == "2"
    assert desk.events.count("open") == 1
    assert "quantity edit" not in desk.events and "dispatch" not in desk.events


@pytest.mark.parametrize("case", ["six", "oversized_stop", "no_plan", "mismatched_plan"])
def test_invalid_position_is_rejected_before_opening_a_ticket(case: str) -> None:
    desk = FakeDesk(6 if case == "six" else 4)
    with pytest.raises(BracketUnavailable) as exc:
        if case == "six":
            desk.click_when_flat(desk.binding, "SELL", lambda: True)
        elif case == "oversized_stop":
            desk.click_with_brackets(desk.binding, "SELL", fixed_guard(desk, "SELL"), 11, 30)
        elif case == "no_plan":
            desk.click_when_flat(desk.binding, "SELL", lambda: True)
        else:
            guard = fixed_guard(desk, "SELL")
            assert guard.risk_plan is not None
            guard.risk_plan["quantity"] = 1
            desk.click_when_flat(desk.binding, "SELL", guard)
    assert exc.value.issue == ("quantity" if case == "six" else "risk_limit")
    assert not desk.events


@pytest.mark.parametrize("side,stop,target,gap,allowed", [
    ("BUY", 30, 30, 4.50, True),
    ("SELL", 30, 30, 4.75, False),
    ("SELL", 48, 24, 0, True),
    ("BUY", 48, 24, .25, False),
])
def test_empty_first_ticket_uses_real_exit_verification_and_risk_guard(side, stop, target, gap, allowed):
    desk = FakeDesk()
    desk.panel = EMPTY_ORDERS
    contract = paper_contract("NQ", "2027-03")
    risk = desktop_risk.plan(contract, "1", {"stop_ticks": stop, "target_ticks": target})
    price = 26750 if side == "BUY" else 26600
    risk["reference_price"] = price - gap
    guard = ObservedClick(lambda: desktop_risk.quotes_within_limit(contract, risk),
                          lambda: desk.events.append("observation"), risk_plan=risk)
    if allowed:
        assert desk.click_with_brackets(BINDING, side, guard, stop, target) == EMPTY_ORDERS
        assert risk["stress_risk_usd"] == 248.10
        assert desk.events[-2:] == ["observation", "dispatch"]
        assert desk.events.count("dispatch") == 1
    else:
        with pytest.raises(BracketUnavailable):
            desk.click_with_brackets(BINDING, side, guard, stop, target)
        assert risk["stress_risk_usd"] == 253.10
        assert "observation" not in desk.events and "dispatch" not in desk.events
    assert desk.stop[2].Value == str(stop) and desk.target[2].Value == str(target)
    assert risk["ticket_reference_price"] == price


@pytest.mark.parametrize("case,issue", [
    ("no_guard", "risk_limit"), ("changed", "panel_changed"), ("bad_stop", "stop_verify"),
    ("bad_target", "target_verify"), ("no_price", "ticket_quote"), ("duplicate_price", "ticket_quote"),
    ("bad_tick", "ticket_quote"), ("switched_off", "stop_verify"), ("wrong_quantity", "quantity"),
])
@pytest.mark.parametrize("panel", [EMPTY_ORDERS, ID_ORDERS])
def test_guarded_grid_does_not_bypass_ticket_guards(case, issue, panel):
    desk = FakeDesk()
    desk.panel = panel
    guard = ObservedClick(lambda: True, lambda: desk.events.append("observation"),
                          risk_plan=None if case == "no_guard" else dict(quantity=1, stop_ticks=30, target_ticks=30,
                                                                        ticket_reference_price=26750))
    if case == "changed":
        desk.on_recheck = lambda: setattr(desk, "panel", OrderPanel(0, ()))
    if case == "bad_stop":
        desk.on_recheck = lambda: setattr(desk.stop[4], "Name", "999.00 USD")
    if case == "bad_target":
        desk.on_recheck = lambda: setattr(desk.target[2], "Value", "31")
    if case == "no_price":
        desk.buy.Name = "Buy"
    if case == "duplicate_price":
        desk.ticket.children.append(Node(1, "Buy 26,750.00"))
    if case == "bad_tick":
        desk.buy.Name = "Buy 26,750.08"
    if case == "switched_off":
        desk.on_recheck = lambda: setattr(desk.stop[0], "ToggleState", 0)
    if case == "wrong_quantity":
        desk.quantity.Value = "2"
    with pytest.raises(BracketUnavailable) as exc:
        desk.click_when_flat(BINDING, "BUY", guard)
    assert exc.value.issue == issue
    assert "observation" not in desk.events and "dispatch" not in desk.events


@pytest.mark.parametrize("case", ["empty_headers", "changed", "covered", "cancel", "draft", "tick"])
def test_fixed_ticket_never_retries_or_clicks_unverified_shortcut(case):
    desk = FakeDesk()
    active = True
    revoked = []

    def capture():
        nonlocal active
        if case == "cancel":
            active = False
        if case == "changed":
            desk.submit.Name = "Sell 3 NQH2027 MARKET"
        if case == "covered":
            desk.hit = None

    if case == "empty_headers":
        desk.panel = OrderPanel(0, (), False)
    elif case == "draft":
        def expire():
            nonlocal active
            active = False
        desk.on_recheck = expire
    elif case == "tick":
        desk.tick.Name = "0.50 USD"
    guard = ObservedClick(lambda: active, capture, lambda: revoked.append(True))
    with pytest.raises(BracketUnavailable):
        desk.click_when_flat(BINDING, "BUY", guard)
    assert "dispatch" not in desk.events
    if case in {"changed", "covered", "cancel"}:
        assert revoked == [True]
    if case == "empty_headers":
        assert not desk.events
