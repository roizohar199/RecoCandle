"""Read Massive daily bars and stream real-time US stock quotes."""

import asyncio
import json
import math
import re
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from websockets.asyncio.client import ClientConnection, connect

DAILY_DOCS = "https://massive.com/docs/rest/stocks/aggregates/custom-bars"
REALTIME_STOCKS = "wss://socket.massive.com/stocks"
EASTERN = ZoneInfo("America/New_York")


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("Massive returned an invalid OHLCV value")
    return float(value)


def massive_daily(symbol: str, start: date, end: date, api_key: str) -> dict[str, Any]:
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol) or start > end or not api_key.strip():
        raise ValueError("Provide a valid Massive stock symbol, date range, and API key")
    url = f"https://api.massive.com/v2/aggs/ticker/{symbol}/range/1/day/{start}/{end}"
    params: dict[str, str] = {"adjusted": "true", "sort": "asc", "limit": "50000"}
    seen: set[str] = set()
    bars: dict[date, dict[str, Any]] = {}
    with httpx.Client(headers={"Authorization": f"Bearer {api_key}"}, timeout=15) as client:
        while url:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != "api.massive.com" or url in seen:
                raise ValueError("Massive returned an invalid pagination URL")
            seen.add(url)
            try:
                response = client.get(url, params=params or None)
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                raise ValueError(f"Massive daily bars returned HTTP {exc.response.status_code}") from None
            except httpx.RequestError:
                raise ValueError("Massive daily bars could not be reached") from None
            if not isinstance(payload, dict) or payload.get("status") not in ("OK", "DELAYED"):
                raise ValueError("Massive did not return a valid daily bars response")
            rows = payload.get("results", [])
            if not isinstance(rows, list):
                raise ValueError("Massive returned an invalid daily bars array")
            for row in rows:
                if not isinstance(row, dict) or type(row.get("t")) is not int:
                    raise ValueError("Massive returned an invalid daily-bar timestamp")
                timestamp = datetime.fromtimestamp(row["t"] / 1000, UTC)
                eastern = timestamp.astimezone(EASTERN)
                # On the documented overnight schedule, a daily session starts the previous evening.
                day = eastern.date() + timedelta(days=int(eastern.hour >= 21))
                if start <= day <= end:
                    opening, high, low, close, volume = (_number(row.get(field)) for field in "ohlcv")
                    if not 0 < low <= min(opening, close) <= max(opening, close) <= high or volume < 0:
                        raise ValueError("Massive returned an invalid daily bar")
                    bars[day] = {"date": day.isoformat(), "bar_start_utc": timestamp.isoformat(),
                                 "open": opening, "high": high, "low": low, "close": close, "volume": volume}
            next_url = payload.get("next_url")
            if next_url is not None and not isinstance(next_url, str):
                raise ValueError("Massive returned an invalid pagination URL")
            url, params = next_url or "", {}
    return {"source": "Massive", "source_url": DAILY_DOCS, "symbol": symbol, "currency": "USD",
            "adjusted_for_splits": True, "bars": [bars[day] for day in sorted(bars)]}


def _messages(raw: str | bytes) -> list[dict[str, Any]]:
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or any(not isinstance(item, dict) for item in parsed):
        raise ValueError("Massive returned an invalid message batch")
    for event in parsed:
        if event.get("ev") == "status" and event.get("status") not in ("connected", "auth_success", "success"):
            raise ValueError("Massive refused real-time stock data or ended the session")
    return parsed


async def _authenticate(socket: ClientConnection, api_key: str, symbols: tuple[str, ...]) -> None:
    await socket.send(json.dumps({"action": "auth", "params": api_key}))
    async with asyncio.timeout(8):
        while True:
            if any(event.get("ev") == "status" and event.get("status") == "auth_success"
                   for event in _messages(await socket.recv())):
                break
        await socket.send(json.dumps({"action": "subscribe", "params": ",".join(f"Q.{s}" for s in symbols)}))


async def massive_quote_batches(api_key: str, symbols: tuple[str, ...]) -> AsyncIterator[
    tuple[datetime, list[dict[str, Any]]]
]:
    async with connect(REALTIME_STOCKS, open_timeout=6, max_queue=16) as socket:
        await _authenticate(socket, api_key, symbols)
        # An empty batch marks a connected session before the first quote, including when the market is closed.
        yield datetime.now(UTC), []
        async for raw in socket:
            received = datetime.now(UTC)
            yield received, [event for event in _messages(raw) if event.get("ev") == "Q"]
        raise ValueError("Massive ended the real-time stock data session")
