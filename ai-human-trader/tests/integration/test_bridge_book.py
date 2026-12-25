"""Signed isolated bridge and a synthetic clock regression for the 13:39:55 BUY."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aht import lean
from aht.contracts import BookQuote, BridgeBatch, Source, Tick, paper_contract
from aht.http_security import signature
from aht.lean import LeanDesk, LeanSettings, Signal, create_app
from aht.learning_replay import Replay
from aht.tradingview_desktop import ChartBinding, ObservedClick, OrderPanel

CFG = LeanSettings("a" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"))
BASE = datetime.fromisoformat("2026-12-14T11:39:51.650+00:00")


def trade(at):
    return Tick(timestamp=at, bid=26664.75, ask=26665, last=26665, volume=2)


def quote(at, **kwargs):
    return BookQuote(timestamp=at, quote_only=True, bid=26665, ask=26665.50, **kwargs)


def batch(*events, reset=False):
    return BridgeBatch(contract=CFG.contract, ticks=list(events), continuity_lost=reset)


def ingest(desk, *events, reset=False):
    return desk.accept(batch(*events, reset=reset), Source.NINJATRADER, uuid4().hex, events[-1].timestamp)


def test_real_book_is_authenticated_and_does_not_print_a_trade(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    desk = LeanDesk(CFG)
    with TestClient(create_app(CFG, desk), base_url=CFG.origin, client=("127.0.0.1", 50000)) as client:
        def post(b, path="/api/bridge/ticks", valid=True):
            stamp, nonce, body = str(int(datetime.now(UTC).timestamp())), uuid4().hex, b.model_dump_json()
            sig = signature(CFG.feed_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{body}".encode())
            return client.post(path, content=body, headers={"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce,
                                                           "X-AHT-Signature": sig if valid else "0" * 64})

        now = datetime.now(UTC)
        accepted = post(batch(trade(now-timedelta(seconds=1))))
        assert accepted.status_code == 200 and accepted.headers["X-AHT-Book"] == "1"
        before = desk.market.chart_data(lean.FRAMES, 10)
        book = batch(quote(now))
        assert post(book, valid=False).status_code == 401
        assert post(book, "/api/feed/ticks").status_code == 422
        assert post(book).json() == {"accepted": 1}
        state = client.get("/api/lean/state").json()
        assert state["fresh"] and state["feed"]["quote_only_count"] == 1
        assert state["feed"]["trade_count"] == 1 and state["feed"]["book_source"] == "quote"
        assert desk.market.chart_data(lean.FRAMES, 10) == before
        assert desk.market.volume == 2 and desk.market.tick.timestamp == now-timedelta(seconds=1)


@pytest.mark.parametrize("variant", ["last_only", "updated", "too_late", "stale_side", "far_breakout"])
async def test_reversal_at_133955_requires_a_current_book_but_never_restarts_the_clock(monkeypatch, variant):
    clock = BASE + timedelta(seconds=3.70983)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)
    attempts, clicks, skips = [], [], []

    def check(binding, side, guard):
        nonlocal clock
        attempts.append(side)
        assert isinstance(guard, ObservedClick)
        clock += timedelta(milliseconds=921)
        if variant == "too_late":
            clock = BASE+timedelta(seconds=8.001)
        if variant != "last_only":
            extra = {"bid_at": BASE+timedelta(seconds=.5)} if variant == "stale_side" else {}
            ingest(desk, quote(clock-timedelta(milliseconds=200), **extra))
        if guard():
            guard.before_dispatch()
            clicks.append(side)
            return OrderPanel(0, ())
        return None

    desktop = SimpleNamespace(click_when_flat=check)
    desk = LeanDesk(CFG, observer=object(), desktop=desktop)
    desk.set_mode("desktop_continuous")
    desk.last_analysis = {}
    desk.lab = SimpleNamespace(feed=lambda *_: None, record_execution_skip=lambda key, row: skips.append((key, row)))
    last = trade(BASE)
    ingest(desk, last)
    if variant == "far_breakout":
        desk.short_breakout_context = (last, {"BUY": lean.ShortBreakout(26661, int(BASE.timestamp())-1)})
    assert desk.fresh()
    event = {"click": None}
    binding = ChartBinding(1, "/chart/demo/", "NQH2027", "1", "test")
    signal = Signal(action="BUY", setup="breakout" if variant == "far_breakout" else "reversal")
    await desk._click_desktop(desktop, binding, signal, BASE, "test", None, execution_observation=event,
                              study_id="demo")
    assert attempts == ["BUY"]
    if variant == "updated":
        assert clicks == ["BUY"] and desk.pending_entry is not None
        assert event["click"]["ask"] == 26665.50 and not skips
    else:
        reason = {"too_late": "stale_decision", "far_breakout": "breakout_extension"}.get(variant, "stale_quote")
        assert not clicks and event["click"] is None
        assert desk.last_analysis["execution_block"] == reason
        assert len(skips) == 1 and skips[0][1]["reason"] == reason
        assert desk.state()["last_execution_skip"]["stage"] == "pre_click"


def test_book_does_not_mask_late_trade_or_seed_after_reset():
    desk = LeanDesk(CFG)
    seen = []
    desk.lab = SimpleNamespace(feed=lambda events, reset: seen.extend(events))
    newer = quote(BASE+timedelta(seconds=3))
    ingest(desk, trade(BASE), newer)
    ingest(desk, trade(BASE+timedelta(seconds=1)), quote(BASE+timedelta(seconds=2)))
    assert desk.market.book == newer and desk.market.volume == 4
    assert [e.timestamp for e in seen] == [BASE, newer.timestamp]
    ingest(desk, quote(BASE+timedelta(seconds=4)), reset=True)
    assert not desk.fresh() and not desk.market.bars["1m"] and desk.market.tick is None


def test_both_side_stamps_follow_clock_correction_and_invalid_quotes_fail():
    desk = LeanDesk(replace(CFG, ninjatrader_clock_correction_ms=3000))
    ingest(desk, trade(BASE), quote(BASE+timedelta(seconds=3), bid_at=BASE))
    assert desk.market.book.oldest_side == BASE-timedelta(seconds=3)
    assert desk.market.book.timestamp == BASE
    for data in ({"ask": 26664}, {"volume": 1}, {"last": 26665}, {"bid_at": BASE-timedelta(seconds=4)},
                 {"ask_at": BASE+timedelta(milliseconds=1)}, {"bid": 26665.12}):
        with pytest.raises(ValidationError):
            batch(BookQuote.model_validate({**quote(BASE).model_dump(), **data}))


@pytest.mark.parametrize(("source", "lead_ms", "trade_age", "side_age", "scan_block"), [
    (Source.NINJATRADER, 350, -.35, -.35, None),
    (Source.NINJATRADER, 600, 0, 0, "future_timestamp"),
    (Source.EXTERNAL, 350, -.35, -.35, "future_timestamp"),
    (Source.NINJATRADER, 350, 4.1, 0, "stale_trade"),
    (Source.NINJATRADER, -300, 1, 4.1, "stale_book_side"),
])
def test_small_clock_lead_does_not_hide_late_trades_or_stale_sides(monkeypatch, source, lead_ms, trade_age,
                                                                  side_age, scan_block):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return BASE.astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)
    desk = LeanDesk(CFG)
    trade_at = BASE - timedelta(seconds=trade_age)
    book_at = BASE + timedelta(milliseconds=lead_ms)
    desk.accept(batch(trade(trade_at), quote(book_at, bid_at=BASE-timedelta(seconds=side_age))),
                Source.NINJATRADER, "clock", BASE)
    desk.source = source
    assert desk.market.tick.timestamp == trade_at and desk.market.book.timestamp == book_at
    assert desk.state()["feed"]["scan_block"] == scan_block
    assert desk.fresh() is (scan_block in {None, "stale_trade"})


def test_quotes_move_paper_fills_without_new_trades():
    replay = Replay("BUY", BASE, None)
    for step in [1, 3, 5, 7]:
        assert replay.update(quote(BASE+timedelta(seconds=step))) is None
    result = replay.update(BookQuote(timestamp=BASE+timedelta(seconds=8), quote_only=True,
                                     bid=26673.50, ask=26673.75))
    assert result["status"] == "closed" and result["exit_kind"] == "TP"
