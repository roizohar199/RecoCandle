"""Compare new-day Dalton signals with identical NQ tick execution in both arms."""

import argparse
import hashlib
import importlib.util
import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from backtest_dalton import PROJECT, SECOND, entry_within_band, outcomes, price_veto, replay, summarize
from aht.contracts import Candle
from aht.dalton_value import ValueArea, value_area
from aht.lean import STOP_RETRY_SECONDS, STOP_RETRY_STREAK
from aht.prior_high import _previous, _session
from aht.setup_breakouts import short_breakout_confirmations
from aht.structure_setups import StructureEntry

ROOT = Path(__file__).resolve().parent
DECODER = PROJECT / "research/nq-mnq-bot-edge/2026-12-14/short-15s-additional/source/decode_nt.py"
LOCAL = ZoneInfo("Asia/Jerusalem")
DAYS = {"2026-12-07":"2026-12", "2026-12-08":"2026-12", "2026-12-09":"2026-12",
        "2026-12-18":"2027-03"}
DELAYS = (1000, 2800)
FIELDS = ["stamp", "last", "size", "bid", "ask"]


def decoder():
    spec = importlib.util.spec_from_file_location("dalton_nt_reader", DECODER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.decode


def read_tape(day, expiry, decode):
    start, end = _session(day)
    folder = Path.home() / "Documents/NinjaTrader 8/db/tick" / ("NQ 12-26" if expiry == "2026-12" else "NQ 03-27")
    start_hour = datetime.fromtimestamp(start, LOCAL).replace(minute=0, second=0)
    last_hour = datetime.fromtimestamp(end, LOCAL).replace(minute=0, second=0) + timedelta(hours=1)
    parts, hashes = [], {}
    while start_hour < last_hour:
        start_hour += timedelta(hours=1)
        name = f"{start_hour:%Y%m%d%H00}.Last.ncd"
        path = folder / name
        if not path.exists() or path.stat().st_size <= 28:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        data = np.fromiter(decode(path), dtype=[(field, "i8") for field in FIELDS])
        if digest != hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError(f"Source file changed: {name}")
        parts.append(data[(data["stamp"] >= start*SECOND) & (data["stamp"] < end*SECOND)])
        hashes[name] = digest
    if not parts:
        raise ValueError("No tick files")
    data = np.concatenate(parts)
    stamp, last, size, bid, ask = (data[field].copy() for field in FIELDS)
    expected = (end-start)//15
    observed = len(np.unique(stamp//(15*SECOND)))
    if observed != expected:
        raise ValueError(f"RTH tick coverage {observed}/{expected}")
    if (np.any(np.diff(stamp)<0) or np.any(size<=0) or np.any(last<=0)
            or np.any(bid<=0) or np.any(ask<bid)):
        raise ValueError("Invalid trade or quote data")
    max_gap = float(np.diff(stamp).max()/SECOND)
    if max_gap > 15 or stamp[0]-start*SECOND > 2*SECOND or end*SECOND-stamp[-1] > 2*SECOND:
        raise ValueError(f"Incomplete boundaries or gap ({max_gap:.3f}s)")
    return (stamp, last, bid, ask, size), {"trades":len(stamp), "bars":observed, "max_gap_s":max_gap, "sha256":hashes}


def eligible_data(tv_coverage, days=None):
    out, exclusions = {}, {}
    decode = decoder()
    for key, expiry in (DAYS if days is None else days).items():
        day = date.fromisoformat(key)
        prior = _previous(day)
        if tv_coverage.get(key) != prior.isoformat():
            exclusions[key] = "Missing complete TradingView prior RTH profile or signal-date bars"
            continue
        try:
            tape, current_meta = read_tape(day, expiry, decode)
            previous_tape, previous_meta = read_tape(prior, expiry, decode)
        except ValueError as error:
            exclusions[key] = str(error)
            continue
        _, last, _, _, size = previous_tape
        base = int(last.min())
        counts = np.bincount(last-base, weights=size)
        area = value_area(prior, Counter({base+i:int(v) for i,v in enumerate(counts) if v}))
        meta = {"previous":prior.isoformat(),"expiry":expiry,"low_tick":area.low,"high_tick":area.high,
                "poc_tick":area.poc,"current_tape":current_meta,"prior_tape":previous_meta}
        out[key] = (tape, area, meta)
    return out, exclusions


def close_bars(tape, boundary, current_price):
    stamp, last, _, _, size = tape
    bars = []
    for at in range(boundary-90, boundary, 15):
        i,j = stamp.searchsorted(np.array([at,at+15])*SECOND)
        if i != j:
            prices = last[i:j]/4
            bars.append(Candle(time=at, open=float(prices[0]),high=float(prices.max()),
                               low=float(prices.min()),close=float(prices[-1]),
                               volume=int(size[i:j].sum()),vwap=float(prices[-1])))
    bars.append(Candle(time=boundary,open=current_price,high=current_price,
                       low=current_price,close=current_price,volume=1,vwap=current_price))
    return bars


def replay_tv(key, tape, signals, delay, stats, *, distance_points=2):
    stamp,last,bid,ask,_ = tape
    gaps = np.flatnonzero(np.diff(stamp)>4*SECOND)+1
    previous_fill_minute = -1
    busy = -1
    seen = set()
    streak = {"BUY":(0,-1),"SELL":(0,-1)}
    for s in sorted(signals,key=lambda e:e["boundary"]):
        stats["candidate"] += 1
        side, at, level = s["side"],s["boundary"],s["level_tick"]/4
        source_index = s.get("confirmation_index")
        if source_index is None:
            source_index = int(stamp.searchsorted(at*SECOND))
        if source_index == len(stamp):
            stats["quote_unavailable"] += 1
            continue
        target = int(stamp[source_index])+delay*(SECOND//1000)
        index = int(stamp.searchsorted(target))
        if index == len(stamp) or stamp[index]-target>4*SECOND:
            stats["quote_unavailable"] += 1
            continue
        if "must_fill_before" in s and stamp[index] >= s["must_fill_before"]*SECOND:
            stats["second_candle_closed_before_fill"] += 1
            continue
        if index<=busy or stamp[source_index]//(60*SECOND)<=previous_fill_minute:
            stats["overlap_or_duplicate"] += 1
            continue
        event = StructureEntry("dalton_rejection",side,s["formation"],int(stamp[source_index]//SECOND)
                               if "confirmation_index" in s else at,level,level,level)
        identity = side,event.formation
        if identity in seen:
            stats["overlap_or_duplicate"] += 1
            continue
        sign = 1 if side=="BUY" else -1
        quote=float((ask if sign==1 else bid)[index])/4
        if not entry_within_band(event,stamp[index]/SECOND,last[index]/4,quote,distance_points):
            stats[price_veto(event,stamp[index]/SECOND,last[index]/4,quote,distance_points)] += 1
            continue
        if np.any(sign*(last[source_index:index+1]/4-level)<=0):
            stats["reversal_of_confirmation"] += 1
            continue
        count, old_exit = streak[side]
        if count>=STOP_RETRY_STREAK and stamp[index]-old_exit<=STOP_RETRY_SECONDS*SECOND:
            boundary = int(stamp[source_index]//(15*SECOND))*15 if "confirmation_index" in s else at
            bars=close_bars(tape,boundary,float(last[source_index])/4)
            confirmation=short_breakout_confirmations(bars,stamp[index]/SECOND,last[index]/4,.25).get(side)
            if confirmation is None or confirmation.bar_closed_at*SECOND<=old_exit:
                stats["stop_retry"] += 1
                continue
        seen.add(identity)
        busy,entry,exit_,kind,net=outcomes(stamp,bid,ask,index,sign,gaps)
        previous_fill_minute=stamp[source_index]//(60*SECOND)
        if net is not None:
            streak[side]=(count+1 if kind=="SL" else 0,stamp[busy])
        stats["simulated_entry"] += 1
        yield {"day":key,"side":side,"signal_at":at,"delay_ms":delay,"entry":entry/4,
               **({"rejection_at":s["rejection_at"],"retest_at":s["retest_at"],
                   "retest_confirmed_at":datetime.fromtimestamp(int(stamp[source_index])/SECOND,UTC).isoformat()}
                  if "retest_at" in s else {}),
               **({"first_candle_closed_at":s["first_candle_closed_at"],
                   "second_candle_due_at":s["must_fill_before"],
                   "early_confirmation_at":datetime.fromtimestamp(int(stamp[source_index])/SECOND,UTC).isoformat()}
                  if "must_fill_before" in s else {}),
               "fill_at":datetime.fromtimestamp(int(stamp[index])/SECOND,UTC).isoformat(),
               "stop":(entry-sign*30)/4,"target":(entry+sign*30)/4,
               "exit":exit_/4 if exit_ is not None else None,"exit_kind":kind,"net_usd":net}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles-only",action="store_true")
    args=parser.parse_args()
    tv_coverage=json.loads((ROOT/"dalton-new-days-tv-coverage.json").read_text(encoding="utf-8"))
    data,excluded=eligible_data(tv_coverage)
    meta={key:item[2] for key,item in data.items()}
    if args.profiles_only:
        print(json.dumps({"days":meta,"excluded":excluded}))
        return
    events=json.loads((ROOT/"dalton-new-days-tv-events.json").read_text(encoding="utf-8"))
    rows={"NinjaTrader":[],"TradingView":[]}
    diagnostics={}
    for key,(tape,area,evidence) in data.items():
        day_events=[e for e in events if e["day"]==key]
        if any(not 0 < e["boundary"]-e["formation"]<=60
               or e["level_tick"]!=(area.low if e["side"]=="BUY" else area.high) for e in day_events):
            raise ValueError(f"TradingView carryover or incorrect value-area level: {key}")
        diagnostics[key]={"NinjaTrader":{delay:Counter() for delay in (0,*DELAYS)},
                          "TradingView":{delay:Counter() for delay in DELAYS}}
        rows["NinjaTrader"].extend(r for r in replay(
            date.fromisoformat(key),evidence["expiry"],area,tape,setup_only="dalton_rejection",
            diagnostics=diagnostics[key]["NinjaTrader"])
                                   if r["delay_ms"] in DELAYS)
        for delay in DELAYS:
            rows["TradingView"].extend(replay_tv(key,tape,day_events,delay,diagnostics[key]["TradingView"][delay]))
    results={"days":meta,"excluded":excluded,"tv_signal_count":len(events),"diagnostics":diagnostics,"scenarios":{}}
    for arm,trades in rows.items():
        results["scenarios"][arm]={}
        for delay in DELAYS:
            sample=[r for r in trades if r["delay_ms"]==delay]
            results["scenarios"][arm][str(delay)]={"summary":summarize(sample),"trades":sample}
    (ROOT/"dalton-new-days-results.json").write_text(json.dumps(results,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"days":list(data),"excluded":excluded,"tv_signals":len(events),"diagnostics":diagnostics,
                      "results":{arm:{k:v["summary"] for k,v in scenarios.items()}
                                 for arm,scenarios in results["scenarios"].items()}},indent=2))


if __name__ == "__main__":
    main()
