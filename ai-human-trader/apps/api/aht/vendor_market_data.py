"""Historical daily equity prices and listing universes for research."""

import csv
import io
import json
import math
from contextlib import closing
from datetime import date, timedelta
from http.client import HTTPException, HTTPSConnection
from typing import Literal
from urllib.parse import urlencode


def _get(
    source: str,
    host: str,
    path: str,
    params: dict[str, str],
    headers: dict[str, str],
) -> bytes:
    # Alpha Vantage requires the key in the URL. Keep request URLs out of HTTP client logs.
    try:
        with closing(HTTPSConnection(host, timeout=20)) as connection:
            connection.request("GET", f"{path}?{urlencode(params)}", headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f"{source} returned HTTP {response.status}")
                return response.read()
    except (OSError, HTTPException, ValueError):
        raise RuntimeError(f"Could not fetch data from {source}") from None


def _key(api_key: str, source: str) -> str:
    if not api_key.strip():
        raise ValueError(f"{source} API key is required")
    return api_key.strip()


def _number(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, (float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def simfin_daily(symbol: str, start: date, end: date, api_key: str) -> dict[str, object]:
    """Return SimFin daily bars within the inclusive date range."""
    symbol = symbol.strip().upper()
    if not symbol or "," in symbol:
        raise ValueError("SimFin requires a single ticker")
    if start > end:
        raise ValueError("Start date must be on or before the end date")

    # Pad the upstream window, then enforce the inclusive bounds locally.
    lower = start - timedelta(days=1) if start > date.min else start
    upper = end + timedelta(days=1) if end < date.max else end
    raw = _get(
        "SimFin", "prod.simfin.com", "/api/v3/companies/prices/compact",
        {"ticker": symbol, "start": lower.isoformat(), "end": upper.isoformat()},
        {"Authorization": _key(api_key, "SimFin"), "Accept": "application/json"},
    )
    try:
        payload: object = json.loads(raw)
    except (json.JSONDecodeError, UnicodeError):
        raise RuntimeError("SimFin did not return JSON prices") from None
    if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
        raise RuntimeError("SimFin did not return a price series")

    matches = [item for item in payload if str(item.get("ticker", "")).upper() == symbol]
    if len(matches) > 1:
        raise RuntimeError("SimFin returned multiple price series for the ticker")

    bars: dict[str, dict[str, object]] = {}
    currency = None
    if matches:
        series = matches[0]
        currency = series.get("currency")
        fields = series.get("columns", [])
        rows = series.get("data")
        if not isinstance(fields, list) or not isinstance(rows, list):
            raise RuntimeError("SimFin returned an unexpected price schema")
        columns = [str(column).strip().lower() for column in fields]
        if rows and not {"date", "open", "high", "low", "close"} <= set(columns):
            raise RuntimeError("SimFin returned an unexpected price schema")
        for row in rows:
            if not isinstance(row, list) or len(row) != len(columns):
                raise RuntimeError("SimFin returned a malformed price row")
            values = dict(zip(columns, row, strict=True))
            try:
                day = date.fromisoformat(str(values["date"]))
            except ValueError:
                raise RuntimeError("SimFin returned an invalid price date") from None
            if start <= day <= end:
                key = day.isoformat()
                if key in bars:
                    raise RuntimeError("SimFin returned duplicate daily prices")
                bars[key] = {
                    "date": key,
                    "open": _number(values["open"]),
                    "high": _number(values["high"]),
                    "low": _number(values["low"]),
                    "close": _number(values["close"]),
                    "adjusted_close": _number(values.get("adj. close")),
                    "volume": _number(values.get("volume")),
                }
    return {
        "source": "SimFin", "symbol": symbol, "currency": currency, "granularity": "1d",
        "start": start.isoformat(), "end": end.isoformat(), "bars": [bars[day] for day in sorted(bars)],
    }


def alpha_listings(
    api_key: str,
    as_of: date | None = None,
    state: Literal["active", "delisted"] = "active",
    symbol: str | None = None,
) -> dict[str, object]:
    """Return the US stock/ETF listing universe, optionally filtered locally by ticker."""
    if state not in ("active", "delisted"):
        raise ValueError("Alpha Vantage listing state must be active or delisted")
    if as_of and as_of <= date(2010, 1, 1):
        raise ValueError("Alpha Vantage listing date must be after 2010-01-01")

    params = {"function": "LISTING_STATUS", "apikey": _key(api_key, "Alpha Vantage")}
    if state == "delisted":
        params["state"] = state
    if as_of:
        params["date"] = as_of.isoformat()
    raw = _get("Alpha Vantage", "www.alphavantage.co", "/query", params, {"Accept": "*/*"})
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        required = {"symbol", "name", "exchange", "assetType", "ipoDate", "delistingDate", "status"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise RuntimeError("Alpha Vantage did not return listing CSV. Check key access and the request limit.")
        ticker = symbol.strip().upper() if symbol is not None else None
        listings = []
        for row in reader:
            if not row["symbol"]:
                continue
            if ticker is None or row["symbol"].upper() == ticker:
                listings.append({
                    "symbol": row["symbol"], "name": row["name"], "exchange": row["exchange"],
                    "asset_type": row["assetType"], "ipo_date": _listing_date(row["ipoDate"]),
                    "delisting_date": _listing_date(row["delistingDate"]), "status": row["status"],
                })
    except (UnicodeError, csv.Error, ValueError):
        raise RuntimeError("Alpha Vantage returned malformed listing data") from None
    return {
        "source": "Alpha Vantage", "state": state, "as_of": params.get("date"),
        "symbol": ticker, "count": len(listings), "listings": listings,
    }


def _listing_date(value: str | None) -> str | None:
    if value is None or value.strip().lower() in {"", "null", "none", "n/a"}:
        return None
    return date.fromisoformat(value).isoformat()
