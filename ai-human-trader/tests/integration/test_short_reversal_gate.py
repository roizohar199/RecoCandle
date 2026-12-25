from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_lean import Desktop, settings

from aht import lean
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.lean import LeanDesk, Signal
from aht.tradingview_desktop import OrderPanel


@pytest.mark.parametrize(("symbol", "side", "setup", "closed_price", "next_close", "allowed"), [
    pytest.param("NQ", "SELL", "reversal", 20000.0, 19998.0, False, id="later-break-cannot-confirm"),
    pytest.param("NQ", "SELL", "reversal", 19999.75, 20002.0, True, id="confirmed-at-snapshot"),
    pytest.param("NQ", "BUY", "reversal", 20000.0, 19998.0, True, id="long-reversal-unaffected"),
    pytest.param("NQ", "SELL", "pullback", 20000.0, 19998.0, True, id="short-pullback-unaffected"),
    pytest.param("NQ", "SELL", "retest", 20000.0, 19998.0, True, id="short-retest-unaffected"),
    pytest.param("NQ", "SELL", "range", 20000.0, 19998.0, True, id="short-range-unaffected"),
    pytest.param("NQ", "SELL", "other", 20000.0, 19998.0, True, id="short-other-unaffected"),
    pytest.param("MNQ", "SELL", "reversal", 20000.0, 19998.0, True, id="other-contract-unaffected"),
])
async def test_continuous_entry_uses_closed_short_reversal_bars_at_snapshot(
    monkeypatch, symbol, side, setup, closed_price, next_close, allowed,
):
    start = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
    snapshot = start + timedelta(seconds=74)

    class Clock(datetime):
        current = snapshot

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    class InMemoryDesktop(Desktop):
        def order_panel(self, binding, restore=None):
            return OrderPanel(0, ())

        def click_when_flat(self, binding, side, current):
            return OrderPanel(0, ()) if self.click(binding, side, current) else None

    class Model:
        async def decide(self, charts, market_quote):
            assert datetime.fromisoformat(market_quote["timestamp"]) == snapshot
            # The new 15s bar closes during inference, while the original snapshot is still fresh.
            publish("after-snapshot", [(76, next_close)])
            return Signal(action=side, setup=setup, reason="Fixture decision")

    def publish(nonce, points):
        ticks = [Tick(timestamp=start + timedelta(seconds=s), last=px, bid=px - 0.25, ask=px + 0.25, volume=1)
                 for s, px in points]
        Clock.current = ticks[-1].timestamp
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks), Source.NINJATRADER, nonce, Clock.current)

    monkeypatch.setattr(lean, "datetime", Clock)
    desktop = InMemoryDesktop()
    desk = LeanDesk(replace(settings(), contract=paper_contract(symbol, "2026-12")), Model(), desktop)
    publish("initial", [
        (0, 20002), (15, 20002), (30, 20000), (36, 20001), (44, 20001),
        (45, 20001), (51, 20001), (59, closed_price), (60, closed_price), (67, next_close), (74, next_close),
    ])
    desk.set_mode("desktop_continuous")
    desk.desktop_ready_at = 0
    await desk.observe()
    await desk.observe()

    assert desk.last_analysis["accepted"] and desk.mode == "desktop_continuous"
    if allowed:
        assert [clicked for _, clicked in desktop.clicks] == [side]
        assert desk.pending_entry is not None and desk.pending_entry.decided_at == snapshot
    else:
        assert desk.status == "waiting_for_short_reversal_confirmation"
        assert desk.last_analysis["execution_block"] == "short_reversal_confirmation"
        assert desk.pending_entry is None and desktop.clicks == []
