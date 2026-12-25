"""Synthetic UIA only. Count lookups and inject changes between ticket checks."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_nq_fixed_30 import full_symbol_position_ticket
from test_ticket_snapshot import make_desk
from test_tradingview_ticket import EMPTY_ORDERS, FakeDesk, Node, fixed_guard

from aht import tradingview_ticket as tickets
from aht.tradingview_desktop import BracketUnavailable


def draft_search(desk, change=None):
    """Expose UIA OR conditions while keeping the rest of the fake provider unchanged."""
    calls = []
    ids = desk.auto.PropertyId
    ids.NameProperty = 2
    api = SimpleNamespace(
        CreatePropertyCondition=lambda prop, value: [(prop, value)],
        CreateOrCondition=lambda left, right: left + right,
    )

    def find(scope, condition):
        assert scope == 4
        assert condition == [(2, "Order ticket"), (2, "Position ticket"), (1, "quantity-field"), (1, "order-type-tabs")]
        calls.append(condition)
        if len(calls) == 2 and change:
            change()
        attrs = {1: "AutomationId", 2: "Name"}
        hits = [node for node in desk.document.descendants()
                if any(getattr(node, attrs[key]) == value for key, value in condition)]
        return SimpleNamespace(Length=len(hits))

    desk.client = SimpleNamespace(instance=lambda: SimpleNamespace(IUIAutomation=api))
    desk.document.Element = SimpleNamespace(FindAll=find)
    return calls


@pytest.mark.parametrize("marker", ["Order ticket", "Position ticket", "quantity-field", "order-type-tabs", "broken"])
def test_draft_appearing_during_preflight_blocks_trade_even_when_hidden(marker):
    desk = FakeDesk()

    def change():
        if marker == "broken":
            raise OSError("UIA unavailable")
        node = Node(0, marker if marker.endswith(" ticket") else "", marker)
        node.IsOffscreen = True
        desk.document.children.append(node)

    calls = draft_search(desk, change)
    with pytest.raises(BracketUnavailable) as error:
        desk.click_when_flat(desk.binding, "SELL", fixed_guard(desk, "SELL"))
    assert error.value.issue == "draft_open"
    assert len(calls) == 2 and desk.events == []


def test_ticket_identity_is_bound_to_first_visible_root():
    desk = FakeDesk()
    lookup = desk._named

    def replace_after_discovery(root, *names):
        result = lookup(root, *names)
        if desk.ticket in result:
            clone = Node(0, "Order ticket")
            clone.children = list(desk.ticket.children)
            desk.document.children[-1] = clone
        return result

    desk._named = replace_after_discovery
    with pytest.raises(BracketUnavailable) as error:
        desk.click_when_flat(desk.binding, "SELL", fixed_guard(desk, "SELL"))
    assert error.value.issue == "ticket_changed"
    assert desk.events == ["open"]


@pytest.mark.parametrize("qty", [1, 2, 3, 4])
def test_disabled_30_30_ticket_reads_each_pattern_once_per_check(qty):
    desk, guard = full_symbol_position_ticket(qty, "SELL", EMPTY_ORDERS)
    desk.select_market()
    desk.events.clear()
    drafts = draft_search(desk)
    for leg in (desk.stop, desk.target):
        leg[2].Value = "30"
        leg[4].Name = f"{150 * qty}.00 USD"
        leg[0].GetTogglePattern = Mock(wraps=leg[0].GetTogglePattern)
        leg[2].GetValuePattern = Mock(wraps=leg[2].GetValuePattern)
    for method in ("_read", "_complete_order_panel", "_hit_control"):
        setattr(desk, method, Mock(wraps=getattr(desk, method)))
    guard = replace(guard, current=Mock(wraps=guard.current))
    assert desk.click_when_flat(desk.binding, "SELL", guard) == EMPTY_ORDERS
    assert len(drafts) == 2 and desk._read.call_count == 4
    assert desk._complete_order_panel.call_count == 2
    assert desk._hit_control.call_count >= 3 and guard.current.call_count >= 16
    for leg in (desk.stop, desk.target):
        # Initial state, pre-toggle, post-toggle, after Orders, after capture.
        assert leg[0].GetTogglePattern.call_count == 5
        # Post-toggle, after Orders and after capture each get a new native field.
        assert leg[2].GetValuePattern.call_count == 3
    assert desk.events == ["open", "sell", "enable Stop loss ticks", "enable Take profit ticks", "dispatch"]


@pytest.mark.parametrize("issue", ["quantity", "field_id", "stop_verify", "target_verify", "submit_button"])
def test_native_fields_still_win_over_metadata_on_final_scan(issue):
    desk, state = make_desk()
    wrapper = desk.ticket.Element
    find = wrapper.FindAllBuildCache

    def stale(*args):
        metadata = find(*args)
        if issue == "quantity":
            desk.quantity.Value = "3"
        elif issue == "field_id":
            desk.quantity.AutomationId = "other"
        elif issue == "stop_verify":
            desk.stop[4].Name = "10.00 USD"
        elif issue == "target_verify":
            desk.target[0].ToggleState = 0
        else:
            desk.submit.IsEnabled = False
        return metadata

    guard = replace(fixed_guard(desk, "SELL"), before_dispatch=lambda: setattr(wrapper, "FindAllBuildCache", stale))
    with pytest.raises(BracketUnavailable) as error:
        desk.click_when_flat(desk.binding, "SELL", guard)
    assert error.value.issue == ("quantity" if issue == "field_id" else issue)
    assert not state.fallback and not guard.ticket.native_attempted
    assert "dispatch" not in desk.events


def test_short_initial_poll_backs_off_without_repeated_action(monkeypatch):
    desk = FakeDesk()
    sleeps = []

    def delayed_open():
        desk.events.append("open")

    def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) == 5:
            desk.document.children.append(desk.ticket)

    desk.trade.action = delayed_open
    monkeypatch.setattr(tickets, "time", SimpleNamespace(monotonic=tickets.time.monotonic, sleep=sleep))
    assert desk.click_when_flat(desk.binding, "BUY", fixed_guard(desk, "BUY")) == desk.panel
    assert sleeps == [0.005, 0.010, 0.020, 0.025, 0.025]
    assert desk.events.count("open") == desk.events.count("dispatch") == 1
