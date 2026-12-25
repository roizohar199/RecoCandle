"""Reconstruct price-only candidates separately from recorded model decisions."""

import argparse
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np

from aht import formula26
from aht.contracts import Candle, Tick, paper_contract
from aht.dalton_value import DaltonValue, value_area
from aht.formula26_ticks import TickWindow
from aht.market import Market
from aht.prior_high import PriorHighDetector, _previous, _session
from aht.structure_setups import candidates

from replay import GAP, SECOND, Tape, compare, dump, read_tapes, report, write_csv


def bar(ticks, start, left, right):
    prices = ticks["last"][left:right]
    opening = int(prices[0]) / 4
    return Candle(time=start, open=opening, high=int(prices.max()) / 4, low=int(prices.min()) / 4,
                  close=int(prices[-1]) / 4, volume=int(ticks["size"][left:right].sum()), vwap=opening)


def histogram(ticks, left, right):
    prices = ticks["last"][left:right]
    floor = int(prices.min())
    counts = np.bincount(prices - floor, weights=ticks["size"][left:right])
    return Counter({floor + int(i): int(counts[i]) for i in np.flatnonzero(counts)})


def prior_inputs(tape, ticks, day):
    start, end = _session(day)
    edges = np.arange(start, end + 1, 15, dtype=np.int64)
    marks = tape.t.searchsorted(edges * SECOND)
    if not np.all(np.diff(marks) > 0):
        return None, []
    area = value_area(day, histogram(ticks, marks[0], marks[-1]))
    minutes = [bar(ticks, at, left, right)
               for at, left, right in zip(edges[:-1:4], marks[:-1:4], marks[4::4], strict=True)]
    return area, minutes


def formula_trigger(tape, previous, items, boundary):
    eligible = [item for item in items if formula26.rejection(item, previous, boundary)]
    if not eligible:
        return None
    start, end = tape.t.searchsorted(np.array([boundary - 34, boundary + formula26.MAX_AGE]) * SECOND)
    window = TickWindow()
    for i in range(int(start), int(end)):
        stamp = int(tape.t[i])
        if i > start and stamp - tape.t[i - 1] > GAP:
            window.reset()
        now, price, bid = stamp / SECOND, int(tape.last[i]) / 4, int(tape.bid[i]) / 4
        window.append(now, price, bid)
        if stamp < boundary * SECOND:
            continue
        for item in sorted(eligible, key=lambda entry: abs(entry.level - price)):
            if window.trigger(item.level, boundary, now, price, bid):
                return stamp, item
    return None


def scan(tape, ticks, day, diagnostics):
    start, end = _session(day)
    contract = paper_contract("NQ", "2027-03")
    market = Market(contract)
    prior = PriorHighDetector(contract)
    dalton = DaltonValue(market, None)
    previous_day = _previous(day)
    dalton.area, previous_minutes = prior_inputs(tape, ticks, previous_day)
    dalton.day, dalton.hours = day, (start, end)
    if previous_minutes:
        market.bars["1m"].extend(previous_minutes)
        market.coverage_started_at = datetime.fromtimestamp(previous_minutes[0].time, UTC)
    diagnostics[day.isoformat()] = {"prior_profile": dalton.area is not None, "prior_high": "no_observation"}
    closed = {15: [], 60: [], 900: []}
    seen = set()
    levels = []
    for boundary in range(start - 479 * 60 // 15 * 15, end, 15):
        right = int(tape.t.searchsorted(boundary * SECOND))
        for width, bars in closed.items():
            if boundary % width:
                continue
            left = int(tape.t.searchsorted((boundary - width) * SECOND))
            if left == right:
                bars.clear()
                continue
            bars.append(bar(ticks, boundary - width, left, right))
            del bars[:-(480 if width == 60 else 26)]
        if boundary < start or not closed[15] or closed[15][-1].time != boundary - 15:
            continue
        if right >= len(ticks) or tape.t[right] - boundary * SECOND > GAP:
            continue
        stamp = int(tape.t[right])
        at = datetime.fromtimestamp(stamp / SECOND, UTC)
        price, bid, ask = (int(series[right]) / 4 for series in (tape.last, tape.bid, tape.ask))
        current = Candle(time=boundary, open=price, high=price, low=price, close=price,
                         volume=int(ticks["size"][right]), vwap=price)
        market.tick = Tick(timestamp=at, last=price, bid=bid, ask=ask, volume=current.volume)
        market.bars["15s"].clear()
        market.bars["15s"].extend([*closed[15], current])
        from_this_day = [b for b in closed[60] if b.time >= start]
        if boundary % 60 == 0:
            market.bars["1m"].clear()
            market.bars["1m"].extend([*previous_minutes, *from_this_day])
            prior.update(market)
            diagnostics[day.isoformat()]["prior_high"] = prior.status
            event = prior.candidate(at)
            if event and "prior_high_short" not in seen:
                seen.add("prior_high_short")
                yield stamp, "prior_high_short", "SELL"
        previous = closed[15][-1]
        left = int(tape.t.searchsorted(previous.time * SECOND))
        dalton.recent[previous.time] = histogram(ticks, left, right)
        dalton.recent.pop(boundary - 75, None)
        events = candidates(closed[60][-26:], previous, 60, .25)
        events = [e for e in events if e.setup == "sir"]
        events.extend(e for e in candidates(closed[900], previous, 900, .25) if e.setup == "breaker_block")
        events.extend(dalton.candidates(market))
        for event in events:
            key = event.setup, event.side, event.formation
            if key not in seen and event.actionable(stamp / SECOND, price, ask if event.side == "BUY" else bid, .25):
                seen.add(key)
                yield stamp, event.setup, event.side
        if boundary == start or boundary % formula26.PERIOD == 0:
            levels = formula26.levels([b.model_dump() for b in closed[60]], boundary)
        if len(closed[15]) >= 2:
            active = [item for item in levels if (item.kind, item.impulse_at) not in seen]
            result = formula_trigger(tape, [b.model_dump() for b in closed[15][-2:]], active, boundary)
            if result:
                trigger, item = result
                seen.add((item.kind, item.impulse_at))
                yield trigger, "formula26", "SELL"


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("frozen_run", type=Path)
    args = cli.parse_args()
    directory = args.frozen_run
    config = json.loads((directory / "run_config.json").read_text(encoding="utf-8"))
    ticks = read_tapes(directory / "ncd", config["ncd_sha256"])
    tape = Tape(ticks)
    rows, diagnostics = [], {}
    for day in config["days"]:
        for stamp, setup, side in scan(tape, ticks, date.fromisoformat(day), diagnostics):
            rows.append({"id": f"{setup}-{side}-{stamp}", "day": day,
                         "at": datetime.fromtimestamp(stamp / SECOND, UTC).isoformat(),
                         "setup": setup, "side": side, "cohort": "reconstructed"})
    rows.sort(key=lambda row: row["at"])
    trials = [trial for row in rows for trial in compare(tape, row)]
    dump(directory / "technical_coverage.json", {
        "days": diagnostics, "candidates": dict(Counter(row["setup"] for row in rows)),
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    })
    write_csv(directory / "technical_trades.csv", trials)
    write_csv(directory / "technical_summary.csv", report(trials))


if __name__ == "__main__":
    main()
