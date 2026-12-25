"""In-memory UIA contract tests. No browser, broker or Windows automation backend."""

from types import SimpleNamespace

import pytest
from test_tradingview_ticket import FakeDesk, fixed_guard

from aht.tradingview_desktop import BracketUnavailable, visible
from aht.tradingview_snapshot import leg_nodes, original
from aht.tradingview_ticket import _Ticket

TYPES = (3, 1, 2, 6)
PROPERTIES = {
    "ControlType": 30003,
    "Name": 30005,
    "AutomationId": 30011,
    "BoundingRectangle": 30001,
    "AriaRole": 30101,
    "LocalizedControlType": 30004,
    "IsOffscreen": 30022,
    "IsEnabled": 30010,
}


def make_desk():
    desk = FakeDesk()
    state = SimpleNamespace(requests=[], fault="", fallback=0)

    def request():
        props = []
        obj = SimpleNamespace(AddProperty=props.append, properties=props)
        state.requests.append(obj)
        return obj

    def condition(prop, value):
        assert prop == PROPERTIES["ControlType"]
        return (value,)

    def find(scope, types, req):
        assert scope == 4 and types == TYPES
        assert req.TreeScope == 1 and req.AutomationElementMode == 1
        assert sorted(req.properties) == sorted(PROPERTIES.values())
        if state.fault == "unsupported":
            raise NotImplementedError
        if state.fault == "stale":
            raise OSError("Ticket disappeared")
        nodes = [node for node in desk.ticket.descendants() if node.ControlType in types]
        elements = [
            SimpleNamespace(native=node, **{"Cached" + k: getattr(node, k, None) for k in PROPERTIES})
            for node in nodes
        ]
        if state.fault == "partial":
            del elements[-1].CachedControlType
        if state.fault == "missing_visibility":
            elements[-1].CachedIsOffscreen = None
        if state.fault == "type":
            elements[-1].CachedControlType = 1000
        return SimpleNamespace(Length=len(elements), GetElement=elements.__getitem__)

    api = SimpleNamespace(
        CreateCacheRequest=request,
        CreatePropertyCondition=condition,
        CreateOrCondition=lambda first, second: first + second,
    )
    desk.client = SimpleNamespace(instance=lambda: SimpleNamespace(IUIAutomation=api))
    desk.auto.PropertyId = SimpleNamespace(**{k + "Property": v for k, v in PROPERTIES.items()})
    desk.auto.Rect = lambda left, top, right, bottom: SimpleNamespace(
        left=left, top=top, right=right, bottom=bottom
    )
    desk.auto.ControlConstructors = {kind: (lambda element: element.native) for kind in TYPES}
    desk.ticket.Element = SimpleNamespace(FindAllBuildCache=find)
    typed = desk._typed

    def fallback(root, *types):
        if types == TYPES:
            state.fallback += 1
        return typed(root, *types)

    desk._typed = fallback
    return desk, state


def test_fresh_snapshot_has_native_order_live_patterns_and_no_property_reuse():
    desk, state = make_desk()
    switch = desk.stop[0]
    switch.ControlType, switch.AriaRole, switch.LocalizedControlType = 1, "switch", "switch"
    first = leg_nodes(desk, desk.ticket, *TYPES)
    source = [n for n in desk.ticket.descendants() if n.ControlType in TYPES]
    assert [original(node) for node in first] == source
    cached = first[source.index(switch)]
    assert cached.AriaRole == cached.LocalizedControlType == "switch"
    assert visible(cached) and cached.IsEnabled
    switch.IsEnabled, switch.IsOffscreen, switch.Name = False, True, "Updated"
    switch.BoundingRectangle.left = -300
    again = leg_nodes(desk, desk.ticket, *TYPES)[source.index(switch)]
    assert not visible(again) and not again.IsEnabled and again.Name == "Updated"
    assert visible(cached) and cached.IsEnabled and cached.Name == ""
    assert cached.BoundingRectangle.left == 100 and again.BoundingRectangle.left == -300
    assert original(cached) is switch and original(cached).Name == "Updated"
    assert len(state.requests) == 2 and state.requests[0] is not state.requests[1]
    assert state.fallback == 0


@pytest.mark.parametrize("fault", ["partial", "type", "missing_visibility", "stale"])
def test_incomplete_result_is_never_mixed_with_a_new_read(fault):
    desk, state = make_desk()
    state.fault = fault
    with pytest.raises(BracketUnavailable) as error:
        leg_nodes(desk, desk.ticket, *TYPES)
    assert error.value.issue == "exit_fields" and not state.fallback


@pytest.mark.parametrize("fault", ["no_api", "unsupported"])
def test_unsupported_provider_uses_fresh_ordinary_controls(fault):
    desk, state = make_desk()
    if fault == "no_api":
        del desk.ticket.Element.FindAllBuildCache
    state.fault = fault
    for name in ("First", "Changed"):
        desk.sell.Name = name
        found = leg_nodes(desk, desk.ticket, *TYPES)
        assert original(found[0]) is desk.sell and found[0].Name == name
    assert state.fallback == 2


def test_leg_verification_uses_current_amount_even_after_the_scan():
    desk, state = make_desk()
    desk.stop[0].Invoke(waitTime=0)
    ticket = _Ticket(
        desk, desk.binding, lambda: True, desk.document, "BUY", verified_symbol=desk.binding.symbol
    )
    _, stop = ticket.legs(desk.ticket)
    assert stop.verified(25)
    desk.stop[4].Name = "124.00 USD"
    assert not stop.verified(25)
    assert len(state.requests) == 1 and state.fallback == 0


@pytest.mark.parametrize("fault", ["", "amount", "toggle", "tick_value"])
def test_cached_discovery_keeps_live_exit_checks(fault):
    desk, state = make_desk()
    if fault == "amount":
        desk.on_recheck = lambda: setattr(desk.stop[4], "Name", "149.00 USD")
    elif fault == "toggle":
        desk.on_recheck = lambda: setattr(desk.target[0], "ToggleState", 0)
    elif fault == "tick_value":
        desk.on_recheck = lambda: setattr(desk.tick, "Name", "10.00 USD")
    if fault:
        with pytest.raises(BracketUnavailable):
            desk.click_when_flat(desk.binding, "SELL", fixed_guard(desk, "SELL"))
        assert "dispatch" not in desk.events
    else:
        assert desk.click_when_flat(desk.binding, "SELL", fixed_guard(desk, "SELL")) == desk.panel
        assert desk.events.count("dispatch") == 1
    assert desk.stop[2].Value == desk.target[2].Value == "30"
    assert len(state.requests) >= 2 and not state.fallback
