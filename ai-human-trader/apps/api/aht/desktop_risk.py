"""TradingView bracket checks. Dollar amounts use integer cents until display."""

from math import isfinite
from typing import Any

from .contracts import Contract
from .tradingview_desktop import TERMINAL_ORDERS, OrderPanel, OrderRow, Side

LIMIT_CENTS = 25_000
FEE_CENTS = 310
STOP_SLIPPAGE_TICKS = 1
FIXED_TICKS = 30
NQ_QUOTE_GAP_TICKS = 1
MAX_CONTRACTS = 5
TICK_CENTS = {"NQ": 500, "MNQ": 50}


def chart_quantity(value: str) -> int | None:
    """Accept only a canonical whole chart quantity. Never normalize or clamp an order size."""
    if not isinstance(value, str) or len(value) != 1 or not value.isascii() or not value.isdigit():
        return None
    return int(value) if 1 <= int(value) <= MAX_CONTRACTS else None


def _scaled_nq(instrument: str, quantity: int, nq_fixed_30: bool) -> bool:
    return (nq_fixed_30 is True and instrument == "NQ" and type(quantity) is int
            and 2 <= quantity <= MAX_CONTRACTS)


def limit_cents(instrument: str, quantity: int, *, nq_fixed_30: bool = False, fixed_pair: bool = True) -> int:
    """Reserve a quote gap only for the scaled fixed NQ pair, separately from stop slippage."""
    if _scaled_nq(instrument, quantity, nq_fixed_30):
        return _risk(TICK_CENTS["NQ"], FIXED_TICKS + (NQ_QUOTE_GAP_TICKS if fixed_pair else 0), quantity)
    return LIMIT_CENTS


def _fixed_pair(plan: dict[str, Any]) -> bool:
    return (plan.get("source") in ("fixed", "validated_setup")
            and plan.get("stop_ticks") == plan.get("target_ticks") == FIXED_TICKS)


def max_stop_ticks(instrument: str, quantity: int, *, nq_fixed_30: bool = False) -> int:
    """The quote reserve cannot be spent on a wider stop in the order ticket."""
    cap = limit_cents(instrument, quantity, nq_fixed_30=nq_fixed_30, fixed_pair=False)
    return (cap // quantity - FEE_CENTS) // TICK_CENTS[instrument] - STOP_SLIPPAGE_TICKS


def fixed_stop_ticks(instrument: str, quantity: int, *, nq_fixed_30: bool = False) -> int:
    if instrument == "NQ" and nq_fixed_30 is True:
        return FIXED_TICKS
    return min(FIXED_TICKS, max_stop_ticks(instrument, quantity))


def _risk(tick_cents: int, stop_ticks: int, quantity: int) -> int:
    return quantity * (FEE_CENTS + tick_cents * (stop_ticks + STOP_SLIPPAGE_TICKS))


def _price(value: float | None) -> bool:
    return (type(value) in (float, int) and value is not None and 0 < value <= 10_000_000
            and isfinite(value) and value * 4 == int(value * 4))


def plan(contract: Contract, quantity: str, ticket: dict[str, Any] | None, *,
         nq_fixed_30: bool = False) -> dict[str, Any] | None:
    """Size the fixed stop only. A structural stop must fit without changing its level."""
    tick = TICK_CENTS[contract.instrument]
    qty = chart_quantity(quantity)
    if qty is None or contract.tick_size != .25 or contract.tick_value * 100 != tick:
        return None
    if ticket is not None and "quantity" in ticket and (
        type(ticket["quantity"]) is not int or ticket["quantity"] != qty
    ):
        return None
    sl = (fixed_stop_ticks(contract.instrument, qty, nq_fixed_30=nq_fixed_30)
          if ticket is None else ticket.get("stop_ticks"))
    tp = FIXED_TICKS if ticket is None else ticket.get("target_ticks")
    if type(sl) is not int or type(tp) is not int or sl < 1 or tp < 1:
        return None
    cap = limit_cents(contract.instrument, qty, nq_fixed_30=nq_fixed_30,
                      fixed_pair=ticket is None or _fixed_pair(ticket))
    risk = _risk(tick, sl, qty)
    if risk > cap or max(sl, tp) > 48:
        return None
    return dict(stop_ticks=sl, target_ticks=tp, quantity=qty, tick_value_usd=tick / 100,
                fee_usd=FEE_CENTS * qty / 100, stop_slippage_ticks=STOP_SLIPPAGE_TICKS,
                planned_risk_usd=risk / 100, limit_usd=cap / 100,
                source=ticket.get("source", "adaptive") if ticket is not None else "fixed")


def prices(side: Side, bid: float | None, ask: float | None, risk: dict[str, Any]) -> dict[str, float] | None:
    if not (_price(bid) and _price(ask)) or bid is None or ask is None or bid > ask:
        return None
    ref, step = (ask, .25) if side == "BUY" else (bid, -.25)
    stop, target = ref - step * risk["stop_ticks"], ref + step * risk["target_ticks"]
    if not (_price(stop) and _price(target)) or min(stop, target) >= bid or max(stop, target) <= ask:
        return None
    return dict(reference_price=ref, stop_price=stop, target_price=target)


def quotes_within_limit(contract: Contract, risk: dict[str, Any], *, nq_fixed_30: bool = False) -> bool:
    """Allow for the fixed exits anchoring to either displayed price during submission."""
    ticket = risk.get("ticket_reference_price")
    if ticket is None:
        return True
    reference = risk.get("reference_price")
    if not _price(reference) or not _price(ticket) or reference is None:
        return False
    gap = int(abs(ticket - reference) * 4)
    worst = _risk(TICK_CENTS[contract.instrument], risk["stop_ticks"] + gap, risk["quantity"])
    risk.update(quote_gap_ticks=gap, stress_risk_usd=worst / 100)
    cap = limit_cents(contract.instrument, risk["quantity"], nq_fixed_30=nq_fixed_30, fixed_pair=_fixed_pair(risk))
    return gap < min(risk["target_ticks"], risk["stop_ticks"]) and worst <= cap


def measure(contract: Contract, side: Side, entry: OrderRow, plan: dict[str, Any], *,
            nq_fixed_30: bool = False) -> dict[str, Any]:
    """Use the displayed average fill, never the pre-click quote or the preset label."""
    fill, stop, target = entry.fill_price, entry.stop_loss, entry.take_profit
    quantity = (int(entry.quantity) if entry.quantity.isascii() and entry.quantity.isdigit()
                and len(entry.quantity) <= 8 else None)
    result: dict[str, Any] = dict(quantity=quantity, stop_ticks=None, target_ticks=None,
                                  planned_risk_usd=None, issue=None, stop_price=stop, target_price=target,
                                  fill_price=fill)
    if (quantity is None or chart_quantity(entry.quantity) is None or type(plan.get("quantity")) is not int
            or quantity != plan["quantity"]):
        return dict(result, issue="wrong_quantity")
    if fill is None or not _price(fill):
        return dict(result, issue="unverified_order")
    direction = 1 if side == "BUY" else -1
    strict = nq_fixed_30 and contract.instrument == "NQ" and _fixed_pair(plan)
    if strict:
        result.update(expected_stop_price=fill - direction * FIXED_TICKS * .25,
                      expected_target_price=fill + direction * FIXED_TICKS * .25)
    if stop is not None and _price(stop):
        sl = int((fill - stop) * direction * 4)
        result.update(stop_ticks=sl, shift_ticks=sl - plan["stop_ticks"])
        if sl > 0:
            risk = _risk(TICK_CENTS[contract.instrument], sl, int(entry.quantity))
            result["planned_risk_usd"] = risk / 100
            if risk > limit_cents(contract.instrument, quantity, nq_fixed_30=nq_fixed_30, fixed_pair=_fixed_pair(plan)):
                result["issue"] = "risk_limit"
    if target is not None and _price(target):
        result["target_ticks"] = int((target - fill) * direction * 4)
    sl, tp = result["stop_ticks"], result["target_ticks"]
    if result["issue"]:
        return result
    if sl is None or tp is None:
        return dict(result, issue="missing_brackets")
    # The quote-gap allowance is for preflight only. After execution a fixed
    # NQ bracket must be centred on the (tick-aligned) average fill itself.
    anchor = fill - direction * result["shift_ticks"] * .25
    allowed: set[float | None] = {fill}
    if not strict and plan["source"] == "fixed":
        allowed.update((plan.get("reference_price"), plan.get("ticket_reference_price")))
    if min(sl, tp) <= 0 or sl + tp != plan["stop_ticks"] + plan["target_ticks"] or anchor not in allowed:
        return dict(result, issue="price_mismatch")
    result["anchor_price"] = anchor
    return result


def translated_fixed_pair(plan: dict[str, Any], check: dict[str, Any]) -> bool:
    """Classify a post-fill translation only. This never authorizes submission or an open position."""
    sl, tp = check.get("stop_ticks"), check.get("target_ticks")
    return (_fixed_pair(plan) and check.get("issue") in {"risk_limit", "price_mismatch"}
            and check.get("quantity") == plan.get("quantity")
            and type(sl) is int and type(tp) is int and min(sl, tp) > 0
            and sl != FIXED_TICKS and sl + tp == 2 * FIXED_TICKS)


def protection_issue(entry: OrderRow, panel: OrderPanel, prior: frozenset[str]) -> str | None:
    """Require two independent matching working prices, not just the parent row."""
    if not panel.protection_columns:
        return "panel_unavailable"
    if not entry.placed_at or not entry.order_id or (not panel.flat and panel.positions != 1):
        return "unverified_order"
    if panel.flat:
        active = [row for row in panel.orders if row.order_id not in prior and row.order_id != entry.order_id
                  and row.symbol == entry.symbol and row.placed_at == entry.placed_at]
        statuses = {row.status.casefold() for row in active}
        if statuses not in ({"filled", "cancelled"}, {"filled", "canceled"}):
            return "unverified_order"
    else:
        active = [row for row in panel.orders if row.status.casefold() not in TERMINAL_ORDERS]
    if len(active) != 2 or {row.kind.casefold() for row in active} != {"stop loss", "take profit"}:
        return "missing_brackets"
    if len({entry.order_id, *(row.order_id for row in active)}) != 3:
        return "unverified_order"
    opposite = "sell" if entry.side.casefold() == "buy" else "buy"
    for order in active:
        if (not order.order_id or order.order_id in prior or order.symbol != entry.symbol
                or order.placed_at != entry.placed_at or order.side.casefold() != opposite
                or (not panel.flat and order.status.casefold() != "working")):
            return "missing_brackets"
        if order.quantity != entry.quantity:
            return "wrong_quantity"
        actual, expected = ((order.stop_trigger, entry.stop_loss) if order.kind.casefold() == "stop loss"
                            else (order.limit_price, entry.take_profit))
        if actual is None or expected is None:
            return "missing_brackets"
        if actual != expected:
            return "price_mismatch"
    return None
