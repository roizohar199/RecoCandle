from datetime import UTC, datetime, timedelta

import pytest

from aht.contracts import Tick, paper_contract
from aht.history import CandleHistory, ClosedMinute, HistoryBatch
from aht.market import Market
from aht.quant_features import FEATURES, compute

START = datetime(2026, 12, 22, 14, 29, tzinfo=UTC)
AT = START + timedelta(minutes=31, seconds=3)


def _tick(k: int) -> Tick:
    ticks = 110000 + (k // 60 % 7) * 4 + (k % 60 // 15) * 2 + (k % 15 % 5) - 1
    return Tick(timestamp=START + timedelta(seconds=k), last=ticks / 4, volume=k % 9 + 1)


@pytest.fixture(scope="module")
def stream() -> Market:
    full = Market(paper_contract("NQ", "2027-03"))
    for k in range(31 * 60 + 3):
        full.apply(_tick(k))
    return full


@pytest.mark.parametrize("side,strength", [("LONG", .5), ("SHORT", -2.5)])
def test_matches_frozen_tick_replay(stream: Market, side: str, strength: float) -> None:
    # Recorded directly from nq-quant/market.py Stream.features on the same
    # one-second tape. No model packages or historical archives needed in CI.
    row = compute(stream, AT, side)
    assert row is not None
    assert tuple(row) == FEATURES == (
        "atr", "rv", "expansion", "efficiency", "body", "wick_ratio", "break_strength", "rel_volume",
    )
    assert tuple(row.values()) == pytest.approx((
        3.357142857142857, 8.775756867820805e-05, .7446808510638298, .2, 2.5, 0., strength, .9679258731290092,
    ), abs=1e-14, rel=1e-13)


def test_ignore_forming_bars_and_future_ticks(stream: Market) -> None:
    from copy import deepcopy
    m = deepcopy(stream)
    boundary = AT - timedelta(seconds=3)
    before = compute(m, boundary, "LONG")
    assert before is not None
    m.apply(Tick(timestamp=AT, last=31000, volume=200_000))
    m.apply(Tick(timestamp=AT + timedelta(minutes=1), last=31002, volume=10))
    assert before == compute(m, AT, "LONG") == compute(m, boundary, "LONG")
    assert compute(m, boundary + timedelta(seconds=15), "LONG") != before


def test_market_context_uses_closed_bars(stream: Market) -> None:
    from copy import deepcopy
    market = deepcopy(stream)
    context = {}
    data = compute(market, AT, "LONG", context=context)
    assert data == compute(market, AT, "LONG")
    assert context["regime"] == "range" and context["volatility"] in {"low", "normal", "high"}
    market.apply(Tick(timestamp=AT + timedelta(seconds=1), last=31000, volume=1000))
    later = {}
    compute(market, AT, "LONG", context=later)
    assert later == context


@pytest.mark.parametrize("frame", ["1m", "15s"])
def test_latest_closed_bar_mandatory(stream: Market, frame: str) -> None:
    from copy import deepcopy
    m = deepcopy(stream)
    del m.bars[frame][-2]
    assert compute(m, AT, "SHORT") is None


def test_minimum_valid_history_and_partial_first_bar(stream: Market) -> None:
    from copy import deepcopy
    m = deepcopy(stream)
    m.coverage_started_at = START + timedelta(minutes=16)
    assert compute(m, AT, "LONG") is not None
    m.coverage_started_at += timedelta(microseconds=1)
    assert compute(m, AT, "LONG") is None
    assert compute(m, AT, "LONG", history=CandleHistory()) is None


def test_validated_warmup_replaces_partial_minute_without_creating_15s_history(stream: Market) -> None:
    m = Market(stream.contract)
    h = CandleHistory()
    for k in range(29 * 60 + 31, 31 * 60 + 3):
        m.apply(_tick(k))
    assert compute(m, AT, "SHORT") is None
    key = h.request_id(m)
    assert key is not None
    closed = [ClosedMinute.model_validate(b.model_dump(exclude={"vwap"})) for b in list(stream.bars["1m"])[:30]]
    h.accept(HistoryBatch(contract=m.contract, request_id=key, minutes=closed), m, AT)
    assert compute(m, AT, "SHORT", history=h) == compute(stream, AT, "SHORT")
    assert len(m.bars["1m"]) == 3
    while len(m.bars["15s"]) > 4:
        m.bars["15s"].popleft()
    assert compute(m, AT, "SHORT", history=h) is None


def test_no_previous_session_carryover_or_partial_history() -> None:
    m = Market(paper_contract("NQ", "2027-03"))
    opening = datetime(2026, 12, 22, 23, tzinfo=UTC)
    for k in range(-30 * 60, 14 * 60 + 1, 5):
        m.apply(Tick(timestamp=opening + timedelta(seconds=k), last=27_000 + k % 7, volume=2))
    assert compute(m, opening + timedelta(minutes=14), "SHORT") is None
    for k in range(14 * 60 + 5, 15 * 60 + 1, 5):
        m.apply(Tick(timestamp=opening + timedelta(seconds=k), last=27_000 + k % 7, volume=2))
    assert compute(m, opening + timedelta(minutes=15), "SHORT") is not None


def test_invalid_bars_direction_instrument_and_time(stream: Market) -> None:
    from copy import deepcopy
    m = deepcopy(stream)
    assert compute(m, AT.replace(tzinfo=None), "SHORT") is None
    assert compute(m, AT, "BUY") is None
    assert compute(Market(paper_contract("NQ", "2027-03")), AT, "LONG") is None
    m.contract = paper_contract("MNQ", "2027-03")
    assert compute(m, AT, "LONG") is None
    m.contract = stream.contract
    m.bars["1m"][-2].volume = 0
    assert compute(m, AT, "LONG") is None
    m.bars["1m"][-2].volume = 1
    m.bars["15s"][-2].close = 0
    assert compute(m, AT, "LONG") is None


def test_flat_path_is_unknown() -> None:
    m = Market(paper_contract("NQ", "2027-03"))
    for k in range(100):
        m.apply(Tick(timestamp=START + timedelta(seconds=15 * k), last=27000, volume=3))
    assert compute(m, START + timedelta(seconds=15 * 99), "SHORT") is None
