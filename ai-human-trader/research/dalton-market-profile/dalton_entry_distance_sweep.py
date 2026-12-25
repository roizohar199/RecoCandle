"""Repeat the two-source Dalton replay varying only permitted entry distance."""

import argparse
import csv
import json
from collections import Counter
from datetime import date

from backtest_dalton import replay, summarize
from dalton_new_days import DELAYS, ROOT, eligible_data, replay_tv


def read_result(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def sweep(data, events):
    summary = {}
    trades = []
    diagnostics = {}
    for distance in (2, 3, 4, 6):
        by_source = {}
        reasons = {}
        for day, (tape, area, meta) in data.items():
            candidates = [event for event in events if event["day"] == day]
            if any(not 0 < event["boundary"] - event["formation"] <= 60 for event in candidates):
                raise ValueError(f"TradingView confirmation exceeds 60 seconds on {day}")
            local_counts = {delay: Counter() for delay in (0, *DELAYS)}
            local = list(replay(date.fromisoformat(day), meta["expiry"], area, tape,
                                setup_only="dalton_rejection", diagnostics=local_counts,
                                distance_points=distance))
            reasons[day] = {"NinjaTrader":local_counts, "TradingView":{}}
            for delay in DELAYS:
                chart_counts = Counter()
                chart = list(replay_tv(day, tape, candidates, delay, chart_counts, distance_points=distance))
                reasons[day]["TradingView"][delay] = chart_counts
                for source, sample in (
                    ("NinjaTrader", [row for row in local if row["delay_ms"] == delay]),
                    ("TradingView", chart),
                ):
                    by_source.setdefault(source, {}).setdefault(delay, []).extend(sample)
                    trades.extend({"source": source, "distance_points": distance, **row} for row in sample)
        diagnostics[distance] = reasons
        summary[distance] = {source: {delay: summarize(sample) for delay, sample in samples.items()}
                             for source, samples in by_source.items()}

    for row in trades:
        direction = 1 if row["side"] == "BUY" else -1
        if ((row["target"] - row["entry"]) * direction != 7.5
                or (row["entry"] - row["stop"]) * direction != 7.5):
            raise ValueError("An exit bracket differs from 30/30")
    return summary, trades, diagnostics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--holdout", action="store_true")
    args = parser.parse_args()
    baseline = read_result("dalton-new-days-results.json")
    if args.holdout:
        research = read_result("dalton-distance-holdout-sessions.json")
        coverage = {day: record["previous"] for day, record in research.items()}
        contracts = {day: record["expiry"] for day, record in research.items()}
        used = set(read_result("dalton-matched-results.json")["profiles"]) | set(baseline["days"])
        if set(coverage) & used:
            raise ValueError("Holdout days overlap the earlier paired runs")
        data, excluded = eligible_data(coverage, contracts)
        events = read_result("dalton-distance-holdout-tv-events.json")
        if set(coverage) != set(data):
            raise ValueError(f"Holdout source failed validation: {excluded}")
        for day, (_, area, _) in data.items():
            if any(e["level_tick"] != (area.low if e["side"] == "BUY" else area.high)
                   for e in events if e["day"] == day):
                raise ValueError(f"TradingView profile input does not match on {day}")
        output = "dalton-distance-holdout"
    else:
        events = read_result("dalton-new-days-tv-events.json")
        data, excluded = eligible_data(read_result("dalton-new-days-tv-coverage.json"))
        if ({day: meta for day, (_, _, meta) in data.items()} != baseline["days"]
                or excluded != baseline["excluded"] or len(events) != baseline["tv_signal_count"]):
            raise ValueError("The original session coverage, native tape hashes, or signal count changed")
        output = "dalton-entry-distance"

    summary, trades, diagnostics = sweep(data, events)
    if not args.holdout:
        for source, delays in summary[2].items():
            for delay, metrics in delays.items():
                if metrics != baseline["scenarios"][source][str(delay)]["summary"]:
                    raise ValueError("The 2-point control differs from the previous run")
    result = {"days": {day: meta for day, (_, _, meta) in data.items()}, "excluded": excluded,
              "summary": summary, "diagnostics": diagnostics}
    (ROOT / f"{output}-results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    with (ROOT / f"{output}-trades.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        columns = list(dict.fromkeys(key for row in trades for key in row))
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(trades)
    print(json.dumps({"days": list(data), "summary": summary}, indent=2))


if __name__ == "__main__":
    main()
