"""Test the same confirmed-candle rules used by live dispatch and replay."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_filled_ticket import desktop

from aht.contracts import Candle, Source, paper_contract
from aht.lean import LeanDesk, LeanSettings
from aht.structure_setups import StructureEntry, candidates


def bar(stamp, open_, high, low, close):
    return Candle(time=stamp, open=open_, high=high, low=low, close=close, volume=10, vwap=close)


def test_sir_uses_confirmed_higher_high_and_protected_low():
    context = [
        bar(0, 101, 104, 100, 103), bar(60, 103, 107, 102, 106),
        bar(120, 106, 106, 100, 102), bar(180, 102, 108, 101, 107),
        bar(240, 107, 110, 106, 109), bar(300, 109, 109, 98, 99),
    ]
    trigger = bar(360, 107.50, 108, 106.5, 107)
    [event] = [e for e in candidates(context, trigger, 60, .25) if e.setup == "sir"]
    assert event.side == "SELL" and event.formation == 300 and event.invalidation == 110
    assert event.actionable(376, 107, 106.75, .25)
    assert not event.actionable(383, 107, 106.75, .25)
    assert not event.actionable(376, 102, 101.75, .25)
    assert not candidates(context[:-1], trigger, 60, .25)
    assert not candidates(context, bar(345, 107.5, 108, 106.5, 107), 60, .25)
    invalidated = trigger.model_copy(update={"high": 110})
    assert not any(e.setup == "sir" for e in candidates(context, invalidated, 60, .25))


def test_breaker_needs_close_through_zone_and_retest():
    context = [
        bar(0, 102, 104, 100, 102), bar(60, 102, 104, 100, 102),
        bar(120, 104, 105, 101, 102), bar(180, 102, 109, 102, 108),
        bar(240, 108, 108, 100, 100.75), bar(300, 100.75, 101, 99, 100),
    ]
    trigger = bar(360, 100, 102, 99.75, 100.25)
    [event] = [e for e in candidates(context, trigger, 60, .25) if e.setup == "breaker_block"]
    assert (event.side, event.formation, event.low, event.high) == ("SELL", 120, 101, 105)
    assert not replace(event, invalidation=100).actionable(376, 100.25, 100, .25)
    wick_only = [*context[:4], context[4].model_copy(update={"close": 101.25}),
                 context[5].model_copy(update={"close": 101})]
    assert not any(e.setup == "breaker_block" for e in candidates(wick_only, trigger, 60, .25))
    reclaimed = trigger.model_copy(update={"high": 106, "close": 105.5})
    assert not any(e.setup == "breaker_block" for e in candidates(context, reclaimed, 60, .25))


async def test_structure_signal_uses_normal_dispatch_once(tmp_path, monkeypatch):
    from aht import structure_setups
    from aht.contracts import Tick

    desk = desktop(True, 2)
    bot = LeanDesk(LeanSettings("x" * 40, "http://127.0.0.1", paper_contract("NQ", "2027-03"),
                                entry_review_path=tmp_path / "entries.db", nq_fixed_30=True, sir_enabled=True),
                   SimpleNamespace(decide=AsyncMock()), desk)
    bot.set_mode("desktop_continuous")
    bot.source = Source.NINJATRADER
    tick_at = datetime.fromtimestamp(1766167200, UTC)
    bot.market.apply(Tick(timestamp=tick_at, last=28000, bid=27999.75, ask=28000.25, volume=1))
    bot.market.coverage_started_at = datetime.fromtimestamp(tick_at.timestamp() - 300, UTC)
    stamp = int(tick_at.timestamp())
    bot.market.bars["15s"].appendleft(bar(stamp - 15, 27999, 28001, 27998, 28000))
    event = StructureEntry("sir", "BUY", stamp - 180, stamp, 27999, 28001, 27998)
    monkeypatch.setattr(structure_setups, "candidates", lambda *_: [event])
    monkeypatch.setattr(bot, "_structure_current", lambda entry: entry == event)
    dispatch = AsyncMock()
    monkeypatch.setattr(bot, "_click_desktop", dispatch)
    record = Mock(return_value="study-id")
    bot.lab = SimpleNamespace(decision=record)
    assert await bot._try_structure(desk, desk.binding)
    assert not await bot._try_structure(desk, desk.binding)
    assert dispatch.await_count == 1
    assert dispatch.await_args.kwargs["structure_entry"] == event
    assert dispatch.await_args.kwargs["study_id"] == "study-id"
    assert record.call_args.kwargs["setup"] == "sir"
    assert record.call_args.kwargs["context"]["execution_venue"] == "tradingview"
    assert record.call_args.kwargs["context"]["structure_setup"]["formation"] == event.formation
    assert bot.last_analysis["setup"] == "sir"
