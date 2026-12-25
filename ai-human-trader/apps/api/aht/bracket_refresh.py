"""Recognize a partially rendered Orders grid. Only a complete new read can verify a trade."""

from .tradingview_desktop import ChartBinding, OrderPanel, OrderRow, Side, ticket_symbols

_EXITS = {"stop loss", "take profit"}
_CANCELLED = {"cancelled", "canceled"}
_PENDING = {"pending", "inactive", "pending cancel", "pending new"}


def exit_ids(panel: OrderPanel, entry: OrderRow, prior: frozenset[str]) -> dict[str, str] | None:
    """Pin both timestamps and IDs even on grids where only the timestamp was required."""
    rows = [row for row in panel.orders if row.order_id not in prior and row.order_id != entry.order_id]
    ids = {row.kind.casefold(): row.order_id for row in rows}
    opposite = "sell" if entry.side.casefold() == "buy" else "buy"
    if (len(rows) != 2 or set(ids) != _EXITS or len(set(ids.values())) != 2
            or any(not r.order_id or r.placed_at != entry.placed_at or r.side.casefold() != opposite
                   or r.symbol != entry.symbol or r.quantity != entry.quantity for r in rows)):
        return None
    return {"stop_order_id": ids["stop loss"], "target_order_id": ids["take profit"],
            "entry_placed_at": entry.placed_at, "entry_symbol": entry.symbol}


def transition(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side) -> str | None:
    """Only retry plausible changes in the rows of this single submitted order."""
    if (not before.can_prepare_ticket or panel.positions not in (0, 1)
            or panel.protection_columns == panel.id_columns
            or (not before.empty_placeholder and before.id_columns != panel.id_columns)):
        return None
    old = set(before.orders)
    if not old.issubset(panel.orders):
        return None
    rows = [row for row in panel.orders if row not in old]
    kinds = {row.kind.casefold(): row for row in rows}
    if ("market" not in kinds or len(kinds) != len(rows) or set(kinds) - _EXITS != {"market"}
            or len({row.order_id for row in panel.orders}) != len(panel.orders)):
        return None
    entry = kinds.pop("market")
    if (entry.status.casefold() != "filled" or entry.fill_price is None or entry.side.upper() != side
            or entry.symbol.removeprefix("CME_MINI:") not in ticket_symbols(binding.symbol)
            or (panel.id_columns and (entry.filled_quantity != entry.quantity or entry.remaining_quantity != "0"))
            or (panel.protection_columns and not entry.placed_at)
            or any(not r.order_id or r.quantity != binding.quantity or r.symbol != entry.symbol
                   or r.placed_at != entry.placed_at for r in rows)):
        return None
    opposite = "sell" if side == "BUY" else "buy"
    for kind, row in kinds.items():
        if (row.side.casefold() != opposite
                or row.status.casefold() not in _PENDING | _CANCELLED | {"filled", "working"}):
            return None
        if panel.id_columns and row.status.casefold() != "filled" and (
                row.filled_quantity not in ("", "0") or row.remaining_quantity not in ("", row.quantity)
                or row.fill_price is not None):
            return None
        price, planned = ((row.stop_trigger, entry.stop_loss) if kind == "stop loss"
                          else (row.limit_price, entry.take_profit))
        if price is not None and planned is not None and price != planned:
            return None
    if len(kinds) < 2:
        return "incomplete_rows"
    statuses = {row.status.casefold() for row in kinds.values()}
    if statuses == {"working"}:
        if panel.positions == 0:
            return "position_update"
        if None in (entry.stop_loss, entry.take_profit, kinds["stop loss"].stop_trigger,
                    kinds["take profit"].limit_price):
            return "incomplete_prices"
    elif statuses & _PENDING:
        return "pending_exits"
    elif "working" in statuses or (panel.positions and "filled" in statuses and statuses & _CANCELLED):
        return "exit_update"
    elif panel.flat and "filled" in statuses and statuses & _CANCELLED and any(
            row.status.casefold() == "filled" and row.fill_price is None for row in kinds.values()):
        return "exit_price"
    return None


def _consistent(first: OrderRow, last: OrderRow, closed: bool) -> bool:
    if (first.symbol, first.kind, first.side, first.quantity, first.placed_at) != (
            last.symbol, last.kind, last.side, last.quantity, last.placed_at):
        return False
    if first.status.casefold() in _CANCELLED | {"filled"}:
        if (first.status != last.status
                or (first.filled_quantity and first.filled_quantity != last.filled_quantity)
                or (first.remaining_quantity and first.remaining_quantity != last.remaining_quantity)):
            return False
    if first.status.casefold() == "working" and last.status.casefold() in _PENDING:
        return False
    for field in ("fill_price", "stop_trigger", "limit_price", "stop_loss", "take_profit"):
        value = getattr(first, field)
        if value is not None and value != getattr(last, field):
            if closed and first.kind.casefold() == "market" and field in ("stop_loss", "take_profit"):
                # Some ID-only grids clear the parent after an exit. Both children must still agree.
                if last.stop_loss is None and last.take_profit is None:
                    continue
            return False
    return True


def same_orders(before: OrderPanel, first: OrderPanel, last: OrderPanel, *, manual_transition: bool = False) -> bool:
    """Rows may appear and change status, never disappear or switch identity or price."""
    if (last.id_columns != first.id_columns or last.protection_columns != first.protection_columns
            or not set(before.orders).issubset(last.orders) or last.empty_placeholder):
        return False
    by_id = {row.order_id: row for row in last.orders}
    if len(by_id) != len(last.orders) or len(last.orders) != len(before.orders) + (4 if manual_transition else 3):
        return False
    if not all(row.order_id in by_id and _consistent(row, by_id[row.order_id],
                                                     last.flat and (last.id_columns or manual_transition))
               for row in first.orders):
        return False
    if manual_transition:
        # The caller must still validate all four rows against the pinned entry and confirm a stable flat grid.
        return True
    if last.flat and last.id_columns:
        old = {row.order_id for row in before.orders}
        legs = {row.kind.casefold(): row for row in last.orders if row.order_id not in old}
        if set(legs) != _EXITS | {"market"}:
            return False
        original = next((row for row in first.orders if row.order_id == legs["market"].order_id), None)
        if (not original or original.stop_loss not in (None, legs["stop loss"].stop_trigger)
                or original.take_profit not in (None, legs["take profit"].limit_price)):
            return False
    return True
