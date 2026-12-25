"""Compare immediate Dalton rejection with a confirmed retest, offline."""

import csv
import json
from collections import Counter
from datetime import UTC, date, datetime

import numpy as np

from backtest_dalton import SECOND, replay, summarize
from dalton_entry_distance_sweep import read_result
from dalton_new_days import DELAYS, ROOT, eligible_data, replay_tv

WAIT_SECONDS = 60
TOUCH_TICKS = 1
RETURN_TICKS = 2


def retest_candidates(tape, candidates, stats):
    stamp, last, _, _, _ = tape
    signals = []
    for candidate in candidates:
        stats["starting_rejections"] += 1
        boundary = candidate["boundary"] * SECOND
        start, end = stamp.searchsorted([boundary, boundary + WAIT_SECONDS * SECOND], side="left")
        if start == end or stamp[start] - boundary >= 8 * SECOND:
            stats["initial_quote_unavailable"] += 1
            continue
        sign = 1 if candidate["side"] == "BUY" else -1
        price_from_level = sign * (last[start:end] - candidate["level_tick"])
        # No retest survives an outside print, or a gap too long to verify the path.
        outside = np.flatnonzero(price_from_level < 0)
        gaps = np.flatnonzero(np.diff(stamp[start:end]) > 4 * SECOND) + 1
        limits = [(len(price_from_level), "no_confirmed_retest")]
        if len(outside):
            limits.append((int(outside[0]), "crossed_back_outside"))
        if len(gaps):
            limits.append((int(gaps[0]), "feed_gap"))
        usable, failure = min(limits, key=lambda item: item[0])
        interior = np.flatnonzero(price_from_level[:usable] >= RETURN_TICKS)
        if not len(interior):
            stats[failure] += 1
            continue
        after_departure = int(interior[0]) + 1
        touches = np.flatnonzero(price_from_level[after_departure:usable] <= TOUCH_TICKS)
        if not len(touches):
            stats[failure] += 1
            continue
        touch = after_departure + int(touches[0])
        after_touch = touch + 1
        returns = np.flatnonzero(price_from_level[after_touch:usable] >= RETURN_TICKS)
        if not len(returns):
            stats[failure] += 1
            continue
        confirmed = start + after_touch + int(returns[0])
        stats["confirmed_retest"] += 1
        signals.append({**candidate, "boundary":int(stamp[confirmed] // SECOND),
                        "confirmation_index":int(confirmed),
                        "rejection_at":datetime.fromtimestamp(boundary / SECOND, UTC).isoformat(),
                        "retest_at":datetime.fromtimestamp(int(stamp[start + touch]) / SECOND, UTC).isoformat()})
    return signals


def main():
    baseline = read_result("dalton-entry-distance-results.json")
    holdout = read_result("dalton-distance-holdout-results.json")
    manifest = read_result("dalton-distance-holdout-sessions.json")
    newer = read_result("dalton-new-days-results.json")
    coverage = {key: meta["previous"] for key, meta in {**newer["days"], **manifest}.items()}
    expiry = {key: meta["expiry"] for key, meta in {**newer["days"], **manifest}.items()}
    data, excluded = eligible_data(coverage, expiry)
    expected = {**newer["days"], **holdout["days"]}
    if excluded or {key: meta for key, (_, _, meta) in data.items()} != expected:
        raise ValueError(f"Verified source coverage or data fingerprints changed: {excluded}")
    chart = read_result("dalton-new-days-tv-events.json") + read_result("dalton-distance-holdout-tv-events.json")
    analyses = {}
    trades = []
    for key, (tape, area, meta) in data.items():
        cohort = "extension" if key in manifest else "prior_pair"
        native = []
        native_immediate = list(replay(date.fromisoformat(key), meta["expiry"], area, tape,
                                       setup_only="dalton_rejection", captures=native))
        analyses[key] = {"cohort":cohort, "source":{}}
        for source, events in (("NinjaTrader",native),("TradingView",[e for e in chart if e["day"] == key])):
            waiting = Counter()
            retests = retest_candidates(tape,events,waiting)
            analyses[key]["source"][source] = {"wait":dict(waiting),"delays":{}}
            for delay in DELAYS:
                immediate_stats, retest_stats = Counter(), Counter()
                if source == "NinjaTrader":
                    immediate = [r for r in native_immediate if r["delay_ms"] == delay]
                else:
                    immediate = list(replay_tv(key,tape,events,delay,immediate_stats))
                waited = list(replay_tv(key,tape,retests,delay,retest_stats))
                analyses[key]["source"][source]["delays"][delay] = {"immediate":summarize(immediate),
                                                                     "retest":summarize(waited),
                                                                     "retest_entry_checks":dict(retest_stats)}
                for variant, entries in (("immediate",immediate),("retest",waited)):
                    trades.extend({"variant":variant,"source":source,"cohort":cohort,**r} for r in entries)
    summaries = {}
    for cohort in ("all","prior_pair","extension"):
        summaries[cohort] = {}
        for source in ("NinjaTrader","TradingView"):
            summaries[cohort][source] = {}
            for delay in DELAYS:
                candidates = [r for r in trades if r["source"]==source and r["delay_ms"]==delay
                              and (cohort == "all" or r["cohort"]==cohort)]
                summaries[cohort][source][delay] = {
                    variant:summarize([row for row in candidates if row["variant"]==variant])
                    for variant in ("immediate","retest")
                }
                if cohort != "all":
                    original = baseline if cohort == "prior_pair" else holdout
                    if summaries[cohort][source][delay]["immediate"] != original["summary"]["2"][source][str(delay)]:
                        raise ValueError("Immediate replay differs from the original two-point control")
    result = {"days":analyses,"summary":summaries,"wait_seconds":WAIT_SECONDS,
              "touch_ticks":TOUCH_TICKS,"return_ticks":RETURN_TICKS}
    (ROOT/"dalton-retest-results.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    with (ROOT/"dalton-retest-trades.csv").open("w",newline="",encoding="utf-8-sig") as stream:
        fields = list(dict.fromkeys(name for row in trades for name in row))
        writer = csv.DictWriter(stream,fieldnames=fields)
        writer.writeheader()
        writer.writerows(trades)
    print(json.dumps({"summary":summaries,"by_day":analyses},indent=2))


if __name__ == "__main__":
    main()
