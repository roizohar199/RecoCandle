"""Replay the March setup through a simulated TradingView panel. No account or UI access."""

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from aht import lean
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal, StopStreak
from aht.tradingview_desktop import ChartBinding, OrderPanel, OrderRow

BOUNDARY = datetime(2026, 12, 14, 14, 36, tzinfo=UTC)


class Clock(datetime):
    now_utc = BOUNDARY

    @classmethod
    def now(cls, tz=None):
        return cls.now_utc.astimezone(tz)


class Model:
    calls = 0

    async def decide(self, charts, quote):
        self.calls += 1
        return Signal(action="WAIT")


class Chart:
    panel = OrderPanel(0, ())
    active = True
    delay = 0
    binding = ChartBinding(4, "/chart/bot/?symbol=CME_MINI%3ANQH2027", "NQH2027", "1", "Market 30")

    def __init__(self):
        self.clicks = []

    def bind(self, contract):
        return self.binding

    def chart_in_foreground(self, binding):
        return self.active

    def order_panel(self, binding, restore=None):
        return self.panel

    def click_when_flat(self, binding, side, current):
        assert self.panel.flat
        Clock.now_utc += timedelta(seconds=self.delay)
        if current():
            current.before_dispatch()
            self.clicks.append(side)
            return self.panel
        return None


def bar(seconds, price):
    return Tick(timestamp=BOUNDARY + timedelta(seconds=seconds), last=price,
                bid=price - .25, ask=price, volume=1)


def feed(desk, *, confirmed=True, source=Source.NINJATRADER):
    ticks = [bar(t, 26795) for t in range(-360, -60, 60)]
    ticks += [bar(-60, 26796), bar(-50, 26797.25), bar(-30, 26797),
              bar(-16, 26796.75), bar(-15, 26796.75), bar(-1, 26796.50 if confirmed else 26796.75),
              bar(0, 26796.25)]
    desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks), source, "start", Clock.now_utc)


async def arm(monkeypatch, tmp_path, mode="desktop_continuous", enabled=True):
    monkeypatch.setattr(lean, "datetime", Clock)
    Clock.now_utc = BOUNDARY
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, entry_strategy="both", entry_review_path=tmp_path / "entries.db",
                            prior_high_layout="bot" if enabled else "", prior_high_preset="Market 30")
    desk = LeanDesk(settings, Model(), Chart())
    desk.set_mode(mode)
    desk.desktop_ready_at = 0
    await desk.observe()
    return desk


@pytest.mark.parametrize("exit_kind", ["Take Profit", "Stop Loss"])
async def test_short_to_history_and_restart(monkeypatch, tmp_path, exit_kind):
    desk = await arm(monkeypatch, tmp_path)
    feed(desk)
    assert desk.prior_high_wakeup.is_set()
    await desk.observe()
    assert desk.desktop.clicks == ["SELL"] and desk.observer.calls == 0
    assert desk.pending_entry and desk.state()["prior_high"]["last_attempt"]["result"] == "dispatched"
    assert not desk.entry_review.page(1)["entries"]
    await desk.dispatch_writer
    with sqlite3.connect(desk.entry_review.path) as con:
        dispatch = json.loads(con.execute("SELECT payload FROM execution_dispatches").fetchone()[0])
    assert dispatch["prior_high_confirmation"]["previous_high"] == 26797
    assert dispatch["execution_observation"]["click"]["bid"] == 26796
    entry = OrderRow("NQH2027", "Sell", "Market", "1", "Filled", "order", "14:36", 26796, 26788.5, 26803.5)
    desk.desktop.panel = OrderPanel(1, (entry,
        OrderRow("NQH2027", "Buy", "Stop Loss", "1", "Working", "sl", "14:36", stop_trigger=26803.5),
        OrderRow("NQH2027", "Buy", "Take Profit", "1", "Working", "tp", "14:36", limit_price=26788.5)))
    await desk.observe()
    row, = desk.entry_review.page(1)["entries"]
    assert not row["closed"] and row["setup"] == "prior_high_short" and row["decision_model"] == "prior_high_rule"
    assert row["prior_high_confirmation"] == dispatch["prior_high_confirmation"]
    assert row["exit_shadow"]["fixed"]["stop_price"] == 26803.5
    assert row["exit_shadow"]["tight"]["stop_price"] == 26797.25
    assert row["stop_price"] == 26803.5 and row["target_price"] == 26788.5
    assert "26797" in row["reason"] and "15" in row["reason"]
    assert desk.state()["prior_high"]["last_attempt"]["result"] == "filled"
    tp = exit_kind == "Take Profit"
    target = OrderRow("NQH2027", "Buy", "Take Profit", "1", "Filled" if tp else "Cancelled", "tp", "14:36", 26788.5)
    stop = OrderRow("NQH2027", "Buy", "Stop Loss", "1", "Cancelled" if tp else "Filled", "sl", "14:36", 26803.5)
    desk.desktop.panel = OrderPanel(0, (entry, target, stop))
    await desk.observe()
    row, = desk.entry_review.page(1)["entries"]
    assert row["closed"] and row["exit_kind"] == exit_kind and row["gross_pnl_usd"] == (150 if tp else -150)
    assert desk.mode == "desktop_continuous" and desk.desktop.clicks == ["SELL"]
    second = await arm(monkeypatch, tmp_path)
    feed(second)
    await second.observe()
    assert second.prior_high_attempt["result"] == "already_attempted" and not second.desktop.clicks
    Clock.now_utc += timedelta(seconds=63)
    desk.accept(TickBatch(contract=desk.settings.contract, ticks=[bar(63, 26797)]),
                Source.NINJATRADER, "resume", Clock.now_utc)
    await desk.observe()
    assert desk.observer.calls == 1 and desk.desktop.clicks == ["SELL"]


@pytest.mark.parametrize("case", ["other_layout", "other_qty", "other_preset", "other_contract", "wrong_source",
                                  "no_confirmation", "slow", "stops", "hidden", "position", "working", "disabled",
                                  "observe", "stopped", "journal"])
async def test_ineligible_sweep_never_dispatches(monkeypatch, tmp_path, case):
    mode = case if case in ("observe", "stopped") else "desktop_continuous"
    desk = await arm(monkeypatch, tmp_path, mode, enabled=case != "disabled")
    feed(desk, confirmed=case != "no_confirmation",
         source=Source.EXTERNAL if case == "wrong_source" else Source.NINJATRADER)
    changes = {"other_layout": {"page": "/chart/bot2/"}, "other_qty": {"quantity": "6"},
               "other_preset": {"preset": "Market 90"}, "other_contract": {"symbol": "NQZ2026"}}
    if case in changes:
        desk.binding = replace(desk.binding, **changes[case])
    if case == "slow":
        desk.desktop.delay = 9
    if case == "stops":
        desk.chart_stop_streaks["SELL"] = StopStreak(2, BOUNDARY)
    if case == "hidden":
        desk.desktop.active = False
    if case == "position":
        desk.desktop.panel = OrderPanel(1, ())
    if case == "working":
        desk.desktop.panel = OrderPanel(0, (OrderRow("NQH2027", "Buy", "Limit", "1", "Working", "old"),))
    if case == "journal":
        desk.entry_review.path = tmp_path
    await desk.observe()
    assert not desk.desktop.clicks and desk.pending_entry is None
    if case in ("disabled", "wrong_source", "no_confirmation"):
        assert desk.observer.calls == 1
    if case == "no_confirmation":
        assert desk.state()["prior_high"]["status"] == "rejected"
    if case == "slow":
        assert desk.prior_high_attempt["result"] == "expired"
    if case == "journal":
        assert desk.prior_high_attempt["result"] == "review_error"
