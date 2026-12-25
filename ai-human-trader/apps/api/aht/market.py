from collections import Counter, deque
from datetime import date, datetime, time
from typing import Any

import numpy as np

from .contracts import CHICAGO, TIMEFRAMES, BookQuote, Candle, Contract, Tick, trading_day


class Market:
    def __init__(self, contract: Contract):
        self.contract = contract
        self.tick: Tick | None = None
        self._quote: BookQuote | None = None
        self.quote_events = 0
        self.coverage_started_at: datetime | None = None
        self.bars: dict[str, deque[Candle]] = {frame: deque(maxlen=480) for frame in TIMEFRAMES}
        self.day: date | None = None
        self.sequence = 0
        self.high = self.low = self.notional = 0.0
        self.volume = 0
        self.previous: tuple[float, float] | None = None
        self.opening: tuple[float, float] | None = None
        self.profile: Counter[int] = Counter()
        self.aggressor_volume: Counter[str] = Counter()
        self.signed_ticks: Counter[int] = Counter()

    @property
    def book(self) -> Tick | BookQuote | None:
        return self._quote or self.tick

    def apply_quote(self, quote: BookQuote) -> bool:
        """Never extend a candle, trade timestamp or trade sequence from the book."""
        previous = self.book
        if previous is not None and quote.timestamp < previous.timestamp:
            return False
        self._quote = quote
        self.quote_events += 1
        return True

    def apply(self, tick: Tick) -> bool:
        if self.tick is not None and tick.timestamp < self.tick.timestamp:
            raise ValueError("Out-of-order market tick")
        prior = self.tick
        if self.coverage_started_at is None:
            self.coverage_started_at = tick.timestamp
        day = trading_day(tick.timestamp)
        if day != self.day:
            self.previous = (self.high, self.low) if self.day else None
            self.day = day
            self.high = self.low = tick.last
            self.notional = 0
            self.volume = 0
            self.opening = None
            self.profile.clear()
            self.aggressor_volume.clear()
            self.signed_ticks.clear()
        self.tick = tick
        if self._quote is not None and self._quote.timestamp <= tick.timestamp:
            self._quote = None
        self.sequence += 1
        self.high = max(self.high, tick.last)
        self.low = min(self.low, tick.last)
        self.notional += tick.last * tick.volume
        self.volume += tick.volume
        index = round(tick.last / self.contract.tick_size)
        self.profile[index] += tick.volume
        if tick.aggressor:
            self.aggressor_volume[tick.aggressor] += tick.volume
            self.signed_ticks[index] += tick.volume * (1 if tick.aggressor == "BUY" else -1)
        if time(8, 30) <= tick.timestamp.astimezone(CHICAGO).time() < time(8, 45):
            high, low = self.opening or (tick.last, tick.last)
            self.opening = (max(high, tick.last), min(low, tick.last))
        second = int(tick.timestamp.timestamp())
        new_minute = False
        for frame, interval in TIMEFRAMES.items():
            bucket = second - second % interval
            window = self.bars[frame]
            if not window or bucket != window[-1].time:
                window.append(Candle(time=bucket, open=tick.last, high=tick.last, low=tick.last,
                                     close=tick.last, volume=tick.volume,
                                     vwap=self.notional / self.volume))
                new_minute |= frame == "1m"
            else:
                bar = window[-1]
                bar.high = max(bar.high, tick.last)
                bar.low = min(bar.low, tick.last)
                bar.close = tick.last
                bar.volume += tick.volume
                bar.vwap = self.notional / self.volume
        return new_minute or (prior is not None and
                              abs(tick.last - prior.last) >= 8 * self.contract.tick_size)

    def levels(self) -> dict[str, Any]:
        if self.tick is None:
            return {}
        size = self.contract.tick_size
        poc = min(self.profile, key=lambda i: (-self.profile[i], i))
        low = high = poc
        target = self.volume * 0.70
        covered = self.profile[poc]
        # Use occupied bins, including quiet gaps in the resulting price interval.
        bins = sorted(self.profile)
        left = right = bins.index(poc)
        while covered < target and (left > 0 or right < len(bins) - 1):
            below = self.profile[bins[left - 1]] if left > 0 else -1
            above = self.profile[bins[right + 1]] if right < len(bins) - 1 else -1
            if below >= above:
                left -= 1
                low = bins[left]
                covered += below
            else:
                right += 1
                high = bins[right]
                covered += above
        complete_flow = sum(self.aggressor_volume.values()) == self.volume
        return {
            "session_high": self.high, "session_low": self.low,
            "previous_day_high": self.previous[0] if self.previous else None,
            "previous_day_low": self.previous[1] if self.previous else None,
            "opening_range": self.opening,
            "vwap": round(self.notional / self.volume, 4), "poc": poc * size,
            "vah": high * size, "val": low * size,
            "profile": [[i * size, self.profile[i]] for i in
                        sorted(self.profile, key=self.profile.__getitem__, reverse=True)[:32]],
            "order_flow": {
                "level1": self.tick.bid is not None and self.tick.ask is not None,
                "level2_depth": None,
                "historical_bid_ask_volume": None,
                "classified_trades_complete": complete_flow,
                "signed_volume": dict(self.aggressor_volume) if complete_flow else None,
                "cumulative_delta": (self.aggressor_volume["BUY"] - self.aggressor_volume["SELL"]
                                     if complete_flow else None),
                "signed_profile": [[i * size, delta] for i, delta in self.signed_ticks.most_common(32)]
                if complete_flow else None,
            },
        }

    def intelligence(self, frames: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for frame in frames:
            bars = list(self.bars[frame])[-51:-1]
            if len(bars) < 5:
                result[frame] = {"regime": "Insufficient history", "completed_bars": len(bars)}
                continue
            highs = np.array([b.high for b in bars])
            lows = np.array([b.low for b in bars])
            closes = np.array([b.close for b in bars])
            tr = np.maximum.reduce([highs[1:] - lows[1:], abs(highs[1:] - closes[:-1]),
                                    abs(lows[1:] - closes[:-1])])
            atr = float(tr[-14:].mean())
            volatility = float(tr[-4:].mean() / max(atr, self.contract.tick_size))
            slope = float(np.polyfit(np.arange(min(len(closes), 10)), closes[-10:], 1)[0])
            bias = ("Bullish" if slope > atr * 0.12 else "Bearish" if slope < -atr * 0.12
                    else "Sideways")
            swings_high = highs[1:-1][(highs[1:-1] > highs[:-2]) & (highs[1:-1] > highs[2:])]
            swings_low = lows[1:-1][(lows[1:-1] < lows[:-2]) & (lows[1:-1] < lows[2:])]
            price = self.bars[frame][-1].close
            supports = [float(level) for level in swings_low if level < price]
            resistances = [float(level) for level in swings_high if level > price]
            gap = None
            if bars[-1].low > bars[-3].high:
                gap = [bars[-3].high, bars[-1].low]
            elif bars[-1].high < bars[-3].low:
                gap = [bars[-1].high, bars[-3].low]
            result[frame] = {
                "regime": bias, "atr": round(atr, 4), "volatility_ratio": round(volatility, 3),
                "swing_highs": swings_high[-6:].tolist(), "swing_lows": swings_low[-6:].tolist(),
                "support": max(supports, default=None), "resistance": min(resistances, default=None),
                "fair_value_gap_candidate": gap,
                "break_of_recent_range": "above" if price > max(highs[-10:]) else
                "below" if price < min(lows[-10:]) else None,
                "last_completed_range": [bars[-1].low, bars[-1].high],
            }
        return result

    def chart_data(self, frames: tuple[str, ...], limit: int) -> dict[str, list[dict[str, Any]]]:
        return {frame: [bar.model_dump() for bar in list(self.bars[frame])[-limit:]] for frame in frames}
