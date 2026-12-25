"""Test early, causal tick rejection versus the two-closed-candle rule."""

import csv
import json
from collections import Counter, deque
from datetime import date, datetime, UTC

import numpy as np

from backtest_dalton import SECOND, entry_within_band, replay, summarize
from dalton_entry_distance_sweep import read_result
from dalton_new_days import DELAYS, ROOT, eligible_data, replay_tv
from aht.prior_high import _session
from aht.structure_setups import StructureEntry


def native_preconditions(day, tape, area):
    """At the first close, use only completed candles and the prior profile."""
    stamp, last, _, _, _ = tape
    start, end = _session(date.fromisoformat(day))
    bars = deque(maxlen=4)
    for open_at in range(start, end-15, 15):
        left, right = stamp.searchsorted(np.array([open_at, open_at+15]) * SECOND)
        if left == right:
            bars.clear()
            continue
        prices = last[left:right]
        first = int(prices[-1])
        bars.append((open_at, int(prices.min()), int(prices.max()), first))
        completed = list(bars)
        if not area.low <= first <= area.high or len(completed) < 2:
            continue
        for sign, level in ((1, area.low), (-1, area.high)):
            if (first-level)*sign < 1:
                continue
            excursion = next((bar for bar in reversed(completed[-3:-1]) if
                              (bar[1] <= level-1 if sign == 1 else bar[2] >= level+1)), None)
            if excursion is None:
                continue
            earlier = [bar for bar in completed[:-1] if bar[0] <= excursion[0]]
            if any((left_bar[3]-level)*sign <= -1 and (right_bar[3]-level)*sign <= -1
                   for left_bar, right_bar in zip(earlier, earlier[1:])):
                continue
            yield {"day":day, "side":"BUY" if sign == 1 else "SELL", "boundary":open_at+15,
                   "formation":excursion[0], "level_tick":level}


def early_events(tape, precursors, stats):
    stamp, last, bid, ask, _ = tape
    events = []
    for raw in precursors:
        stats["first_bar_precursors"] += 1
        start = raw["boundary"]
        end = start + 15
        if not 0 < end-raw["formation"] <= 60:
            raise ValueError("The second bar would close beyond the 60-second rejection window")
        left, right = stamp.searchsorted(np.array([start,end])*SECOND)
        if right-left < 2 or stamp[left]-start*SECOND > 4*SECOND:
            stats["insufficient_ticks"] += 1
            continue
        side, level_tick = raw["side"], raw["level_tick"]
        sign = 1 if side == "BUY" else -1
        low_start, low_end = stamp.searchsorted(np.array([start-15,start])*SECOND)
        if sign == -1 and low_start == low_end:
            stats["prior_short_bar_missing"] += 1
            continue
        first_bar_low = int(last[low_start:low_end].min()) if sign == -1 else None
        level = level_tick / 4
        event = StructureEntry("dalton_rejection",side,raw["formation"],start,level,level,level)
        qualified_at = None
        for i in range(int(left),int(right)):
            if i > left and stamp[i]-stamp[i-1] > 4*SECOND:
                stats["gap_before_confirmation"] += 1
                break
            if sign*(int(last[i])-level_tick) < 0:
                stats["back_outside_before_confirmation"] += 1
                break
            book = float((ask if sign == 1 else bid)[i])/4
            inside = sign*(int(last[i])-level_tick) >= 1
            short_cleared = first_bar_low is None or int(last[i]) <= first_bar_low-1
            # This event is deliberately aged from the current observation:
            # the first closed 15s bar only starts the 15s detection window.
            if inside and short_cleared and entry_within_band(
                    event, start, last[i]/4, book):
                if qualified_at is not None and stamp[i] > qualified_at:
                    stats["early_confirmed"] += 1
                    events.append({**raw, "boundary":int(stamp[i]//SECOND), "confirmation_index":i,
                                   "first_candle_closed_at":start, "must_fill_before":end})
                    break
                qualified_at = stamp[i]
            else:
                qualified_at = None
        else:
            stats["no_in_band_tick_confirmation"] += 1
    return events


def main():
    prior = read_result("dalton-new-days-results.json")
    extension = read_result("dalton-distance-holdout-results.json")
    expected = {**prior["days"], **extension["days"]}
    coverage = {day:m["previous"] for day,m in expected.items()}
    expiry = {day:m["expiry"] for day,m in expected.items()}
    data, excluded = eligible_data(coverage,expiry)
    if excluded or {d:m for d,(_,_,m) in data.items()} != expected:
        raise ValueError(f"Original fingerprints or session coverage changed: {excluded}")
    chart_early = read_result("dalton-early-first-bar-tv.json")
    chart_closed = read_result("dalton-new-days-tv-events.json") + read_result("dalton-distance-holdout-tv-events.json")
    notes, rows, signals = {}, [], []
    for day,(tape,area,meta) in data.items():
        cohort = "extension" if day in extension["days"] else "prior_pair"
        native_baseline = list(replay(date.fromisoformat(day),meta["expiry"],area,tape,setup_only="dalton_rejection"))
        notes[day] = {}
        sources = {"NinjaTrader":list(native_preconditions(day,tape,area)),
                   "TradingView":[s for s in chart_early if s["day"]==day]}
        for source, precursors in sources.items():
            if any(s["level_tick"] != (area.low if s["side"]=="BUY" else area.high) for s in precursors):
                raise ValueError(f"Unexpected value boundary on {day}")
            gate = Counter()
            candidates = early_events(tape,precursors,gate)
            notes[day][source] = {"confirmation":dict(gate),"execution":{}}
            for candidate in candidates:
                i = candidate["confirmation_index"]
                observed = int(tape[0][i])
                signals.append({"day":day,"source":source,"side":candidate["side"],
                                "confirmed_at_utc":datetime.fromtimestamp(observed/SECOND,UTC).isoformat(),
                                "second_close_utc":datetime.fromtimestamp(candidate["must_fill_before"],UTC).isoformat(),
                                "lead_seconds":round(candidate["must_fill_before"]-observed/SECOND,4)})
            for delay in DELAYS:
                stats = Counter()
                early = list(replay_tv(day,tape,candidates,delay,stats))
                if source == "NinjaTrader":
                    closed = [r for r in native_baseline if r["delay_ms"]==delay]
                else:
                    selected = [s for s in chart_closed if s["day"]==day]
                    closed = list(replay_tv(day,tape,selected,delay,Counter()))
                notes[day][source]["execution"][delay] = dict(stats)
                for variant, settled in (("closed",closed),("early",early)):
                    for trade in settled:
                        if variant=="early" and datetime.fromisoformat(trade["fill_at"])>=datetime.fromtimestamp(trade["second_candle_due_at"],UTC):
                            raise ValueError("Early arm filled at or after the second close")
                        rows.append({"variant":variant,"source":source,"cohort":cohort,**trade})
    results = {}
    for cohort in ("all","prior_pair","extension"):
        results[cohort] = {}
        for source in ("NinjaTrader","TradingView"):
            results[cohort][source] = {}
            for delay in DELAYS:
                selected = [r for r in rows if r["source"]==source and r["delay_ms"]==delay and
                            (cohort=="all" or cohort==r["cohort"])]
                results[cohort][source][delay] = {
                    variant:summarize([r for r in selected if r["variant"]==variant])
                    for variant in ("closed","early")}
    expect = read_result("dalton-retest-results.json")["summary"]
    for cohort,result in results.items():
        for source,delays in result.items():
            for delay,arm in delays.items():
                if arm["closed"]!=expect[cohort][source][str(delay)]["immediate"]:
                    raise ValueError("Original two-candle control did not reproduce")
    result = {"summary":results,"diagnostics":notes,"early_confirmations":signals}
    (ROOT/"dalton-early-tick-results.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    with (ROOT/"dalton-early-tick-trades.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer = csv.DictWriter(stream,fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps({"all":results["all"],"cohorts":{c:list(d for d in data if (d in extension["days"])==(c=="extension")) for c in ("prior_pair","extension")}},indent=2))


if __name__=="__main__":
    main()
