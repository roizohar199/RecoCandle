import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from aht.contracts import Tick
from aht.learning_replay import FollowThrough, Replay

START = datetime(2026, 12, 14, 15, tzinfo=UTC)


def tick(seconds: float, bid: float | None = 99.5, ask: float | None = 99.75) -> Tick:
    # Deliberately unrelated last trade. The simulation must use executable quotes.
    return Tick(timestamp=START + timedelta(seconds=seconds), bid=bid, ask=ask, last=300, volume=1)


def anchors() -> dict[str, Any]:
    return {
        "version": 1, "quantity": 1, "instrument": "NQ", "expiry": "2027-03",
        "cutoff_s": int(START.timestamp()), "low_ticks": 396, "high_ticks": 412,
        "pivot_high_ticks": [420, 432], "pivot_low_ticks": [364, 372],
    }


def test_two_exits_same_next_price_without_retroactive_fill() -> None:
    history = anchors()
    replay = Replay("BUY", START.astimezone(timezone(timedelta(hours=2))), history)
    history["pivot_high_ticks"].clear()
    assert replay.update(tick(-1, 101, 102)) is None
    assert replay.update(tick(0, 103, 103)) is None
    assert replay.update(tick(.1, None, 102)) is None
    assert replay.update(tick(.2)) is None
    assert replay.update(tick(1, 105.25, 105.5)) is None
    result = replay.update(tick(1, 108, 108.25))
    assert result and result["status"] == "closed"
    assert result["entry_at"] == tick(.2).timestamp.isoformat()
    assert result["entry_price"] == 100 and result["fixed"]["exit_price"] == 107.5
    assert result["exit_kind"] == "TP" and result["net_usd"] == 146.90
    assert result["tight_net_usd"] == 96.90 and result["tight"]["exit_price"] == 105
    assert result["mfe_ticks"] == 32 and result["mae_ticks"] == 2
    assert result["tight"]["mfe_ticks"] == 21
    assert replay.update(tick(190)) == json.loads(json.dumps(result))


def test_sell_gap_through_stop_and_separate_exit_paths() -> None:
    replay = Replay("SELL", START, anchors())
    assert replay.update(tick(1, 100.25, 100.5)) is None
    assert replay.update(tick(2, 92, 93.25)) is None  # Bid alone cannot fill a buy exit.
    assert replay.update(tick(3, 92.75, 93)) is None
    result = replay.update(tick(4, 110, 110.25))
    assert result and result["entry_price"] == 100
    assert result["tight"]["exit_kind"] == "TP" and result["tight_net_usd"] == 136.90
    assert result["exit_kind"] == "SL" and result["net_usd"] == -213.10
    assert result["fixed"]["exit_price"] == 110.5
    assert result["tight"]["closed_at"] == tick(3).timestamp.isoformat()
    assert result["closed_at"] == tick(4).timestamp.isoformat()
    assert result["mfe_ticks"] == 28 and result["mae_ticks"] == 41


def test_immediate_tight_stop_does_not_close_fixed_trade() -> None:
    replay = Replay("BUY", START, anchors() | {"low_ticks": 400})
    assert replay.update(tick(1)) is None
    result = replay.update(tick(2, 92.5, 93))
    assert result and result["fixed"]["exit_price"] == 92.25
    assert result["net_usd"] == -158.10
    assert result["tight"]["closed_at"] == tick(1).timestamp.isoformat()
    assert result["tight_net_usd"] == -18.10


def test_market_time_exit_uses_elapsed_time_from_fill() -> None:
    replay = Replay("SELL", START, None)
    for second in range(4, 184, 4):
        assert replay.update(tick(second, 100.25, 100.5)) is None
    result = replay.update(tick(184, 99, 99.5))
    assert result and result["exit_kind"] == "time_exit"
    assert result["fixed"]["exit_price"] == 99.75 and result["net_usd"] == 1.90
    assert result["tight_net_usd"] is None and result["tight_reason"] == "missing_anchors"


@pytest.mark.parametrize(("change", "reason"), [
    ({"cutoff_s": int(START.timestamp()) + 15}, "future_anchors"),
    ({"quantity": 2}, "invalid_anchors"),
])
def test_unusable_anchors_never_backfill_with_future_prices(change: dict[str, int], reason: str) -> None:
    replay = Replay("BUY", START, anchors() | change)
    assert replay.update(tick(1)) is None
    result = replay.update(tick(2, 108, 109))
    assert result and result["net_usd"] == 146.90 and result["tight_net_usd"] is None
    assert result["tight_reason"] == reason


@pytest.mark.parametrize(("later", "reason"), [
    (tick(1.5), "out_of_order"),
    (tick(6.01, 110, 111), "feed_gap"),
    (tick(3, None, 110), "invalid_exit_quote"),
    (tick(3, 109.1, 110), "invalid_exit_quote"),
])
def test_no_assumed_path_on_ambiguous_quotes(later: Tick, reason: str) -> None:
    replay = Replay("BUY", START, anchors())
    assert replay.update(tick(2)) is None
    result = replay.update(later)
    assert result and result["status"] == "invalid" and result["reason"] == reason
    assert result["net_usd"] is result["tight_net_usd"] is None


def test_fixed_result_retained_when_only_tight_is_unobservable() -> None:
    replay = Replay("BUY", START, anchors() | {"pivot_high_ticks": [440]})
    assert replay.update(tick(1)) is None
    assert replay.update(tick(2, 107.5, 108)) is None
    result = replay.update(tick(10, 110, 111))
    assert result and result["status"] == "closed"
    assert result["net_usd"] == 146.90 and result["closed_at"] == tick(2).timestamp.isoformat()
    assert result["tight_reason"] == "feed_gap" and result["tight_net_usd"] is None


def test_missing_book_never_extends_entry_deadline() -> None:
    replay = Replay("BUY", START, None)
    assert replay.update(tick(3, None, None)) is None
    result = replay.update(tick(4.001))
    assert result and result["status"] == "invalid" and result["reason"] == "entry_timeout"
    with pytest.raises(ValueError):
        Replay("WAIT", START, None)
    with pytest.raises(ValueError):
        Replay("BUY", START.replace(tzinfo=None), None)


def test_continuation_during_longer_alternative_and_after_handoff() -> None:
    replay = Replay("BUY", START, anchors() | {"pivot_high_ticks": [440]})
    assert replay.update(tick(1)) is None
    assert replay.update(tick(2, 107.5, 108)) is None
    follow = replay.follow
    assert follow and follow.result is None
    assert replay.update(tick(6, 100, 101)) is None
    result = replay.update(tick(10, 110, 111))
    assert result and result["fixed"]["closed_at"] == tick(2).timestamp.isoformat()
    assert result["closed_at"] == tick(10).timestamp.isoformat()
    assert result["net_usd"] == 146.90 and follow.result is None
    for s in range(14, 32, 4):
        assert follow.update(tick(s, 107, 108)) is None
    mark = follow.update(tick(33, 125, 126))
    assert mark and mark["status"] == "closed" and mark["markout_ticks"] == -2
    assert mark["quote_at"] == tick(30).timestamp.isoformat()
    assert mark["closed_at"] == tick(32).timestamp.isoformat()
    assert mark["mfe_ticks"] == 10 and mark["mae_ticks"] == 30
    assert replay.update(tick(34)) == result


def test_continuation_can_be_complete_before_alternative_exit() -> None:
    replay = Replay("SELL", START, anchors() | {"pivot_low_ticks": [360]})
    assert replay.update(tick(1, 100.25, 100.50)) is None
    assert replay.update(tick(2, 92, 92.5)) is None
    for s in range(5, 33, 3):
        assert replay.update(tick(s, 90, 91)) is None
    result = replay.update(tick(33, 89, 90))
    assert result and result["net_usd"] == 146.90 and result["tight_net_usd"] == 196.90
    assert replay.follow and replay.follow.result and replay.follow.result["markout_ticks"] == 6
    assert replay.follow.update(tick(39)) == replay.follow.result


def test_continuation_requires_continuous_executable_quotes() -> None:
    for no_quote in (tick(5), tick(2, 100, None)):
        follow = FollowThrough("SELL", 101, START)
        assert follow.update(tick(0)) is None
        mark = follow.update(no_quote)
        assert mark and mark["status"] == "invalid"
        assert mark["markout_ticks"] is mark["mfe_ticks"] is mark["mae_ticks"] is None
