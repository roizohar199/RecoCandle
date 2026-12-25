"""Match a separate closing Market execution to an already verified desktop position."""

from dataclasses import replace
from datetime import datetime
from math import isfinite
from typing import Any

from .order_ids import Bracket, Unlinked, awaiting_activation
from .tradingview_desktop import ChartBinding, OrderPanel, OrderRow, Side, ticket_symbols

CANCELLED = {"cancelled", "canceled"}


def same_flat(first: OrderPanel, second: OrderPanel) -> bool:
    return (first.flat and second.flat and first.id_columns == second.id_columns
            and first.protection_columns == second.protection_columns and not second.empty_placeholder
            and len(first.orders) == len(second.orders) and set(first.orders) == set(second.orders))


def candidate(panel: OrderPanel, prior: frozenset[str], entry_id: str) -> bool:
    rows = [row for row in panel.orders if row.order_id not in prior and row.order_id != entry_id]
    return (any(row.kind.casefold() == "market" for row in rows)
            or sum(row.status.casefold() in CANCELLED for row in rows) >= 2)


def incomplete(panel: OrderPanel, prior: frozenset[str], entry_id: str) -> bool:
    """The table can publish both cancellations just before the independent closing fill."""
    rows = [r for r in panel.orders if r.order_id not in prior and r.order_id != entry_id]
    cancelled = [r for r in rows if r.status.casefold() in CANCELLED]
    if len(cancelled) != 2 or {r.kind.casefold() for r in cancelled} != {"stop loss", "take profit"}:
        return False
    if len(rows) == 2:
        return True
    return len(rows) == 3 and any(
        r.kind.casefold() == "market" and r.status.casefold() == "filled"
        and (r.fill_price is None or (panel.id_columns and (not r.filled_quantity or not r.remaining_quantity)))
        for r in rows)


def _filled(row: OrderRow, by_id: bool) -> bool:
    return (row.kind.casefold() == "market" and row.status.casefold() == "filled"
            and row.fill_price is not None and isfinite(row.fill_price) and 0 < row.fill_price <= 10_000_000
            and row.limit_price is None and row.stop_trigger is None
            and (row.filled_quantity == row.quantity or (not by_id and not row.filled_quantity))
            and (row.remaining_quantity == "0" or (not by_id and not row.remaining_quantity)))


def _cancelled(row: OrderRow) -> bool:
    return (row.status.casefold() in CANCELLED and row.fill_price is None
            and row.filled_quantity in ("", "0") and row.remaining_quantity in ("", row.quantity)
            and row.take_profit is None and row.stop_loss is None)


def _rejected_market(row: OrderRow, symbol: str, opposite: str) -> bool:
    """Only an unexecuted broker rejection can accompany a separate full close."""
    return (row.status.casefold() == "rejected" and row.kind.casefold() == "market"
            and row.symbol == symbol and row.side.upper() == opposite
            and row.quantity.isascii() and row.quantity.isdecimal() and not row.quantity.startswith("0")
            and row.filled_quantity in ("", "0") and row.remaining_quantity in ("", "0", row.quantity)
            and row.fill_price is None and not row.fill_time and row.limit_price is None
            and row.stop_trigger is None and row.take_profit is None and row.stop_loss is None)


def evidence(panel: OrderPanel, prior: frozenset[str]) -> dict[str, Any]:
    """Called only after the full, unfiltered ledger matched on both reads."""
    proof: dict[str, Any] = {"order_type": "Market", "verified_flat_reads": 2}
    cancelled = {}
    for row in panel.orders:
        if row.order_id in prior:
            continue
        if row.status.casefold() == "rejected":
            proof.update(rejected_order_id=row.order_id, rejected_quantity=row.quantity)
        elif _cancelled(row):
            cancelled[row.kind.casefold()] = row.order_id
    if set(cancelled) == {"stop loss", "take profit"}:
        proof.update(method="opposite_market_fill", cancelled_stop_id=cancelled["stop loss"],
                     cancelled_target_id=cancelled["take profit"])
    return proof


def inactive_close(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side,
                   prior: tuple[OrderRow, ...]) -> Bracket | None:
    """Prior rows were checked by pending_rows. Never use an inactive pair for editing."""
    if not panel.id_columns or not panel.flat or not awaiting_activation(prior):
        return None
    by_kind = {row.kind.casefold(): row for row in prior}
    pair = Bracket(by_kind["market"], by_kind["stop loss"], by_kind["take profit"], None)
    try:
        match_pinned_close(before, panel, binding, side, pair)
    except Unlinked:
        return None
    # The caller must still verify the full close on a second independent read.
    return pair


def reconcile(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side,
              entry_id: str, verified: dict[str, Any]) -> Bracket:
    """Require four linked rows. The caller separately confirms a second flat snapshot."""
    if not verified or verified.get("issue"):
        raise Unlinked("bracket_link")
    return _match(before, panel, binding, side, entry_id, verified)


def match_pinned_close(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side,
                       pinned: Bracket) -> Bracket:
    """A separate closing fill can resolve a previously observed, shifted working pair."""
    if pinned.exit_order or panel.id_columns != (not pinned.entry.placed_at):
        raise Unlinked("bracket_link")
    identity = dict(quantity=pinned.entry.quantity, entry_symbol=pinned.entry.symbol,
                    entry_placed_at=pinned.entry.placed_at, fill_price=pinned.entry.fill_price,
                    stop_order_id=pinned.stop.order_id, stop_price=pinned.stop.stop_trigger,
                    target_order_id=pinned.target.order_id, target_price=pinned.target.limit_price,
                    link_method="order_ids" if panel.id_columns else "placing_time")
    result = _match(before, panel, binding, side, pinned.entry.order_id, identity)
    if result.stop.symbol != pinned.stop.symbol:
        raise Unlinked("bracket_link")
    return result


def _match(before: OrderPanel, panel: OrderPanel, binding: ChartBinding, side: Side,
           entry_id: str, verified: dict[str, Any]) -> Bracket:
    if (not before.can_prepare_ticket or not panel.flat or panel.empty_placeholder
            or panel.id_columns == panel.protection_columns
            or (not before.empty_placeholder and before.id_columns != panel.id_columns)
            or panel.id_columns != (verified.get("link_method") == "order_ids")):
        raise Unlinked("bracket_link")
    old = {row.order_id: row for row in before.orders}
    now = {row.order_id: row for row in panel.orders}
    if (not all(now) or len(now) != len(panel.orders) or len(old) != len(before.orders)
            or any(now.get(key) != row for key, row in old.items())):
        raise Unlinked("bracket_link")
    fresh = {key: row for key, row in now.items() if key not in old}
    entry = fresh.pop(entry_id, None)
    stop = fresh.pop(verified.get("stop_order_id", ""), None)
    target = fresh.pop(verified.get("target_order_id", ""), None)
    if not entry or not stop or not target:
        raise Unlinked("bracket_link")
    opposite = "SELL" if side == "BUY" else "BUY"
    # Orders All retains a failed reversal alongside the later closing fill.
    # Narrow only the candidates, never the two snapshots or the pinned IDs.
    if panel.id_columns and len(fresh) == 2:
        fresh = {key: row for key, row in fresh.items()
                 if not _rejected_market(row, entry.symbol, opposite)}
    if len(fresh) != 1:
        raise Unlinked("bracket_link")
    close = next(iter(fresh.values()))
    if (str(verified.get("quantity")) != binding.quantity
            or any(row.quantity != binding.quantity for row in (entry, stop, target, close))):
        raise Unlinked("wrong_quantity")
    if (entry.symbol.removeprefix("CME_MINI:") not in ticket_symbols(binding.symbol)
            or entry.side.upper() != side or not _filled(entry, panel.id_columns)
            or any(r.symbol != entry.symbol or r.side.upper() != opposite for r in (stop, target, close))
            or stop.kind.casefold() != "stop loss" or target.kind.casefold() != "take profit"
            or stop.limit_price is not None or target.stop_trigger is not None
            or not _cancelled(stop) or not _cancelled(target)
            or not _filled(close, panel.id_columns) or close.stop_loss is not None or close.take_profit is not None):
        raise Unlinked("bracket_link")
    if not panel.id_columns:
        if (entry.symbol != verified.get("entry_symbol") or entry.placed_at != verified.get("entry_placed_at")
                or stop.placed_at != entry.placed_at or target.placed_at != entry.placed_at):
            raise Unlinked("bracket_link")
        try:
            if datetime.fromisoformat(close.placed_at) < datetime.fromisoformat(entry.placed_at):
                raise Unlinked("bracket_link")
        except (TypeError, ValueError) as exc:
            raise Unlinked("bracket_link") from exc
    sl, tp = stop.stop_trigger, target.limit_price
    if (sl is None or tp is None or (entry.stop_loss, entry.take_profit) not in ((sl, tp), (None, None))
            or (entry.fill_price, sl, tp) != (verified.get("fill_price"), verified.get("stop_price"),
                                             verified.get("target_price"))):
        raise Unlinked("price_mismatch")
    # Some grids clear parent prices after closing. Preserve the originally verified pair in history.
    original = replace(entry, symbol=binding.symbol if panel.id_columns else entry.symbol, stop_loss=sl, take_profit=tp)
    return Bracket(original, stop, target, replace(close, kind="Manual"))
