from datetime import timedelta

import pytest
from conftest import MOMENT

from aht.analytics import performance
from aht.contracts import Source, paper_contract
from aht.reasoning import Analysis
from aht.replay import read_ticks
from aht.runtime import Runtime


class FixtureReasoner:
    available = True
    max_request_budget = 0.01
    name = "test-fixture"

    def __init__(self, template):
        self.template = template
        self.contexts = []
        self.fail = False

    async def analyze(self, context, images):
        assert 1 <= len(images) <= 3
        self.contexts.append(context)
        if self.fail:
            raise TimeoutError
        proposal = self.template.model_validate({**self.template.model_dump(),
            "decision_id": context["decision_id"], "snapshot_id": context["snapshot_id"],
            "timestamp_utc": context["timestamp_utc"], "valid_until_utc": context["deadline_utc"]})
        return Analysis(proposal, self.name, 1, 0.001)

    async def close(self):
        pass


def test_csv_no_guessed_quotes_or_silent_reordering():
    contract = paper_contract("NQ", "2026-12")
    partial = read_ticks(b"timestamp,last,volume\n2026-01-05T15:00:00Z,20000.25,1\n", contract)
    assert partial[0].bid is None and partial[0].ask is None
    with pytest.raises(ValueError, match="goes backward"):
        read_ticks(b"timestamp,last,volume\n2026-01-05T15:01:00Z,20000.25,1\n"
                   b"2026-01-05T15:00:00Z,20000.25,1\n", contract)


async def test_same_decision_engine_is_causal_and_archived(settings, provision, config, tick, proposal):
    ai = FixtureReasoner(proposal)
    run = Runtime(settings, ai)
    await run.start()
    await run.configure(config)
    ticks = [tick, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=1)}),
             tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=2),
                                     "last": 20_006, "bid": 20_006, "ask": 20_006.25})]
    try:
        await run.start_replay(ticks, len(ticks), "max", Source.HISTORICAL, True)
        await run.replay_task
        assert len(ai.contexts) == 2
        assert ai.contexts[0]["latest_tick"]["last"] == 20_000
        assert ai.contexts[0]["market_levels"]["session_high"] == 20_000
        assert all(b["high"] == 20_000 for b in ai.contexts[0]["candles"]["1m"])
        closed = await run.store.history("trade")
        assert len(closed) == 1
        trade = closed[0]["data"]["trade"]
        assert trade["pnl"] == 95.5 and trade["exit_reason"] == "TAKE_PROFIT"
        assert trade["entry_images"] and trade["exit_images"]
        assert all((settings.artifact_dir / path).is_file() for path in trade["entry_images"] + trade["exit_images"])
        stats = performance(closed)
        assert stats["total_trades"] == 1 and stats["expectancy"] == 95.5
        assert len(await run.store.history("decision")) == 2
        assert not run.replay_account.lots and not run.paper.lots
    finally:
        await run.shutdown()
