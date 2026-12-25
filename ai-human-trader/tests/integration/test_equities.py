from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from test_lean import Observer, quotes, settings

from aht.contracts import Source
from aht.equities import EquityBatch, EquityFeed, EquitySettings
from aht.http_security import signature
from aht.lean import LeanDesk, Signal, create_app


def batch(timestamp, price):
    return EquityBatch.model_validate({"quotes": {
        "NVDA": {"timestamp": timestamp, "bid": price - 0.005, "ask": price + 0.005},
    }})


def test_equity_context_uses_only_fresh_quotes_at_or_before_the_futures_event():
    now = datetime.now(UTC)
    desk = EquityFeed(EquitySettings(allow_ai=True))
    for seconds, price in [(60, 100), (15, 100.1), (0, 100.2), (-1, 120)]:
        stamp = now - timedelta(seconds=seconds)
        assert desk.accept(batch(stamp, price).quotes, stamp) == 1
    assert desk.accept(batch(now, 999).quotes, now) == 0
    assert desk.model_context(now)["stocks"]["NVDA"] == {"return_15s_bps": 9.99, "return_60s_bps": 20.0}
    assert desk.model_context(now + timedelta(seconds=10)) == {}
    desk.settings = replace(desk.settings, allow_ai=False)
    assert desk.model_context(now) == {}


def test_signed_stock_input_does_not_replace_nq_source_or_accept_replays():
    cfg = replace(settings(), equity_settings=EquitySettings())
    desk = LeanDesk(cfg)
    now = datetime.now(UTC)
    desk.accept(quotes(desk), Source.NINJATRADER, "futures", now)
    body = batch(now, 100).model_dump_json()
    path = "/api/feed/equities"
    stamp, nonce = str(int(now.timestamp())), "a" * 32
    signed = signature(cfg.feed_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{body}".encode())
    headers = {"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce, "X-AHT-Signature": signed}
    with TestClient(create_app(cfg, desk), base_url=cfg.origin, client=("127.0.0.1", 50000)) as client:
        assert client.post(path, headers={**headers, "X-AHT-Signature": "0" * 64}, content=body).status_code == 401
        assert client.post(path, headers=headers, content=body).json() == {"accepted": 1}
        assert client.post(path, headers=headers, content=body).status_code == 409
        state = client.get("/api/lean/state").json()
        assert state["source"] == Source.NINJATRADER.value and state["price"] == 20000.25


@pytest.mark.parametrize("allow_ai", [False, True])
async def test_lean_observer_receives_equities_only_with_permission(allow_ai):
    class Capture(Observer):
        async def decide(self, charts, market_quote):
            assert ("nasdaq_equities" in market_quote) == allow_ai
            if allow_ai:
                assert market_quote["nasdaq_equities"]["basket"]["60s"]["available"] == 1
            return Signal(action="WAIT")

    desk = LeanDesk(replace(settings(), equity_settings=EquitySettings(allow_ai=allow_ai)), Capture([]))
    market_batch = quotes(desk)
    now = market_batch.ticks[-1].timestamp
    older = now - timedelta(seconds=60)
    desk.accept_equities(batch(older, 100), "older-stock", older)
    desk.accept_equities(batch(now, 101), "latest-stock", now)
    desk.accept(market_batch, Source.EXTERNAL, "futures", now)
    desk.set_mode("observe")
    await desk.observe()
    assert desk.status == "watching" and desk.state()["signal"] == "WAIT"


async def test_alpaca_quotes_are_parsed_and_crossed_markets_are_ignored():
    desk = EquityFeed(EquitySettings(feed="iex", key="local-stub", secret="local-stub"))
    stamp = datetime.now(UTC).isoformat()

    def quote_response(request):
        assert request.url.path == "/v2/stocks/quotes/latest" and request.url.params["feed"] == "iex"
        return httpx.Response(200, json={"quotes": {
            "NVDA": {"t": stamp, "bp": 100, "ap": 100.02},
            "AAPL": {"t": stamp, "bp": 101, "ap": 100},
            "UNKNOWN": {"t": stamp, "bp": 95, "ap": 96},
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(quote_response)) as client:
        assert await desk.fetch_alpaca(client, {"symbols": "NVDA,AAPL", "feed": "iex"}) == 1
    assert desk.history["NVDA"][0][1] == pytest.approx(100.01)
    assert not desk.history["AAPL"]


def test_explicit_alpaca_basic_selects_streaming_iex(monkeypatch):
    monkeypatch.setenv("AHT_ENABLE_EQUITIES", "true")
    monkeypatch.setenv("AHT_EQUITY_SOURCE", "alpaca")
    monkeypatch.setenv("AHT_ALPACA_FEED", "iex")
    monkeypatch.setenv("AHT_ALPACA_KEY_ID", "test-id")
    monkeypatch.setenv("AHT_ALPACA_SECRET_KEY", "test-secret")
    cfg = EquitySettings.from_env()
    assert cfg is not None and cfg.streaming and cfg.alpaca and cfg.feed == "iex"
    monkeypatch.delenv("AHT_EQUITY_SOURCE")
    legacy_cfg = EquitySettings.from_env()
    assert legacy_cfg is not None and legacy_cfg.alpaca and not legacy_cfg.streaming


async def test_iex_second_context_reaches_observer_without_lookahead():
    class Capture(Observer):
        async def decide(self, charts, market_quote):
            context = market_quote["nasdaq_equities"]
            assert context["stocks"]["NVDA"] == {"3s": "up", "5s": "up"}
            assert context["basket"]["3s"] == {"advancing": 1, "declining": 0, "available": 1}
            return Signal(action="WAIT")

    cfg = EquitySettings(allow_ai=True, key="local-stub", secret="local-stub", alpaca_stream=True)
    desk = LeanDesk(replace(settings(), equity_settings=cfg), Capture([]))
    market_batch = quotes(desk)
    as_of = market_batch.ticks[-1].timestamp
    for offset, midpoint in [(-5, 99), (-3, 100), (0, 101), (1, 140)]:
        stamp = as_of + timedelta(seconds=offset)
        record = {"S": "NVDA", "t": stamp.isoformat(), "bp": midpoint - .01, "ap": midpoint + .01}
        assert desk.equities.accept_alpaca_quote(record["S"], record, stamp) == 1
    assert desk.equities.accept_alpaca_quote("TSLA", record, as_of - timedelta(seconds=2)) == 0
    assert not desk.equities.model_context(as_of + timedelta(seconds=30))
    desk.accept(market_batch, Source.NINJATRADER, "futures", as_of)
    desk.set_mode("observe")
    await desk.observe()
    assert desk.state()["signal"] == "WAIT"
    assert desk.state()["last_equity_analysis"] == {
        "snapshot_at": as_of.isoformat(), "tickers": ["NVDA"], "signal": "WAIT",
    }


def test_alpaca_clock_lead_uses_receipt_time_without_using_duplicate_or_stale_quotes():
    feed = EquityFeed(EquitySettings(allow_ai=True, key="test", secret="test", alpaca_stream=True))
    now = datetime.now(UTC)
    ahead = {"t": (now + timedelta(milliseconds=1400)).isoformat(), "bp": 120, "ap": 120.02}
    assert feed.accept_alpaca_quote("AAPL", ahead, now) == 1
    assert feed.history["AAPL"][-1][0] == now
    assert feed.accept_alpaca_quote("AAPL", ahead, now + timedelta(milliseconds=500)) == 0
    assert not feed.changes(now - timedelta(milliseconds=1))
    assert not feed.accept_alpaca_quote("NVDA", {**ahead, "t": (now + timedelta(seconds=3)).isoformat()}, now)
    assert not feed.accept_alpaca_quote("TSLA", {**ahead, "t": (now - timedelta(seconds=9)).isoformat()}, now)


def test_massive_keeps_timely_quotes_and_drops_delayed_or_invalid_quotes():
    feed = EquityFeed(EquitySettings(massive_key="local-stub"))
    now = datetime.now(UTC)
    stamp = int(now.timestamp() * 1000)
    records = [
        {"sym": "NVDA", "t": stamp, "bp": 100, "ap": 100.02},
        {"sym": "AAPL", "t": stamp - 15 * 60 * 1000, "bp": 100, "ap": 101},
        {"sym": "TSLA", "t": stamp, "bp": 101, "ap": 100},
        {"sym": "META", "t": 10 ** 1000, "bp": 100, "ap": 101},
    ]
    assert feed.ingest_massive(records, now) == 1
    assert feed.status()["fresh_symbols"] == 1
