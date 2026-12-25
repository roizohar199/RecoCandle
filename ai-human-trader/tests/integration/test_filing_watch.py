from dataclasses import replace
from datetime import timedelta

from test_lean import Observer, quotes, settings

from aht.contracts import Source
from aht.lean import LeanDesk, Signal


def filings(accepted_at, *accessions):
    return {"filings": {"recent": {
        "form": ["8-K"] * len(accessions),
        "accessionNumber": list(accessions),
        "filingDate": [accepted_at.date().isoformat()] * len(accessions),
        "acceptanceDateTime": [accepted_at.isoformat()] * len(accessions),
    }}}


async def test_observer_uses_only_new_filings_received_by_the_snapshot():
    class Capture(Observer):
        async def decide(self, charts, market_quote):
            [notice] = market_quote["edgar_notices"]
            assert notice["accession"] == "0001045810-26-000002"
            assert notice["symbol"] == "NVDA" and notice["form"] == "8-K"
            return Signal(action="WAIT")

    desk = LeanDesk(replace(settings(), sec_user_agent="Test Fixture tests@example.com"), Capture([]))
    batch = quotes(desk)
    as_of = batch.ticks[-1].timestamp
    accepted = as_of - timedelta(minutes=1)
    baseline = "0001045810-26-000001"
    recent = "0001045810-26-000002"
    later = "0001045810-26-000003"
    desk.filings._observe("0001045810", filings(accepted, baseline), accepted)
    desk.filings._observe("0001045810", filings(accepted, recent, baseline), as_of - timedelta(seconds=1))
    desk.filings._observe("0001045810", filings(accepted, later, recent, baseline), as_of + timedelta(seconds=1))
    assert desk.filings.recent(as_of + timedelta(minutes=31)) == []
    desk.accept(batch, Source.NINJATRADER, "futures", as_of)
    desk.set_mode("observe")
    await desk.observe()
    assert desk.state()["signal"] == "WAIT"
