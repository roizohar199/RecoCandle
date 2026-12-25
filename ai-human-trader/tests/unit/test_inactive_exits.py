"""Replay delayed activation of both exits in the 18:33 broker grid."""
from dataclasses import replace

import pytest
from test_exit_scrolling import one_row
from test_shifted_exit import close


async def activation(tmp_path, monkeypatch, *, qty=2, fault="", reads=4):
    bot, desk = await one_row(tmp_path, monkeypatch, qty=qty, prices=(27977.75, 27984.50, 27969.50))
    active = desk.panel
    old, entry, stop, target = active.orders
    inactive = replace(active, orders=(old, entry, replace(stop, status="Inactive"),
                                       replace(target, status="Inactive")))
    desk.panel = inactive
    original = desk.order_panel
    calls = []

    def read(*args):
        calls.append(1)
        if len(calls) == reads + 1:
            assert not any(e.startswith(("scroll", "open Stop", "confirm")) for e in desk.events)
            if fault == "id":
                desk.panel = replace(active, orders=(old, entry, replace(stop, order_id="999"), target))
            elif fault == "price":
                desk.panel = replace(active, orders=(old, entry, stop, replace(target, limit_price=27970.25)))
            elif fault == "closed":
                desk.panel = close(active, "TP")
            elif fault == "one":
                desk.panel = replace(active, orders=(old, entry, stop, replace(target, status="Inactive")))
            else:
                desk.panel = active
        elif len(calls) == reads + 2 and fault == "one":
            desk.panel = active
        return original(*args)

    desk.order_panel = read
    return bot, desk, calls


@pytest.mark.parametrize("qty,reads,fault", [(2, 4, ""), (4, 6, "one"), (5, 5, "")])
async def test_recheck_inactive_then_scroll_and_verify(tmp_path, monkeypatch, qty, reads, fault):
    bot, desk, _ = await activation(tmp_path, monkeypatch, qty=qty, fault=fault, reads=reads)
    await bot.observe()
    check = bot.state()["fill_alignment"]
    assert check and check.get("verified_working_reads") == 2, (desk.events, check, bot.desktop_detail)
    assert check["edit_scroll_requested"] and check["target_scroll_requested"]
    assert desk.panel.orders[2].stop_trigger == 27985.25
    assert desk.panel.orders[3].limit_price == 27970.25
    desk.panel = close(desk.panel, "TP")
    await bot.observe()
    [record] = bot.entry_review.page(1)["entries"]
    assert record["closed"] and record["gross_pnl_usd"] == 150 * qty
    link = record["execution_observation"]["initial_link"]
    assert link["status"] == "verified" and link["activation_rechecks"] > 0
    assert not bot.desktop_cancel.is_set() and bot.pending_entry is None
    assert desk.events.count("dispatch") == desk.events.count("dismiss") == 1


@pytest.mark.parametrize("fault", ["id", "price", "expired", "closed"])
async def test_no_edits_on_late_conflict_or_already_closed(tmp_path, monkeypatch, fault):
    bot, desk, calls = await activation(tmp_path, monkeypatch, fault=fault)
    if fault == "expired":
        bot.pending_entry = replace(bot.pending_entry, dispatched_at=bot.pending_entry.dispatched_at - 5)
    await bot.observe()
    assert desk.events.count("dispatch") == 1
    assert not any(e.startswith(("scroll", "open Stop", "confirm")) for e in desk.events)
    if fault == "expired":
        assert len(calls) == 4
    if fault != "closed":
        assert bot.desktop_cancel.is_set()


@pytest.mark.parametrize("qty", range(1, 6))
@pytest.mark.parametrize("late", [True, False])
async def test_manual_close_while_exits_inactive(tmp_path, monkeypatch, qty, late):
    bot, desk, _ = await activation(tmp_path, monkeypatch, qty=qty, reads=100)
    flat = close(desk.panel, "Manual")
    flat = replace(flat, orders=(*flat.orders[:-1], replace(flat.orders[-1], fill_price=27976.75)))
    if late:
        bot.pending_entry = replace(bot.pending_entry, dispatched_at=bot.pending_entry.dispatched_at - 5)
    else:
        original = desk.order_panel

        def read(*args):
            result = original(*args)
            desk.panel = flat
            return result

        desk.order_panel = read
    await bot.observe()
    assert bot.desktop_cancel.is_set() and not bot.entry_review.page(1)["entries"][0]["closed"]
    desk.panel = flat
    desk.hit = desk.close
    await bot.observe()
    [record] = bot.entry_review.page(1)["entries"]
    assert record["closed"] and record["exit_kind"] == "Manual" and record["gross_pnl_usd"] == 20 * qty
    proof = record["execution_observation"]["manual_exit"]
    assert proof["cancelled_stop_id"] == "102" and proof["cancelled_target_id"] == "103"
    assert proof["before_activation"] and proof["verified_flat_reads"] == 2
    assert proof["ticket_return"]["close_requested"]
    assert proof["exit_order_id"] == "104" and proof["exit_quantity"] == qty
    assert not bot.desktop_cancel.is_set() and not bot.pending_entry
    assert not any(e.startswith(("scroll", "open Stop", "confirm")) for e in desk.events)
    assert desk.events.count("dispatch") == desk.events.count("dismiss") == 1


@pytest.mark.parametrize("fault", ["missing", "partial", "replaced", "duplicate", "same_side", "still_open"])
async def test_inactive_exit_requires_full_independent_close(tmp_path, monkeypatch, fault):
    bot, desk, _ = await activation(tmp_path, monkeypatch, reads=100)
    bot.pending_entry = replace(bot.pending_entry, dispatched_at=bot.pending_entry.dispatched_at - 5)
    await bot.observe()
    grid = close(desk.panel, "Manual")
    old, parent, sl, tp, exit_order = grid.orders
    if fault == "missing":
        grid = replace(grid, orders=grid.orders[:-1])
    if fault == "partial":
        grid = replace(grid, orders=(old, parent, sl, tp, replace(exit_order, filled_quantity="1")))
    if fault == "replaced":
        grid = replace(grid, orders=(old, parent, replace(sl, order_id="99"), tp, exit_order))
    if fault == "duplicate":
        grid = replace(grid, orders=(*grid.orders, replace(exit_order, order_id="109")))
    if fault == "same_side":
        grid = replace(grid, orders=(old, parent, sl, tp, replace(exit_order, side=parent.side)))
    if fault == "still_open":
        grid = replace(grid, positions=1)
    desk.panel = grid
    await bot.observe()
    assert bot.desktop_cancel.is_set() and "dismiss" not in desk.events
    assert not bot.entry_review.page(1)["entries"][0]["closed"]
