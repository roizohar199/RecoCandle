"""Reconcile broker tables without a placement time. The workstation is an in-memory double."""

from dataclasses import replace

import pytest
from test_desktop_risk import CHART, EMPTY_ORDERS, workstation

from aht.lean import Signal
from aht.tradingview_desktop import OrderPanel, OrderRow

FOUR = replace(CHART, quantity="4")
STOP, TARGET = 26997.5, 27007.5


def broker_panel(positions, *rows):
    return OrderPanel(positions, rows, protection_columns=False, id_columns=True)


def working_orders():
    return (
        OrderRow("NQH7", "Buy", "Market", "4", "Filled", "101", fill_price=27000,
                 stop_loss=STOP, take_profit=TARGET, filled_quantity="4", remaining_quantity="0"),
        OrderRow("NQH7", "Sell", "Stop Loss", "4", "Working", "102", stop_trigger=STOP),
        OrderRow("NQH7", "Sell", "Take Profit", "4", "Working", "103", limit_price=TARGET),
    )


def closed_orders(stopped=False):
    entry, stop, target = working_orders()
    # On this broker, the parent displays no protective prices once the position closes.
    entry = replace(entry, stop_loss=None, take_profit=None)
    fill = dict(status="Filled", filled_quantity="4", remaining_quantity="0")
    if stopped:
        return entry, replace(stop, **fill, fill_price=STOP - .25), replace(target, status="Cancelled")
    return entry, replace(stop, status="Cancelled"), replace(target, **fill, fill_price=TARGET)


def old_order():
    return replace(working_orders()[0], order_id="100")


async def dispatch(tmp_path, *, before=None):
    desk, table, now = workstation(tmp_path)
    desk.binding = FOUR
    table.view = before or broker_panel(0, old_order())
    previous = table.view.orders
    assert table.view.can_prepare_ticket
    assert await desk._ready_for_entry(table, FOUR, desk.epoch)

    def submit(binding, side, guard):
        assert binding == FOUR and guard() and guard.risk_plan["quantity"] == 4
        guard.before_dispatch()
        table.clicks.append(side)
        return table.view

    table.click_when_flat = submit
    await desk._click_desktop(table, FOUR, Signal(action="BUY", setup="other"), now, "test", None)
    await desk.dispatch_writer
    assert table.clicks == ["BUY"]
    assert desk.pending_entry.prior_orders == frozenset(o.order_id for o in previous)
    return desk, table, previous


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("stopped", [True, False])
async def test_id_only_bracket_reconciles_four_contracts_and_resumes(tmp_path, first, stopped):
    desk, table, previous = await dispatch(tmp_path, before=EMPTY_ORDERS if first else None)
    table.view = broker_panel(1, *working_orders(), *previous)
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat"
    risk = desk.pending_entry.execution_observation["risk_fill"]
    assert risk["issue"] is None and risk["planned_risk_usd"] == 232.40
    assert (risk["quantity"], risk["stop_ticks"], risk["target_ticks"]) == (4, 10, 30)

    # Changing row order must not change the link to the original entry.
    table.view = broker_panel(0, *previous, *reversed(closed_orders(stopped)))
    assert await desk._ready_for_entry(table, FOUR, desk.epoch)
    assert desk.mode == "desktop_continuous" and not desk.desktop_cancel.is_set()
    assert desk.pending_entry is None and table.clicks == ["BUY"]
    [record] = desk.entry_review.page(1)["entries"]
    assert record["closed"] and record["order_id"] == "101" and record["quantity"] == 4
    assert record["symbol"] == FOUR.symbol
    assert record["entry_placed_at"] is None and record["entry_fill_time_displayed"] is None
    assert (record["stop_price"], record["target_price"]) == (STOP, TARGET)
    assert record["exit_order_id"] == ("102" if stopped else "103")
    assert record["gross_pnl_usd"] == (-220 if stopped else 600)


@pytest.mark.parametrize("stopped", [True, False])
async def test_first_observation_can_be_a_completed_bracket_without_parent_levels(tmp_path, stopped):
    desk, table, previous = await dispatch(tmp_path)
    table.view = broker_panel(0, *previous, *closed_orders(stopped))
    assert await desk._ready_for_entry(table, FOUR, desk.epoch)
    [record] = desk.entry_review.page(1)["entries"]
    assert record["closed"] and record["exit_order_id"] == ("102" if stopped else "103")
    assert (record["stop_price"], record["target_price"]) == (STOP, TARGET)
    risk = record["execution_observation"]["risk_fill"]
    assert risk["issue"] is None and risk["planned_risk_usd"] == 232.40
    assert (risk["link_method"], risk["stop_order_id"], risk["target_order_id"]) == ("order_ids", "102", "103")
    assert not desk.pending_entry and not desk.desktop_cancel.is_set()


@pytest.mark.parametrize("id_first", [True, False])
async def test_preflight_schema_cannot_change_after_dispatch(tmp_path, id_first):
    # Both snapshots are individually readable, but they use incompatible linking rules.
    previous = old_order()
    classic = replace(previous, symbol=FOUR.symbol, placed_at="old")
    before = broker_panel(0, previous) if id_first else OrderPanel(0, (classic,))
    desk, table, _ = await dispatch(tmp_path, before=before)
    if id_first:
        rows = tuple(replace(o, symbol=FOUR.symbol, placed_at="new") for o in working_orders())
        table.view = OrderPanel(1, (classic, *rows))
    else:
        table.view = broker_panel(1, previous, *working_orders())
    await desk.observe()
    assert desk.desktop_cancel.is_set() and desk.status == "adaptive_protection"
    assert table.clicks == ["BUY"]


@pytest.mark.parametrize("fault", [
    "missing_stop", "missing_old_id", "duplicate", "reused", "extra_market", "extra_terminal",
    "wrong_contract", "partial", "child_quantity", "child_fill", "wrong_side", "inactive",
    "missing_stop_price", "parent_mismatch", "swapped_levels", "over_cap", "no_id_columns",
])
async def test_new_bracket_must_be_complete_unique_and_within_plan(tmp_path, fault):
    desk, table, previous = await dispatch(tmp_path)
    entry, stop, target = working_orders()
    if fault == "duplicate":
        target = replace(target, order_id=stop.order_id)
    elif fault == "reused":
        stop = replace(stop, order_id=previous[0].order_id)
        previous = ()
    elif fault == "missing_old_id":
        previous = ()
    elif fault == "wrong_contract":
        target = replace(target, symbol="NQH8")
    elif fault == "partial":
        entry = replace(entry, filled_quantity="3", remaining_quantity="1")
    elif fault == "child_quantity":
        target = replace(target, quantity="1")
    elif fault == "child_fill":
        stop = replace(stop, filled_quantity="1", remaining_quantity="3")
    elif fault == "wrong_side":
        stop = replace(stop, side="Buy")
    elif fault == "inactive":
        target = replace(target, status="Inactive")
    elif fault == "missing_stop_price":
        stop = replace(stop, stop_trigger=None)
    elif fault == "parent_mismatch":
        entry = replace(entry, take_profit=TARGET + .25)
    elif fault == "swapped_levels":
        stop = replace(stop, stop_trigger=TARGET)
        target = replace(target, limit_price=STOP)
    elif fault == "over_cap":
        # Slippage of one extra tick pushes the observed risk above $250 for four contracts.
        entry = replace(entry, fill_price=27000.25)
    rows = (entry, target) if fault == "missing_stop" else (entry, stop, target)
    if fault == "extra_market":
        rows += (replace(entry, order_id="104"),)
    elif fault == "extra_terminal":
        rows += (replace(target, order_id="104", status="Cancelled"),)
    table.view = broker_panel(1, *previous, *rows)
    if fault == "no_id_columns":
        table.view = replace(table.view, id_columns=False)
    await desk.observe()
    assert desk.desktop_cancel.is_set() and desk.status == "adaptive_protection"
    assert table.clicks == ["BUY"]


@pytest.mark.parametrize("fault", [
    "swapped_ids", "replacement", "missing", "moved", "both_filled", "both_cancelled", "partial_exit",
])
async def test_flat_panel_cannot_release_pinned_bracket_on_inconsistent_exit(tmp_path, fault):
    desk, table, previous = await dispatch(tmp_path)
    table.view = broker_panel(1, *previous, *working_orders())
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat"
    entry, stop, target = closed_orders()
    if fault == "swapped_ids":
        stop, target = replace(stop, order_id=target.order_id), replace(target, order_id=stop.order_id)
    elif fault == "replacement":
        stop = replace(stop, order_id="104")
    elif fault == "moved":
        stop = replace(stop, stop_trigger=STOP + .25)
    elif fault == "both_filled":
        stop = closed_orders(stopped=True)[1]
    elif fault == "both_cancelled":
        target = closed_orders(stopped=True)[2]
    elif fault == "partial_exit":
        target = replace(target, filled_quantity="2", remaining_quantity="2")
    rows = (entry, target) if fault == "missing" else (entry, stop, target)
    table.view = broker_panel(0, *previous, *rows)
    assert not await desk._ready_for_entry(table, FOUR, desk.epoch)
    assert desk.desktop_cancel.is_set() and desk.status == "adaptive_protection"
    assert table.clicks == ["BUY"]


async def test_protection_lock_only_tracks_the_original_exit_without_resuming(tmp_path):
    desk, table, previous = await dispatch(tmp_path)
    entry, stop, target = working_orders()
    table.view = broker_panel(1, *previous, entry, stop, target)
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat"
    table.view = broker_panel(1, *previous, entry, target)
    await desk.observe()
    assert desk.desktop_cancel.is_set() and desk.status == "adaptive_protection"

    entry, stop, target = closed_orders()
    table.view = broker_panel(0, *previous, entry, stop, replace(target, order_id="104"))
    await desk.observe()
    [record] = desk.entry_review.page(1)["entries"]
    assert not record["closed"] and record["exit_order_id"] is None
    assert desk.pending_entry and desk.desktop_cancel.is_set()

    table.view = broker_panel(0, *previous, entry, stop, target)
    await desk.observe()
    [record] = desk.entry_review.page(1)["entries"]
    assert record["closed"] and record["exit_order_id"] == "103"
    assert record["gross_pnl_usd"] == 600
    assert not desk.pending_entry and desk.desktop_cancel.is_set()
    assert desk.status == "adaptive_protection" and table.clicks == ["BUY"]


@pytest.mark.parametrize("n", [1, 2])
@pytest.mark.parametrize("change", ["complete", "changed_id", "changed_price", "still_missing", "unavailable"])
async def test_first_rows_can_finish_loading_without_another_click(tmp_path, n, change):
    desk, table, previous = await dispatch(tmp_path)
    entry, stop, target = working_orders()
    first = broker_panel(1, *previous, *(entry, stop)[:n])
    calls = []

    def read(binding, restore):
        calls.append(restore)
        if len(calls) == 1:
            return first
        assert restore is None
        if change == "unavailable":
            raise RuntimeError("view changed")
        if change == "still_missing":
            return first
        updated = entry
        if change == "changed_id":
            updated = replace(entry, order_id="888")
        elif change == "changed_price":
            updated = replace(entry, fill_price=26999.75)
        return broker_panel(1, *previous, target, updated, stop)

    table.order_panel = read
    await desk.observe()
    assert len(calls) == 2 and calls[1] is None and table.clicks == ["BUY"]
    if change == "complete":
        assert desk.status == "desktop_waiting_for_flat" and not desk.desktop_cancel.is_set()
        assert desk.pending_entry.id_bracket.ids == ("101", "102", "103")
    else:
        assert desk.status == "adaptive_protection" and desk.desktop_cancel.is_set()
