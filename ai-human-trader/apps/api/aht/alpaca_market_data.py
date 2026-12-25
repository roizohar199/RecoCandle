"""Subscribe to timestamped US stock quotes on Alpaca's market-data WebSocket."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Literal

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

ALPACA_STREAMS = {feed: f"wss://stream.data.alpaca.markets/v2/{feed}" for feed in ("iex", "sip")}
# The WebSocket library's debug logs can include opening-handshake headers.
_STREAM_LOGGER = logging.Logger(__name__)
_STREAM_LOGGER.disabled = True


class _DirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def _messages(raw: str | bytes) -> list[dict[str, Any]]:
    try:
        events = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("Alpaca returned an invalid market-data message") from None
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise ValueError("Alpaca returned an invalid market-data batch")
    for event in events:
        if event.get("T") == "error":
            code = event.get("code")
            if code == 402:
                raise ValueError("Alpaca rejected the market-data credentials")
            if code == 406:
                raise ValueError("Alpaca's market-data connection limit was reached")
            if code in (405, 409, 410):
                raise ValueError("Alpaca did not grant the requested stock quote subscription")
            raise ValueError("Alpaca refused or ended the market-data session")
    return events


def _quotes(events: list[dict[str, Any]], symbols: set[str]) -> list[dict[str, Any]]:
    return [event for event in events if event.get("T") == "q"
            and isinstance(event.get("S"), str) and event["S"] in symbols]


async def _subscribe(socket: ClientConnection, symbols: tuple[str, ...]) -> tuple[
    datetime, list[dict[str, Any]]
]:
    async with asyncio.timeout(8):
        while True:
            if any(event.get("T") == "success" and event.get("msg") == "authenticated"
                   for event in _messages(await socket.recv())):
                break
        await socket.send(json.dumps({"action": "subscribe", "quotes": symbols}))
        while True:
            raw = await socket.recv()
            received = datetime.now(UTC)
            events = _messages(raw)
            for event in events:
                if event.get("T") == "subscription":
                    subscribed = event.get("quotes")
                    if (not isinstance(subscribed, list) or not all(isinstance(symbol, str) for symbol in subscribed)
                        or not set(symbols).issubset(subscribed)):
                        raise ValueError("Alpaca did not confirm all requested stock symbols")
                    return received, _quotes(events, set(symbols))


async def alpaca_quote_batches(key: str, secret: str, feed: Literal["iex", "sip"], symbols: tuple[str, ...]
                               ) -> AsyncIterator[tuple[datetime, list[dict[str, Any]]]]:
    if not key or not secret or any(c in (key + secret) for c in "\r\n"):
        raise ValueError("Both Alpaca market-data credentials are required")
    if feed not in ALPACA_STREAMS or not symbols or any(not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", s) for s in symbols):
        raise ValueError("Provide an Alpaca IEX or SIP feed and specific stock symbols")
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    subscribed = set(symbols)
    try:
        async with _DirectConnect(ALPACA_STREAMS[feed], additional_headers=headers, open_timeout=6,
                                  logger=_STREAM_LOGGER, max_queue=16) as socket:
            # An empty batch confirms a recognized subscription even while its market is closed.
            yield await _subscribe(socket, symbols)
            async for raw in socket:
                received = datetime.now(UTC)
                quotes = _quotes(_messages(raw), subscribed)
                if quotes:
                    yield received, quotes
            raise ValueError("Alpaca ended the real-time stock data session")
    except InvalidStatus as error:
        if error.response.status_code in (401, 403):
            raise ValueError("Alpaca denied access to the market-data stream") from None
        raise ValueError("Alpaca did not open the market-data stream") from None
    except (WebSocketException, OSError, TimeoutError, EOFError):
        raise ValueError("Alpaca's market-data stream was unavailable or disconnected") from None
