"""Offline technical candidates from the dated TradingView NQ second archive.

Run from the repository root with
    .venv/Scripts/python.exe -B research/nq-quant/pairs/tv_archive.py
No trading connection, model decisions, OHLC interpolation or order-book reconstruction.
"""
from __future__ import annotations

# ruff: noqa: E402
import calendar
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
QUANT = HERE.parent
RESEARCH = QUANT.parent
API = RESEARCH.parent / "apps/api"
SOURCE = RESEARCH / "nq-mnq-bot-edge/2026-12-12/structure-exits/local-crosscheck"
OUT = HERE / "tv_data"
sys.path[:0] = [str(QUANT / ".deps"), str(SOURCE / "source"), str(API)]

import numpy as np
import pandas as pd
from decode import packet_fields, read_packet, report_markers

from aht.setup_breakouts import short_breakout_confirmations
from aht.structure_setups import candidates

S = 10**7
NY = ZoneInfo("America/New_York")
HOUR = 3600
START = 9
OPEN = 1800
END = 7 * HOUR
LENGTH = 8 * HOUR
FLAT = LENGTH - 5
TICK = .25
FEE = 5.14
GAP = 4
TTL = 8
FEATURES = ["atr", "rv", "expansion", "efficiency", "body", "wick_ratio", "break_strength", "rel_volume"]


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def lead(day):
    """Fixed calendar roll on Monday of the third Friday's week, never volume-fitted."""
    for yr in (day.year, day.year + 1):
        for month, code in zip((3, 6, 9, 12), "HMUZ"):
            first = date(yr, month, 1)
            friday = first + timedelta(days=14 + (calendar.FRIDAY - first.weekday()) % 7)
            if day < friday - timedelta(days=4):
                return f"NQ{code}{yr}"
    raise AssertionError(day)


def interior(path):
    # Native reports may cover just part of the first and last transport block.
    prev = None
    for i, marker in enumerate(report_markers(path)):
        if i >= 2:
            yield prev
        prev = marker


def archive():
    inventory = json.loads((SOURCE / "tape-inventory.json").read_text())
    sources = []
    dropped = Counter()
    grouped = defaultdict(list)
    seen = set()
    for item in inventory:
        name, symbol = item["file"], item["symbol"]
        path = SOURCE / "source" / name
        sha = digest(path)
        if sha != item["sha256"]:
            raise ValueError(f"Source changed: {name}")
        if sha in seen:
            dropped["duplicate_files"] += 1
            continue
        seen.add(sha)
        grouped[symbol].append((path, sha))
    for symbol in sorted(grouped, key=lambda sym: (sym[3:], "HMUZ".index(sym[2]))):
        # Per-second columns are integer tick OHLC and real traded volume.
        # Covered empty seconds are distinct from unknown archive intervals.
        days = {}
        for path, sha in sorted(grouped[symbol]):
            count = 0
            dropped["edge_packets"] += 2
            for marker in interior(path):
                name, batch, _, _, _, _, width = packet_fields(marker)
                if name != "CME_MINI:" + symbol:
                    dropped["foreign_packets"] += 1
                    continue
                dt = datetime.fromtimestamp(batch, NY)
                day = dt.date()
                if not START <= dt.hour < 17 or day.weekday() >= 5:
                    dropped["outside_09_17_packets"] += 1
                    continue
                if lead(day) != symbol:
                    dropped["off_roll_packets"] += 1
                    continue
                if day not in days:
                    days[day] = (np.zeros((LENGTH, 5), dtype=np.int32), np.zeros(LENGTH, dtype=np.int8))
                tape, quality = days[day]
                start = (dt.hour - START) * HOUR + dt.minute * 60 + dt.second
                span = 30 if width == 1 else int(marker.split("|", 3)[2])
                _, _, decoded = read_packet(marker, name)
                chunk = np.zeros((span, 5), dtype=np.int32)
                records = np.array(decoded)
                chunk[records[:, 0] - batch] = records[:, 1:]
                value, ok = tape[start:start+span], quality[start:start+span]
                conflict = (ok == 1) & np.any(chunk != value, axis=1)
                value[ok == 0] = chunk[ok == 0]
                ok[ok == 0] = 1
                ok[conflict] = -1
                count += 1
            sources.append(dict(file=path.name, sha256=sha, packets_checked=count, contract=symbol))
        print(symbol, len(days), "dated tapes", flush=True)
        for day, (tape, quality) in sorted(days.items()):
            yield day, symbol, tape, quality, sources, dropped


class Bar(NamedTuple):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: int


def bars(tape, start, width):
    """Aggregate only actual prints. An empty interval breaks the context."""
    a = tape.reshape(-1, width, 5)
    traded = a[:, :, 0] > 0
    first = traded.argmax(axis=1)
    last = width - 1 - traded[:, ::-1].argmax(axis=1)
    ii = np.arange(len(a))
    o = a[ii, first, 0] * TICK
    h = a[:, :, 1].max(axis=1) * TICK
    low = np.where(traded, a[:, :, 2], 2**30).min(axis=1) * TICK
    c = a[ii, last, 3] * TICK
    v = a[:, :, 4].sum(axis=1)
    return [Bar(start + i * width, float(o[i]), float(h[i]), float(low[i]), float(c[i]), int(v[i]))
            if o[i] > 0 else None for i in range(len(a))]


def minute_features(b):
    """Match market.Stream.features on exactly the last 30 completed minutes."""
    c = np.array([bar.close for bar in b])
    h = np.array([bar.high for bar in b])
    low = np.array([bar.low for bar in b])
    tr = np.maximum(h[1:], c[:-1]) - np.minimum(low[1:], c[:-1])
    path = np.diff(c[-11:])
    atr = tr[-14:].mean()
    mean_volume = np.mean([bar.volume for bar in b[-15:-1]])
    body = b[-1].close - b[-1].open
    return dict(atr=atr, rv=np.diff(np.log(c)).std(), expansion=tr[-1] / atr if atr else np.nan,
                efficiency=abs(path.sum()) / np.abs(path).sum() if np.any(path) else np.nan,
                body=body, wick_ratio=(h[-1] - low[-1] - abs(body)) / max(TICK, abs(body)),
                rel_volume=b[-1].volume / mean_volume if mean_volume else np.nan)


def signals(short, minute, slow, epoch):
    """Evaluate fresh 15s trigger closes, once per candle, independently of position state."""
    claimed = set()
    for sec in range(OPEN, END, 15):
        j = sec // 15
        last = short[j-5:j]
        if None in last:
            continue
        trigger, prev = last[-1], last[-4:-1]
        at = epoch + sec
        top, bottom = max(b.high for b in prev), min(b.low for b in prev)
        # Actual 15s confirmation routine. Omit prior events and any intra-bar retries.
        for side, event in short_breakout_confirmations(last, at, trigger.close, TICK).items():
            if event.bar_closed_at == at and abs(trigger.close - event.level) <= 4:
                yield sec, "breakout", side, event.level, None
        # OpportunityScanner._matches, substituting the closing Last for quote tests.
        if bottom < trigger.close < top:
            if trigger.low < bottom and trigger.high <= top and trigger.close - bottom <= 4:
                yield sec, "sweep", "BUY", bottom, None
            if trigger.high > top and trigger.low >= bottom and top - trigger.close <= 4:
                yield sec, "sweep", "SELL", top, None
        # Same context widths and trigger timing as Lean._try_structure. Never
        # include the minute/quarter-hour containing the 15s trigger itself.
        matches = []
        for name, b, width in (("sir", minute, 60), ("breaker_block", slow, 900)):
            k = (sec - 15) // width
            if k < 6:
                continue
            context = [bar for bar in b[max(0, k-24):k] if bar is not None]
            for e in candidates(context, trigger, width, TICK):
                if e.setup == name and e.actionable(at, trigger.close, trigger.close, TICK):
                    matches.append(e)
        if matches and len({e.side for e in matches}) == 1:
            e = matches[0]
            key = (e.setup, e.side, e.formation)
            if key not in claimed:
                claimed.update((m.setup, m.side, m.formation) for m in matches)
                yield sec, e.setup, e.side, e.low if e.side == "BUY" else e.high, e


def entry_check(row, sec, tape, sign, shape):
    # Only the first complete second after the trigger is known at dispatch.
    o, high, low, close, _ = tape[sec]
    if not o:
        return "dispatch_no_print"
    now = row["send"] / S
    if row["setup"] == "breakout":
        dist = sign * (close * TICK - row["level"])
        if dist < TICK or dist > 4:
            return "breakout_lost_or_extended"
    if shape:
        breached = low * TICK <= shape.invalidation if sign > 0 else high * TICK >= shape.invalidation
        if breached or not shape.actionable(now, close * TICK, close * TICK, TICK):
            return "structure_expired"
    return ""


def replay(ticks, live, gaps, epoch, sec, sign):
    """Last-price OHLC proxy. No invented quotes, tick order or favourable limit gaps."""
    i = int(live.searchsorted(sec + 1))
    if i >= len(live) or live[i] - sec > min(GAP, TTL):
        return dict(failure="entry_gap")
    entry = int(ticks[i, 0]) + sign
    target, stop = entry + 30 * sign, entry - 30 * sign
    a = int(gaps.searchsorted(i, side="right"))
    limit = int(gaps[a]) if a < len(gaps) else len(live)
    final = int(live.searchsorted(FLAT))
    row = dict(fill_stamp=(epoch + int(live[i])) * S, entry_price=entry * TICK,
               target=target * TICK, stop=stop * TICK)
    # Short blocks keep the common fast hits inexpensive.
    for left in range(i, min(limit, final), 128):
        p = ticks[left:min(left + 128, limit, final)]
        stop_hits = p[:, 2] <= stop if sign > 0 else p[:, 1] >= stop
        # A resting TP limit requires a trade THROUGH the price (queue unknown).
        tp_hits = p[:, 1] > target if sign > 0 else p[:, 2] < target
        hits = np.flatnonzero(stop_hits | tp_hits)
        if len(hits):
            k = int(hits[0])
            j = left + k
            opening = int(p[k, 0])
            if (opening - stop) * sign <= 0:
                outcome, reference = "SL", opening
            elif (opening - target) * sign > 0:
                outcome, reference = "TP", target
            elif stop_hits[k] and tp_hits[k]:
                return dict(**row, exit_stamp=(epoch + int(live[j]) + 1) * S,
                            failure="same_second_both", lower_net=-155-FEE, upper_net=150-FEE)
            elif stop_hits[k]:
                outcome, reference = "SL", stop
            else:
                outcome, reference = "TP", target
            break
    else:
        if final >= limit:
            return dict(**row, failure="exit_gap")
        j = final
        opening = int(ticks[j, 0])
        if (opening - stop) * sign <= 0:
            outcome, reference = "SL", opening
        elif (opening - target) * sign > 0:
            outcome, reference = "TP", target
        else:
            outcome, reference = "TIMEOUT", opening
    exit_ticks = reference - sign * (outcome != "TP")
    gross = (reference - int(ticks[i, 0])) * sign * 5
    slippage = 5 + 5 * (outcome != "TP")
    net = round(gross - slippage - FEE, 2)
    assert abs(net - ((exit_ticks - entry) * sign * 5 - FEE)) < 1e-8
    return dict(**row, failure="", exit_stamp=(epoch + int(live[j]) + 1) * S,
                outcome=outcome, exit_price=exit_ticks * TICK, gross=gross, net=net,
                commission=FEE, slippage=slippage)


def session(day, symbol, tape):
    start = int(datetime.combine(day, datetime.min.time(), tzinfo=NY).replace(hour=START).timestamp())
    short, minute, slow = (bars(tape, start, width) for width in (15, 60, 900))
    features = {i: minute_features(minute[i-30:i]) for i in range(30, len(minute))
                if None not in minute[i-30:i]}
    live = np.flatnonzero(tape[:, 0])
    ticks = tape[live]
    gaps = np.flatnonzero(np.diff(live) > GAP) + 1
    for sec, setup, side, level, shape in signals(short, minute, slow, start):
        at = start + sec
        sign = 1 if side == "BUY" else -1
        j = sec // 15
        prev = short[j-4:j-1]
        ref = max(b.high for b in prev) if sign > 0 else min(b.low for b in prev)
        row = dict(id=f"tv-{symbol}-{at}-{setup}-{side}", day=day.isoformat(),
                   at=datetime.fromtimestamp(at, UTC).isoformat(), hour=START + sec // HOUR,
                   stamp=at*S, send=(at+1)*S, snapshot=at*S, event=at*S if setup == "breakout" else -1,
                   setup=setup, side="LONG" if sign > 0 else "SHORT", level=level,
                   contract=symbol, family="reversal" if setup == "sweep" else setup,
                   source="tv_1s_technical_proxy", break_strength=sign * (short[j-1].close - ref),
                   **features.get(sec // 60, {}))
        if sec // 60 not in features or not all(np.isfinite(row[name]) for name in FEATURES):
            yield dict(**row, failure="incomplete_features")
        elif not tape[sec-GAP:sec, 0].any():
            yield dict(**row, failure="stale_last")
        elif reason := entry_check(row, sec, tape, sign, shape):
            yield dict(**row, failure=reason)
        else:
            yield dict(**row, **replay(ticks, live, gaps, start, sec, sign))


def write_csv(path, frame, first):
    frame.to_csv(path, index=False, mode="w" if first else "a", header=first)


def main():
    OUT.mkdir(exist_ok=True)
    log = {}
    counts = Counter()
    totals = Counter()
    first = True
    dest = OUT / "paths.csv"
    columns = ["id", "day", "at", "hour", "stamp", "send", "snapshot", "event", "setup", "side",
               "level", "contract", "family", "source", *FEATURES, "failure", "fill_stamp", "exit_stamp",
               "entry_price", "exit_price", "target", "stop", "outcome", "gross", "net", "commission",
               "slippage", "lower_net", "upper_net"]
    for day, symbol, tape, quality, sources, dropped in archive():
        assert day not in log and symbol == lead(day)
        status = "complete" if np.all(quality == 1) else "incomplete_or_conflicting"
        audit = log[day] = dict(day=day.isoformat(), contract=symbol, status=status,
                                missing=int((quality == 0).sum()), conflicts=int((quality == -1).sum()),
                                observed_seconds=int((tape[:, 0] > 0).sum()), candidates=0, valid=0)
        if status != "complete":
            continue
        rows = list(session(day, symbol, tape))
        if not rows:
            continue
        frame = pd.DataFrame(rows, columns=columns)
        assert frame["id"].is_unique
        for field in ("fill_stamp", "exit_stamp"):
            frame[field] = pd.array([row.get(field) for row in rows], dtype="Int64")
        audit.update(candidates=len(rows), valid=int((frame.failure == "").sum()))
        counts.update(row["failure"] or "valid" for row in rows)
        totals.update(f"{row['setup']}_{row['side']}" for row in rows if not row["failure"])
        write_csv(dest, frame, first)
        first = False
    day = min(log)
    while day <= max(log):
        if day.weekday() < 5 and day not in log:
            log[day] = dict(day=day.isoformat(), contract=lead(day), status="no_day_or_holiday",
                            missing=LENGTH, conflicts=0, observed_seconds=0, candidates=0, valid=0)
        day += timedelta(days=1)
    pd.DataFrame(log[d] for d in sorted(log)).to_csv(OUT / "coverage.csv", index=False)
    included = [d.isoformat() for d in sorted(log) if log[d]["status"] == "complete"]
    meta = {
        "description": "Price and volume technical opportunities only. No model prompts, actual fills or L2.",
        "command": ".venv/Scripts/python.exe -B research/nq-quant/pairs/tv_archive.py",
        "inputs": str((SOURCE / "source").relative_to(RESEARCH.parent)),
        "raw_tradingview_sources": sources,
        "sha256": {str(p.relative_to(RESEARCH.parent)): digest(p) for p in [
            Path(__file__).resolve(), SOURCE / "source/decode.py", SOURCE / "tape-inventory.json",
            QUANT / "market.py", QUANT / "protocol.json", API / "aht/opportunity_scan.py",
            API / "aht/structure_setups.py", API / "aht/setup_breakouts.py", dest, OUT / "coverage.csv"]},
        "days": len(included), "first": included[0], "last": included[-1],
        "day_status": Counter(item["status"] for item in log.values()),
        "excluded_transports": dropped, "path_status": counts, "valid_by_pair": totals,
        "calendar": "America/New_York. One dated NQ contract per day. Switch on the Monday of the third Friday's week. No splicing. Require all audited interior packets from 09:00 to 17:00. Missing weekdays include holidays. No partial sessions.",
        "scanner": "09:30 to 16:00 NY, closed 15s triggers. Fresh breakout above/below 3 prior candles, 1–16 ticks beyond. Sweep returns inside after unilateral breach and closes within 16 ticks. SIR uses up to 24 completed 1m bars, breaker block up to 24 completed 15m bars from 09:00. Structure deduplicated by formation. No delayed scans, trade-state blocks, model selection or overlap gating.",
        "features": "Closed 30x1m and 5x15s only. No reconstructed spread, flow or order book. Last stands in for bid/ask gating. Dispatch after 1s with breakout and structure recheck from previous second.",
        "prices": "One NQ. First traded second open at or after dispatch plus one adverse tick. 30/30 from this fill. Resting TP needs trade through by at least one tick, fills at target. SL touch fills at stop or worse opening gap plus one adverse tick. First print at or after 16:59:55 ET times out with one adverse tick if open inside. No position crosses the cutoff. All costs in USD, $5 per tick, $5.14 round trip per protocol.json. Gross at unslipped references. Net deducts costs once.",
        "quality": "A known empty second is not interpolated. Exclude missing dispatch prints, stale inputs, execution gaps >4s and same-second unordered dual hits. Lower and upper tie net are stop-first and target-first at stipulated slippage. No subsecond ordering. Exit stamp is exclusive end of hit second. Filter failure empty before fitting. These dates have been reused for prior studies.",
    }
    (OUT / "provenance.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(included[0], included[-1], len(included), counts, totals)


if __name__ == "__main__":
    main()
