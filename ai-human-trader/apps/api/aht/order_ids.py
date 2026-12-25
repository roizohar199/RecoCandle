"""Verify a complete TradingView bracket by identity, including both exit orders."""

from dataclasses import dataclass, replace
from math import isfinite

from .tradingview_desktop import ChartBinding, OrderPanel, OrderRow, Side, ticket_symbols


class Unlinked(ValueError):
    """There is no unique, consistent bracket for this dispatch."""


@dataclass(frozen=True)
class Bracket:
    entry: OrderRow
    stop: OrderRow
    target: OrderRow
    exit_order: OrderRow | None

    @property
    def ids(self) -> tuple[str, str, str]:
        return self.entry.order_id, self.stop.order_id, self.target.order_id

    @property
    def reduced_cancel(self) -> OrderRow | None:
        if self.exit_order is None:
            return None
        other = self.stop if self.exit_order == self.target else self.target
        return other if other.quantity != self.entry.quantity else None


def _filled(row: OrderRow, timed: bool) -> bool:
    return (row.status.casefold() == "filled"
            and (row.filled_quantity == row.quantity or (timed and not row.filled_quantity))
            and (row.remaining_quantity == "0" or (timed and not row.remaining_quantity))
            and row.fill_price is not None
            and isfinite(row.fill_price) and 0 < row.fill_price <= 10_000_000)


def _unfilled(row: OrderRow) -> bool:
    return (row.fill_price is None and row.filled_quantity in ("", "0")
            and row.remaining_quantity in ("", row.quantity))


def _symbol(symbol: str, dated: str) -> bool:
    # Only resolve a broker's one-digit year inside the already bound dated chart.
    return symbol.removeprefix("CME_MINI:") in ticket_symbols(dated)


def pending_rows(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side,
                 prior: tuple[OrderRow, ...] = ()) -> tuple[OrderRow, ...]:
    """Accept only a growing, non-conflicting set of broker rows, never proof of protection."""
    if (not before.can_prepare_ticket or not (before.id_columns or before.empty_placeholder)
            or not panel.id_columns or panel.protection_columns or panel.empty_placeholder
            or panel.positions not in (0, 1)):
        raise Unlinked("grid_schema")
    rows = {r.order_id: r for r in panel.orders}
    if len(rows) != len(panel.orders) or not all(rows):
        raise Unlinked("duplicate_id")
    for old in before.orders:
        if rows.pop(old.order_id, None) != old:
            raise Unlinked("history_changed")
    kinds = {r.kind.casefold() for r in rows.values()}
    if len(kinds) != len(rows) or kinds - {"market", "stop loss", "take profit"}:
        raise Unlinked("extra_orders")
    opposite = "BUY" if side == "SELL" else "SELL"
    for row in rows.values():
        market = row.kind.casefold() == "market"
        if (not _symbol(row.symbol, binding.symbol) or row.side.upper() != (side if market else opposite)
                or row.quantity != binding.quantity):
            raise Unlinked("identity_conflict")
        state = row.status.casefold()
        if state not in {"pending", "pending new", "inactive", "working", "partially filled",
                         "filled", "cancelled", "canceled"}:
            raise Unlinked("order_status")
        if market and (state in {"cancelled", "canceled"} or row.stop_trigger is not None
                       or row.limit_price is not None):
            raise Unlinked("market_conflict")
        if state == "filled" and (row.filled_quantity not in ("", row.quantity)
                                  or row.remaining_quantity not in ("", "0")):
            raise Unlinked("fill_count")
        if not market and state != "filled" and not _unfilled(row):
            raise Unlinked("partial_exit")
    for a in prior:
        b = rows.get(a.order_id)
        if b is None or (a.symbol, a.kind, a.side, a.quantity) != (b.symbol, b.kind, b.side, b.quantity):
            raise Unlinked("order_replaced")
        if a.status.casefold() in {"cancelled", "canceled", "filled"} and a.status != b.status:
            raise Unlinked("status_reversed")
        if a.status.casefold() == "filled" and (a.fill_price is not None and a.fill_price != b.fill_price
                or a.filled_quantity and a.filled_quantity != b.filled_quantity
                or a.remaining_quantity and a.remaining_quantity != b.remaining_quantity):
            raise Unlinked("fill_changed")
        if (a.stop_trigger is not None and a.stop_trigger != b.stop_trigger
                or a.limit_price is not None and a.limit_price != b.limit_price):
            raise Unlinked("price_changed")
        if not (panel.flat and b.stop_loss is None and b.take_profit is None) and (
                a.stop_loss is not None and a.stop_loss != b.stop_loss
                or a.take_profit is not None and a.take_profit != b.take_profit):
            raise Unlinked("parent_changed")
    return tuple(rows.values())


def awaiting_activation(rows: tuple[OrderRow, ...]) -> bool:
    """For pending_rows only. Permit another read, never an edit or a new order."""
    by_kind = {row.kind.casefold(): row for row in rows}
    if len(rows) != 3 or set(by_kind) != {"market", "stop loss", "take profit"}:
        return False
    entry, stop, target = by_kind["market"], by_kind["stop loss"], by_kind["take profit"]
    states = {stop.status.casefold(), target.status.casefold()}
    return (_filled(entry, False) and "inactive" in states and states <= {"inactive", "working"}
            and stop.symbol == target.symbol == entry.symbol
            and all(_unfilled(row) and row.take_profit is None and row.stop_loss is None
                    for row in (stop, target))
            and stop.limit_price is None and target.stop_trigger is None
            and entry.stop_loss is not None and entry.take_profit is not None
            and (entry.stop_loss, entry.take_profit) == (stop.stop_trigger, target.limit_price))


def confirmed_market(rows: tuple[OrderRow, ...], binding: ChartBinding) -> OrderRow | None:
    """Record the fill independently. Never copy unverified parent exit prices."""
    entry = next((r for r in rows if r.kind.casefold() == "market"), None)
    if entry is None or not _filled(entry, False):
        return None
    return replace(entry, symbol=binding.symbol, stop_loss=None, take_profit=None)


def journal_fill(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side) -> OrderRow | None:
    """An invalid exit must not hide a proven fill. This result is for history only."""
    old = {r.order_id for r in before.orders}
    fresh = [r for r in panel.orders if r.order_id not in old]
    kinds = {r.kind.casefold() for r in fresh}
    if (len(kinds) != len(fresh) or len(set(r.order_id for r in panel.orders)) != len(panel.orders)
            or "market" not in kinds or kinds - {"market", "take profit", "stop loss"}):
        return None
    market_grid = replace(panel, orders=tuple(r for r in panel.orders
                                              if r.order_id in old or r.kind.casefold() == "market"))
    try:
        market = pending_rows(before, market_grid, binding, side)
    except Unlinked:
        return None
    return confirmed_market(market, binding)


def reconcile(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side,
              pinned: Bracket | None, *, timed: bool = False) -> Bracket | None:
    """Return None only while awaiting the first rows. Never match by update time or row order."""
    if (not before.can_prepare_ticket or (not before.empty_placeholder and before.id_columns != panel.id_columns)
            or panel.id_columns == timed or panel.protection_columns != timed or panel.empty_placeholder):
        raise Unlinked("bracket_link")
    old = {row.order_id: row for row in before.orders}
    now = {row.order_id: row for row in panel.orders}
    if (len(old) != len(before.orders) or len(now) != len(panel.orders) or not all(now)
            or any(now.get(key) != row for key, row in old.items())):
        raise Unlinked("bracket_link")
    fresh = [row for key, row in now.items() if key not in old]
    if not fresh and not panel.positions and pinned is None:
        return None
    by_kind = {row.kind.casefold(): row for row in fresh}
    if len(fresh) != 3 or set(by_kind) != {"market", "stop loss", "take profit"}:
        raise Unlinked("bracket_link")
    entry, stop, target = by_kind["market"], by_kind["stop loss"], by_kind["take profit"]
    # The time-based grid does not provide fill counts. Require the full symbol, all
    # three IDs and the same immutable placement time as well as the Filled status.
    if timed and (entry.symbol.removeprefix("CME_MINI:") != binding.symbol or not entry.placed_at
                  or any(row.placed_at != entry.placed_at for row in fresh)
                  or (pinned and entry.placed_at != pinned.entry.placed_at)):
        raise Unlinked("bracket_link")
    if entry.quantity != binding.quantity:
        raise Unlinked("wrong_quantity")
    if any(row.quantity != binding.quantity for row in (stop, target)):
        # Some ID grids show only the residual quantity on the cancelled sibling.
        # Never infer a close from it. Require a previously verified full working
        # pair, a flat grid, and an independently complete opposite fill.
        if (timed or not panel.flat or pinned is None or pinned.exit_order is not None
                or pinned.entry.quantity != binding.quantity or not _filled(pinned.entry, False)
                or any(r.status.casefold() != "working" or r.quantity != binding.quantity
                       or not _unfilled(r) for r in (pinned.stop, pinned.target))):
            raise Unlinked("wrong_quantity")
        for child, sibling in ((stop, target), (target, stop)):
            if child.quantity == binding.quantity:
                continue
            if (child.status.casefold() not in {"cancelled", "canceled"} or not _unfilled(child)
                    or child.quantity not in {"1", "2", "3", "4"} or binding.quantity not in {"2", "3", "4", "5"}
                    or int(child.quantity) >= int(binding.quantity) or sibling.quantity != binding.quantity
                    or not _filled(sibling, False)):
                raise Unlinked("wrong_quantity")
    opposite = "SELL" if side == "BUY" else "BUY"
    if (not _symbol(entry.symbol, binding.symbol) or entry.side.upper() != side or not _filled(entry, timed)
            or entry.stop_trigger is not None or entry.limit_price is not None
            or any(child.symbol != entry.symbol or child.side.upper() != opposite
                   or child.take_profit is not None or child.stop_loss is not None for child in (stop, target))
            or stop.limit_price is not None or target.stop_trigger is not None):
        raise Unlinked("bracket_link")
    sl, tp = stop.stop_trigger, target.limit_price
    if sl is None or tp is None:
        raise Unlinked("missing_brackets")
    # A completed trade can clear both parent prices. In that case use both
    # independent exit rows and still require the original risk/price checks.
    if (entry.stop_loss, entry.take_profit) != (sl, tp):
        if not (panel.flat and entry.stop_loss is None and entry.take_profit is None):
            raise Unlinked("price_mismatch")
    exit_order = None
    if panel.flat:
        filled = [row for row in (stop, target) if _filled(row, timed)]
        cancelled = [row for row in (stop, target) if row.status.casefold() in {"cancelled", "canceled"}
                     and _unfilled(row)]
        if len(filled) != 1 or len(cancelled) != 1:
            raise Unlinked("bracket_link")
        exit_order = filled[0]
        if exit_order is target and (exit_order.fill_price is None or (
                exit_order.fill_price < tp if side == "BUY" else exit_order.fill_price > tp)):
            raise Unlinked("price_mismatch")
    elif panel.positions != 1 or not all(
            row.status.casefold() == "working" and _unfilled(row) for row in (stop, target)):
        raise Unlinked("bracket_link")
    normalized = replace(entry, symbol=entry.symbol if timed else binding.symbol, stop_loss=sl, take_profit=tp)
    result = Bracket(normalized, stop, target, exit_order)
    if pinned:
        if result.ids != pinned.ids or pinned.stop.symbol != stop.symbol:
            raise Unlinked("bracket_link")
        if (sl, tp, entry.fill_price) != (pinned.stop.stop_trigger, pinned.target.limit_price, pinned.entry.fill_price):
            raise Unlinked("price_mismatch")
    return result
