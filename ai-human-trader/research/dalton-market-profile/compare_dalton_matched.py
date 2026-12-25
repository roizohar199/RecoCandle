"""Paired-date attribution for the Dalton rejection backtest. Research only."""

import json
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import numpy as np

from backtest_dalton import SECOND, load, outcomes, replay, sources, summarize
from aht.contracts import Candle, Tick, paper_contract
from aht.dalton_value import DaltonValue, ValueArea, value_area
from aht.market import Market
from aht.prior_high import NY, _previous, _session

ROOT = Path(__file__).resolve().parent


def local_value_day(day, tape):
    _, last, _, _, size = tape
    lowest = int(last.min())
    counts = np.bincount(last - lowest, weights=size)
    return value_area(day, Counter({lowest + i: int(v) for i, v in enumerate(counts) if v}))


def matching_profiles(records):
    feeds = sources()
    matches = {}
    for row in records:
        day, previous = (date.fromisoformat(row[key]) for key in ("day", "previous"))
        if day not in feeds or previous not in feeds or previous != _previous(day):
            continue
        current, prior = feeds[day], feeds[previous]
        if current[2] != prior[2]:
            continue
        value = local_value_day(previous, load(previous, *prior[:2]))
        matches[row["day"]] = {
            **row, "expiry": current[2],
            "nt_low_tick": value.low, "nt_high_tick": value.high, "nt_poc_tick": value.poc,
        }
    return matches


def tv_reprice(day, tape, trades):
    stamp, _, bid, ask, _ = tape
    gaps = np.flatnonzero(np.diff(stamp) > 4 * SECOND) + 1
    busy = -1
    for trade in trades:
        index = int(stamp.searchsorted(trade["entry"]["t"] * SECOND))
        sign = 1 if trade["entry"]["type"] == "le" else -1
        status = None
        if index == len(stamp) or int(stamp[index]) - trade["entry"]["t"] * SECOND > 4 * SECOND:
            status = "missing_quote"
        elif index <= busy:
            status = "blocked_overlap"
        if status is not None:
            yield {"day":day, "side":"BUY" if sign == 1 else "SELL", "exit_kind":status, "net_usd":None}
            continue
        busy, entry, exit_, kind, net = outcomes(stamp, bid, ask, index, sign, gaps)
        yield {
            "day":day, "side":"BUY" if sign == 1 else "SELL",
            "tv_fill_at":trade["entry"]["t"],
            "tv_price":trade["entry"]["price"], "tv_exit":trade["exit"]["comment"],
            "nt_price":entry / 4, "nt_exit_price":exit_ / 4 if exit_ is not None else None,
            "difference_ticks": sign * (entry - trade["entry"]["price"] * 4),
            "exit_kind":kind, "net_usd":net,
        }


def check_tv_signal(day, tape, trade, evidence, profile):
    stamp, last, bid, ask, size = tape
    fields = trade["entry"].get("comment", "").split("|")
    boundary = int(fields[0]) // 1000 if len(fields) == 3 else trade["entry"]["t"]
    signal_index = int(stamp.searchsorted(boundary * SECOND))
    if signal_index == len(stamp):
        return "missing_quote"
    market = Market(paper_contract("NQ", evidence["expiry"]))
    detector = DaltonValue(market, None)
    prior = date.fromisoformat(evidence["previous"])
    prefix = "nt" if profile == "native" else "tv"
    low, high = (evidence[f"{prefix}_{level}_tick"] for level in ("low", "high"))
    detector.area = ValueArea(prior, low, low, high)
    detector.day, detector.hours = day, _session(day)
    for bar_at in range(boundary - 75, boundary, 15):
        start, end = stamp.searchsorted(np.array([bar_at, bar_at + 15]) * SECOND)
        if start == end:
            continue
        prices = last[start:end]
        market.bars["15s"].append(Candle(
            time=bar_at, open=float(prices[0])/4, close=float(prices[-1])/4, high=float(prices.max())/4,
            low=float(prices.min())/4, vwap=float(prices[-1])/4, volume=int(size[start:end].sum())))
        if bar_at >= boundary - 60:
            detector.recent[bar_at] = Counter({int(row):1 for row in set(prices)})
    price = float(last[signal_index]) / 4
    moment = datetime.fromtimestamp(int(stamp[signal_index]) / SECOND, NY)
    market.tick = Tick(timestamp=moment, last=price, volume=1)
    market.bars["15s"].append(Candle(
        time=boundary, open=price, close=price, high=price, low=price, vwap=price, volume=1))
    side = "BUY" if trade["entry"]["type"] == "le" else "SELL"
    quote = float((ask if side == "BUY" else bid)[signal_index]) / 4
    candidate = next((c for c in detector.candidates(market)
                      if c.setup == "dalton_rejection" and c.side == side), None)
    if candidate is None:
        return "no_local_rejection_at_boundary"
    if not candidate.actionable(moment.timestamp(), price, quote, .25):
        return "executable_quote_outside_entry_band"
    return "local_rejection_and_price_valid"


def run(records, tv_results):
    matches = matching_profiles(records)
    feeds = sources()
    reports = {"profiles":matches, "tv":tv_results}
    local = {profile:[] for profile in ("native", "tv_levels")}
    repriced = {profile:[] for profile in tv_results}
    checks = {profile:[] for profile in tv_results}
    for key, evidence in matches.items():
        day, prior = date.fromisoformat(key), date.fromisoformat(evidence["previous"])
        expiry, tape = evidence["expiry"], load(day, *feeds[day][:2])
        for profile, report in local.items():
            prefix = "nt" if profile == "native" else "tv"
            low, high = (evidence[f"{prefix}_{level}_tick"] for level in ("low", "high"))
            poc = evidence["nt_poc_tick"] if profile == "native" else low
            report.extend(replay(day, expiry, ValueArea(prior, low, poc, high), tape, setup_only="dalton_rejection"))
        for profile, result in tv_results.items():
            entries = [t for t in result["trades"] if datetime.fromtimestamp(t["entry"]["t"], NY).date() == day]
            repriced[profile].extend(tv_reprice(key, tape, entries))
            for trade in entries:
                checks[profile].append({"day":key, "at":trade["entry"]["t"],
                                       "native":check_tv_signal(day, tape, trade, evidence, "native"),
                                       "shared":check_tv_signal(day, tape, trade, evidence, "shared")})
    for profile, report in local.items():
        reports[f"nt_{profile}"] = {}
        for delay in (0, 1000, 2800):
            sample = [row for row in report if row["delay_ms"] == delay]
            reports[f"nt_{profile}"][str(delay)] = {"summary":summarize(sample), "trades":sample}
    reports["tv_orders_at_nt_quotes"] = {
        profile:{"summary":summarize(trades),"trades":trades} for profile, trades in repriced.items()
    }
    reports["local_signal_checks"] = checks
    return reports


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles-only", action="store_true")
    args = parser.parse_args()
    records = json.loads((ROOT/"dalton-match-tv-profiles.json").read_text(encoding="utf-8"))
    if args.profiles_only:
        print(json.dumps(matching_profiles(records)))
        return
    tv_results = json.loads((ROOT/"dalton-match-tv-trades.json").read_text(encoding="utf-8"))
    reports = run(records, tv_results)
    (ROOT/"dalton-matched-results.json").write_text(json.dumps(reports, indent=2)+"\n", encoding="utf-8")
    for name, value in reports.items():
        if name.startswith("nt_"):
            print(name, {delay: subset["summary"] for delay, subset in value.items()})
    print("paired", len(reports["profiles"]))
    print("TV signals repriced", {p:r["summary"] for p,r in reports["tv_orders_at_nt_quotes"].items()})


if __name__ == "__main__":
    main()
