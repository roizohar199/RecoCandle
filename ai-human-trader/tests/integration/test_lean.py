import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openai import omit

from aht import lean
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.http_security import signature
from aht.lean import FRAMES, ChartObserver, LeanDesk, LeanSettings, Signal, create_app
from aht.openai_budget import BudgetGuard
from aht.setup_breakouts import ShortBreakout
from aht.tradingview_desktop import (
    ChartBinding,
    ChartNotForeground,
    DesktopBlocked,
    OrderPanel,
    OrderPanelUnavailable,
    OrderRow,
    dated_symbol,
)
from aht.vision import ChartInput


def settings() -> LeanSettings:
    return LeanSettings("b" * 40, "http://127.0.0.1:8765", paper_contract("MNQ", "2026-12"))


def quotes(desk: LeanDesk) -> TickBatch:
    now = datetime.now(UTC)
    return TickBatch(contract=desk.settings.contract, ticks=[
        Tick(timestamp=now - timedelta(seconds=62), last=20000, bid=19999.75, ask=20000.25, volume=1),
        Tick(timestamp=now, last=20000.25, bid=20000, ask=20000.25, volume=1),
    ])


class Observer:
    def __init__(self, actions):
        self.actions = iter(actions)

    async def decide(self, charts, market_quote):
        assert market_quote["ask"] == 20000.25
        assert tuple(charts.frames) == FRAMES
        assert len(charts.frames["1m"]) == 2
        return Signal(action=next(self.actions))

    async def close(self):
        pass


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-4.1-mini-2025-04-14"])
async def test_lean_sends_the_tested_astra_profile(monkeypatch, model):
    desk = LeanDesk(replace(settings(), api_key="test", model=model, allow_ai=True))
    assert isinstance(desk.observer, ChartObserver)
    observer = desk.observer
    columns = ["time", "open", "high", "low", "close", "volume", "vwap"]
    bars = [{column: index * 10 + offset for offset, column in enumerate(columns)} for index in range(18)]
    charts = ChartInput({frame: bars for frame in FRAMES}, "NQ", {})
    quote = {"last": 25000, "nasdaq_equities": {"stocks": {"NVDA": {"15s": 1}}}}
    request = {}

    async def parse(**options):
        request.update(options)
        return SimpleNamespace(status="completed", output_parsed=Signal(
            action="BUY", setup="breakout", reason="Breakout on 5m"))

    monkeypatch.setattr(observer.renderer, "render", lambda _: (b"png", {}))
    monkeypatch.setattr(observer.client.responses, "parse", parse)
    try:
        assert (await observer.decide(charts, quote)).action == "BUY"
    finally:
        await observer.close()
    assert request["model"] == model
    content = request["input"][0]["content"]
    assert content[1] == {"type": "input_image", "image_url": "data:image/png;base64,cG5n", "detail": "low"}
    assert "agreement or divergence with NQ" in request["instructions"]
    payload = json.loads(content[0]["text"])
    assert payload["quote"] == quote and tuple(payload["bars"]) == FRAMES
    assert payload["equity_horizon_unit"] == "seconds"
    if model == "gpt-6.2-astra":
        assert request["reasoning"] == {"effort": "low"} and request["max_output_tokens"] == 1024
        assert payload["bar_columns"] == columns
        assert all(rows == [list(row.values()) for row in bars[-16:]] for rows in payload["bars"].values())
    else:
        assert request["reasoning"] is omit and request["max_output_tokens"] == 220
        assert "bar_columns" not in payload and all(rows == bars[-16:] for rows in payload["bars"].values())


async def test_chart_observer_excludes_partial_history_and_labels_forming_candles(monkeypatch):
    observer = ChartObserver("test", "gpt-4.1-mini-2025-04-14")
    base = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    opening = int(base.timestamp())
    capture = {}

    def candle(offset):
        return dict(time=opening + offset, open=20000, high=20001, low=19999, close=20000, volume=2, vwap=20000)

    def render(chart):
        capture["frames"] = chart.frames
        return b"png", {}

    async def parse(**options):
        capture["payload"] = json.loads(options["input"][0]["content"][0]["text"])
        return SimpleNamespace(status="completed", output_parsed=Signal(action="WAIT"))

    original = ChartInput({"15s": [candle(offset) for offset in range(0, 76, 15)],
                           "1m": [candle(0), candle(60)], "1h": [candle(0)]}, "NQ", {}, opening + 5)
    monkeypatch.setattr(observer.renderer, "render", render)
    monkeypatch.setattr(observer.client.responses, "parse", parse)
    try:
        await observer.decide(original, {"timestamp": (base + timedelta(seconds=80)).isoformat()})
    finally:
        await observer.close()
    assert capture["frames"] == capture["payload"]["bars"]
    assert [bar["time"] - opening for bar in capture["frames"]["15s"]] == [15, 30, 45, 60, 75]
    assert not capture["frames"]["1m"] and not capture["frames"]["1h"]
    assert capture["payload"]["candle_coverage"]["15s"] == {
        "closed_candles_supplied": 4, "forming_candle_open_epoch_seconds": opening + 75,
    }
    assert original.frames["1h"] == [candle(0)]


def test_lean_workspace_needs_no_store_or_feed_history(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cfg = settings()
    desk = LeanDesk(cfg)

    with TestClient(create_app(cfg, desk), base_url=cfg.origin, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/health").json()["profile"] == "lean"
        state_response = client.get("/api/lean/state")
        assert state_response.status_code == 200
        assert state_response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
        assert client.get("/api/journal").status_code == 404
        assert client.post("/api/lean/control", json={"mode": "observe"}).status_code == 403
        controls = {"Origin": cfg.origin}
        assert client.post("/api/lean/control", headers=controls, json={"mode": "trade"}).status_code == 422
        assert client.post("/api/lean/control", headers=controls, json={"mode": "desktop"}).status_code == 409

        path = "/api/feed/ticks"
        stamp = str(int(datetime.now(UTC).timestamp()))
        nonce = "f" * 32
        body = quotes(desk).model_dump_json()
        digest = signature(cfg.feed_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{body}".encode())
        signed = {"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce, "X-AHT-Signature": digest}
        assert client.post(path, headers=signed, content=body).json() == {"accepted": 2}
        assert client.post(path, headers=signed, content=body).status_code == 409
        state = client.get("/api/lean/state").json()
        assert state["source"] == "Authorized external feed" and state["price"] == 20000.25
        assert {"account", "journal", "orders_ready", "order_status"}.isdisjoint(state)
    assert list(tmp_path.iterdir()) == []


def test_tokenless_controls_reject_external_clients_sites_and_hosts():
    cfg = settings()
    desk = LeanDesk(cfg, Observer([]))
    app = create_app(cfg, desk)
    path = "/api/lean/control"
    payload = {"mode": "observe"}

    with TestClient(app, base_url=cfg.origin, client=("192.0.2.1", 50000)) as remote:
        assert remote.get("/api/lean/state").status_code == 403
        assert remote.post(path, json=payload, headers={"Origin": cfg.origin}).status_code == 403

    with TestClient(app, base_url=cfg.origin, client=("127.0.0.1", 50000)) as local:
        assert local.get("/api/lean/state", headers={"Host": "example.com"}).status_code == 400
        assert local.get("/api/lean/state", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert local.post(path, json=payload, headers={"Origin": "https://example.com"}).status_code == 403
        assert local.post(path, json=payload, headers={"Origin": cfg.origin, "Sec-Fetch-Site": "same-site"}).status_code == 403
        assert desk.mode == "stopped"
        assert local.post(path, json=payload, headers={"Origin": cfg.origin, "Sec-Fetch-Site": "same-origin"}).json()["mode"] == "observe"


def test_budget_verification_checks_the_cycle_and_never_increases_the_current_allowance(tmp_path, monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 12, 9, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)
    cfg = replace(settings(), budget_path=tmp_path / "budget.sqlite3")
    budget = BudgetGuard.initialize(cfg.budget_path, monthly_limit_micros=100_000_000,
                                   renewal_anchor=datetime(2026, 11, 19, tzinfo=UTC),
                                   opening_spent_micros=45_500_000)
    path = "/api/lean/budget/verify"
    headers = {"Origin": cfg.origin}
    period = budget.snapshot(Clock.current).period_end
    verified = {"period_end": period.isoformat(), "remaining_usd": "54.23"}

    with TestClient(create_app(cfg), base_url=cfg.origin, client=("127.0.0.1", 50000)) as client:
        assert client.post(path, json=verified).status_code == 403
        assert client.post(path, headers=headers, json={**verified, "remaining_usd": "100.01"}).status_code == 422
        assert client.post(path, headers=headers, json={**verified, "remaining_usd": "54.231"}).status_code == 422
        assert client.post(path, headers=headers, json=verified).json()["analysis_budget"]["remaining_usd"] == 54.23
        response = client.post(path, headers=headers, json={**verified, "remaining_usd": "100.00"})
        assert response.json()["analysis_budget"]["remaining_usd"] == 54.23

        Clock.current = period + timedelta(hours=1)
        assert client.get("/api/lean/state").json()["analysis_budget"]["authorized"] is False
        assert client.post(path, headers=headers, json=verified).status_code == 409
        next_period = budget.snapshot(Clock.current).period_end.isoformat()
        renewal = client.post(path, headers=headers, json={"period_end": next_period, "remaining_usd": "98.75"})
        assert renewal.json()["analysis_budget"] == {"authorized": True, "blocked": False, "limit_usd": 100.0,
                                                     "period_end": next_period, "remaining_usd": 98.75}
    assert BudgetGuard(cfg.budget_path).snapshot(Clock.current).remaining_micros == 98_750_000


async def test_lean_displays_signals_and_clears_them_when_stopped():
    desk = LeanDesk(settings(), Observer(["BUY", "WAIT", "SELL"]))
    desk.accept(quotes(desk), Source.EXTERNAL, "fixture-1", datetime.now(UTC))
    desk.set_mode("observe")
    for action in ("BUY", "WAIT", "SELL"):
        await desk.observe()
        assert desk.state()["signal"] == action
        assert desk.state()["last_analysis"]["accepted"] is True
        assert desk.state()["last_analysis"]["action"] == action
    desk.set_mode("stopped")
    assert desk.state()["signal"] is None
    assert desk.state()["last_analysis"] is None


@pytest.mark.parametrize(("age", "expected"), [(7.999, "BUY"), (8.001, None)])
async def test_lean_measures_decision_age_even_when_feed_stays_fresh(monkeypatch, age, expected):
    now = datetime.now(UTC)
    start = now

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    class Delayed(Observer):
        async def decide(self, charts, market_quote):
            nonlocal now
            now = start + timedelta(seconds=age)
            batch = TickBatch(contract=desk.settings.contract, ticks=[Tick(
                timestamp=now, last=20000.25, bid=20000, ask=20000.25, volume=1)])
            desk.accept(batch, Source.EXTERNAL, "fresh", now)
            return Signal(action="BUY")

    monkeypatch.setattr(lean, "datetime", Clock)
    desk = LeanDesk(settings(), Delayed([]))
    batch = quotes(desk)
    batch.ticks[-1] = batch.ticks[-1].model_copy(update={"timestamp": start})
    desk.accept(batch, Source.EXTERNAL, "start", now)
    desk.set_mode("observe")
    await desk.observe()
    state = desk.state()
    assert state["fresh"] is True and state["signal"] == expected
    assert state["last_analysis"]["accepted"] is (expected is not None)
    assert state["last_analysis"]["snapshot_age_ms"] == pytest.approx(age * 1000)


def test_ninjatrader_clock_correction_preserves_quote_freshness_check():
    now = datetime.now(UTC)
    cfg = replace(settings(), ninjatrader_clock_correction_ms=3000)
    desk = LeanDesk(cfg)
    tick = Tick(timestamp=now + timedelta(milliseconds=2700), last=20000, bid=19999.75, ask=20000.25, volume=1)
    batch = TickBatch(contract=cfg.contract, ticks=[tick])
    with pytest.raises(ValueError, match="future"):
        desk.accept(batch, Source.EXTERNAL, "uncorrected", now)
    desk.accept(batch, Source.NINJATRADER, "corrected", now)
    assert desk.market.tick.timestamp == now - timedelta(milliseconds=300)
    assert desk.fresh()


async def test_stop_ignores_an_analysis_already_in_progress():
    started = asyncio.Event()
    resume = asyncio.Event()

    class Delayed(Observer):
        async def decide(self, charts, market_quote):
            started.set()
            await resume.wait()
            return Signal(action="BUY")

    desk = LeanDesk(settings(), Delayed([]))
    desk.accept(quotes(desk), Source.EXTERNAL, "fixture-1", datetime.now(UTC))
    desk.set_mode("observe")
    analysis = asyncio.create_task(desk.observe())
    await started.wait()
    desk.set_mode("stopped")
    resume.set()
    await analysis
    assert desk.mode == "stopped" and desk.signal is None


class Desktop:
    def __init__(self):
        self.clicks = []
        self.panel = OrderPanel(0, ())

    def order_panel(self, binding, restore=None):
        return self.panel

    def click_when_flat(self, binding, side, current):
        assert self.panel.flat
        return self.panel if self.click(binding, side, current) else None

    def bind(self, contract):
        return ChartBinding(30, "/chart/demo/", dated_symbol(contract), "1", "Market bracket")

    def chart_in_foreground(self, binding):
        return True

    def click(self, binding, side, current):
        if not current():
            return False
        self.clicks.append((binding, side))
        return True


async def arm_desktop(desk):
    desk.accept(quotes(desk), Source.EXTERNAL, "fixture-1", datetime.now(UTC))
    desk.set_mode("desktop")
    desk.desktop_ready_at = 0
    await desk.observe()
    assert desk.status == "desktop_armed"


@pytest.mark.parametrize("direction", ["BUY", "SELL"])
async def test_one_click_handoff_for_five_frame_decision(direction):
    desktop = Desktop()
    desk = LeanDesk(settings(), Observer(["WAIT", direction, "WAIT"]), desktop)
    await arm_desktop(desk)
    await desk.observe()
    assert desktop.clicks == []
    await desk.observe()
    assert desk.status == "desktop_waiting_for_order" and desk.pending_entry is not None
    desktop.panel = OrderPanel(0, (OrderRow("MNQZ2026", direction, "Market", "1", "Rejected", "one"),))
    await desk.observe()
    await desk.observe()
    assert desktop.clicks == [(desktop.bind(desk.settings.contract), direction)]
    assert desk.state()["desktop_detail"] == direction
    assert desk.mode == "observe" and desk.status == "watching" and desk.state()["desktop_result"] == "desktop_clicked"


@pytest.mark.parametrize("retraces_before_click", [False, True])
async def test_breakout_waits_for_the_15_second_close_and_is_checked_again_before_click(
    tmp_path, monkeypatch, retraces_before_click,
):
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    class Clock(datetime):
        current = start + timedelta(seconds=61)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    class BreakoutObserver:
        async def decide(self, charts, market_quote):
            return Signal(action="BUY", setup="breakout", reason="The short range has broken.")

    class RecordingDesktop(Desktop):
        panel = OrderPanel(0, ())

        def order_panel(self, binding, restore=None):
            return self.panel

        def click_when_flat(self, binding, side, current):
            if retraces_before_click:
                publish("retraced", [(76, 20000.0)])
            return self.panel if self.click(binding, side, current) else None

    def publish(nonce, trades):
        ticks = [Tick(timestamp=start + timedelta(seconds=second), last=price,
                      bid=price - 0.25, ask=price + 0.25, volume=1) for second, price in trades]
        Clock.current = ticks[-1].timestamp
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks), Source.EXTERNAL, nonce, Clock.current)

    monkeypatch.setattr(lean, "datetime", Clock)
    desktop = RecordingDesktop()
    desk = LeanDesk(replace(settings(), entry_review_path=tmp_path / "entries.sqlite3"),
                    BreakoutObserver(), desktop)
    publish("initial", [(1, 20000.0), (16, 20000.0), (31, 20000.0), (46, 20000.0), (61, 20000.5)])
    desk.set_mode("desktop_continuous")
    desk.desktop_ready_at = 0
    await desk.observe()
    await desk.observe()
    assert desk.status == "waiting_for_breakout_confirmation"
    assert desk.state()["last_analysis"]["execution_block"] == "breakout_confirmation"
    assert desktop.clicks == []

    publish("closed", [(75, 20000.5)])
    await desk.observe()
    assert desk.entry_review is not None
    if retraces_before_click:
        assert desk.status == "waiting_for_breakout_confirmation"
        assert desktop.clicks == [] and desk.entry_review.page(1)["entries"] == []
    else:
        assert len(desktop.clicks) == 1
        desktop.panel = OrderPanel(1, (OrderRow(
            "CME_MINI:MNQZ2026", "Buy", "Market", "1", "Filled", "confirmed", "2026-12-10 12:01:16", 20000.5,
        ),))
        await desk.observe()
        [record] = desk.entry_review.page(1)["entries"]
        assert record["order_id"] == "confirmed"
        assert record["breakout_confirmation"] == {"level": 20000.0, "bar_closed_at": int(start.timestamp()) + 75}


@pytest.mark.parametrize("side,direction", [("BUY", 1), ("SELL", -1)])
@pytest.mark.parametrize("case", ["at_limit", "over_limit", "moves_before_click"])
async def test_breakout_distance_uses_executable_quote_again_before_click(monkeypatch, side, direction, case):
    start = datetime(2026, 12, 10, 10, 0, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return start.astimezone(tz)

    class RecheckDesktop(Desktop):
        def click_when_flat(self, binding, side, current):
            if case == "moves_before_click":
                publish(4.25)
            return OrderPanel(0, ()) if self.click(binding, side, current) else None

    def publish(distance):
        last = 20000 + direction * (distance - 0.25)
        trade = Tick(timestamp=start, last=last, bid=last - 0.25, ask=last + 0.25, volume=1)
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=[trade]), Source.NINJATRADER,
                    str(distance), start)
        desk.short_breakout_context = (trade, {side: ShortBreakout(20000.0, int(start.timestamp()) - 5)})

    monkeypatch.setattr(lean, "datetime", Clock)
    desktop = RecheckDesktop()
    desk = LeanDesk(replace(settings(), contract=paper_contract("NQ", "2026-12")), Observer([]), desktop)
    desk.set_mode("desktop_continuous")
    desk.last_analysis = {}
    publish(4.25 if case == "over_limit" else 4.0)
    await desk._click_desktop(desktop, desktop.bind(desk.settings.contract),
                              Signal(action=side, setup="breakout"), start, None, None)
    if case == "at_limit":
        assert len(desktop.clicks) == 1
        assert desk.pending_entry is not None
    else:
        assert not desktop.clicks
        assert desk.status == "waiting_for_breakout_price"
        assert desk.last_analysis["execution_block"] == "breakout_extension"


@pytest.mark.parametrize("scenario, should_click", [
    ("same_side", False), ("old_confirmation", False), ("new_confirmation", True),
    ("opposite_side", True), ("elapsed", True), ("profitable_stop", True),
])
async def test_losing_stop_streak_requires_a_fresh_same_side_entry(tmp_path, monkeypatch, scenario, should_click):
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    class Clock(datetime):
        current = start

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    class ReviewDesktop(Desktop):
        panel = OrderPanel(0, ())

        def order_panel(self, binding, restore=None):
            return self.panel

        def click_when_flat(self, binding, side, current):
            return self.panel if self.panel.flat and self.click(binding, side, current) else None

    def tick(offset):
        Clock.current = start + timedelta(seconds=offset)
        trade = Tick(timestamp=Clock.current, last=20000, bid=19999.75, ask=20000.25, volume=1)
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=[trade]),
                    Source.EXTERNAL, str(offset), Clock.current)
        return trade

    monkeypatch.setattr(lean, "datetime", Clock)
    desktop = ReviewDesktop()
    desk = LeanDesk(replace(settings(), entry_review_path=tmp_path / "entries.sqlite3"), Observer([]), desktop)
    desk.set_mode("desktop_continuous")
    binding = desktop.bind(desk.settings.contract)
    sell = Signal(action="SELL", setup="reversal", reason="Price rejected the upper range.")
    first_orders = ()
    for number in range(2):
        offset = number * 70
        await desk._click_desktop(desktop, binding, sell, tick(offset).timestamp, None, None, snapshot_price=20000)
        assert len(desktop.clicks) == number + 1
        symbol = "CME_MINI:MNQZ2026"
        placed = f"2026-12-10 10:0{number}:01"
        # Observe attached exits before the simulated stop is moved and filled.
        desktop.panel = OrderPanel(1, first_orders + (
            OrderRow(symbol, "Sell", "Market", "1", "Filled", f"entry{number}", placed, 20000, 19992.5, 20007.5),
            OrderRow(symbol, "Buy", "Stop Loss", "1", "Working", f"sl{number}", placed, stop_trigger=20007.5),
            OrderRow(symbol, "Buy", "Take Profit", "1", "Working", f"tp{number}", placed, limit_price=19992.5),
        ))
        assert not await desk._ready_for_entry(desktop, binding, desk.epoch)
        assert desk.status == "desktop_waiting_for_flat"
        stop_fill = 19999.75 if scenario == "profitable_stop" and number == 1 else 20001
        first_orders += (
            OrderRow(symbol, "Sell", "Market", "1", "Filled", f"entry{number}", placed, 20000, 19998, 20001),
            OrderRow(symbol, "Buy", "Stop Loss", "1", "Filled", f"sl{number}", placed, stop_fill,
                     stop_trigger=20000.75),
            OrderRow(symbol, "Buy", "Take Profit", "1", "Cancelled", f"tp{number}", placed),
        )
        tick(offset + 5)
        desktop.panel = OrderPanel(0, first_orders)
        assert await desk._ready_for_entry(desktop, binding, desk.epoch)
    record = desk.entry_review.page(1)["entries"][0]
    assert record["entry_fill_price"] == record["snapshot_price"] == 20000
    assert record["exit_fill_price"] == stop_fill and record["exit_order_id"] == "sl1"
    assert record["stop_price"] == 20001 and record["target_price"] == 19998
    assert record["exit_stop_trigger"] == 20000.75
    assert record["stop_slippage_usd"] == (stop_fill - 20000.75) * 2
    assert record["exit_observed_at"] == Clock.now(UTC).isoformat()

    latest = tick(136 if scenario == "elapsed" else 92)
    if scenario in ("old_confirmation", "new_confirmation"):
        end = 60 if scenario == "old_confirmation" else 90
        desk.short_breakout_context = (latest, {"SELL": ShortBreakout(20000.25, int(start.timestamp()) + end)})
    next_signal = Signal(action="BUY", setup="other", reason="Downside rejection.") if scenario == "opposite_side" else sell
    desk.last_analysis = {}
    await desk._click_desktop(desktop, binding, next_signal, latest.timestamp, None, None)
    assert len(desktop.clicks) == (3 if should_click else 2)
    if not should_click:
        assert desk.last_analysis["execution_block"] == "same_side_stop"
        assert desk.status == "waiting_for_retry_confirmation"


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("scenario", ["approved", "opposite", "retrace", "unclassified", "occupied", "gap"])
async def test_nq_absorption_independent_entry_and_review(tmp_path, monkeypatch, direction, scenario):
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    side = "BUY" if direction == 1 else "SELL"
    opposite = "SELL" if direction == 1 else "BUY"

    class Clock(datetime):
        current = start

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    class Reviewer:
        requests = []

        async def decide(self, charts, quote):
            candidate = quote.get("absorption_setup")
            self.requests.append(candidate)
            if candidate is None:
                return Signal(action="WAIT")
            return Signal(action=opposite if scenario == "opposite" else side, setup="retest",
                          reason="The closed candle confirms the absorption retest.")

    class AbsorptionDesktop(Desktop):
        panel = OrderPanel(0, ())

        def order_panel(self, binding, restore=None):
            return self.panel

        def click_when_flat(self, binding, side, current):
            if scenario == "retrace":
                publish(9, [13], seconds=5)
            return self.panel if self.panel.flat and self.click(binding, side, current) else None

    def publish(minute, prices, *, seconds=0, retest=False, gap=False):
        ticks = []
        for i, value in enumerate(prices):
            price = 20000 + direction * value * 0.25
            absorption_print = retest and value == 12
            if absorption_print and scenario != "unclassified":
                bid, ask = (price, price + 0.25) if direction == 1 else (price - 0.25, price)
            else:
                bid, ask = price - 0.25, price + 0.25
            ticks.append(Tick(timestamp=start + timedelta(minutes=minute, seconds=seconds + i),
                              last=price, bid=bid, ask=ask, volume=5 if absorption_print else 1))
        Clock.current = ticks[-1].timestamp
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks, continuity_lost=gap),
                    Source.NINJATRADER, f"{minute}:{seconds}", Clock.current)

    monkeypatch.setattr(lean, "datetime", Clock)
    desktop, observer = AbsorptionDesktop(), Reviewer()
    desk = LeanDesk(replace(settings(), contract=paper_contract("NQ", "2026-12"), entry_strategy="both",
                            entry_review_path=tmp_path / "entries.sqlite3"), observer, desktop)
    desk.set_mode("desktop_continuous")
    desk.desktop_ready_at = 0
    for minute, values in enumerate([[8], [9, 8], [10, 8], [12, 10], [10, 9], [11, 10],
                                     [14, 13], [12, 14, 13], [15]]):
        publish(minute, values, retest=minute == 7, gap=scenario == "gap" and minute == 8)
        await desk.observe()
    assert observer.requests and all(request is None for request in observer.requests)
    assert not desktop.clicks

    if scenario == "occupied":
        desktop.panel = OrderPanel(1, ())
    publish(9, [16])
    await desk.observe()
    requests = [request for request in observer.requests if request is not None]
    if scenario in {"unclassified", "occupied", "gap"}:
        assert not requests and not desktop.clicks
        return
    [candidate] = requests
    assert candidate["side"] == side
    assert candidate["confirmed_at"] == int(start.timestamp()) + 9 * 60
    assert candidate["absorption_delta"] == 5

    if scenario != "approved":
        assert not desktop.clicks
        await desk.observe()
        assert [request for request in observer.requests if request is not None] == [candidate]
        return

    assert [clicked for _, clicked in desktop.clicks] == [side]
    symbol, stamp = "CME_MINI:NQZ2026", "2026-12-10 10:09:00"
    fill_price = 20000 + direction * 4
    desktop.panel = OrderPanel(0, (
        OrderRow(symbol, side, "Market", "1", "Filled", "entry", stamp, fill_price,
                 fill_price + direction * 7.5, fill_price - direction * 7.5),
        OrderRow(symbol, opposite, "Stop Loss", "1", "Cancelled", "stop", stamp,
                 stop_trigger=fill_price - direction * 7.5),
        OrderRow(symbol, opposite, "Take Profit", "1", "Filled", "target", stamp, fill_price + direction * 7.5,
                 limit_price=fill_price + direction * 7.5),
    ))
    await desk.observe()
    [row] = desk.entry_review.page(1)["entries"]
    assert row["absorption_confirmation"] == candidate
    assert row["exit_kind"] == "Take Profit" and row["gross_pnl_usd"] == 150
    assert row["execution_observation"]["risk_fill"]["issue"] is None
    assert "breakout_confirmation" not in row


def test_tradingview_launch_starts_observation_without_arming():
    cfg = replace(settings(), desktop_enabled=True)
    desktop = Desktop()
    desk = LeanDesk(cfg, Observer([]), desktop)
    assert desk.mode == "observe" and desk.status == "waiting_for_quotes"
    assert desk.binding is None and desktop.clicks == []


async def test_desktop_waits_for_chart_before_binding_and_before_deciding():
    class Tabbed(Desktop):
        foreground = False

        def bind(self, contract):
            if not self.foreground:
                raise ChartNotForeground("Chart is in a background tab")
            return super().bind(contract)

        def chart_in_foreground(self, binding):
            return self.foreground

    desktop = Tabbed()
    desk = LeanDesk(settings(), Observer(["BUY"]), desktop)
    desk.accept(quotes(desk), Source.EXTERNAL, "fixture-1", datetime.now(UTC))
    desk.set_mode("desktop")
    desk.desktop_ready_at = 0
    await desk.observe()
    assert desk.mode == "desktop" and desk.binding is None and desk.status == "desktop_waiting_for_chart"
    desktop.foreground = True
    await desk.observe()
    desktop.foreground = False
    await desk.observe()
    assert desk.mode == "desktop" and desk.status == "desktop_waiting_for_chart" and desktop.clicks == []
    desktop.foreground = True
    await desk.observe()
    assert [side for _, side in desktop.clicks] == ["BUY"]


async def test_old_buy_signal_is_discarded_if_tab_changes_during_analysis():
    class Tabbed(Desktop):
        available = False

        def click(self, binding, side, current):
            if not self.available:
                raise ChartNotForeground("The selected tab changed during analysis")
            return super().click(binding, side, current)

    desktop = Tabbed()
    desk = LeanDesk(settings(), Observer(["BUY", "WAIT", "SELL"]), desktop)
    await arm_desktop(desk)
    await desk.observe()
    assert desk.mode == "desktop" and desk.signal is None and desk.status == "desktop_waiting_for_chart"
    desktop.available = True
    await desk.observe()
    assert desktop.clicks == [] and desk.state()["signal"] == "WAIT"
    await desk.observe()
    assert [side for _, side in desktop.clicks] == ["SELL"]


async def test_transient_model_error_leaves_observation_running():
    class Retrying(Observer):
        failed = False

        async def decide(self, charts, market_quote):
            if not self.failed:
                self.failed = True
                raise RuntimeError("temporary provider outage")
            return await super().decide(charts, market_quote)

    desk = LeanDesk(settings(), Retrying(["WAIT"]))
    desk.accept(quotes(desk), Source.EXTERNAL, "fixture-1", datetime.now(UTC))
    desk.set_mode("observe")
    await desk.observe()
    assert desk.mode == "observe" and desk.status == "analysis_unavailable"
    desk.analysis_retry_at = 0
    await desk.observe()
    assert desk.state()["signal"] == "WAIT"


async def test_changed_desktop_preset_disarms_without_stopping_observation():
    class Moved(Desktop):
        def click(self, binding, side, current):
            raise DesktopBlocked("Selected preset changed")

    desktop = Moved()
    desk = LeanDesk(settings(), Observer(["SELL"]), desktop)
    await arm_desktop(desk)
    await desk.observe()
    assert desktop.clicks == []
    assert desk.mode == "observe" and desk.state()["desktop_result"] == "desktop_blocked"


async def test_stop_revokes_in_progress_desktop_click():
    waiting, resume = Event(), Event()

    class DelayedClick(Desktop):
        def click(self, binding, side, current):
            waiting.set()
            assert resume.wait(timeout=3)
            return super().click(binding, side, current)

    desktop = DelayedClick()
    desk = LeanDesk(settings(), Observer(["BUY"]), desktop)
    await arm_desktop(desk)
    analysis = asyncio.create_task(desk.observe())
    assert await asyncio.to_thread(waiting.wait, 2)
    desk.set_mode("stopped")
    with pytest.raises(ValueError, match="current desktop session"):
        desk.set_mode("desktop")
    resume.set()
    await analysis
    assert desktop.clicks == []
    assert desk.status == "stopped"


async def test_continuous_desktop_waits_for_confirmation_and_rearms_without_user_input(monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 12, 8, 21, 3, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    class SessionDesktop(Desktop):
        foreground = True
        panel = OrderPanel(0, ())
        restore_attempts = 0

        def chart_in_foreground(self, binding):
            return self.foreground

        def order_panel(self, binding, restore=None):
            if self.panel is None:
                if restore is not None and restore():
                    self.restore_attempts += 1
                raise OrderPanelUnavailable("Open Orders")
            return self.panel

        def click_when_flat(self, binding, side, current):
            panel = self.order_panel(binding)
            assert panel.flat
            return panel if self.click(binding, side, current) else None

    class SessionObserver(Observer):
        async def decide(self, charts, market_quote):
            return Signal(action=next(self.actions))

    monkeypatch.setattr(lean, "datetime", Clock)
    desktop = SessionDesktop()
    desk = LeanDesk(settings(), SessionObserver(["SELL", "BUY"]), desktop)
    contract = desk.settings.contract
    initial = Tick(timestamp=Clock.instant, last=20000.25, bid=20000, ask=20000.25, volume=1)
    batch = TickBatch(contract=contract, ticks=[
        initial.model_copy(update={"timestamp": Clock.instant - timedelta(minutes=1)}), initial,
    ])
    desk.accept(batch, Source.EXTERNAL, "start", Clock.instant)
    desk.set_mode("desktop_continuous")
    desk.desktop_ready_at = 0
    await desk.observe()

    entry = OrderRow("CME_MINI:MNQZ2026", "Sell", "Market", "1", "Filled", "new-entry", "12:00",
                     20000, 19992.5, 20007.5)
    old_order = replace(entry, order_id="old-entry")
    stop = OrderRow(entry.symbol, "Buy", "Stop Loss", "1", "Working", "stop", "12:00", stop_trigger=20007.5)
    target = OrderRow(entry.symbol, "Buy", "Take Profit", "1", "Working", "target", "12:00", limit_price=19992.5)
    desktop.panel = None
    await desk.observe()
    assert desk.status == "desktop_waiting_for_orders_panel" and not desktop.clicks
    desktop.panel = OrderPanel(0, (old_order, stop))
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat" and not desktop.clicks
    desktop.panel = OrderPanel(0, (old_order,))
    await desk.observe()
    assert desk.status == "desktop_waiting_for_order" and desk.state()["desktop_detail"] == "SELL"
    await desk.observe()
    assert desk.status == "desktop_waiting_for_order" and len(desktop.clicks) == 1

    desktop.panel = None
    await desk.observe()
    assert desktop.restore_attempts == 2
    assert desk.pending_entry is not None and desk.status == "desktop_waiting_for_orders_panel"
    assert len(desktop.clicks) == 1

    desktop.panel = OrderPanel(1, (old_order, entry, stop, target))
    await desk.observe()
    assert desk.status == "desktop_waiting_for_flat" and len(desktop.clicks) == 1
    desktop.panel = OrderPanel(0, (old_order, entry, replace(stop, status="Filled", fill_price=20007.5),
                                   replace(target, status="Cancelled")))
    await desk.observe()
    assert desk.status == "desktop_waiting_for_next_candle" and len(desktop.clicks) == 1

    Clock.instant += timedelta(minutes=1)
    desk.accept(TickBatch(contract=contract, ticks=[initial.model_copy(update={"timestamp": Clock.instant})]),
                Source.EXTERNAL, "next", Clock.instant)
    desktop.foreground = False
    await desk.observe()
    assert desk.status == "desktop_waiting_for_chart" and len(desktop.clicks) == 1
    desktop.foreground = True
    await desk.observe()
    assert desk.mode == "desktop_continuous"
    assert [side for _, side in desktop.clicks] == ["SELL", "BUY"]
    desk.set_mode("stopped")
    await desk.observe()
    assert desk.status == "stopped" and len(desktop.clicks) == 2


@pytest.mark.parametrize("uncertain", [False, True])
async def test_continuous_desktop_stays_armed_after_a_fault_and_checks_before_retrying(uncertain):
    class FaultyDesktop(Desktop):
        covered = True
        attempted = []

        def order_panel(self, binding, restore=None):
            return OrderPanel(0, ())

        def check_buttons(self, binding):
            if self.covered:
                raise DesktopBlocked("The trade button is covered or unavailable.")

        def click_when_flat(self, binding, side, current):
            self.attempted.append(side)
            if self.covered and uncertain:
                raise RuntimeError("The result of the click is unknown")
            self.check_buttons(binding)
            return self.order_panel(binding) if self.click(binding, side, current) else None

    desktop = FaultyDesktop()
    desk = LeanDesk(settings(), Observer(["BUY", "SELL"]), desktop)
    desk.accept(quotes(desk), Source.EXTERNAL, "initial", datetime.now(UTC))
    desk.set_mode("desktop_continuous")
    desk.desktop_ready_at = 0
    await desk.observe()
    await desk.observe()
    expected = "desktop_uncertain" if uncertain else "desktop_blocked"
    assert desk.mode == "desktop_continuous" and desk.status == expected
    assert desk.signal is None

    await desk.observe()
    assert desktop.attempted == ["BUY"] and not desktop.clicks
    desktop.covered = False
    await desk.observe()
    assert desk.mode == "desktop_continuous"
    if uncertain:
        assert desk.status == expected and desktop.attempted == ["BUY"] and not desktop.clicks
    else:
        assert desktop.attempted == ["BUY", "SELL"]
        assert [side for _, side in desktop.clicks] == ["SELL"]
        assert desk.status == "desktop_waiting_for_order"


@pytest.mark.parametrize("matched_exit,retry_write", [(True, False), (False, False), (True, True)])
async def test_entry_review_keeps_the_model_setup_and_matches_a_confirmed_bracket(
    tmp_path, monkeypatch, matched_exit, retry_write,
):
    class ReviewDesktop(Desktop):
        panel = OrderPanel(0, ())

        def order_panel(self, binding, restore=None):
            return self.panel

        def click_when_flat(self, binding, side, current):
            return self.panel if self.panel.flat and self.click(binding, side, current) else None

    class SetupObserver(ChartObserver):
        async def decide(self, charts, market_quote):
            return Signal(action="BUY", setup="retest", reason="בדקה המחיר בדק שוב את רמת הפריצה.")

    desktop = ReviewDesktop()
    cfg = replace(settings(), entry_review_path=tmp_path / "entries.sqlite3", budget_path=tmp_path / "budget.sqlite3")
    now = datetime.now(UTC)
    budget = BudgetGuard.initialize(cfg.budget_path, monthly_limit_micros=100_000_000,
                                   renewal_anchor=now.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
                                   opening_spent_micros=45_770_000)
    observer = SetupObserver("test", "gpt-6.2-astra", astra_low=True, budget=budget)
    desk = LeanDesk(cfg, observer, desktop)
    desk.accept(quotes(desk), Source.EXTERNAL, "review", datetime.now(UTC))
    desk.set_mode("desktop_continuous")
    desk.desktop_ready_at = 0
    await desk.observe()
    await desk.observe()
    assert desk.entry_review.page(1)["entries"] == []
    budget.tighten_remaining(datetime.now(UTC), 52_000_000)

    stamp = "2026-12-09 10:01:05"
    entry = OrderRow("CME_MINI:MNQZ2026", "Buy", "Market", "1", "Filled", "entry", stamp, 20000.0, 20007.5, 19992.5)
    stop = OrderRow(entry.symbol, "Sell", "Stop Loss", "1", "Working", "stop", stamp, stop_trigger=19992.5)
    target = OrderRow(entry.symbol, "Sell", "Take Profit", "1", "Working", "target", stamp, limit_price=20007.5)
    desktop.panel = OrderPanel(1, (entry, stop, target))
    await desk.observe()
    await desk.observe()
    [open_trade] = desk.entry_review.page(1)["entries"]
    assert open_trade["setup"] == "retest" and open_trade["reason"] == "בדקה המחיר בדק שוב את רמת הפריצה."
    assert open_trade["order_id"] == "entry" and not open_trade["closed"]
    assert open_trade["decision_model"] == "gpt-6.2-astra"
    assert open_trade["credit_remaining_usd"] == 54.23

    exit_order = replace(target, status="Filled", fill_price=20007.5, placed_at=stamp if matched_exit else "different")
    desktop.panel = OrderPanel(0, (entry, replace(stop, status="Cancelled"), exit_order))
    save = desk.entry_review.save
    if retry_write:
        def temporarily_busy(records):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(desk.entry_review, "save", temporarily_busy)
    await desk.observe()
    if retry_write:
        assert desk.state()["entry_review_error"] and desk.mode == "desktop_continuous"
        monkeypatch.setattr(desk.entry_review, "save", save)
        await desk.observe()
        assert not desk.state()["entry_review_error"]

    with TestClient(create_app(cfg), base_url=cfg.origin, client=("127.0.0.1", 50000)) as client:
        result = client.get("/api/lean/entries")
    assert result.status_code == 200
    [closed_trade] = result.json()["entries"]
    assert closed_trade["id"] == open_trade["id"] and closed_trade["closed"]
    assert closed_trade["gross_pnl_usd"] == (15.0 if matched_exit else None)
    assert closed_trade["decision_model"] == open_trade["decision_model"]
    assert closed_trade["credit_remaining_usd"] == open_trade["credit_remaining_usd"]
    await observer.close()
