"""Compare the frozen SIR rules on unused, complete NinjaTrader NQ sessions."""

import argparse
import csv
import hashlib
import importlib.util
import json
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from scripts.backtest_structure_setups import replay
from scripts.replay_formula26 import archives

from aht.learning_archive import NY, SECOND, SESSION

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "research/nq-mnq-bot-edge"
ADDITIONAL = RESEARCH / "2026-12-17/formula26/additional_days"
DECODER = RESEARCH / "2026-12-14/short-15s-additional/source/decode_nt.py"
CONTRACT = "NQ 03-27"
LOCAL = ZoneInfo("Asia/Jerusalem")
DTYPE = [(key, "i8") for key in ("stamp", "last", "size", "bid", "ask")]
DELAYS = (1000, 2800)


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def session_bounds(day):
    start = datetime.combine(date.fromisoformat(day), time(9, 30), NY)
    return start, int(start.timestamp()) * SECOND


def coverage(stamps, start):
    session = stamps[(stamps >= start) & (stamps < start + SESSION * SECOND)]
    return {
        "ticks": len(session),
        "closed_15s_buckets": int(len(np.unique((session - start) // (15 * SECOND)))),
        "maximum_gap_seconds": float(np.diff(session).max() / SECOND) if len(session) > 1 else None,
    }


def native_day(day, native, decoder, output):
    start, start_ticks = session_bounds(day)
    close = start_ticks + SESSION * SECOND
    first = start.replace(minute=0) - timedelta(hours=8)
    last = start.replace(hour=16, minute=0)
    raw_parts = []
    sources = []
    while first < last:
        first += timedelta(hours=1)
        name = first.astimezone(LOCAL).strftime("%Y%m%d%H00.Last.ncd")
        source = native / name
        if not source.is_file() or source.stat().st_size <= 28:
            continue
        digest = checksum(source)
        # Decode an immutable copy so a concurrently updated cache cannot enter the study.
        copied = output / "native" / digest[:16] / name
        copied.parent.mkdir(parents=True, exist_ok=True)
        if not copied.exists():
            copied.write_bytes(source.read_bytes())
        if checksum(copied) != digest or checksum(source) != digest:
            raise ValueError(f"Native hour changed during capture: {name}")
        raw_parts.append(np.fromiter(decoder.decode(copied), dtype=DTYPE))
        sources.append(dict(file=name, sha256=digest))
    raw = np.concatenate(raw_parts) if raw_parts else np.empty(0, dtype=DTYPE)
    raw = raw[(raw["stamp"] >= start_ticks - 480 * 60 * SECOND) & (raw["stamp"] < close)]
    if (np.any(np.diff(raw["stamp"]) < 0) or np.any(raw["size"] <= 0)
            or np.any(raw["last"] <= 0) or np.any(raw["bid"] <= 0) or np.any(raw["bid"] > raw["ask"])):
        raise ValueError(f"Invalid timestamp, size or quote in {day}")
    meta = dict(day=day, contract=CONTRACT, sources=sources, **coverage(raw["stamp"], start_ticks))
    if meta["closed_15s_buckets"] != SESSION // 15:
        return None, meta
    tape = output / f"{day}.npz"
    np.savez_compressed(tape, **{field: raw[field] for field, _ in DTYPE})
    return tape, dict(meta, sha256=checksum(tape))


def comparison(trades, days):
    result = {}
    for delay in DELAYS:
        groups = {}
        for name in ("without_ema", "ema_5m"):
            rows = [r for r in trades if r["variant"] == name and r["delay_ms"] == delay and r["day"] in days]
            counts = Counter(r["exit_kind"] or "unresolved" for r in rows)
            groups[name] = dict(signals=len(rows), tp=counts["TP"], sl=counts["SL"],
                                time_exit=counts["time_exit"], unresolved=counts["unresolved"],
                                net_usd=round(sum(r["net_usd"] or 0 for r in rows), 2))
        groups["ema_delta_usd"] = round(groups["ema_5m"]["net_usd"] - groups["without_ema"]["net_usd"], 2)
        result[str(delay)] = groups
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--native-root", type=Path,
                        default=Path.home() / "Documents/NinjaTrader 8/db/tick" / CONTRACT)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    prior = set(archives(True))
    assert len(prior) == 29
    feeds = {}
    manifest, exclusions = [], []
    with (ADDITIONAL / "coverage.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            day = row["day"]
            if day in prior:
                raise ValueError(f"Overlapping prior date: {day}")
            if row["group"] != "complete" or day >= "2026-12-14":
                if day < "2026-12-14":
                    exclusions.append(dict(day=day, reason=row["group"], closed_15s_buckets=int(row["bars15s"])))
                continue
            tape = ADDITIONAL / "tapes" / row["tape"]
            if checksum(tape) != row["sha256"]:
                raise ValueError(f"Archive checksum mismatch: {day}")
            with np.load(tape, allow_pickle=False) as data:
                meta = coverage(data["stamp"], session_bounds(day)[1])
            assert meta["closed_15s_buckets"] == SESSION // 15
            feeds[day] = tape
            manifest.append(dict(day=day, contract=row["instrument"], sha256=row["sha256"], **meta))
    spec = importlib.util.spec_from_file_location("nt_decoder", DECODER)
    assert spec and spec.loader
    decoder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(decoder)
    for day in ("2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"):
        tape, meta = native_day(day, args.native_root, decoder, args.output)
        if tape is not None:
            feeds[day] = tape
            manifest.append(meta)
        else:
            exclusions.append(dict(reason="incomplete_native_session", **meta))
    assert not prior.intersection(feeds)
    trades = []
    for day, tape in sorted(feeds.items()):
        for trend in (False, True):
            name = "ema_5m" if trend else "without_ema"
            trades.extend(dict(variant=name, **r) for r in replay(day, tape, sir_trend=trend)
                          if r["setup"] == "sir" and r["timeframe_seconds"] == 60 and r["delay_ms"] in DELAYS)
    with (args.output / "trades.csv").open("w", newline="", encoding="utf-8") as stream:
        fields = list(dict.fromkeys(key for row in trades for key in row))
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(trades)
    days = set(feeds)
    summary = dict(sessions=len(days), dates=sorted(days), prior_dates=sorted(prior),
                   december_dates=sorted(d for d in days if d.startswith("2026-12")),
                   all=comparison(trades, days), december=comparison(trades, {d for d in days if d.startswith("2026-12")}),
                   included=manifest, excluded=exclusions,
                   fill_model="One NQ. 30/30. First later Bid/Ask. $3.10 round trip; one tick of entry/market-stop slippage; limit target; 180s timeout. Unresolved feed gaps excluded from net.")
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("sessions", "dates", "december_dates", "all", "december")}, indent=2))


if __name__ == "__main__":
    main()
