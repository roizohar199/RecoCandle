from contextlib import aclosing
from datetime import UTC
from types import SimpleNamespace

import pytest

from aht import alpaca_market_data


class _Socket:
    def __init__(self, messages, quotes=()):
        self.messages = iter(messages)
        self.quotes = quotes
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def recv(self):
        return next(self.messages)

    async def send(self, message):
        self.sent.append(message)

    async def __aiter__(self):
        for quote in self.quotes:
            yield quote


@pytest.mark.asyncio
async def test_uses_fixed_market_data_host_and_waits_for_confirmed_subscription(monkeypatch):
    socket = _Socket([
        '[{"T":"success","msg":"connected"}]',
        '[{"T":"success","msg":"authenticated"}]',
        '[{"T":"subscription","quotes":["NVDA","AAPL"]}]',
    ], ['[{"T":"q","S":"NVDA","t":"2026-12-01T15:00:00.123456789Z","bp":130.10,"ap":130.11},'
        '{"T":"q","S":"OTHER","t":"2026-12-01T15:00:00Z","bp":100,"ap":101}]'])

    def connect(uri, **kwargs):
        assert uri == "wss://stream.data.alpaca.markets/v2/iex"
        assert kwargs["additional_headers"] == {
            "APCA-API-KEY-ID": "test-key",
            "APCA-API-SECRET-KEY": "test-secret",
        }
        assert kwargs["logger"].disabled
        return socket

    monkeypatch.setattr(alpaca_market_data, "_DirectConnect", connect)
    batches = alpaca_market_data.alpaca_quote_batches("test-key", "test-secret", "iex", ("NVDA", "AAPL"))
    async with aclosing(batches):
        ready_at, ready_prices = await anext(batches)
        assert ready_at.tzinfo == UTC and ready_prices == []
        assert socket.sent == ['{"action": "subscribe", "quotes": ["NVDA", "AAPL"]}']
        received, prices = await anext(batches)
        assert received >= ready_at
        assert prices == [{"T": "q", "S": "NVDA", "t": "2026-12-01T15:00:00.123456789Z",
                           "bp": 130.1, "ap": 130.11}]


@pytest.mark.parametrize(("server_message", "expected"), [
    ('[{"T":"subscription","quotes":["NVDA"]}]', "did not confirm"),
    ('[{"T":"error","code":406,"msg":"unexpected untrusted raw text"}]', "connection limit"),
])
@pytest.mark.asyncio
async def test_incomplete_or_refused_subscription_never_marks_ready(monkeypatch, server_message, expected):
    socket = _Socket(['[{"T":"success","msg":"authenticated"}]', server_message])
    monkeypatch.setattr(alpaca_market_data, "_DirectConnect", lambda *args, **kwargs: socket)
    batches = alpaca_market_data.alpaca_quote_batches("test-key", "test-secret", "iex", ("NVDA", "AAPL"))
    with pytest.raises(ValueError, match=expected) as info:
        await anext(batches)
    assert "untrusted" not in str(info.value)


def test_redirect_does_not_forward_credentials():
    connector = alpaca_market_data._DirectConnect("wss://stream.data.alpaca.markets/v2/iex")
    redirect = alpaca_market_data.InvalidStatus(SimpleNamespace(status_code=302))
    assert connector.process_redirect(redirect) is redirect
