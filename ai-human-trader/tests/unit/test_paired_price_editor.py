"""Offline copies of the two-price Trading panel. No external UI calls."""

from dataclasses import replace

import pytest
from test_fill_alignment import recenter, simulate_editor
from test_filled_ticket import Node
from test_shifted_exit import close, submit

from aht import fill_alignment, tradingview_ticket


def price_editor(bot, d, monkeypatch, case):
    _, _, row, *_ = simulate_editor(monkeypatch, bot, d)
    d.pane.Name = "Trading panel"
    d.pane.GetRuntimeId = lambda: (70, 44)
    _, parent, stop, target = d.panel.orders
    direction = "Long" if parent.side == "Buy" else "Short"
    summary = Node(6, f"{direction} {parent.quantity} @ {parent.fill_price:,.2f}")
    submit_button = Node(1, "Confirm")
    submit_button.IsEnabled = False
    initial = d.pane.children
    expected = recenter(d.panel)

    def leg(name, value, wanted):
        switch = Node(1, "")
        switch.AriaRole = "switch"
        switch.ToggleState = 1
        field = Node(2, "", value=f"{value:.2f}")
        ticks = Node(1, f"{int(abs(value - parent.fill_price) * 4)} ticks", "dropdownId")

        def edit():
            assert field.Value == f"{wanted:.2f}"
            d.events.append(name)
            if case != "frozen":
                ticks.Name = "30 ticks"
            if case == "new_order":
                d.panel = replace(d.panel, positions=0)
            submit_button.IsEnabled = True

        field.action = edit
        return [switch, Node(1, name), field, ticks]

    tp = leg("Take profit price", target.limit_price, expected.orders[3].limit_price)
    sl = leg("Stop loss price", stop.stop_trigger, expected.orders[2].stop_trigger)
    tick = Node(6, f"{5 * int(parent.quantity)}.00")
    controls = [d.header, d.close, summary, Node(6, "Exits"), *tp, *sl, Node(6, "Tick value"),
                tick, Node(6, "USD"), Node(1, "Add level"), submit_button, Node(1, "Discard")]

    def show():
        d.events.append("open price editor")
        d.pane.children = controls
        d.hit = submit_button
        if case == "identity":
            d.pane.GetRuntimeId = lambda: (70, 45)
        if case == "quantity":
            summary.Name = summary.Name.replace(" 1 @", " 2 @")
        if case == "price":
            tp[2].Value = "27389.75"
        if case == "tick_value":
            tick.Name = "20.00"
        if case == "off":
            sl[0].ToggleState = 0
        if case == "duplicate":
            controls.append(Node(1, "Confirm"))
        if case == "edited":
            submit_button.IsEnabled = True
        if case == "wrong_order":
            tp[1].Name, sl[1].Name = sl[1].Name, tp[1].Name

    def apply():
        d.events.append("amend")
        d.panel = expected
        if case.startswith("historical"):
            d.panel = replace(expected, orders=(expected.orders[0], parent, *expected.orders[2:]))
            if case == "historical_partial":
                d.panel = replace(d.panel, orders=(*d.panel.orders[:3], target))
            if case == "historical_wrong_parent":
                other = replace(parent, stop_loss=parent.stop_loss + .25)
                d.panel = replace(d.panel, orders=(expected.orders[0], other, *expected.orders[2:]))
            if case == "historical_wrong_id":
                d.panel = replace(d.panel, orders=(*d.panel.orders[:3], replace(expected.orders[3], order_id="x")))
            if case == "historical_fast":
                d.panel = close(d.panel)
        d.pane.children = initial
        if case.startswith("return"):
            d.ticket.GetRuntimeId = lambda: (70, 52)
        if case == "return_draft":
            d.submit.Name = "Buy 1 NQH2027 MARKET"
        if case == "return_foreign":
            d.pane.GetRuntimeId = lambda: (70, 45)
        d.hit = d.close

    row.children[1].action, submit_button.action = show, apply


def simulate_redraw(monkeypatch, bot, d, *, failures, case="return_idle", interrupt=None, after_stop=False):
    price_editor(bot, d, monkeypatch, case)
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 441)
    original, initial = d._named, d.pane.children
    errors = []

    def lookup(root, *names):
        waiting = ("Trading panel",) if after_stop else ("Position ticket",)
        if (names == waiting and d.pane.children is not initial and len(errors) < failures
                and (not after_stop or "Stop loss price" in d.events)):
            errors.append(1)
            if interrupt:
                interrupt()
            raise OSError("transient UI provider failure")
        return original(root, *names)

    monkeypatch.setattr(d, "_named", lookup)
    return initial, errors


@pytest.mark.parametrize("failures,after_stop", [(1, False), (2, False), (1, True)])
@pytest.mark.parametrize("qty", [1, 2, 3, 4])
async def test_redraw_retries_only_reads_and_releases_after_close(tmp_path, monkeypatch, failures, after_stop, qty):
    bot, d = await submit(tmp_path, monkeypatch, qty=qty)
    # Reproduce the 10:38 shift of eight ticks. The two prices must both change.
    old, entry, stop, target = d.panel.orders
    entry = replace(entry, fill_price=27511, stop_loss=27501.50, take_profit=27516.50)
    d.panel = replace(d.panel, orders=(old, entry, replace(stop, stop_trigger=27501.50),
                                       replace(target, limit_price=27516.50)))
    bot.market.apply(bot.market.tick.model_copy(update={"last": 27511, "bid": 27510.75, "ask": 27511.25}))
    _, errors = simulate_redraw(monkeypatch, bot, d, failures=failures, after_stop=after_stop)
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit["status"] == "verified" and audit["verified_working_reads"] == 2, audit
    assert len(errors) == audit["editor_read_retries"] == failures
    assert bot.state()["ticket_cleanup"]["editor_read_retries"] == 2
    assert (d.panel.orders[2].stop_trigger, d.panel.orders[3].limit_price) == (27503.50, 27518.50)
    d.panel = close(d.panel, "TP")
    await bot.observe()
    await bot.observe()
    assert bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set()
    assert bot.pending_entry is None and bot._return_ticket is None
    for evt in ("dispatch", "open price editor", "Stop loss price", "Take profit price", "amend", "dismiss"):
        assert d.events.count(evt) == 1, d.events


@pytest.mark.parametrize("case", ["idle", "draft", "intervention", "foreign", "editing", "orders", "stop"])
async def test_persistent_error_needs_flat_and_idle_owned_panel(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    initial, errors = simulate_redraw(monkeypatch, bot, d, failures=20)
    await bot.observe()
    assert len(errors) == 3 and bot.state()["fill_alignment"]["reason"] == "provider_error"
    assert not bot.pending_entry.ticket_handle.price_panel_id and bot.desktop_cancel.is_set()
    assert "Stop loss price" not in d.events and "amend" not in d.events
    if case != "editing":
        d.pane.children = initial
        d.ticket.GetRuntimeId = lambda: (70, 52)
        d.hit = d.close
    await bot.observe()
    assert "dismiss" not in d.events and bot.desktop_cancel.is_set()
    d.panel = close(d.panel)
    if case == "draft":
        d.submit.Name = "Buy 1 NQH2027 MARKET"
    elif case == "intervention":
        monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 442)
    elif case == "foreign":
        d.pane.GetRuntimeId = lambda: (71, 44)
    elif case == "orders":
        d.panel = replace(d.panel, orders=(*d.panel.orders, replace(d.panel.orders[0], order_id="other",
                                                                    status="Working", fill_price=None)))
    elif case == "stop":
        bot.set_mode("stopped")
    await bot.observe()
    assert d.events.count("dismiss") == int(case == "idle")
    assert d.events.count("dispatch") == d.events.count("open price editor") == 1
    if case == "idle":
        assert bot.state()["shift_recovery"]["phase"] == "resumed" and not bot.desktop_cancel.is_set()
        assert bot.pending_entry is None and bot.mode == "desktop_continuous"
    elif case == "stop":
        assert bot.mode == "stopped"
    else:
        assert bot.desktop_cancel.is_set() and bot.pending_entry


@pytest.mark.parametrize("case", ["manual", "quote", "ledger", "identity"])
async def test_changed_context_during_retry_never_edits(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)

    def change():
        if case == "manual":
            monkeypatch.setattr(fill_alignment, "_input_stamp", lambda: 442)
        elif case == "quote":
            bot.market.apply(bot.market.tick.model_copy(update={"last": 26842, "bid": 26841, "ask": 26842}))
        elif case == "ledger":
            d.panel = close(d.panel)
        else:
            d.pane.GetRuntimeId = lambda: (77, 77)

    simulate_redraw(monkeypatch, bot, d, failures=1, interrupt=change)
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    assert d.events.count("open price editor") == 1
    assert "Stop loss price" not in d.events and "amend" not in d.events


@pytest.mark.parametrize("qty", [1, 2, 3, 4])
@pytest.mark.parametrize("sell", [False, True])
async def test_exits_in_prices_with_tick_readback(tmp_path, monkeypatch, qty, sell):
    bot, d = await submit(tmp_path, monkeypatch, qty=qty, sell=sell)
    if not sell:
        old, entry, stop, target = d.panel.orders
        entry = replace(entry, fill_price=27397.25, stop_loss=27389.50, take_profit=27404.50)
        d.panel = replace(d.panel, orders=(old, entry, replace(stop, stop_trigger=27389.50),
                                           replace(target, limit_price=27404.50)))
        bot.market.apply(bot.market.tick.model_copy(update={"last": 27397.25, "bid": 27397, "ask": 27397.50}))
    price_editor(bot, d, monkeypatch, "ok")
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit["status"] == "verified" and audit["verified_working_reads"] == 2, audit
    assert audit["editor_format"] == "paired_prices"
    assert d.events.count("amend") == 1
    if not sell:
        assert (d.panel.orders[2].stop_trigger, d.panel.orders[3].limit_price) == (27389.75, 27404.75)


@pytest.mark.parametrize("case", ["quantity", "price", "wrong_order", "duplicate", "edited", "tick_value", "off",
                                  "new_order", "frozen", "identity"])
async def test_do_not_confirm_unknown_or_changed_price_editor(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    price_editor(bot, d, monkeypatch, case)
    await bot.observe()
    assert bot.desktop_cancel.is_set() and "amend" not in d.events
    assert d.events.count("dispatch") == 1
    if case not in {"frozen", "new_order"}:
        assert "Stop loss price" not in d.events


@pytest.mark.parametrize("case", ["return_idle", "return_input", "return_draft", "return_foreign"])
async def test_redrawn_ticket_must_be_the_same_empty_panel(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    price_editor(bot, d, monkeypatch, case)
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 442 if case == "return_input" else 441)
    await bot.observe()
    assert d.events.count("amend") == 1
    d.panel = close(d.panel, "TP")
    await bot.observe()
    await bot.observe()
    assert d.events.count("dispatch") == 1
    assert d.events.count("dismiss") == int(case == "return_idle")
    assert (bot._return_ticket is None) == (case == "return_idle")
    assert bot.mode == "desktop_continuous" and not bot.desktop_cancel.is_set()


@pytest.mark.parametrize("exit_kind", ["SL", "TP", "Manual"])
@pytest.mark.parametrize("sell", [False, True])
async def test_original_market_prices_and_two_amended_exits(tmp_path, monkeypatch, exit_kind, sell):
    bot, d = await submit(tmp_path, monkeypatch, qty=1, sell=sell)
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 441)
    if not sell:
        old, entry, stop, target = d.panel.orders
        entry = replace(entry, fill_price=27411.75, stop_loss=27404.50, take_profit=27419.50)
        d.panel = replace(d.panel, orders=(old, entry, replace(stop, stop_trigger=27404.50),
                                           replace(target, limit_price=27419.50)))
        bot.market.apply(bot.market.tick.model_copy(update={"last": 27411.25, "bid": 27411, "ask": 27411.50}))
    price_editor(bot, d, monkeypatch, "historical")
    await bot.observe()
    audit = bot.state()["fill_alignment"]
    assert audit["parent_kept_original_prices"] and audit["verified_working_reads"] == 2
    await bot.observe()
    assert not bot.desktop_cancel.is_set()
    d.panel = close(d.panel, exit_kind)
    if not sell and exit_kind == "SL":
        d.panel = replace(d.panel, orders=(*d.panel.orders[:2], replace(d.panel.orders[2], fill_price=27402.50),
                                           d.panel.orders[3]))
    await bot.observe()
    assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
    assert d.events.count("dispatch") == d.events.count("amend") == 1
    [entry] = bot.entry_review.page(1)["entries"]
    assert entry["closed"]
    risk = entry["execution_observation"]["risk_fill"]
    assert risk["stop_ticks"] == risk["target_ticks"] == 30
    if not sell and exit_kind == "SL":
        assert entry["gross_pnl_usd"] == -185
        assert entry["stop_slippage_usd"] == 35


@pytest.mark.parametrize("case", ["historical_wrong_id", "historical_partial", "historical_wrong_parent",
                                  "historical_fast"])
async def test_mismatch_or_flat_before_double_readback(tmp_path, monkeypatch, case):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    monkeypatch.setattr(tradingview_ticket, "_input_stamp", lambda: 441)
    price_editor(bot, d, monkeypatch, case)
    await bot.observe()
    assert bot.desktop_cancel.is_set()
    await bot.observe()
    assert d.events.count("dispatch") == d.events.count("amend") == 1
    if case == "historical_fast":
        assert bot.pending_entry is None and not bot.desktop_cancel.is_set()
        [row] = bot.entry_review.page(1)["entries"]
        assert row["closed"] and row["execution_observation"]["fill_alignment"]["exact_at_close"]
    else:
        assert bot.pending_entry and bot.desktop_cancel.is_set()
