import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from aht import es_context, learning_router
from aht.contracts import Source, TickBatch, paper_contract
from aht.http_security import signature
from aht.lean import FRAMES, ChartObserver, LeanDesk, LeanSettings, create_app
from aht.vision import ChartInput


def packet(now):
    return {
        "contract": {"instrument": "ES", "contract_expiry": "2027-03", "tick_size": 0.25, "point_value": 50},
        "ticks": [{"timestamp": (now - timedelta(seconds=offset)).isoformat(),
                   "last": 6800 - offset * .25, "volume": 1} for offset in range(63, -1, -1)],
    }


def test_signed_es_trades_are_isolated_from_sim101_and_nq(tmp_path):
    cfg = LeanSettings("s" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                       desktop_enabled=True, nq_fixed_30=True, entry_review_path=tmp_path / "entries.db")
    desk = LeanDesk(cfg)
    now = datetime.now(UTC)
    path = "/api/bridge/es"

    def post(client, path, payload):
        body = json.dumps(payload)
        stamp, nonce = str(int(now.timestamp())), uuid4().hex
        signed = signature(cfg.feed_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{body}".encode())
        return client.post(path, content=body, headers={"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce,
                                                        "X-AHT-Signature": signed})

    with TestClient(create_app(cfg, desk), base_url=cfg.origin, client=("127.0.0.1", 50000)) as client:
        report = {"session": "e" * 32, "account": "Sim101", "quantity": 2, "instrument": "NQ",
                  "expiry": "2027-03", "flat": True, "ready": True, "bracket_mode": "shared_average"}
        assert post(client, "/api/bridge/ninjatrader/orders", report).json() == {"command": None}
        for item in packet(now)["ticks"][-4:]:
            batch = packet(now)
            batch["ticks"] = [item]
            assert post(client, path, batch).json() == {"accepted": 1}
        state = client.get("/api/lean/state").json()
        assert state["ninja_execution"]["account"] == "Sim101"
        assert state["ninja_execution"]["quantity"] == 2
        assert state["es_feed"]["fresh"] and not state["es_feed"]["ready"]
        assert desk.market.tick is None and desk.pending_entry is None
        batch["contract"]["contract_expiry"] = "2027-06"
        assert post(client, path, batch).status_code == 409
        assert post(client, "/api/bridge/ticks", batch).status_code == 422


def test_es_context_uses_only_fresh_ticks_at_or_before_nq_and_resets_after_gap():
    now = datetime.now(UTC)
    tape = es_context.EsTape("2027-03")
    batch = es_context.EsBatch.model_validate(packet(now))
    for tick in batch.ticks:
        assert tape.accept(batch.model_copy(update={"ticks": [tick]}), tick.timestamp, 0) == 1
    info = tape.context(now - timedelta(seconds=1), now)
    assert info is not None
    assert (info.last, info.change_15s_ticks, info.change_60s_ticks) == (6799.75, 15, 60)
    assert tape.context(now, now + timedelta(seconds=5)) is None
    batch = batch.model_copy(update={"continuity_lost": True, "ticks": batch.ticks[-1:]})
    assert tape.accept(batch, now, 0) == 1 and tape.context(now, now) is None


async def test_nq_wait_records_es_attribution_and_scanning_continues_after_es_disconnect(monkeypatch):
    now = datetime.now(UTC)
    effect = "ES נחלש בזמן ש־NQ בדק התנגדות"

    class Observer:
        async def decide(self, charts, quote):
            if "es_context" not in quote:
                return learning_router.Signal(action="BUY", setup="retest", reason="אישור ריטסט")
            assert quote["es_context"]["change_15s_ticks"] == 15
            return learning_router.EsSignal(action="WAIT", reason="עדיין אין אישור ב־NQ", es_effect=effect)

    cfg = LeanSettings("s" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"))
    desk = LeanDesk(cfg, Observer())
    monkeypatch.setattr(desk.history, "ready", lambda market: True)
    batch = es_context.EsBatch.model_validate(packet(now))
    for index, tick in enumerate(batch.ticks):
        desk.accept_es(batch.model_copy(update={"ticks": [tick]}), str(index), tick.timestamp)
    desk.accept(TickBatch(contract=cfg.contract, ticks=[
        {"timestamp": now, "last": 28000, "bid": 27999.75, "ask": 28000, "volume": 1},
    ]), Source.NINJATRADER, "nq", now)
    desk.set_mode("observe")
    await desk.observe()
    state = desk.state()
    assert state["signal"] == "WAIT"
    assert state["last_analysis"]["es_decision"]["effect"] == effect
    assert state["recent_waits"][0]["es_effect"] == effect
    desk.es.samples.clear()
    await desk.observe()
    state = desk.state()
    assert state["signal"] == "BUY" and "es_decision" not in state["last_analysis"]


@pytest.mark.parametrize(("model", "action"), [("gpt-4.1-mini-2025-04-14", "BUY"), ("gpt-6.2-astra", "WAIT")])
async def test_model_receives_es_and_returns_a_separate_attribution(monkeypatch, model, action):
    observer = ChartObserver("test", model)
    chart = ChartInput({frame: [] for frame in FRAMES}, "NQ 2027-03", {})
    quote = {"last": 28000, "es_context": {"change_15s_ticks": -4, "change_60s_ticks": 2}}
    effect = "מגמת ES מעורבת וההחלטה נשענת על מבנה NQ"

    async def parse(**options):
        assert options["text_format"] is learning_router.EsSignal
        assert es_context.INSTRUCTION in options["instructions"]
        data = json.loads(options["input"][0]["content"][0]["text"])
        assert data["quote"]["es_context"] == quote["es_context"]
        return SimpleNamespace(status="completed", output_parsed=learning_router.EsSignal(
            action=action, setup="breakout" if action == "BUY" else None, reason="מבנה בגרף NQ", es_effect=effect))

    monkeypatch.setattr(observer.renderer, "render", lambda _: (b"png", {}))
    monkeypatch.setattr(observer.client.responses, "parse", parse)
    try:
        answer = await observer.decide(chart, quote)
        assert answer.action == action and answer.model_dump()["es_effect"] == effect
    finally:
        await observer.close()
