"""Read-only monitoring of newly observed public SEC filings."""

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .public_market_data import parse_sec_filings, sec_headers, sec_submissions_url

# CIKs from https://www.sec.gov/files/company_tickers.json.
# Alphabet's two share classes represent the same SEC issuer.
ISSUERS = {
    "0001045810": ("NVDA",),
    "0000320193": ("AAPL",),
    "0001318605": ("TSLA",),
    "0000789019": ("MSFT",),
    "0001018724": ("AMZN",),
    "0001652044": ("GOOGL", "GOOG"),
    "0001326801": ("META",),
    "0000723125": ("MU",),
    "0000002488": ("AMD",),
    "0001730168": ("AVGO",),
}
WATCHED_FORMS = {"8-K", "10-K", "10-Q"}
ROUND_SECONDS = 15
REQUEST_SPACING_SECONDS = 0.25
THROTTLE_BACKOFF_SECONDS = 60
ISSUER_FRESHNESS = timedelta(seconds=60)
NOTICE_MAX_AGE = timedelta(minutes=30)
MAX_SEEN_PER_ISSUER = 128
MAX_NOTICES = 24


@dataclass(frozen=True)
class ObservedFiling:
    cik: str
    form: str
    accession: str
    accepted_at: datetime
    first_observed_at: datetime

    def notice(self) -> dict[str, str]:
        symbols = ISSUERS[self.cik]
        return {
            "symbol": symbols[0],
            "symbols": ",".join(symbols),
            "form": self.form,
            "accession": self.accession,
            "accepted_at": self.accepted_at.isoformat(),
            "first_observed_at": self.first_observed_at.isoformat(),
        }


class FilingWatch:
    """Poll EDGAR and surface changes after the first successful poll for each issuer."""

    def __init__(self, user_agent: str) -> None:
        self._headers = sec_headers(user_agent)
        self._seen: dict[str, deque[str]] = {}
        self._last_success: dict[str, datetime] = {}
        self._observed: deque[ObservedFiling] = deque(maxlen=MAX_NOTICES)

    def _observe(self, cik: str, payload: object, observed_at: datetime) -> None:
        parsed = parse_sec_filings(payload, cik, limit=None)
        recent: list[dict[str, Any]] = [
            filing for filing in parsed["filings"] if filing["form"] in WATCHED_FORMS
        ][:MAX_SEEN_PER_ISSUER]
        seen = self._seen.get(cik)
        self._last_success[cik] = observed_at
        if seen is None:
            self._seen[cik] = deque(
                dict.fromkeys(filing["accession_number"] for filing in reversed(recent)),
                maxlen=MAX_SEEN_PER_ISSUER,
            )
            return

        # Append oldest first to keep the newest on overflow.
        prior = set(seen)
        for filing in reversed(recent):
            accession = filing["accession_number"]
            if accession in prior:
                continue
            seen.append(accession)
            prior.add(accession)
            accepted_value = filing.get("accepted_at")
            if not isinstance(accepted_value, str):
                continue
            accepted_at = datetime.fromisoformat(accepted_value)
            if accepted_at.tzinfo is None or accepted_at > observed_at:
                continue
            self._observed.append(ObservedFiling(cik, filing["form"], accession, accepted_at, observed_at))

    def recent(self, as_of: datetime) -> list[dict[str, str]]:
        """Expose only filings already observed at the caller's timestamp."""
        cutoff = as_of - NOTICE_MAX_AGE
        return [
            filing.notice()
            for filing in reversed(self._observed)
            if cutoff <= filing.first_observed_at <= as_of
        ]

    def health(self) -> dict[str, int | bool]:
        now = datetime.now(UTC)
        fresh = sum(now - ISSUER_FRESHNESS <= seen <= now for seen in self._last_success.values())
        return {
            "ready": fresh == len(ISSUERS),
            "fresh_issuers": fresh,
            "configured_issuers": len(ISSUERS),
        }

    async def poll(self) -> None:
        loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(headers=self._headers, timeout=4.0) as client:
            while True:
                next_round = loop.time() + ROUND_SECONDS
                for cik in ISSUERS:
                    try:
                        response = await client.get(sec_submissions_url(cik))
                        observed_at = datetime.now(UTC)
                        response.raise_for_status()
                        self._observe(cik, response.json(), observed_at)
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code in (403, 429):
                            retry_after = error.response.headers.get("Retry-After", "")
                            delay = int(retry_after) if retry_after.isascii() and retry_after.isdecimal() else 0
                            await asyncio.sleep(max(THROTTLE_BACKOFF_SECONDS, delay))
                            break
                    except (httpx.RequestError, ValueError):
                        pass
                    await asyncio.sleep(REQUEST_SPACING_SECONDS)
                await asyncio.sleep(max(0.0, next_round - loop.time()))
