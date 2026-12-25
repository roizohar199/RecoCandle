"""Offline replay of the four-contract NQ short closed at 12:19:57 on 18 December."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_fill_alignment import recenter
from test_paired_price_editor import price_editor
from test_shifted_exit import Clock, close, quote, submit
from test_tradingview_ticket import Node

from aht import fill_alignment, order_ids, tradingview_ticket
from aht.tradingview_desktop import DesktopBlocked


async def replay(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, qty=4, by_id=True, sell=True)
    old, entry, stop, target = d.panel.orders
    entry = replace(entry, order_id="766946410407", fill_price=27530.25, stop_loss=27538.25,
                    take_profit=27523.25)
    stop = replace(stop, order_id="766946410421", stop_trigger=entry.stop_loss)
    target = replace(target, order_id="766946410419", limit_price=entry.take_profit)
    d.panel = replace(d.panel, orders=(old, entry, stop, target))
    bot.market.apply(bot.market.tick.model_copy(update={"last": 27530.25, "bid": 27530, "ask": 27530.5}))
    price_editor(bot, d, monkeypatch, "ok")
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 441)
    row = d.document.children[-1].children[-1]
    row.children[0].Name = stop.order_id
    return bot, d, row


def reduced(panel, kind="TP", qty="3"):
    old, entry, stop, target = close(panel, kind).orders
    if kind == "TP":
        stop = replace(stop, quantity=qty)
    else:
        target = replace(target, quantity=qty)
    return replace(panel, positions=0, orders=(old, replace(entry, stop_loss=None, take_profit=None), stop, target))


async def test_original_407_with_unavailable_edit_resumes_on_verified_flat(tmp_path, monkeypatch):
    bot, d, row = await replay(tmp_path, monkeypatch)
    row.children.pop()
    d.hit = d.close
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit["edit_lookup_retries"] == 2 and audit["edit_lookup_issue"] == "missing"
    assert bot.desktop_cancel.is_set() and "amend" not in d.events and "dismiss" not in d.events
    d.panel = reduced(d.panel)
    await bot.observe()
    assert bot.state()["shift_recovery"]["phase"] == "resumed"
    assert bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set()
    assert bot.pending_entry is None and d.events.count("dismiss") == d.events.count("dispatch") == 1
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["closed"] and trade["gross_pnl_usd"] == 560 and trade["exit_order_id"] == "766946410419"
    obs = trade["execution_observation"]
    assert obs["risk_fill"]["stop_ticks"] == 32 and obs["risk_fill"]["target_ticks"] == 28
    assert obs["reduced_cancel"] == {"order_id": "766946410421", "quantity": "3", "verified_flat_reads": 2}
    await bot.observe()
    assert bot.status == "desktop_waiting_for_next_candle" and d.events.count("dispatch") == 1
    Clock.instant += timedelta(minutes=1)
    d.hit = d.submit
    d.submit.Name = "Sell 4 NQH7 MARKET"
    quote(bot, "next", sell=True)
    await bot.observe()
    assert d.events.count("dispatch") == bot.observer.decide.await_count == 2
    await bot.dispatch_writer


@pytest.mark.parametrize("case", ["missing", "scroll", "covered", "provider"])
@pytest.mark.parametrize("kind", ["SL", "TP"])
async def test_retry_exact_stop_and_verify_both_legs(tmp_path, monkeypatch, case, kind):
    bot, d, row = await replay(tmp_path, monkeypatch)
    edit = row.children[1]
    typed, hit = d._typed, d._button_point
    calls = []

    def lookup(root, *types):
        if root is row and not calls and case in ("missing", "provider"):
            calls.append(case)
            if case == "provider":
                raise RuntimeError("redraw")
            return []
        return typed(root, *types)

    def point(binding, button):
        if button is edit and not calls and case == "covered":
            calls.append(case)
            raise DesktopBlocked("transient overlay")
        return hit(binding, button)

    def reveal(waitTime):
        assert waitTime == 0
        calls.append(case)
        edit.IsOffscreen = False

    d._typed, d._button_point = lookup, point
    if case == "scroll":
        edit.IsOffscreen = True
        edit.GetScrollItemPattern = lambda: SimpleNamespace(ScrollIntoView=reveal)
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert calls == [case] and audit["edit_lookup_retries"] == 1
    assert audit["verified_working_reads"] == 2 and audit["status"] == "verified"
    assert d.panel.orders[2].stop_trigger == 27537.75 and d.panel.orders[3].limit_price == 27522.75
    assert d.events.count("open price editor") == d.events.count("amend") == 1
    d.panel = reduced(d.panel, kind)
    await bot.observe()
    assert bot.pending_entry is None and bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set()
    assert d.events.count("dispatch") == d.events.count("dismiss") == 1
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["gross_pnl_usd"] == (600 if kind == "TP" else -700)
    assert trade["execution_observation"]["reduced_cancel"]["verified_flat_reads"] == 2


@pytest.mark.parametrize("case", ["input", "chart", "closed", "duplicate", "wrong_symbol", "invoke_timeout"])
async def test_no_retry_of_actions_or_changed_identity(tmp_path, monkeypatch, case):
    bot, d, row = await replay(tmp_path, monkeypatch)
    typed = d._typed
    calls = []

    def lookup(root, *types):
        if root is row and not calls:
            calls.append(case)
            if case == "input":
                monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 442)
            elif case == "chart":
                d.foreground = False
            elif case == "closed":
                d.panel = reduced(d.panel)
            elif case == "duplicate":
                row.children.append(Node(1, "Modify Order…"))
            elif case == "wrong_symbol":
                d.header.Name = "NQH8"
            elif case == "invoke_timeout":
                def timeout():
                    d.events.append("attempt")
                    raise RuntimeError("response lost")
                row.children[1].action = timeout
            return []
        return typed(root, *types)

    d._typed = lookup
    await bot.observe()
    assert "amend" not in d.events and "Stop loss price" not in d.events
    assert d.events.count("attempt") == int(case == "invoke_timeout")
    assert d.events.count("dispatch") == 1 and bot.desktop_cancel.is_set()


@pytest.mark.parametrize("case", ["no_prior", "working", "partial", "cancel_fill", "replacement",
                                  "price", "extra", "larger", "zero", "blank", "open", "other_symbol"])
async def test_residual_quantity_never_proves_a_close_by_itself(tmp_path, monkeypatch, case):
    bot, d, _ = await replay(tmp_path, monkeypatch)
    before = bot.pending_entry.before_panel
    pair = order_ids.reconcile(before, d.panel, d.binding, "SELL", None)
    panel = reduced(d.panel)
    old, entry, stop, target = panel.orders
    if case == "no_prior":
        pair = None
    elif case == "working":
        stop = replace(stop, status="Working")
    elif case == "partial":
        target = replace(target, filled_quantity="3", remaining_quantity="1")
    elif case == "cancel_fill":
        stop = replace(stop, filled_quantity="1")
    elif case == "replacement":
        stop = replace(stop, order_id="other")
    elif case == "price":
        stop = replace(stop, stop_trigger=27538)
    elif case in {"larger", "zero", "blank"}:
        stop = replace(stop, quantity={"larger": "5", "zero": "0", "blank": ""}[case])
    elif case == "open":
        panel = replace(panel, positions=1)
    elif case == "other_symbol":
        target = replace(target, symbol="NQH8")
    extra = (replace(old, order_id="extra"),) if case == "extra" else ()
    with pytest.raises(order_ids.Unlinked):
        order_ids.reconcile(before, replace(panel, orders=(old, entry, stop, target, *extra)), d.binding, "SELL", pair)


@pytest.mark.parametrize("quantity", [2, 3, 4])
@pytest.mark.parametrize("sell", [True, False])
async def test_prior_working_pair_required_and_ledger_rechecked(tmp_path, monkeypatch, quantity, sell):
    bot, d = await submit(tmp_path, monkeypatch, by_id=True, qty=quantity, sell=sell)
    d.panel = recenter(d.panel)
    await bot.observe()
    assert bot.pending_entry.id_bracket is not None
    d.panel = reduced(d.panel, qty=str(quantity - 1))
    reads = []

    def fresh(*_):
        reads.append(1)
        if len(reads) == 2 and sell:
            return replace(d.panel, positions=1)
        return d.panel

    d.order_panel = fresh
    await bot.observe()
    assert len(reads) >= 2
    [trade] = bot.entry_review.page(1)["entries"]
    assert trade["closed"] is not sell
    if sell:
        assert bot.desktop_cancel.is_set() and trade["gross_pnl_usd"] is None
    else:
        assert not bot.desktop_cancel.is_set() and trade["gross_pnl_usd"] == 150 * quantity
