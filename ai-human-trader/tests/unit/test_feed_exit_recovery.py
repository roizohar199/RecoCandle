"""Fake chart and local journal only. Replay a shifted short across feed resets."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_fill_alignment import simulate_editor
from test_filled_ticket import idle
from test_shifted_exit import Clock, close, submit

from aht import fill_alignment
from aht.contracts import Source, Tick, TickBatch


def receive(bot, nonce, reset=False):
    tick = Tick(timestamp=Clock.instant, last=27406, bid=27405.75, ask=27406.25, volume=1)
    batch = TickBatch(contract=bot.settings.contract, continuity_lost=reset, ticks=[tick])
    bot.accept(batch, Source.NINJATRADER, nonce, Clock.instant)


async def shifted_short(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, qty=1, sell=True)
    old, entry, sl, tp = d.panel.orders
    entry = replace(entry, order_id="3957387066", fill_price=27406, stop_loss=27412.5, take_profit=27397.50)
    sl = replace(sl, order_id="3957387067", stop_trigger=27412.50)
    tp = replace(tp, order_id="3957387068", limit_price=27397.50)
    d.panel = replace(d.panel, orders=(old, entry, sl, tp))
    receive(bot, "live")
    await bot.observe()
    assert bot.desktop_cancel.is_set() and bot.pending_entry.shifted_pair
    closed = close(d.panel)
    closed = replace(closed, orders=(old, entry, replace(closed.orders[2], fill_price=27412), closed.orders[3]))
    return bot, d, closed


@pytest.mark.parametrize("already_closed", [True, False])
async def test_reset_before_or_after_verified_short_exit(tmp_path, monkeypatch, already_closed):
    bot, d, closed = await shifted_short(tmp_path, monkeypatch)
    cancel = bot.desktop_cancel
    if already_closed:
        d.submit.Name = "Sell 1 NQH2027 MARKET"
        d.panel = closed
        await bot.observe()
        assert bot.pending_entry.shifted_closed
        idle(d)
    receive(bot, "gap", True)
    await bot.observe()
    assert cancel.is_set() and bot.pending_entry and "dismiss" not in d.events
    d.panel = closed
    receive(bot, "again", True)
    await bot.observe()
    assert bot.state()["shift_recovery"]["reason"] == "waiting_feed"
    assert "dismiss" not in d.events and bot.desktop_cancel.is_set()
    Clock.instant += timedelta(minutes=1)
    receive(bot, "fresh")
    await bot.observe()
    assert not bot.pending_entry and bot.mode == "desktop_continuous"
    assert cancel.is_set() and not bot.desktop_cancel.is_set()
    assert bot.state()["shift_recovery"]["phase"] == "resumed"
    assert d.events.count("dispatch") == d.events.count("dismiss") == 1
    [row] = bot.entry_review.page(1)["entries"]
    assert row["closed"] and row["gross_pnl_usd"] == -120
    assert bot.chart_stop_streaks[row["side"]].count == 1
    check = row["execution_observation"]["risk_fill"]
    assert (check["stop_ticks"], check["target_ticks"]) == (26, 34)


@pytest.mark.parametrize("case", ["stop", "position", "extra", "changed", "stale", "draft"])
async def test_feed_reset_never_clears_unverified_orders_or_explicit_stop(tmp_path, monkeypatch, case):
    bot, d, closed = await shifted_short(tmp_path, monkeypatch)
    receive(bot, "gap", True)
    Clock.instant += timedelta(minutes=1)
    receive(bot, "fresh")
    d.panel = closed
    if case == "stop":
        bot.set_mode("stopped")
    if case == "position":
        d.panel = replace(closed, positions=1)
    if case == "extra":
        extra = replace(closed.orders[2], order_id="another", status="Working", fill_price=None)
        d.panel = replace(closed, orders=(*closed.orders, extra))
    if case == "changed":
        d.panel = replace(closed, orders=(*closed.orders[:3], replace(closed.orders[3], order_id="other")))
    if case == "stale":
        Clock.instant += timedelta(seconds=10)
    if case == "draft":
        d.submit.Name = "Sell 1 NQH2027 MARKET"
    await bot.observe()
    if case == "stop":
        assert bot.mode == "stopped"
    else:
        assert bot.pending_entry and bot.desktop_cancel.is_set()
    assert "dismiss" not in d.events and d.events.count("dispatch") == 1


async def test_delayed_paired_editor_is_identified_without_second_invoke(tmp_path, monkeypatch):
    bot, d = await submit(tmp_path, monkeypatch, qty=1)
    editor, *_ = simulate_editor(monkeypatch, bot, d)
    elapsed = [0.]
    named = d._named

    def delayed(doc, name, *args, **kwargs):
        if name == "Position ticket" and editor in d.document.children and elapsed[0] < .55:
            return []
        return named(doc, name, *args, **kwargs)

    def sleep(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(fill_alignment, "time", SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep))
    monkeypatch.setattr(d, "_named", delayed)
    await bot.observe()
    assert bot.state()["fill_alignment"]["status"] == "verified"
    assert elapsed[0] >= .55 and d.events.count("amend") == 1
