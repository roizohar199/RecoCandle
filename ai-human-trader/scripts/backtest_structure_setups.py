"""Replay SIR and Breaker Block on archived NQ ticks. No desktop or model calls."""

import argparse
import csv
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
from scripts.replay_formula26 import archives

from aht.contracts import Candle
from aht.lean import STOP_RETRY_SECONDS, STOP_RETRY_STREAK
from aht.learning_archive import NY, SECOND, SESSION, _exits
from aht.setup_breakouts import short_breakout_confirmations, short_reversal_confirmed
from aht.structure_setups import candidates

WIDTHS = (60, 300, 900)
DELAYS_MS = (0, 1000, 2800)


def replay(day, path, *, sir_trend=False, spread_stress_ticks=0, sir_followthrough=False):
    start = int(datetime.fromisoformat(day + "T09:30").replace(tzinfo=NY).timestamp())
    end = start + SESSION
    with np.load(path, allow_pickle=False) as tape:
        stamp, last, bid, ask = (tape[key].astype(np.int64) for key in ("stamp", "last", "bid", "ask"))
    if (not len(stamp) or np.any(np.diff(stamp) < 0)
            or np.any(last <= 0) or np.any(bid <= 0) or np.any(ask < bid)):
        raise ValueError(f"Invalid quotes in {day}")
    fill_bid, fill_ask = bid - spread_stress_ticks, ask + spread_stress_ticks
    gaps = np.flatnonzero(np.diff(stamp) > 4 * SECOND) + 1
    bars = {width: [] for width in (*WIDTHS, 15)}
    seen = set()
    busy = defaultdict(int)
    streak = defaultdict(lambda: (0, 0))
    rows = []
    trends: list[tuple[float, float]] = []
    retests = {}
    scheduled = set()
    for boundary in range(start - 24 * 900, end, 15):
        right = int(stamp.searchsorted(boundary * SECOND))
        for width in bars:
            if boundary % width:
                continue
            left = int(stamp.searchsorted((boundary - width) * SECOND))
            if left == right:
                bars[width].clear()
                if width == 300:
                    trends.clear()
                continue
            prices = last[left:right] / 4
            bars[width].append(Candle(time=boundary - width, open=float(prices[0]), high=float(prices.max()),
                                      low=float(prices.min()), close=float(prices[-1]), volume=1, vwap=0))
            bars[width] = bars[width][-26:]
            if width == 300:
                close = float(prices[-1])
                previous = trends[-1][1] if trends else close
                trends.append((close, previous + .2 * (close - previous)))
                trends = trends[-3:]
        if boundary < start or not bars[15] or right == len(stamp):
            continue
        trigger = bars[15][-1]
        if trigger.time + 15 != boundary:
            continue
        signal_at = int(stamp[right])
        if signal_at >= (boundary + 8) * SECOND:
            continue
        for width in WIDTHS:
            matches = candidates(bars[width], trigger, width, .25)
            ema_evidence = {}
            if sir_trend:
                # When the trigger ends exactly at a five-minute boundary,
                # ignore the five-minute bar that was still forming at its open.
                visible = trends[:-1] if boundary % 300 == 0 else trends
                if len(visible) < 2:
                    continue
                close, ema = visible[-1]
                previous = visible[-2][1]
                ema_evidence = dict(trend_close=close, ema9=ema, ema9_previous=previous)
                rising, falling = close > ema > previous, close < ema < previous
                matches = [e for e in matches if e.setup == "sir" and
                           ((e.side == "BUY" and rising) or (e.side == "SELL" and falling))]
            evidence = {e: dict(ema_evidence, retest_at=boundary, retest_high=trigger.high,
                                retest_low=trigger.low, retest_close=trigger.close) for e in matches}
            if sir_followthrough:
                pending_at, pending = retests.get(width, (0, []))
                queue = []
                if len({e.side for e in matches}) == 1:
                    for e in matches:
                        key = (width, e.side, e.formation)
                        quote = (ask if e.side == "BUY" else bid)[right] / 4
                        if (key in scheduled or not e.actionable(signal_at / SECOND, last[right] / 4, quote, .25)
                                or e.side == "SELL" and not short_reversal_confirmed(
                                    bars[15], signal_at / SECOND, .25, bars[15][0].time)):
                            continue
                        scheduled.add(key)
                        queue.append((e, evidence[e]))
                retests[width] = (boundary, queue)
                matches = []
                evidence = {}
                if pending_at + 15 == boundary:
                    for e, retest in pending:
                        continues = (trigger.close >= retest["retest_high"] + .25 and trigger.low > e.invalidation
                                     if e.side == "BUY" else
                                     trigger.close <= retest["retest_low"] - .25 and trigger.high < e.invalidation)
                        if continues:
                            confirmed = replace(e, confirmed_at=boundary)
                            matches.append(confirmed)
                            evidence[confirmed] = dict(retest, followthrough_at=boundary,
                                                       followthrough_close=trigger.close)
            for delay in DELAYS_MS:
                decision = signal_at + delay * (SECOND // 1000)
                quote_index = max(right, int(stamp.searchsorted(decision, side="right")) - 1)
                if decision - stamp[quote_index] > 4 * SECOND:
                    continue
                valid = [event for event in matches if event.actionable(
                    decision / SECOND, last[quote_index] / 4,
                    (ask if event.side == "BUY" else bid)[quote_index] / 4, .25)]
                if len({event.side for event in valid}) > 1:
                    continue
                for event in valid:
                    group = (width, delay, event.setup)
                    key = (*group, event.side, event.formation)
                    if key in seen or decision <= busy[group]:
                        continue
                    seen.add(key)
                    if not sir_followthrough and event.setup == "sir" and event.side == "SELL" and not short_reversal_confirmed(
                            bars[15], signal_at / SECOND, .25, bars[15][0].time):
                        continue
                    current_left = int(stamp.searchsorted(boundary * SECOND))
                    move = last[current_left:quote_index+1] / 4
                    if (event.side == "BUY" and move.min() <= event.invalidation
                            or event.side == "SELL" and move.max() >= event.invalidation):
                        continue
                    side_key = (*group, event.side)
                    count, previous = streak[side_key]
                    if count >= STOP_RETRY_STREAK and decision - previous <= STOP_RETRY_SECONDS * SECOND:
                        confirm = short_breakout_confirmations(
                            bars[15], signal_at / SECOND, last[quote_index] / 4, .25
                        ).get(event.side)
                        if confirm is None or confirm.bar_closed_at * SECOND <= previous:
                            continue
                    result = _exits(stamp, fill_bid, fill_ask, np.array([decision], dtype=np.int64), gaps,
                                    1 if event.side == "BUY" else -1)[0]
                    closed = int(datetime.fromisoformat(result["closed_at"]).timestamp() * SECOND)
                    busy[group] = closed
                    if result["status"] == "closed":
                        streak[side_key] = (count + 1 if result["exit_kind"] == "SL" else 0, closed)
                    rows.append(dict(day=day, timeframe_seconds=width, delay_ms=delay, setup=event.setup,
                                     side=event.side, formation=event.formation, zone_low=event.low,
                                     zone_high=event.high, invalidation=event.invalidation,
                                     **evidence[event], **result))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sir-trend", action="store_true", help="Require alignment with closed five-minute EMA9.")
    parser.add_argument("--spread-stress-ticks", type=int, choices=(0, 1), default=0,
                        help="Widen the executable quotes by this many ticks on each side.")
    args = parser.parse_args()
    feeds = archives(True)
    trades = [row for day, (path, _) in sorted(feeds.items()) for row in replay(
        day, path, sir_trend=args.sir_trend, spread_stress_ticks=args.spread_stress_ticks
    )]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="", encoding="utf-8") as f:
        fields = list(dict.fromkeys(k for t in trades for k in t))
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(trades)
    print(f"{len(feeds)} sessions, {min(feeds)} to {max(feeds)}")
    for width in WIDTHS:
        for setup in ("sir", "breaker_block"):
            for delay in DELAYS_MS:
                selected = [t for t in trades if (t["timeframe_seconds"], t["setup"], t["delay_ms"])
                            == (width, setup, delay)]
                outcomes = Counter(t["exit_kind"] or "unresolved" for t in selected)
                net = sum(t["net_usd"] or 0 for t in selected)
                holdout = sum(t["net_usd"] or 0 for t in selected if t["day"] >= "2026-12-01")
                print(width, setup, delay, dict(outcomes), round(net, 2), "December", round(holdout, 2))


if __name__ == "__main__":
    main()
