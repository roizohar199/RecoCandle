"""No external calls: a signed native signal and a fake TradingView order panel."""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aht import lean
from aht.absorption import RetestFlow
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.http_security import signature
from aht.lean import LeanDesk, LeanSettings, Signal, create_app
from aht.roi_inbox import RoiInbox, RoiMessage
from aht.tradingview_desktop import ChartBinding, OrderPanel, OrderRow

BASE = datetime(2026, 12, 14, 11, 26, tzinfo=UTC)


class Clock(datetime):
    current = BASE

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz)


def config(tmp_path):
    return LeanSettings("x"*40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                        entry_strategy="both", roi_path=tmp_path/"roi.db", entry_review_path=tmp_path/"entry.db",
                        prior_high_layout="Example")


def packet(side="BUY", expiry="2027-03", at=BASE):
    sign = 1 if side == "BUY" else -1
    ts = int(at.timestamp())
    return RoiMessage.model_validate(dict(kind="signal", instrument="NQ", expiry=expiry, sent_at=ts+1,
        signal=dict(confirmed_at=ts, retest_at=ts-60, absorption_delta=3, side=side,
                    level=20000, rejection_extreme=20000+sign, confirmation_close=20000+2*sign)))


def test_native_endpoint_auth_and_mode(tmp_path):
    settings = config(tmp_path)
    now = int(datetime.now(UTC).timestamp())
    route = "/api/bridge/roi-nq"
    raw = json.dumps(dict(instrument="NQ", expiry="2027-03", sent_at=now, kind="heartbeat", signal=None))
    nonce = uuid4().hex
    digest = signature(settings.feed_secret, f"POST\n{route}\n{now}\n{nonce}\n{raw}".encode())
    headers = {"X-Aht-Timestamp": str(now), "X-Aht-Nonce": nonce, "X-Aht-Signature": digest}
    with TestClient(create_app(settings), base_url=settings.origin, client=("127.0.0.1", 1234)) as api:
        assert api.post(route, content=raw+" ", headers=headers).status_code == 401
        assert api.post(route, content=raw, headers=headers).json() == {"status": "heartbeat"}
        assert api.post(route, content=raw, headers=headers).status_code == 409
        audit = api.get("/api/lean/state").json()["roi_nq"]
        assert audit["source"] == "indicator" and audit["last_contact_at"] and not audit["recent"]


@pytest.mark.parametrize("field,value", [("side", "WAIT"), ("confirmed_at", 1), ("absorption_delta", 0),
                                         ("level", 20000.1), ("confirmation_close", 20000.75)])
def test_bad_signal(field, value):
    raw = packet().model_dump()
    raw["signal"][field] = value
    with pytest.raises(ValidationError):
        RoiMessage.model_validate(raw)


class Desktop:
    panel = OrderPanel(0, ())

    def __init__(self):
        self.clicks = []

    def chart_in_foreground(self, binding):
        return True

    def order_panel(self, binding, current):
        return self.panel

    def click_when_flat(self, binding, side, current):
        if current() and self.panel.flat:
            current.before_dispatch()
            self.clicks.append(side)
            return self.panel


class NoApproval:
    calls = 0

    async def decide(self, *args):
        self.calls += 1
        return Signal(action="WAIT")


def prep(tmp_path, monkeypatch, side="BUY", *, with_retest=False):
    monkeypatch.setattr(lean, "datetime", Clock)
    Clock.current = BASE-timedelta(seconds=20)
    desktop, observer = Desktop(), NoApproval()
    desk = LeanDesk(config(tmp_path), observer, desktop)
    desk.set_mode("desktop_continuous")
    desk.binding = ChartBinding(1, "https://www.tradingview.com/chart/Example/", "NQH2027", "1", "bracket")
    Clock.current = BASE+timedelta(seconds=1)
    price = 20002 if side == "BUY" else 19998
    ticks = [Tick(timestamp=Clock.current-timedelta(seconds=d), last=price, bid=price-.25, ask=price, volume=1)
             for d in (61, 0)]
    if with_retest:
        ticks = [Tick(timestamp=BASE+timedelta(seconds=sec), last=20000, bid=20000, ask=20000.25, volume=3)
                 for sec in range(-121, -60)] + [
            Tick(timestamp=BASE+timedelta(seconds=sec), last=20002, bid=20001.75, ask=20002, volume=1)
            for sec in range(-60, 2)]
    desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks), Source.NINJATRADER, uuid4().hex, Clock.current)
    return desktop, desk, observer


@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_once_no_model_gate_and_entry_journal(tmp_path, monkeypatch, side):
    desktop, desk, observer = prep(tmp_path, monkeypatch, side)
    assert desk.absorption is None
    results = await asyncio.gather(*(desk.receive_roi(packet(side), uuid4().hex, Clock.current) for _ in range(2)))
    assert sorted(results) == ["duplicate", "waiting"]
    await desk.observe()
    assert desktop.clicks == [side] and observer.calls == 0
    assert desk.roi.recent[0]["status"] == "dispatched"
    assert desk.pending_entry.decision_model == "roi_nq_v11"
    sym, opposite = "CME_MINI:NQH2027", "SELL" if side == "BUY" else "BUY"
    diff = 7.5 if side == "BUY" else -7.5
    desktop.panel = OrderPanel(0, (
        OrderRow(sym, side, "Market", "1", "Filled", "entry", "stamp", 20000, 20000 + diff, 20000 - diff),
        OrderRow(sym, opposite, "Stop Loss", "1", "Cancelled", "stop", "stamp", stop_trigger=20000 - diff),
        OrderRow(sym, opposite, "Take Profit", "1", "Filled", "target", "stamp", 20000 + diff,
                 limit_price=20000 + diff)))
    await desk.observe()
    await desk.roi.flush()
    assert desk.roi.recent[0]["status"] == "closed"
    if desk.dispatch_writer:
        await desk.dispatch_writer
    row, = desk.entry_review.page(1)["entries"]
    assert row["decision_model"] == "roi_nq_v11" and row["absorption_confirmation"]["level"] == 20000
    assert row["execution_observation"]["absorption_30s"] == {"status": "unavailable"}
    assert desktop.clicks == [side] and row["closed"]
    assert row["execution_observation"]["risk_fill"]["issue"] is None
    restored = RoiInbox(desk.settings.roi_path, "2027-03")
    assert await restored.receive(packet(side), Clock.current, desk.mode, False) == "duplicate"
    assert not restored.pending and restored.recent[0]["status"] == "closed"


async def test_native_signal_keeps_retest_evidence_without_a_second_gate(tmp_path, monkeypatch):
    desktop, desk, observer = prep(tmp_path, monkeypatch, with_retest=True)
    await desk.receive_roi(packet(), uuid4().hex, Clock.current)
    await desk.observe()
    assert desktop.clicks == ["BUY"] and observer.calls == 0
    flow = desk.pending_entry.execution_observation["absorption_30s"]
    assert flow["status"] == "observed"
    assert not any(half["held"] for half in flow["halves"])
    assert "ללא אישור" in desk.pending_entry.signal.reason


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_retest_flow_uses_only_closed_halves(side):
    flow = RetestFlow(.25)
    event = packet(side).signal
    sign = 1 if side == "BUY" else -1
    for sec in range(-121, 1):
        price = 20000 if sec in (-92, -90) else 20000 + sign * .5
        if sec == -61:
            price = 20000 - sign * .25
        tick = Tick(timestamp=BASE+timedelta(seconds=sec), last=price, volume=5,
                    bid=price if sign == 1 else price-.25, ask=price+.25 if sign == 1 else price)
        flow.apply(tick)
        if sec == -61:
            assert flow.evidence(event)["status"] == "unavailable"
    first, second = flow.evidence(event)["halves"]
    assert first["held"] and first["peak_delta"] == 5 and first["close_distance_ticks"] == 2
    assert not second["held"] and second["close_distance_ticks"] == -1
    assert second["bid_volume" if sign == 1 else "ask_volume"] == 10


def test_retest_flow_does_not_infer_absorption_across_gap():
    flow = RetestFlow(.25)
    for sec in range(-121, -59):
        if -84 <= sec <= -80:
            continue
        flow.apply(Tick(timestamp=BASE+timedelta(seconds=sec), last=20000, bid=20000, ask=20000.25, volume=5))
    assert flow.evidence(packet().signal) == {"status": "unavailable"}


@pytest.mark.parametrize("scenario", ["observe", "stopped", "busy", "wrong_contract", "wrong_layout",
                                      "expired", "feed_reset", "unarmed", "price_reversed", "chart_unavailable"])
async def test_no_entry_when_blocked(tmp_path, monkeypatch, scenario):
    desktop, desk, _ = prep(tmp_path, monkeypatch)
    if scenario in ("observe", "stopped", "unarmed"):
        desk.set_mode("stopped")
        if scenario != "stopped":
            desk.set_mode("observe" if scenario == "observe" else "desktop_continuous")
    if scenario == "busy":
        desktop.panel = OrderPanel(1, ())
    if scenario == "chart_unavailable":
        desktop.chart_in_foreground = lambda binding: False
    if scenario == "wrong_layout":
        desk.binding = ChartBinding(1, "https://www.tradingview.com/chart/Other/", "NQH2027", "1", "bracket")
    if scenario == "expired":
        Clock.current += timedelta(seconds=13)
    payload = packet("SELL" if scenario == "price_reversed" else "BUY",
                     "2026-12" if scenario == "wrong_contract" else "2027-03")
    await desk.receive_roi(payload, uuid4().hex, Clock.current)
    if scenario == "feed_reset":
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=[desk.market.tick], continuity_lost=True),
                    Source.NINJATRADER, uuid4().hex, Clock.current)
    await desk.observe()
    if scenario == "chart_unavailable":
        Clock.current += timedelta(seconds=13)
        await desk.observe()
    await desk.roi.flush()
    assert not desktop.clicks and desk.roi.pending is None
    assert desk.roi.recent[0]["status"] == scenario


async def test_new_triangle_supersedes_unfinished_chart_analysis(tmp_path, monkeypatch):
    desktop, desk, observer = prep(tmp_path, monkeypatch)

    async def competing_decision(*args):
        assert await desk.receive_roi(packet(), uuid4().hex, Clock.current) == "waiting"
        return Signal(action="SELL", setup="other", reason="conflicting chart")

    observer.decide = competing_decision
    await desk.observe()
    assert not desktop.clicks and desk.prior_high_wakeup.is_set()
    await desk.observe()
    await desk.roi.flush()
    if desk.dispatch_writer:
        await desk.dispatch_writer
    assert desktop.clicks == ["BUY"]


async def test_recheck_price_at_dispatch_and_do_not_retry(tmp_path, monkeypatch):
    desktop, desk, observer = prep(tmp_path, monkeypatch)
    await desk.receive_roi(packet(), uuid4().hex, Clock.current)

    def move_price(binding, side, current):
        assert current()
        Clock.current += timedelta(milliseconds=100)
        desk.market.apply(Tick(timestamp=Clock.current, last=20000, bid=19999.75, ask=20000, volume=1))
        assert not current()
        return None

    desktop.click_when_flat = move_price
    await desk.observe()
    await desk.roi.flush()
    assert not desktop.clicks and desk.roi.recent[0]["status"] == "price_reversed"
    assert await desk.receive_roi(packet(), uuid4().hex, Clock.current) == "duplicate"
