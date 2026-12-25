"""One-NQ exit research only. No order, clock, storage or network dependencies.

Capture just before dispatch. Resolve against the same contract's confirmed
single fill. These levels never trail and require separate tick replay to score.
Coverage checks detect gaps between buckets, not missing ticks within a bucket.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import Expiry
from .market import Market

_FIXED = 30
_FEE_CENTS = 310
_TICK_CENTS = 500
# Reserve one adverse stop tick after the confirmed fill. Gaps can exceed this.
_LIMIT = (25_000 - _FEE_CENTS) // _TICK_CENTS - 1
_Level = Annotated[int, Field(gt=0, le=40_000_000)]
_Pivots = Annotated[list[_Level], Field(max_length=19)]


class _Anchors(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(ge=1, le=1)
    instrument: Literal["NQ"]
    expiry: Expiry
    quantity: int = Field(ge=1, le=1)
    cutoff_s: int = Field(gt=0, multiple_of=15)
    low_ticks: _Level | None
    high_ticks: _Level | None
    pivot_high_ticks: _Pivots | None
    pivot_low_ticks: _Pivots | None

    @model_validator(mode="after")
    def validate_coverage(self) -> "_Anchors":
        if (self.low_ticks is None) != (self.high_ticks is None):
            raise ValueError("Incomplete extrema")
        if self.low_ticks is not None and self.high_ticks is not None and self.low_ticks > self.high_ticks:
            raise ValueError("Inverted extrema")
        if (self.pivot_high_ticks is None) != (self.pivot_low_ticks is None):
            raise ValueError("Incomplete pivots")
        for pivots in (self.pivot_high_ticks, self.pivot_low_ticks):
            if pivots is not None and (self.low_ticks is None or pivots != sorted(set(pivots))):
                raise ValueError("Invalid pivot coverage or ordering")
        return self


def _ticks(price: float) -> int:
    if type(price) not in (int, float) or not 0 < price <= 10_000_000 or price * 4 % 1:
        raise ValueError("Expected a positive NQ price on the quarter-point grid")
    return int(price * 4)


def _pivots(values: list[int], sign: int) -> list[int]:
    # Two closed neighbours on either side. Equal extrema do not qualify.
    return sorted({
        values[i] for i in range(2, len(values) - 2)
        if all(sign * (values[i] - values[i + d]) > 0 for d in (-2, -1, 1, 2))
    })


def snapshot(market: Market) -> dict[str, Any] | None:
    """Freeze both directions before fill. Null means missing coverage, [] means no pivots."""
    contract, tick, start = market.contract, market.tick, market.coverage_started_at
    if (contract.instrument != "NQ" or contract.tick_size != 0.25 or contract.point_value != 20
            or tick is None or start is None or start > tick.timestamp):
        return None
    cutoff = int(tick.timestamp.timestamp()) // 15 * 15
    bars = list(market.bars["15s"])[-61:]
    if not bars or bars[-1].time != cutoff:
        return None
    highs, lows = [], []
    try:
        covered_from = start.timestamp()
        for i, bar in enumerate(reversed(bars[:-1]), 1):
            if bar.time != cutoff - 15 * i or bar.time < covered_from:
                break
            if bar.high < bar.low:
                return None
            highs.append(_ticks(bar.high))
            lows.append(_ticks(bar.low))
        anchors = _Anchors(
            version=1, instrument="NQ", expiry=contract.contract_expiry, quantity=1, cutoff_s=cutoff,
            low_ticks=min(lows[:2]) if len(lows) >= 2 else None,
            high_ticks=max(highs[:2]) if len(highs) >= 2 else None,
            pivot_high_ticks=_pivots(highs, 1) if len(highs) == 60 else None,
            pivot_low_ticks=_pivots(lows, -1) if len(lows) == 60 else None,
        )
    except ValueError:
        return None
    return anchors.model_dump() if market.tick is tick else None


def plan(snapshot: dict[str, Any], side: str, fill_price: float) -> dict[str, Any]:
    """Return hypothetical brackets only. Caller verifies fill quantity and expiry.

    Risk includes a $3.10 round trip and one adverse exit tick. The $250 cap
    limits planned distance only. An actual stop can fill beyond that price.
    """
    data = _Anchors.model_validate(snapshot)
    if side not in ("BUY", "SELL"):
        raise ValueError("Expected BUY or SELL")
    entry = _ticks(fill_price)
    sign = 1 if side == "BUY" else -1
    extreme = data.low_ticks if sign == 1 else data.high_ticks
    pivots = data.pivot_high_ticks if sign == 1 else data.pivot_low_ticks

    def bracket(sl: int, tp: int, stop_basis: str, target_basis: str) -> dict[str, Any]:
        stop, target = min(sl, _LIMIT), min(tp, _LIMIT)
        sl_price, tp_price = (entry - sign * stop) / 4, (entry + sign * target) / 4
        if min(sl_price, tp_price) <= 0:
            raise ValueError("Non-positive bracket level")
        return {
            "stop_price": sl_price, "target_price": tp_price,
            "stop_ticks": stop, "target_ticks": target,
            "stop_basis": stop_basis, "target_basis": target_basis,
            "stop_clipped": sl > _LIMIT, "target_clipped": tp > _LIMIT,
            "planned_risk_usd": ((stop + 1) * _TICK_CENTS + _FEE_CENTS) / 100,
        }

    sl = tp = _FIXED
    stop_basis = target_basis = "missing"
    if extreme is not None:
        distance = sign * (entry - extreme) + 1
        if distance > 0:
            sl, stop_basis = distance, "structure"
        else:
            stop_basis = "wrong_side"
    if pivots is not None:
        distances = [sign * (p - entry) for p in pivots if sign * (p - entry) > 0]
        if distances:
            tp, target_basis = min(distances), "structure"
        else:
            target_basis = "no_pivot"
    return {
        "version": data.version, "instrument": data.instrument, "expiry": data.expiry,
        "quantity": data.quantity, "side": side, "fill_price": fill_price,
        "fixed": bracket(_FIXED, _FIXED, "fixed", "fixed"),
        "tight": bracket(sl, tp, stop_basis, target_basis),
    }
