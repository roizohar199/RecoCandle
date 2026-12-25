"""Historical warm-up is chart-only. No trade, level, order, model or timer side effects."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aht.contracts import BookQuote, BridgeBatch, Tick, paper_contract
from aht.history import CandleHistory, ClosedMinute, HistoryBatch
from aht.http_security import signature
from aht.lean import FRAMES, ChartObserver, LeanDesk, LeanSettings, Signal, create_app
from aht.market import Market
from aht.vision import OpenCVChartRenderer

CFG = LeanSettings("b" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"))
BASE = datetime(2026, 12, 14, 12, 13, 36, tzinfo=UTC)


def tick(at):
    return Tick(timestamp=at, bid=26645.25, ask=26645.5, last=26645.5, volume=2)


def minute(at):
    return ClosedMinute(time=at, open=26630.25, high=26633, low=26629.5, close=26630.5, volume=20)


def chart(key, n=720):
    until = int(key.split(".")[1])
    return HistoryBatch(contract=CFG.contract, request_id=key,
                        minutes=[minute(t) for t in range(until-60*n, until, 60)])


def test_server_requests_history_after_first_live_trade_and_again_on_restart_or_reset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    previous = None
    for _ in range(2):
        desk = LeanDesk(CFG)
        with TestClient(create_app(CFG, desk), base_url=CFG.origin, client=("127.0.0.1", 50000)) as client:
            def post(b, path="/api/bridge/history", valid=True, nonce=None):
                stamp = str(int(datetime.now(UTC).timestamp()))
                nonce = nonce or uuid4().hex
                body = b.model_dump_json()
                sig = signature(CFG.feed_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{body}".encode())
                return client.post(path, content=body, headers={"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce,
                                                               "X-AHT-Signature": sig if valid else "0"*64})

            now = datetime.now(UTC) - timedelta(seconds=.1)
            q = BookQuote(quote_only=True, bid=26645.25, ask=26645.50, timestamp=now)
            book = post(BridgeBatch(contract=CFG.contract, ticks=[q]), "/api/bridge/ticks")
            assert book.status_code == 200 and "X-AHT-History" not in book.headers
            b = BridgeBatch(contract=CFG.contract, ticks=[tick(now)])
            nonce = uuid4().hex
            key = post(b, "/api/bridge/ticks", nonce=nonce).headers["X-AHT-History"]
            seed = chart(key)
            assert len(seed.model_dump_json().encode()) < 131_072
            if previous:
                assert key != previous.request_id and post(previous).status_code == 409
            previous = seed
            assert post(seed, valid=False).status_code == 401
            assert post(seed, nonce=nonce).status_code == 409
            assert post(seed.model_copy(update={"contract": paper_contract("NQ", "2026-12")})).status_code == 409
            previous_data = desk.market.chart_data(FRAMES, 100)
            prior = desk.market.tick
            assert post(seed).json() == {"accepted": 720}
            assert post(seed).status_code == 409
            state = client.get("/api/lean/state").json()
            assert state["history"]["status"] == "loaded"
            assert state["history"]["minutes"] == 720
            assert state["history"]["closed_bars"]["1h"] >= 11
            assert state["mode"] == "stopped" and state["last_analysis"] is None
            assert state["feed"]["quote_only_count"] == state["feed"]["trade_count"] == 1
            assert desk.market.tick is prior and desk.market.volume == 2 and desk.market.coverage_started_at == now
            assert desk.market.chart_data(FRAMES, 100) == previous_data
            assert "X-AHT-History" not in post(b, "/api/bridge/ticks").headers
            reset = post(b.model_copy(update={"continuity_lost": True}), "/api/bridge/ticks")
            assert reset.headers["X-AHT-History"] != key
            assert desk.history.status()["minutes"] == 0 and post(seed).status_code == 409


def test_partial_startup_bars_never_look_complete_or_duplicate_the_chart():
    m, h = Market(CFG.contract), CandleHistory()
    assert not h.ready(m) and h.request_id(m) is None
    m.apply(tick(BASE))
    assert not h.ready(m)
    first = chart(h.request_id(m))
    assert h.accept(first, m, BASE) == 720 and h.ready(m)
    rendered = h.chart(m, FRAMES, 32)
    assert not rendered.frames["15s"] and m.bars["15s"]
    assert rendered.frames["1m"][-1]["time"] == int(BASE.timestamp())//60*60-60
    assert rendered.frames["1h"][-1]["time"] == int(BASE.timestamp())//3600*3600-3600
    assert all(b["volume"] == 1200 and b["vwap"] == 0 for b in rendered.frames["1h"])
    assert len(h.chart_data(m, FRAMES, 1000)["1m"]) == 721
    # At the next rollover the NT chart supplies the missing first seconds of the live minute.
    # Its authoritative full minute replaces only the incomplete view of the original live bar.
    for minute_count in [1, 2, 47]:
        now = BASE + timedelta(minutes=minute_count)
        m.apply(tick(now))
        key = h.request_id(m)
        assert key is not None
        h.accept(chart(key), m, now)
        assert not h.request_id(m)
        result = h.chart(m, FRAMES, 1000)
        for frame, bars in result.frames.items():
            times = [row["time"] for row in bars]
            assert times == sorted(set(times))
        assert all(b["time"]>=BASE.timestamp() for b in result.frames["15s"])
        assert result.frames["1m"][-2]["volume"] == (20 if minute_count == 1 else 2)
        assert result.frames["1m"][-1]["volume"] == 2
        assert result.frames["1m"][-1]["vwap"] == 26645.5
    assert result.frames["1h"][-2]["volume"] == 1200
    assert result.frames["1h"][-1]["volume"] == 2
    assert m.bars["1m"][0].volume == 2 and m.volume == 8


def test_missing_minutes_cannot_fabricate_higher_bars_or_future_prices():
    m, h = Market(CFG.contract), CandleHistory()
    m.apply(tick(BASE))
    key = h.request_id(m)
    batch = chart(key, 75)
    cutoff = int(BASE.timestamp())//60*60
    # Missing even one minute disqualifies the hour that contains it.
    minutes = [bar for bar in batch.minutes if bar.time != cutoff-20*60]
    for bars in (minutes+[minute(cutoff)], [minute(cutoff-7*86400-60)] + minutes,
                 [minute(cutoff-5*86400)]):
        with pytest.raises(ValueError):
            h.accept(HistoryBatch(contract=CFG.contract, request_id=key, minutes=bars), m, BASE)
    assert h.request_id(m) == key
    with pytest.raises(ValueError):
        h.accept(batch, m, BASE - timedelta(minutes=2))
    h.accept(HistoryBatch(contract=CFG.contract, request_id=key, minutes=minutes), m, BASE)
    assert h.status()["status"] == "partial"
    assert h.status()["closed_bars"]["1h"] == 0
    assert not h.chart(m, FRAMES, 100).frames["1h"]


def test_malformed_history_rejected_before_merge():
    t = int(BASE.timestamp())//60*60
    bar = minute(t).model_dump()
    body = dict(contract=CFG.contract, request_id=uuid4().hex+"."+str(t), minutes=[bar])
    for bad in [{"time": t+1}, {"high": 1}, {"low": 26700}, {"volume": -1}, {"volume": 0},
                {"close": 26630.12}, {"close": float("nan")}, {"ask": 26632}]:
        with pytest.raises(ValidationError):
            HistoryBatch.model_validate({**body, "minutes": [bar | bad]})
    for bars in ([], [bar, bar], [bar, minute(t-60)], [minute(t+i*60) for i in range(721)]):
        with pytest.raises(ValidationError):
            HistoryBatch.model_validate({**body, "minutes": bars})


@pytest.mark.parametrize("compact", [False, True])
async def test_first_prompt_includes_real_history_and_keeps_live_coverage_honest(compact):
    m, h = Market(CFG.contract), CandleHistory()
    m.apply(tick(BASE))
    h.accept(chart(h.request_id(m)), m, BASE)
    observed = []

    async def parse(**kwargs):
        observed.append(kwargs)
        return SimpleNamespace(status="completed", output_parsed=Signal(action="WAIT", reason="No clear setup"))

    # No client is instantiated or connected. Render the actual chart and inspect the encoded prompt.
    observer = object.__new__(ChartObserver)
    observer.astra_low = compact
    observer.renderer = OpenCVChartRenderer()
    observer.model = "fixture"
    observer.budget = None
    observer.client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
    await observer.decide(h.chart(m, FRAMES, 32), m.tick.model_dump(mode="json"))
    assert len(observed) == 1 and "vwap=0" in observed[0]["instructions"]
    data = json.loads(observed[0]["input"][0]["content"][0]["text"])
    assert data["quote"]["last"] == m.tick.last
    assert data["bars"]["15s"] == []
    for frame in ("1h", "15m", "5m", "1m"):
        coverage = data["candle_coverage"][frame]
        assert coverage["closed_candles_supplied"] == len(data["bars"][frame]) >= 11
        assert coverage["forming_candle_open_epoch_seconds"] is None
        assert isinstance(data["bars"][frame][0], list if compact else dict)
    assert m.coverage_started_at == BASE and m.sequence == 1
