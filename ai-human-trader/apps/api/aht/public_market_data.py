"""Read public research data from SEC EDGAR and the Bank of Israel."""

import csv
import io
import math
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

BOI_SERIES = "RER_USD_ILS"
BOI_URL = "https://edge.boi.org.il/FusionEdgeServer/sdmx/v2/data/dataflow/BOI.STATISTICS/EXR/1.0/" + BOI_SERIES
SEC_REPORT_FORMS = frozenset({"10-K", "10-Q", "8-K", "20-F", "40-F", "6-K"})
TIMEOUT = httpx.Timeout(15, connect=5)


def _sec_cik(cik: str) -> str:
    digits = cik.strip().upper().removeprefix("CIK")
    if not re.fullmatch(r"[0-9]{1,10}", digits) or int(digits) == 0:
        raise ValueError("CIK must be a nonzero SEC identifier of up to ten digits")
    return digits.zfill(10)


def sec_submissions_url(cik: str) -> str:
    return f"https://data.sec.gov/submissions/CIK{_sec_cik(cik)}.json"


def sec_headers(user_agent: str) -> dict[str, str]:
    user_agent = user_agent.strip()
    if (
        any(not 32 <= ord(character) <= 126 for character in user_agent)
        or not re.fullmatch(r"[^@]+\s+[^@\s]+@[^@\s]+\.[^@\s]+", user_agent)
    ):
        raise ValueError("SEC EDGAR requires a User-Agent with your name or organization and a contact email")
    return {"User-Agent": user_agent, "Accept": "application/json"}


def _sec_columns(recent: dict[str, Any]) -> dict[str, list[str]]:
    forms = recent.get("form")
    if not isinstance(forms, list):
        raise ValueError("SEC EDGAR returned no recent filing forms")
    columns = {}
    for key in ("form", "accessionNumber", "filingDate", "reportDate", "acceptanceDateTime", "primaryDocument"):
        values = recent.get(key)
        if values is None and key in ("reportDate", "acceptanceDateTime", "primaryDocument"):
            values = [""] * len(forms)
        if not isinstance(values, list) or len(values) != len(forms) or not all(isinstance(v, str) for v in values):
            raise ValueError(f"SEC EDGAR returned an invalid recent filings column: {key}")
        columns[key] = values
    return columns


def _date_text(value: str) -> str | None:
    return date.fromisoformat(value).isoformat() if value else None


def _utc_text(value: str) -> str | None:
    if not value:
        return None
    timestamp = datetime.fromisoformat(value)
    return timestamp.astimezone(UTC).isoformat() if timestamp.utcoffset() is not None else None


def parse_sec_filings(payload: object, cik: str, limit: int | None = 10) -> dict[str, Any]:
    """Parse contemporary financial reporting filings from the SEC company submissions response."""
    if limit is not None and limit < 1:
        raise ValueError("The filing limit must be positive")
    padded_cik = _sec_cik(cik)
    if not isinstance(payload, dict) or not isinstance(payload.get("filings"), dict):
        raise ValueError("SEC EDGAR returned an invalid company submissions response")
    returned_cik = payload.get("cik")
    if returned_cik is not None and _sec_cik(str(returned_cik)) != padded_cik:
        raise ValueError("SEC EDGAR returned filings for a different CIK")
    recent = payload["filings"].get("recent")
    if not isinstance(recent, dict):
        raise ValueError("SEC EDGAR returned no recent filings collection")
    columns = _sec_columns(recent)
    filings = []
    for index, form in enumerate(columns["form"]):
        if form.removesuffix("/A") not in SEC_REPORT_FORMS:
            continue
        accession = columns["accessionNumber"][index]
        if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
            raise ValueError("SEC EDGAR returned an invalid filing accession number")
        directory = f"https://www.sec.gov/Archives/edgar/data/{int(padded_cik)}/{accession.replace('-', '')}"
        document = columns["primaryDocument"][index]
        filings.append({
            "form": form,
            "accession_number": accession,
            "filed_date": _date_text(columns["filingDate"][index]),
            "report_date": _date_text(columns["reportDate"][index]),
            "accepted_at": _utc_text(columns["acceptanceDateTime"][index]),
            "filing_url": f"{directory}/{accession}-index.htm",
            "document_url": f"{directory}/{quote(document, safe='')}" if document and document not in (".", "..") else None,
        })
        if limit is not None and len(filings) == limit:
            break
    return {
        "source": "SEC EDGAR",
        "source_url": sec_submissions_url(cik),
        "cik": padded_cik,
        "company": payload.get("name"),
        "tickers": payload.get("tickers", []),
        "filings": filings,
    }


def sec_filings(cik: str, user_agent: str, limit: int = 10) -> dict[str, Any]:
    """Get recent SEC filings and links to their financial reports. No SEC API key is required."""
    if limit < 1:
        raise ValueError("The filing limit must be positive")
    response = httpx.get(sec_submissions_url(cik), headers=sec_headers(user_agent), timeout=TIMEOUT)
    response.raise_for_status()
    return parse_sec_filings(response.json(), cik, limit)


def usd_ils_rates(start: date, end: date) -> dict[str, Any]:
    """Get the daily representative exchange rate, in NIS per US dollar, for an inclusive range."""
    if start > end:
        raise ValueError("The start date must be on or before the end date")
    params = {"format": "csv", "startperiod": start.isoformat(), "endperiod": end.isoformat()}
    response = httpx.get(BOI_URL, params=params, timeout=TIMEOUT)
    if response.status_code == 404:
        # Verify empty holidays and weekends against an overlapping range rather than treating every 404 as empty.
        preceding = start - timedelta(days=min(7, start.toordinal() - 1))
        response = httpx.get(BOI_URL, params={**params, "startperiod": preceding.isoformat()}, timeout=TIMEOUT)
    response.raise_for_status()
    data = csv.DictReader(io.StringIO(response.text.lstrip("\ufeff")))
    metadata = {
        "SERIES_CODE": BOI_SERIES, "FREQ": "D", "BASE_CURRENCY": "USD", "COUNTER_CURRENCY": "ILS",
        "UNIT_MEASURE": "ILS", "DATA_TYPE": "OF00", "UNIT_MULT": "0",
    }
    if not set(data.fieldnames or ()).issuperset((*metadata, "TIME_PERIOD", "OBS_VALUE")):
        raise ValueError("Bank of Israel returned an unexpected exchange-rate schema")
    rates: dict[date, float] = {}
    for row in data:
        if any(row[key] != value for key, value in metadata.items()):
            raise ValueError("Bank of Israel returned a different currency series or unit")
        observed = date.fromisoformat(row["TIME_PERIOD"])
        if not start <= observed <= end:
            continue
        value = float(row["OBS_VALUE"])
        if not math.isfinite(value) or value <= 0:
            raise ValueError("Bank of Israel returned an invalid representative exchange rate")
        if rates.setdefault(observed, value) != value:
            raise ValueError(f"Bank of Israel returned conflicting exchange rates for {observed}")
    return {
        "source": "Bank of Israel",
        "source_url": str(httpx.URL(BOI_URL, params=params)),
        "series": BOI_SERIES,
        "frequency": "daily fixing",
        "unit": "ILS per USD",
        "base_currency": "USD",
        "quote_currency": "ILS",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "rates": [{"date": observed.isoformat(), "rate": rates[observed]} for observed in sorted(rates)],
    }
