"""No broker or UI access. Exercise the live adapter against synthetic UIA controls."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_fill_alignment import simulate_editor
from test_shifted_exit import submit
from test_tradingview_ticket import Node

from aht import desktop_risk, fill_alignment, order_ids


async def test_54_row_stop_lookup_handles_nested_chromium_text(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    editor, confirm, row, _, _ = simulate_editor(monkeypatch, bot, d)
    table = row.GetParentControl()
    header = table.children[0]
    # Replay the reported long, keeping the fake order IDs and a matching full-fill grid.
    base, entry, stop, target = d.panel.orders
    earlier = tuple(replace(base, order_id=f"older-{i}") for i in range(51))
    entry = replace(entry, fill_price=27601.50, stop_loss=27593, take_profit=27608)
    stop = replace(stop, stop_trigger=27593)
    target = replace(target, limit_price=27608)
    d.panel = replace(d.panel, orders=(*earlier, entry, stop, target))
    initial = replace(d.panel, positions=0, orders=earlier)
    bot.pending_entry = replace(bot.pending_entry, before_panel=initial, prior_orders=frozenset(
        order.order_id for order in earlier))
    bot.market.apply(bot.market.tick.model_copy(update={"last": 27601.50, "bid": 27601, "ask": 27601.5}))
    editor.children[5].Name = "27,601.50"

    def apply_once():
        d.events.append("amend")
        updated = replace(entry, stop_loss=27594, take_profit=27609)
        d.panel = replace(d.panel, orders=(*earlier, updated, replace(stop, stop_trigger=27594),
                                           replace(target, limit_price=27609)))
        d.document.children.remove(editor)
        d.hit = d.close

    confirm.action = apply_once
    other_rows = [Node(12, order.order_id) for order in d.panel.orders if order.order_id != stop.order_id]
    table.children = [header, *other_rows, row]
    table.GetFirstChildControl = lambda: header
    table.GetChildren = Mock(side_effect=AssertionError("Do not walk 54 rows for one cell"))
    cell = row.children[0]
    cell.ControlType = 12
    repeated = Node(6, cell.Name)
    repeated.GetParentControl = lambda: cell
    cell.children = [repeated]
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit["stage"] == audit["status"] == "verified" and "reason" not in audit
    assert (audit["stop_price"], audit["target_price"]) == (27594, 27609)
    assert audit["verified_working_reads"] == 2 and d.events.count("amend") == 1
    assert not bot.desktop_cancel.is_set()
    table.GetChildren.assert_not_called()


@pytest.mark.parametrize("by_id", [True, False])
async def test_reordered_but_unchanged_orders_can_be_verified(tmp_path, monkeypatch, by_id):
    bot, d = await submit(tmp_path, monkeypatch, by_id=by_id)
    simulate_editor(monkeypatch, bot, d)
    reads = []

    def fresh_panel(*_):
        reads.append("read")
        orders = d.panel.orders
        offset = len(reads) % len(orders)
        return replace(d.panel, orders=orders[offset:] + orders[:offset])

    d.order_panel = fresh_panel
    d._order_panel = lambda _: d.panel
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert len(reads) >= 4 and audit["stage"] == "verified"
    assert audit["method"] == "paired_editor" and audit["verified_working_reads"] == 2
    assert d.events.count("amend") == 1 and d.events.count("dispatch") == 1


@pytest.mark.parametrize("change", ["prior_fill", "duplicate", "missing", "positions", "schema", "blank_id"])
async def test_sort_does_not_hide_ledger_changes(tmp_path, monkeypatch, change):
    bot, d = await submit(tmp_path, monkeypatch)
    simulate_editor(monkeypatch, bot, d)
    a, b, c, e = d.panel.orders
    d.order_panel = lambda *_: d.panel
    d._order_panel = lambda _: {
        "prior_fill": replace(d.panel, orders=(e, c, b, replace(a, fill_price=27001))),
        "duplicate": replace(d.panel, orders=(e, c, b, e)),
        "missing": replace(d.panel, orders=(e, c, b)),
        "positions": replace(d.panel, positions=2, orders=(e, c, b, a)),
        "schema": replace(d.panel, protection_columns=False, orders=(e, c, b, a)),
        "blank_id": replace(d.panel, orders=(e, c, b, replace(a, order_id=""))),
    }[change]
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert (audit["stage"], audit["reason"]) == ("check_ledger", "ledger_changed")
    assert bot.desktop_cancel.is_set() and "open position" not in d.events and "amend" not in d.events
    if change in {"duplicate", "blank_id"}:
        bad = d._order_panel(None)
        assert not fill_alignment._same_ledger(bad, bad)


@pytest.mark.parametrize("failure,stage,reason", [
    ("input", "input_stamp", "manual_input"),
    ("old_ticket", "check_ticket", "ticket_unverified"),
    ("duplicate", "locate_stop", "ledger_changed"),
    ("wrong_column", "locate_stop", "ledger_changed"),
    ("missing_button", "locate_edit", "editor_unavailable"),
    ("wrong_form", "verify_original_exits", "editor_unverified"),
    ("unexpected_error", "refresh_orders", "provider_error"),
    ("input_before_invoke", "final_editor", "manual_input"),
    ("input_during_chart_read", "final_editor", "manual_input"),
    ("quote_during_chart_read", "final_editor", "book_unavailable"),
    ("late_edit", "final_editor", "editor_unverified"),
    ("timeout", "await_readback", "submit_unconfirmed"),
    ("partial", "verify_readback", "ledger_changed"),
])
async def test_blocked_editor_records_stage_without_repeating_action(tmp_path, monkeypatch, failure, stage, reason):
    bot, d = await submit(tmp_path, monkeypatch)
    editor, confirm, row, stop, _ = simulate_editor(monkeypatch, bot, d)
    table = row.GetParentControl()
    if failure == "input":
        bot.pending_entry.ticket_handle.input_stamp = 99
    elif failure == "old_ticket":
        d.ticket.GetRuntimeId = lambda: (999,)
    elif failure == "duplicate":
        duplicate, child = Node(12, "duplicate"), Node(0, "102")
        duplicate.children = [child]
        duplicate.GetChildren = lambda: duplicate.children
        duplicate.GetParentControl = lambda: table
        child.GetParentControl = lambda: duplicate
        table.children.append(duplicate)
    elif failure == "wrong_column":
        row.children.insert(0, Node(0, "different"))
    elif failure == "missing_button":
        row.children[1].Name = "Cancel"
    elif failure == "wrong_form":
        editor.children[0].Name = "NQZ2026"
    elif failure == "unexpected_error":
        d.order_panel = Mock(side_effect=[d.panel, RuntimeError("sensitive provider details")])
    elif failure == "input_before_invoke":
        def intervene():
            monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 999)
            return confirm

        confirm.GetInvokePattern = intervene
    elif failure in {"input_during_chart_read", "quote_during_chart_read"}:
        def read_after_change(_):
            if failure == "input_during_chart_read":
                monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 999)
            else:
                bot.market.apply(bot.market.tick.model_copy(update={"last": 26842, "bid": 26841, "ask": 26842}))
            return True

        def bind_guard():
            d._chart_matches = read_after_change
            return confirm

        confirm.GetInvokePattern = bind_guard
    elif failure == "late_edit":
        def guard(_doc):
            if stop[2].Value == "30" and guard.called:
                stop[2].Value = "31"
            guard.called = stop[2].Value == "30"
            return d.panel

        guard.called = False
        d._order_panel = guard
    else:
        def fail():
            d.events.append("amend")
            if failure == "timeout":
                raise TimeoutError()
            a, b, c, e = d.panel.orders
            d.panel = replace(d.panel, orders=(a, b, replace(c, stop_trigger=26846.75), e))

        confirm.action = fail
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    audit = bot.pending_entry.execution_observation["fill_alignment"]
    assert (audit["stage"], audit["reason"]) == (stage, reason)
    assert "sensitive" not in repr(audit)
    assert audit["elapsed_ms"] >= 0
    assert d.events.count("amend") == int(failure in {"timeout", "partial"})
    assert d.events.count("dispatch") == 1
    [saved] = bot.entry_review.page(1)["entries"]
    assert saved["execution_observation"]["fill_alignment"] == audit


@pytest.mark.parametrize("reason", ["time_limit", "book_unavailable", "guard_cancelled"])
async def test_preserve_detailed_current_reason(tmp_path, monkeypatch, reason):
    bot, d = await submit(tmp_path, monkeypatch)
    pending = bot.pending_entry
    before = pending.before_panel
    pair = order_ids.reconcile(before, d.panel, d.binding, "BUY", None, timed=True)
    risk = pending.execution_observation["risk_plan"]
    check = desktop_risk.measure(bot.settings.contract, "BUY", pair.entry, risk, nq_fixed_30=True)
    audit = fill_alignment.targets(check)

    def denied():
        audit["reason"] = reason
        return False

    assert fill_alignment.align(d, d.binding, bot.settings.contract, "BUY", pending.ticket_handle, before,
                                d.panel, pair, risk, check, audit, denied) is None
    assert (audit["reason"], audit["stage"]) == (reason, "check_dispatch")
    assert "open position" not in d.events
