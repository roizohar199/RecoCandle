import json
from datetime import UTC, datetime
from typing import Any

import pytest

from aht.contracts import Tick, paper_contract
from aht.exit_shadow import plan, snapshot
from aht.market import Market

_BASE = int(datetime(2026, 12, 14, 15, tzinfo=UTC).timestamp())


def _apply(market: Market, i: int, price: float, offset: int = 0) -> None:
    market.apply(Tick(timestamp=datetime.fromtimestamp(_BASE + 15 * i + offset, UTC),
                      last=price, volume=1))


def _market(skip: int = -1, first_offset: int = 0) -> Market:
    market = Market(paper_contract("NQ", "2027-03"))
    prices = {3: 105, 8: 91, 14: 108, 19: 93, 22: 105, 30: 101, 31: 101,
              37: 99, 39: 98, 40: 98, 58: 99, 59: 103, 60: 350}
    for i in range(61):
        if i != skip:
            _apply(market, i, prices.get(i, 100), first_offset if i == 0 else 0)
    return market


def _freeze(market: Market) -> dict[str, Any]:
    data = snapshot(market)
    assert data is not None
    decoded: dict[str, Any] = json.loads(json.dumps(data))
    return decoded


def test_freeze_then_resolve_using_confirmed_fill() -> None:
    market = _market()
    data = _freeze(market)
    assert data == dict(version=1, quantity=1, instrument="NQ", expiry="2027-03",
                        cutoff_s=_BASE + 900, high_ticks=412, low_ticks=396,
                        pivot_high_ticks=[420, 432], pivot_low_ticks=[364, 372])
    _apply(market, 60, 10, 3)
    assert data == snapshot(market)
    _apply(market, 61, 500)
    assert data != snapshot(market)
    for side, fill, stop, target in [("BUY", 100, 98.75, 105), ("SELL", 100, 103.25, 93),
                                     ("BUY", 105, 98.75, 108), ("SELL", 93, 103.25, 91)]:
        result = plan(data, side, fill)
        sign = 1 if side == "BUY" else -1
        fixed, tight = result["fixed"], result["tight"]
        assert (fixed["stop_price"], fixed["target_price"]) == (fill - sign * 7.5, fill + sign * 7.5)
        assert fixed["planned_risk_usd"] == 158.10
        assert (tight["stop_price"], tight["target_price"]) == (stop, target)
        assert tight["stop_basis"] == tight["target_basis"] == "structure"
        assert not tight["stop_clipped"] and not tight["target_clipped"]


def test_gaps_and_partial_history_fall_back_independently() -> None:
    for market in (_market(skip=45), _market(first_offset=1)):
        data = _freeze(market)
        assert data["pivot_high_ticks"] is data["pivot_low_ticks"] is None
        tight = plan(data, "SELL", 100)["tight"]
        assert tight["stop_price"] == 103.25
        assert tight["target_ticks"] == 30 and tight["target_basis"] == "missing"
    for skip in (58, 59):
        missing = plan(_freeze(_market(skip=skip)), "BUY", 100)["tight"]
        assert missing["stop_basis"] == missing["target_basis"] == "missing"
        assert missing["stop_ticks"] == missing["target_ticks"] == 30


def test_wrong_side_no_pivot_and_clipping() -> None:
    market = _market()
    data = _freeze(market)
    wrong = plan(data, "BUY", 98)["tight"]
    assert wrong["stop_ticks"] == 30 and wrong["stop_basis"] == "wrong_side"
    assert wrong["target_ticks"] == 28 and wrong["target_basis"] == "structure"
    far = plan(data, "BUY", 112)["tight"]
    assert far["stop_clipped"] and far["stop_ticks"] == 48 and far["planned_risk_usd"] == 248.10
    assert far["target_basis"] == "no_pivot" and far["target_ticks"] == 30
    distant = plan(data, "SELL", 110)["tight"]
    assert distant["target_clipped"] and distant["target_ticks"] == 48
    flat = Market(market.contract)
    for i in range(61):
        _apply(flat, i, 100)
    flat_data = _freeze(flat)
    assert flat_data["pivot_high_ticks"] == flat_data["pivot_low_ticks"] == []
    assert plan(flat_data, "SELL", 100)["tight"]["target_basis"] == "no_pivot"


def test_invalid_or_unsupported_input() -> None:
    assert snapshot(Market(paper_contract("NQ", "2027-03"))) is None
    micro = Market(paper_contract("MNQ", "2027-03"))
    _apply(micro, 0, 100)
    assert snapshot(micro) is None
    market = _market()
    data = _freeze(market)
    market.bars["15s"][-2].high = 108.1
    assert snapshot(market) is None
    for invalid in ({"instrument": "MNQ"}, {"quantity": 2}, {"version": True}, {"low_ticks": None},
                    {"pivot_high_ticks": [435, 410]}, {"expiry": "2027-02"}, {"cutoff_s": _BASE + 1}):
        with pytest.raises(ValueError):
            plan(data | invalid, "BUY", 100)
    for price in (True, 100.1, 0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            plan(data, "BUY", price)
    with pytest.raises(ValueError):
        plan(data, "WAIT", 100)
