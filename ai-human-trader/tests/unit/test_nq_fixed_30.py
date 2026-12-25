"""NQ quantity-dependent limits in cents, simulated TradingView controls only."""

from dataclasses import replace

import pytest
from test_broker_ticket import broker_desk
from test_tradingview_ticket import EMPTY_ORDERS, ID_ORDERS, FakeDesk, Node

from aht import desktop_risk, lean
from aht.contracts import paper_contract
from aht.tradingview_desktop import BracketUnavailable, ObservedClick, OrderPanel, OrderRow
from aht.tradingview_ticket import inspect_draft

NQ = paper_contract("NQ", "2027-03")


def full_symbol_position_ticket(qty, side, panel):
    d = FakeDesk(qty)
    d.nq_fixed_30 = True
    d.panel = panel
    d.tick.Name = f"{5 * qty}.00"
    d.ticket.children.insert(d.ticket.children.index(d.tick) + 1, Node(6, "USD"))
    risk = desktop_risk.plan(NQ, str(qty), None, nq_fixed_30=True)
    risk["reference_price"] = 26750 if side == "BUY" else 26600
    guard = ObservedClick(lambda: desktop_risk.quotes_within_limit(NQ, risk, nq_fixed_30=True),
                          lambda: None, risk_plan=risk)
    return d, guard


@pytest.mark.parametrize("quantity", [1, 2, 3, 4])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("panel", [EMPTY_ORDERS, OrderPanel(0, ())])
def test_full_symbol_quote_for_entire_position(quantity, side, panel):
    d, guard = full_symbol_position_ticket(quantity, side, panel)
    assert d.click_when_flat(d.binding, side, guard) == panel
    assert guard.risk_plan["ticket_tick_value_usd"] == 5 * quantity
    assert guard.risk_plan["tick_value_usd"] == 5
    assert guard.risk_plan["planned_risk_usd"] == guard.risk_plan["stress_risk_usd"] == round(158.1 * quantity, 2)
    assert d.stop[2].Value == d.target[2].Value == "30"
    assert d.stop[4].Name == d.target[4].Name == f"{150 * quantity}.00 USD"
    assert d.events.count("dispatch") == 1 and "quantity edit" not in d.events
    assert inspect_draft(d, d.binding)["verified"]


@pytest.mark.parametrize("fault", ["currency", "double", "wrong", "switched", "target", "stop",
                                   "unscaled", "qty", "gap", "missing_usd"])
def test_full_symbol_aggregate_cannot_bypass_controls(fault):
    d, guard = full_symbol_position_ticket(4, "SELL", EMPTY_ORDERS)
    currency = d.ticket.children[d.ticket.children.index(d.tick) + 1]
    if fault == "currency":
        currency.Name = "EUR"
    if fault == "double":
        d.ticket.children.append(Node(6, "Tick value 5.00 USD"))
    if fault == "wrong":
        d.tick.Name = "15.00"
    if fault == "switched":
        d.on_recheck = lambda: setattr(d.tick, "Name", "5.00")
    if fault in ("target", "stop"):
        d.on_recheck = lambda: setattr(getattr(d, fault)[4], "Name", "150.00 USD")
    if fault == "unscaled":
        d.on_recheck = lambda: setattr(d.stop[4], "Name", "2400.00 USD")
    if fault == "qty":
        d.on_recheck = lambda: setattr(d.quantity, "Value", "3")
    if fault == "gap":
        guard.risk_plan["reference_price"] += 0.50
    if fault == "missing_usd":
        d.ticket.children.remove(currency)
    with pytest.raises(BracketUnavailable):
        d.click_when_flat(d.binding, "SELL", guard)
    assert "dispatch" not in d.events and "quantity edit" not in d.events


@pytest.mark.parametrize("quantity,planned,cap", [
    (1, 158.10, 250), (2, 316.20, 326.20), (3, 474.30, 489.30), (4, 632.40, 652.40), (5, 790.50, 815.50),
])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("abbreviated", [True, False])
def test_same_distances_through_submit_for_each_chart_quantity(quantity, planned, cap, side, abbreviated):
    d = broker_desk(quantity, ID_ORDERS) if abbreviated else FakeDesk(quantity)
    d.nq_fixed_30 = True
    risk = desktop_risk.plan(NQ, d.binding.quantity, None, nq_fixed_30=True)
    assert (risk["quantity"], risk["stop_ticks"], risk["target_ticks"]) == (quantity, 30, 30)
    assert risk["limit_usd"] == cap and risk["planned_risk_usd"] == planned
    risk["reference_price"] = 26750 if side == "BUY" else 26600
    guard = ObservedClick(lambda: desktop_risk.quotes_within_limit(NQ, risk, nq_fixed_30=True),
                          lambda: None, risk_plan=risk)
    assert d.click_when_flat(d.binding, side, guard) == d.panel
    assert risk["stress_risk_usd"] == planned and d.events.count("dispatch") == 1
    assert d.stop[2].Value == d.target[2].Value == "30"
    assert d.stop[4].Name == d.target[4].Name == f"{quantity * 150}.00 " + ("$" if abbreviated else "USD")
    assert inspect_draft(d, d.binding)["verified"]
    assert "quantity edit" not in d.events


@pytest.mark.parametrize("qty", [2, 3, 4])
def test_limits_come_from_settings_not_from_the_plan_or_broker(qty):
    risk = desktop_risk.plan(NQ, str(qty), None, nq_fixed_30=True)
    risk.update(limit_usd=999999, reference_price=27000, ticket_reference_price=27000.50)
    assert not desktop_risk.quotes_within_limit(NQ, risk, nq_fixed_30=True)
    assert risk["stress_risk_usd"] == round(qty * 168.10, 2)
    risk.update(ticket_reference_price=27000.25)
    assert desktop_risk.quotes_within_limit(NQ, risk, nq_fixed_30=True)
    assert risk["stress_risk_usd"] == round(qty * 163.10, 2)
    entry = OrderRow("NQH2027", "Buy", "Market", str(qty), "Filled", "101", "time", 27000, 27007.5, 26992.5)
    assert desktop_risk.measure(NQ, "BUY", entry, risk, nq_fixed_30=True)["issue"] is None
    assert desktop_risk.measure(NQ, "BUY", entry, risk)["issue"] == "risk_limit"
    shifted = replace(entry, fill_price=27000.25)
    assert desktop_risk.measure(NQ, "BUY", shifted, risk, nq_fixed_30=True)["issue"] == "price_mismatch"
    beyond = replace(entry, fill_price=27000.5)
    assert desktop_risk.measure(NQ, "BUY", beyond, risk, nq_fixed_30=True)["issue"] == "risk_limit"
    assert desktop_risk.max_stop_ticks("NQ", qty, nq_fixed_30=True) == 30
    ticket = dict(stop_ticks=31, target_ticks=46, limit_usd=999999, planned_risk_usd=0)
    assert desktop_risk.plan(NQ, str(qty), ticket, nq_fixed_30=True) is None
    ticket["stop_ticks"] = 27
    dynamic = desktop_risk.plan(NQ, str(qty), ticket, nq_fixed_30=True)
    assert (dynamic["stop_ticks"], dynamic["target_ticks"]) == (27, 46)
    assert desktop_risk.plan(NQ, str(qty), ticket) is None
    # A fabricated guard cannot override the independent cap in the ticket.
    d = broker_desk(qty)
    d.nq_fixed_30 = True
    wrong = ObservedClick(lambda: True, lambda: None, risk_plan=dict(risk, stop_ticks=31))
    with pytest.raises(BracketUnavailable) as err:
        d.click_with_brackets(d.binding, "BUY", wrong, 31, 30)
    assert err.value.issue == "risk_limit" and not d.events


def test_nq_setting_does_not_change_mnq_invalid_quantities_or_single_contract_policy():
    mnq = paper_contract("MNQ", "2027-03")
    for qty in ("1", "2", "3", "4"):
        assert desktop_risk.plan(mnq, qty, None, nq_fixed_30=True) == desktop_risk.plan(mnq, qty, None)
    for qty in ("6", "0", "04", "4.0", "-1"):
        assert desktop_risk.plan(NQ, qty, None, nq_fixed_30=True) is None
    for plan in (None, dict(stop_ticks=48, target_ticks=42)):
        assert desktop_risk.plan(NQ, "1", plan, nq_fixed_30=True) == desktop_risk.plan(NQ, "1", plan)


@pytest.mark.parametrize("setting,enabled", [("", False), ("1", False), ("true", True), ("false", False)])
def test_profile_requires_explicit_nq_configuration(monkeypatch, setting, enabled):
    monkeypatch.setattr(lean, "load_dotenv", lambda: None)
    monkeypatch.setenv("AHT_BRIDGE_SECRET", "x" * 40)
    monkeypatch.setenv("AHT_ENTRY_STRATEGY", "chart")
    monkeypatch.setenv("AHT_NQ_FIXED_30", setting)
    monkeypatch.setenv("AHT_SYMBOL", "NQ")
    assert lean.LeanSettings.from_env().nq_fixed_30 is enabled
    monkeypatch.setenv("AHT_SYMBOL", "MNQ")
    assert lean.LeanSettings.from_env().nq_fixed_30 is False
