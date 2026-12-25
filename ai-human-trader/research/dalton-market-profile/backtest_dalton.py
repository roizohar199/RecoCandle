"""Offline replay of the deployed Dalton rules on fixed-expiry NQ trades and BBO."""

import csv
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np

from profile_diagnostic import PROJECT, SECOND, archives
from aht.contracts import Candle, Tick, paper_contract
from aht.dalton_value import DaltonValue, value_area
from aht.lean import MAX_NQ_BREAKOUT_DISTANCE_POINTS, STOP_RETRY_SECONDS, STOP_RETRY_STREAK
from aht.market import Market
from aht.prior_high import _previous, _session
from aht.setup_breakouts import short_breakout_confirmations, short_reversal_confirmed

DELAYS = (0, 1000, 2800)
FEE = 3.10
SLIPPAGE = 1


def sources():
    feeds = {date.fromisoformat(day): (*paths, "2026-12") for day, paths in archives(True).items()}
    directory = PROJECT / "var/backtest-structure-setups/sir-new-sessions"
    extra = PROJECT / "research/nq-mnq-bot-edge/2026-12-17/formula26/additional_days"
    with (extra / "coverage.csv").open(encoding="utf-8-sig", newline="") as stream:
        old_paths = {r["day"]: extra / "tapes" / r["tape"] for r in csv.DictReader(stream) if r["group"] == "complete"}
    for row in json.loads((directory / "summary.json").read_text(encoding="utf-8"))["included"]:
        name = row["day"]
        path = directory / f"{name}.npz"
        if not path.exists():
            path = old_paths[name]
        day = date.fromisoformat(name)
        if day in feeds or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"Invalid archived day {day}")
        expiry = {"NQ 12-26": "2026-12", "NQ 03-27": "2027-03"}[row["contract"]]
        feeds[day] = (path, None, expiry)
    return feeds


def load(day, path, sizes):
    with np.load(path, allow_pickle=False) as tape:
        stamp, last, bid, ask = (tape[key] for key in ("stamp", "last", "bid", "ask"))
        if sizes is None:
            size = tape["size"]
        else:
            with np.load(sizes, allow_pickle=False) as volume:
                size = volume["volume"]
    if not (len(stamp) == len(last) == len(bid) == len(ask) == len(size)) or np.any(np.diff(stamp) < 0):
        raise ValueError(f"Unaligned tape: {day}")
    start, end = _session(day)
    left, right = stamp.searchsorted(np.array([start, end]) * SECOND)
    stamp, last, bid, ask, size = (a[left:right] for a in (stamp, last, bid, ask, size))
    if (len(np.unique(stamp // (15 * SECOND))) != (end - start) // 15
            or np.any(size <= 0) or np.any(bid <= 0) or np.any(ask < bid)):
        raise ValueError(f"Invalid or missing RTH ticks: {day}")
    return stamp, last, bid, ask, size


def outcomes(stamp, bid, ask, index, sign, gaps):
    entry = int((ask if sign == 1 else bid)[index]) + sign * SLIPPAGE
    executable = bid if sign == 1 else ask
    stop, target = entry - sign * 30, entry + sign * 30
    following = sign * (executable[index:] - entry)
    hits = np.flatnonzero((following <= -30) | (following >= 31))
    close = index + int(hits[0]) if len(hits) else len(stamp) - 1
    if np.any((gaps > index) & (gaps <= close)):
        return close, entry, None, "invalid_gap", None
    if not len(hits):
        exit_, kind = int(executable[close]) - sign * SLIPPAGE, "RTH_close"
    elif sign * (int(executable[close]) - target) >= 1:
        exit_, kind = target, "TP"
    else:
        exit_, kind = int(executable[close]) - sign * SLIPPAGE, "SL"
    return close, entry, exit_, kind, round((exit_ - entry) * sign * 5 - FEE, 2)


def entry_within_band(event, at, last, quote, distance_points=2):
    if distance_points == 2:
        return event.actionable(at, last, quote, .25)
    # StructureEntry already allows eight ticks on NQ. Adjust only the edges
    # so the age and invalidation checks continue to use the existing rule.
    expansion = distance_points - 2
    adjusted = replace(event, low=event.low - expansion, high=event.high + expansion)
    return adjusted.actionable(at, last, quote, .25)


def price_veto(event, at, last, quote, distance_points=2):
    if not 0 <= at - event.confirmed_at < 8:
        return "entry_expired"
    if not all(event.low - distance_points <= price <= event.high + distance_points for price in (last, quote)):
        return "outside_two_point_band" if distance_points == 2 else "outside_entry_band"
    return "price_at_or_beyond_invalidation"


def replay(day, expiry, area, tape, *, setup_only=None, diagnostics=None, distance_points=2, captures=None):
    stamp, last, bid, ask, size = tape
    market = Market(paper_contract("NQ", expiry))
    detector = DaltonValue(market, None)
    detector.area, detector.day, detector.hours = area, day, _session(day)
    start, end = detector.hours
    gaps = np.flatnonzero(np.diff(stamp) > 4 * SECOND) + 1
    bars = market.bars["15s"]
    seen = defaultdict(set)
    busy = defaultdict(lambda: -1)
    last_minute = defaultdict(lambda: -1)
    streaks = defaultdict(lambda: (0, -1))
    for boundary in range(start, end, 15):
        left, right = stamp.searchsorted(np.array([boundary, boundary + 15]) * SECOND)
        if left == right:
            bars.clear()
            detector.recent.clear()
            continue
        prices = last[left:right]
        initial = float(prices[0]) / 4
        bars.append(Candle(time=boundary, open=initial, high=initial, low=initial, close=initial, volume=1, vwap=initial))
        market.tick = Tick(timestamp=datetime.fromtimestamp(int(stamp[left])/SECOND, UTC),
                           last=initial, volume=int(size[left]))
        candidates = detector.candidates(market)
        if setup_only is not None:
            candidates = [event for event in candidates if event.setup == setup_only]
        if len({event.side for event in candidates}) > 1:
            candidates = []
        for event in candidates:
            if captures is not None and (
                    event.side == "BUY" or short_reversal_confirmed(
                        bars, stamp[left]/SECOND, .25, bars[0].time)):
                captures.append({"day":day.isoformat(),"side":event.side,"boundary":boundary,
                                 "formation":event.formation,"level_tick":round(event.low*4)})
            for delay in DELAYS:
                stats = diagnostics[delay] if diagnostics is not None else Counter()
                stats["candidate"] += 1
                when = int(stamp[left]) + delay * (SECOND // 1000)
                index = int(stamp.searchsorted(when))
                key = event.setup, event.side, event.formation
                if index >= len(stamp) or stamp[index] - when > 4 * SECOND:
                    stats["quote_unavailable"] += 1
                    continue
                if index <= busy[delay] or boundary // 60 <= last_minute[delay] or key in seen[delay]:
                    stats["overlap_or_duplicate"] += 1
                    continue
                sign = 1 if event.side == "BUY" else -1
                quote = int((ask if sign == 1 else bid)[index]) / 4
                traded = last[left:index + 1] / 4
                if not entry_within_band(event, stamp[index]/SECOND, last[index]/4, quote, distance_points):
                    if diagnostics is not None:
                        stats[price_veto(event, stamp[index]/SECOND, last[index]/4, quote, distance_points)] += 1
                    continue
                if np.any(sign * (traded - event.invalidation) <= 0):
                    stats["reversal_of_confirmation"] += 1
                    continue
                if event.setup == "dalton_rejection" and sign < 0 and not short_reversal_confirmed(
                        bars, stamp[left]/SECOND, .25, bars[0].time):
                    stats["short_confirmation"] += 1
                    continue
                confirmed = short_breakout_confirmations(list(bars), stamp[index]/SECOND, last[index]/4, .25).get(event.side)
                if event.setup == "dalton_acceptance" and (
                        confirmed is None or sign * (quote - confirmed.level) > MAX_NQ_BREAKOUT_DISTANCE_POINTS):
                    stats["breakout_confirmation"] += 1
                    continue
                count, prior_exit = streaks[delay, event.side]
                if count >= STOP_RETRY_STREAK and stamp[index] - prior_exit <= STOP_RETRY_SECONDS * SECOND and (
                        confirmed is None or confirmed.bar_closed_at * SECOND <= prior_exit):
                    stats["stop_retry"] += 1
                    continue
                seen[delay].add(key)
                close, entry, exit_, kind, net = outcomes(stamp, bid, ask, index, sign, gaps)
                busy[delay] = close
                last_minute[delay] = boundary // 60
                if kind != "invalid_gap":
                    streaks[delay, event.side] = (count + 1 if kind == "SL" else 0, stamp[close])
                stats["simulated_entry"] += 1
                yield dict(day=day.isoformat(), previous=area.day.isoformat(), expiry=expiry, setup=event.setup,
                           side=event.side, delay_ms=delay, signal_at=boundary,
                           fill_at=datetime.fromtimestamp(int(stamp[index])/SECOND, UTC).isoformat(),
                           entry=entry/4, stop=(entry-sign*30)/4, target=(entry+sign*30)/4,
                           exit=exit_/4 if exit_ is not None else None, exit_kind=kind, net_usd=net)
        bars[-1] = Candle(time=boundary, open=initial, high=float(prices.max())/4, low=float(prices.min())/4,
                          close=float(prices[-1])/4, volume=int(size[left:right].sum()), vwap=initial)
        counts = np.bincount(prices - prices.min(), weights=size[left:right])
        detector.recent[boundary] = Counter({int(prices.min()) + i: int(v) for i, v in enumerate(counts) if v})
        detector.recent.pop(boundary - 60, None)


def summarize(rows):
    closed = [r for r in rows if r["net_usd"] is not None]
    net = np.array([r["net_usd"] for r in closed])
    equity = np.r_[0, np.cumsum(net)]
    return dict(orders=len(rows), settled=len(closed), exits=dict(Counter(r["exit_kind"] for r in rows)),
                net_usd=round(float(net.sum()), 2), drawdown_usd=round(float(max(np.maximum.accumulate(equity)-equity)), 2),
                win_rate=round(float(np.mean(net > 0)), 4) if len(net) else None)


def main():
    feeds, areas, rows, days = sources(), {}, [], []
    for day, (tape_path, sizes, expiry) in sorted(feeds.items()):
        tape = load(day, tape_path, sizes)
        previous = areas.get((_previous(day), expiry))
        if previous is not None:
            rows.extend(replay(day, expiry, previous, tape))
            days.append(day.isoformat())
        last, size = tape[1], tape[4]
        lowest = int(last.min())
        histogram = Counter({lowest+i:int(v) for i,v in enumerate(np.bincount(last-lowest, weights=size)) if v})
        areas[day, expiry] = value_area(day, histogram)
    summary = {"archive_days": len(feeds), "eligible_days": days, "variants": {
        str(delay): {label: summarize([r for r in rows if r["delay_ms"] == delay and
                                      (label == "all" or r["setup"] == label)])
                     for label in ("all", "dalton_acceptance", "dalton_rejection")}
        for delay in DELAYS}}
    out = Path(__file__).parent
    (out / "dalton-backtest-summary.json").write_text(json.dumps(summary, indent=2)+"\n", encoding="utf-8")
    if rows:
        with (out / "dalton-backtest-trades.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
