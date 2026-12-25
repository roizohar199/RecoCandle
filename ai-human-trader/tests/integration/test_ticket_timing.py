"""Ticket time measurements on synthetic, isolated adapters only."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import perf_counter
from types import SimpleNamespace

import pytest

from aht import ticket_timing as timing
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, LeanSettings, Signal
from aht.tradingview_desktop import BracketUnavailable, ChartBinding, OrderPanel


async def test_ticket_time_from_decision_and_from_each_stage(monkeypatch):
    # Decision, attempt, queued, worker, open, marker, recheck, native start, return, finish.
    moments = iter([1.003, 1.007, 1.023, 1.053, 1.072, 1.076, 1.126, 1.130])
    monkeypatch.setattr(timing, "perf_counter", lambda: next(moments))
    timer = timing.TicketTiming(1.001, 1.000)

    def work():
        for name in ("open", "marker", "recheck", "native_start", "native_return"):
            timing.mark(name)

    await timer.to_thread(work)
    record = timer.finish("returned", "SELL", "1")
    assert record["origin"] == "decision"
    assert record["elapsed_ms"] == {
        "attempt_start": 1,
        "queued": 3,
        "worker_start": 7,
        "open": 23,
        "marker": 53,
        "recheck": 72,
        "native_start": 76,
        "native_return": 126,
        "finished": 130,
    }
    assert record["stage_ms"]["worker_start"] == 4
    assert record["stage_ms"]["native_return"] == 50
    assert sum(record["stage_ms"].values()) == 130


async def test_parallel_timers_isolate_workers_and_do_not_leak_after_exception():
    barrier = Barrier(2)
    timers = [timing.TicketTiming(perf_counter()) for _ in range(2)]

    def work(index):
        barrier.wait(timeout=3)
        timing.mark(f"job_{index}")
        for _ in range(index + 1):
            timing.bump("page_moves")
        if index:
            raise RuntimeError("adapter failed")
        return 8

    ok, error = await asyncio.gather(
        *(timer.to_thread(work, i) for i, timer in enumerate(timers)), return_exceptions=True
    )
    assert ok == 8 and isinstance(error, RuntimeError)
    timing.mark("outside")
    await asyncio.to_thread(timing.bump, "page_moves")
    for i, timer in enumerate(timers):
        record = timer.finish("blocked", "BUY", "2")
        assert record["origin"] == "attempt"
        assert record["counts"] == {"page_moves": i + 1}
        assert set(record["elapsed_ms"]) == {
            "attempt_start",
            "queued",
            "worker_start",
            f"job_{i}",
            "finished",
        }


@pytest.mark.parametrize(
    ("outcome", "failure"),
    [
        ("returned", None),
        ("blocked", None),
        ("uncertain", None),
        ("returned", "clock"),
        ("returned", "finish"),
    ],
)
async def test_timing_survives_state_and_dispatch_storage(tmp_path, monkeypatch, outcome, failure):
    def unavailable(*args):
        raise OSError("diagnostic error")

    if failure == "clock":
        monkeypatch.setattr(timing, "perf_counter", unavailable)
    elif failure == "finish":
        monkeypatch.setattr(timing.TicketTiming, "finish", unavailable)
    contract = paper_contract("NQ", "2027-03")
    binding = ChartBinding(1, "/chart/test", "NQH2027", "1", "simulated")
    journal = tmp_path / "test.sqlite3"
    panel = OrderPanel(0, ())
    settings = LeanSettings("x" * 40, "http://127.0.0.1", contract, entry_review_path=journal)

    class Observer:
        async def decide(self, charts, quote):
            return Signal(action="BUY", setup="other")

    def order(chart, side, guard):
        assert chart == binding and side == "BUY" and guard()
        timing.bump("page_moves")
        timing.mark("orders_before")
        guard.before_dispatch()
        if outcome == "blocked":
            guard.on_veto()
            raise BracketUnavailable("unverified private fields", "stop_verify")
        timing.mark("native_start")
        if outcome == "uncertain":
            raise RuntimeError("ambiguous click")
        timing.mark("native_return")
        return panel

    desktop = SimpleNamespace(
        chart_in_foreground=lambda *_: True, order_panel=lambda *_: panel, click_when_flat=order
    )
    desk = LeanDesk(settings, Observer(), desktop)
    now = datetime.now(UTC)
    ticks = [
        Tick(timestamp=now - timedelta(seconds=offset), last=20000, bid=19999.75, ask=20000, volume=1)
        for offset in (62, 0)
    ]
    desk.accept(TickBatch(contract=contract, ticks=ticks), Source.NINJATRADER, "test", now)
    desk.set_mode("desktop_continuous")
    desk.binding = binding
    assert desk.state()["last_ticket_timing"] is None
    await desk.observe()
    record = desk.state()["last_ticket_timing"]
    if failure:
        assert record == {"outcome": "returned", "timing_unavailable": True}
        await desk.dispatch_writer
        assert desk.pending_entry.execution_observation["ticket_timing"] == record
        return
    assert record["origin"] == "decision" and record["outcome"] == outcome
    assert record["counts"] == {"page_moves": 1}
    assert record["side"] == "BUY" and record["quantity"] == "1"
    elapsed = record["elapsed_ms"]
    assert (
        0
        <= elapsed["attempt_start"]
        <= elapsed["worker_start"]
        <= elapsed["orders_before"]
        <= elapsed["marker"]
    )
    if outcome == "blocked":
        assert "native_start" not in elapsed and desk.dispatch_writer is None
        assert desk.last_execution_skip["ticket_timing"] == record
        assert desk.pending_entry is None
        assert "unverified private fields" not in str(record)
        return
    assert elapsed["marker"] <= elapsed["native_start"] <= elapsed["finished"]
    await desk.dispatch_writer
    with closing(sqlite3.connect(journal)) as conn:
        [(data,)] = conn.execute("SELECT payload FROM execution_dispatches").fetchall()
    assert json.loads(data)["execution_observation"]["ticket_timing"] == record
    if outcome == "uncertain":
        assert "native_return" not in elapsed and desk.pending_entry is None
    else:
        assert elapsed["native_start"] <= elapsed["native_return"] <= elapsed["finished"]
        assert desk.pending_entry.execution_observation["ticket_timing"] == record
