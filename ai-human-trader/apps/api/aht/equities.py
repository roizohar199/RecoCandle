"""Timestamped market context from an authorized US equity feed."""

import asyncio
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, cast, get_args

import httpx
from pydantic import AwareDatetime, Field, ValidationError, model_validator
from websockets.exceptions import WebSocketException

from .alpaca_market_data import alpaca_quote_batches
from .contracts import Model, PositivePrice
from .massive_market_data import massive_quote_batches

Ticker = Literal["NVDA", "AAPL", "TSLA", "MSFT", "AMZN", "GOOG", "GOOGL", "META", "MU", "AMD", "AVGO"]
SYMBOLS: tuple[str, ...] = get_args(Ticker)
MAX_AGE = timedelta(seconds=8)
ALPACA_FUTURE_TOLERANCE = timedelta(seconds=2)
POLL_SECONDS = 3
DEFAULT_HORIZONS = (15, 60)
STREAM_HORIZONS = (3, 5, 15, 60)


class EquityQuote(Model):
    timestamp: AwareDatetime
    bid: PositivePrice
    ask: PositivePrice

    @model_validator(mode="after")
    def valid_spread(self) -> "EquityQuote":
        if self.bid > self.ask:
            raise ValueError("Crossed equity quote")
        return self


class EquityBatch(Model):
    quotes: Annotated[dict[Ticker, EquityQuote], Field(min_length=1, max_length=len(SYMBOLS))]


@dataclass(frozen=True)
class EquitySettings:
    allow_ai: bool = False
    feed: Literal["iex", "sip"] = "iex"
    key: str = field(default="", repr=False)
    secret: str = field(default="", repr=False)
    massive_key: str = field(default="", repr=False)
    alpaca_stream: bool = False

    @property
    def alpaca(self) -> bool:
        return bool(self.key and self.secret)

    @property
    def provider_managed(self) -> bool:
        return self.alpaca or bool(self.massive_key)

    @property
    def streaming(self) -> bool:
        return self.alpaca_stream or bool(self.massive_key)

    @classmethod
    def from_env(cls) -> "EquitySettings | None":
        if os.getenv("AHT_ENABLE_EQUITIES", "false").lower() != "true":
            return None
        key = os.getenv("AHT_ALPACA_KEY_ID", "").strip()
        secret = os.getenv("AHT_ALPACA_SECRET_KEY", "").strip()
        configured_source = os.getenv("AHT_EQUITY_SOURCE", "").strip().lower()
        source = configured_source or ("alpaca" if key or secret else "signed")
        allow_ai = os.getenv("AHT_ALLOW_EQUITY_PROVIDER_AI", "false").lower() == "true"
        if source == "signed":
            return cls(allow_ai=allow_ai)
        if source == "massive":
            massive_key = os.getenv("MASSIVE_API_KEY", "").strip()
            if not massive_key:
                raise ValueError("Set MASSIVE_API_KEY to use the Massive equity source")
            return cls(allow_ai=allow_ai, massive_key=massive_key)
        if source == "alpaca":
            feed = os.getenv("AHT_ALPACA_FEED", "").strip().lower() or "iex"
            if feed != "iex" and feed != "sip":
                raise ValueError("AHT_ALPACA_FEED must be iex or sip")
            if not key or not secret:
                raise ValueError("Set both Alpaca credentials to use the Alpaca equity source")
            return cls(allow_ai=allow_ai, feed=cast(Literal["iex", "sip"], feed), key=key, secret=secret,
                       alpaca_stream=bool(configured_source))
        raise ValueError("AHT_EQUITY_SOURCE must be signed, alpaca, or massive")


class EquityFeed:
    def __init__(self, settings: EquitySettings) -> None:
        self.settings = settings
        self.history: dict[str, deque[tuple[datetime, float]]] = {
            symbol: deque(maxlen=128) for symbol in SYMBOLS
        }
        self.provider_unavailable = False
        self.alpaca_event_time: dict[str, datetime] = {}

    def accept(self, quotes: dict[Ticker, EquityQuote], now: datetime) -> int:
        accepted = 0
        for symbol, quote in quotes.items():
            history = self.history[symbol]
            if not now - MAX_AGE <= quote.timestamp <= now or (history and quote.timestamp <= history[-1][0]):
                continue
            midpoint = (quote.timestamp, (quote.bid + quote.ask) / 2)
            if self.settings.streaming and history and quote.timestamp.replace(microsecond=0) == (
                history[-1][0].replace(microsecond=0)
            ):
                history[-1] = midpoint
            else:
                history.append(midpoint)
            accepted += 1
        return accepted

    def changes(self, as_of: datetime) -> dict[str, dict[str, float]]:
        result = {}
        horizons = STREAM_HORIZONS if self.settings.streaming else DEFAULT_HORIZONS
        for symbol, history in self.history.items():
            latest = next((sample for sample in reversed(history) if sample[0] <= as_of), None)
            if latest is None or as_of - latest[0] > MAX_AGE:
                continue
            changes = {}
            for seconds in horizons:
                target = as_of - timedelta(seconds=seconds)
                tolerance = timedelta(seconds=1) if seconds < 15 else MAX_AGE
                earlier = next((sample for sample in reversed(history) if sample[0] <= target), None)
                if earlier is not None and target - earlier[0] <= tolerance and as_of - latest[0] <= tolerance:
                    changes[f"return_{seconds}s_bps"] = return_bps(latest[1], earlier[1])
            if changes:
                result[symbol] = changes
        return result

    def model_context(self, as_of: datetime) -> dict[str, Any]:
        if not self.settings.allow_ai or self.provider_unavailable:
            return {}
        changes = self.changes(as_of)
        direction_only = self.settings.alpaca and self.settings.feed == "iex"
        return equity_context(changes, direction_only=direction_only) if changes else {}

    def status(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        tickers = [] if self.provider_unavailable else [
            symbol for symbol, history in self.history.items()
            if history and now - MAX_AGE <= history[-1][0] <= now
        ]
        return {
            "configured_symbols": len(SYMBOLS),
            "fresh_symbols": len(tickers),
            "fresh_tickers": tickers,
            "sending_to_ai": self.settings.allow_ai,
            "source": ("Massive real-time" if self.settings.massive_key else
                       f"Alpaca {self.settings.feed.upper()}" if self.settings.alpaca else "Signed feed"),
            "unavailable": self.provider_unavailable,
        }

    async def stream_quotes(self) -> None:
        while True:
            try:
                if self.settings.massive_key:
                    stream = massive_quote_batches(self.settings.massive_key, SYMBOLS)
                else:
                    stream = alpaca_quote_batches(self.settings.key, self.settings.secret, self.settings.feed, SYMBOLS)
                async for received, records in stream:
                    if self.settings.massive_key:
                        self.ingest_massive(records, received)
                    else:
                        for record in records:
                            self.accept_alpaca_quote(record.get("S"), record, received)
                    self.provider_unavailable = False
            except (OSError, ValueError, WebSocketException):
                self.provider_unavailable = True
            await asyncio.sleep(15)

    def ingest_massive(self, records: list[dict[str, Any]], received: datetime) -> int:
        accepted = 0
        for record in records:
            symbol, stamp = record.get("sym"), record.get("t")
            if not isinstance(symbol, str) or symbol not in self.history or type(stamp) is not int:
                continue
            received_ms = int(received.timestamp() * 1000)
            if not received_ms - MAX_AGE.total_seconds() * 1000 <= stamp <= received_ms:
                continue
            try:
                quote = EquityQuote.model_validate({"timestamp": datetime.fromtimestamp(stamp / 1000, UTC),
                                                    "bid": record.get("bp"), "ask": record.get("ap")})
            except ValidationError:
                continue
            accepted += self.accept({cast(Ticker, symbol): quote}, received)
        return accepted

    async def poll_alpaca(self) -> None:
        headers = {"APCA-API-KEY-ID": self.settings.key, "APCA-API-SECRET-KEY": self.settings.secret}
        params = {"symbols": ",".join(SYMBOLS), "feed": self.settings.feed}
        async with httpx.AsyncClient(headers=headers, timeout=3.0) as client:
            while True:
                try:
                    await self.fetch_alpaca(client, params)
                    self.provider_unavailable = False
                except (httpx.HTTPError, ValueError):
                    self.provider_unavailable = True
                await asyncio.sleep(15 if self.provider_unavailable else POLL_SECONDS)

    async def fetch_alpaca(self, client: httpx.AsyncClient, params: dict[str, str]) -> int:
        response = await client.get("https://data.alpaca.markets/v2/stocks/quotes/latest", params=params)
        response.raise_for_status()
        payload = response.json()
        quotes = payload.get("quotes") if isinstance(payload, dict) else None
        if not isinstance(quotes, dict):
            raise ValueError("Alpaca did not return a quote map")
        accepted = 0
        now = datetime.now(UTC)
        for symbol, record in quotes.items():
            if isinstance(record, dict):
                accepted += self.accept_alpaca_quote(symbol, record, now)
        return accepted

    def accept_alpaca_quote(self, symbol: object, record: dict[str, Any], received: datetime) -> int:
        stamp = record.get("t")
        if not isinstance(symbol, str) or symbol not in self.history or not isinstance(stamp, str):
            return 0
        try:
            quote = EquityQuote.model_validate({"timestamp": stamp, "bid": record.get("bp"), "ask": record.get("ap")})
        except ValidationError:
            return 0
        event_at = quote.timestamp
        previous = self.alpaca_event_time.get(symbol)
        if event_at > received + ALPACA_FUTURE_TOLERANCE or (previous is not None and event_at <= previous):
            return 0
        if event_at > received:
            # Use the first local receipt for a small provider-clock lead. Preserve the original clock for deduplication.
            quote = quote.model_copy(update={"timestamp": received})
        accepted = self.accept({cast(Ticker, symbol): quote}, received)
        if accepted:
            self.alpaca_event_time[symbol] = event_at
        return accepted


def return_bps(current: float, previous: float) -> float:
    return round((current / previous - 1) * 10_000, 3)


def equity_context(changes: dict[str, dict[str, float]], *, direction_only: bool = False) -> dict[str, Any]:
    summary: dict[str, dict[str, float | int]] = {}
    for seconds in STREAM_HORIZONS:
        key = f"return_{seconds}s_bps"
        values = [item[key] for item in changes.values() if key in item]
        if values:
            summary[f"{seconds}s"] = {
                "advancing": sum(value > 0 for value in values),
                "declining": sum(value < 0 for value in values),
                "available": len(values),
            }
            if not direction_only:
                summary[f"{seconds}s"]["equal_weight_return_bps"] = round(sum(values) / len(values), 3)
    if direction_only:
        directions = {
            symbol: {key.removeprefix("return_").removesuffix("_bps"): ("up" if value > 0 else "down" if value < 0 else "flat")
                     for key, value in returns.items()}
            for symbol, returns in changes.items()
        }
        return {"stocks": directions, "basket": summary}
    return {"stocks": changes, "basket": summary}
