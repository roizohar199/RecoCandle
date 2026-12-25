from datetime import timedelta

from conftest import MOMENT
from replay.test_replay import FixtureReasoner

from aht.contracts import TickBatch, paper_contract
from aht.execution import Entry, PaperExecution
from aht.runtime import Runtime


async def test_recovery_keeps_filled_protection_cancels_open_remainder(settings, provision, config, tick, proposal):
    first = Runtime(settings)
    await first.start()
    await first.configure(config)
    config.maximum_position_size = 2
    config.contracts = 2
    first.paper.entry = Entry(proposal=proposal, contract=paper_contract("NQ", "2026-12"),
                              config=config, remaining=2, submitted=MOMENT, reference=tick.ask,
                              evidence=[], input_context={}, model="test", prompt="test")
    entry = first.paper.entry
    lot = PaperExecution().fill(entry, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=1)}), 1)
    first.paper.lots = [lot]
    entry.remaining = 1
    await first.commit([])
    await first.shutdown()
    after = Runtime(settings)
    await after.start()
    try:
        assert after.paper.entry.remaining == 0 and after.paper.lots[0].tp == lot.tp
        assert not after.running and not after.paper.circuit
        assert len(await after.store.history("execution")) == 1
    finally:
        await after.shutdown()


async def test_disconnected_execution_and_ai_failure_preserve_protection(settings, provision, config, tick, proposal):
    from aht.contracts import Source

    ai = FixtureReasoner(proposal)
    run = Runtime(settings, ai)
    await run.start()
    await run.configure(config)
    ticks = [tick, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=1)}),
             tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=5)})]
    try:
        original_analyze = ai.analyze

        async def fail_after_first(context, images):
            result = await original_analyze(context, images)
            ai.fail = True
            return result

        ai.analyze = fail_after_first
        await run.start_replay(ticks, 3, "max", Source.HISTORICAL, True)
        await run.replay_task
        assert len(run.account.lots) == 1 and run.account.lots[0].sl == 19_997.5
        assert run.provider_status == "error"
        await run.command("flatten")
        assert not run.account.lots

        await run.command("close_replay")
        run.execution.connected = False
        ai.fail = False
        await run.start_replay(ticks[:2], 2, "max", Source.HISTORICAL, True)
        await run.replay_task
        assert run.last_risk == "execution_adapter_disconnected"
        assert not run.account.lots
    finally:
        await run.shutdown()


async def test_gap_pauses_without_treating_an_old_batch_as_fresh(settings, provision, config, tick):
    run = Runtime(settings)
    await run.start()
    try:
        await run.configure(config)
        await run.command("start")
        batch = TickBatch(contract=paper_contract("NQ", "2026-12"), ticks=[tick], continuity_lost=True)
        await run.bridge(batch)
        assert not run.running
        assert run.view()["data_status"] == "stale"
    finally:
        await run.shutdown()
