"""Independent NQ detector replay on local NinjaTrader Last ticks. No votes or order access.

From the repository root run
    .venv/Scripts/python.exe -B research/nq-quant/pairs/nt_supplement.py
"""

from __future__ import annotations

import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from train import FEATURES, HERE, ROOT, Q, encode, np, pd

# isort: split
# train installs the archive dependencies before loading the replay engine.
import market
from market import S

from aht import formula26
from aht.absorption import AbsorptionTracker
from aht.formula26_ticks import TickWindow

_paths = sys.path.copy()
try:
    sys.path.insert(0, str(Q.parent / "nq-absorption-comparison"))
    import signals
finally:
    sys.path[:] = _paths

OUT = HERE / "results" / "nt_supplement"
SOURCE = "nt_detector_proxy"
DISPATCH = market.C["dispatch_ms"] * S // 1000
FIELDS = ["day", "id", "setup", "side", "outcome", "net", *FEATURES, "source", "rule", "contract",
          "stamp", "send", "fill_stamp", "exit_stamp", "session_end", "level", "feature_last_tick",
          "confirmed_at", "gross", "commission", "slippage", "entry_price", "exit_price"]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def absorptions(stream):
    """Use the unmodified Python tracker. A new event exists only on the first print after close."""
    tracker = AbsorptionTracker(.25)
    tick = SimpleNamespace()
    previous = None
    bucket = stream.t // (60 * S)
    edges = np.r_[0, np.flatnonzero(np.diff(bucket)) + 1, len(bucket)]
    for left, right in zip(edges, edges[1:]):
        current = SimpleNamespace(time=int(bucket[left]) * 60)
        data = (a[left:right].tolist() for a in (stream.p, stream.v, stream.bid, stream.ask))
        for i, (last, size, bid, ask) in enumerate(zip(*data, strict=True)):
            tick.last, tick.volume, tick.bid, tick.ask = last / 4, size, bid / 4, ask / 4
            tracker.apply(tick, current, previous)
            if i == 0 and tracker.latest is not None:
                event = tracker.latest
                require(event.confirmed_at == current.time, "Unexpected carryover of a prior signal")
                stamp = int(stream.t[left])
                yield dict(stamp=stamp, setup="absorption", rule="AbsorptionTracker",
                           side="LONG" if event.side == "BUY" else "SHORT", level=event.level,
                           confirmed_at=event.confirmed_at, absorption=asdict(event),
                           reason="" if event.actionable(tick, stamp / S) else "not_actionable")
        # Only after this minute's decision do these OHLC values become a previous bar.
        p = stream.p[left:right]
        current.high, current.low, current.close = int(p.max()) / 4, int(p.min()) / 4, int(p[-1]) / 4
        previous = current


def candles(stream, width):
    """Aligned bars indexed by opening epoch second, with no empty bars invented."""
    bucket = stream.t // (width * S)
    first = np.r_[0, np.flatnonzero(np.diff(bucket)) + 1]
    last = np.r_[first[1:], len(bucket)] - 1
    prices = stream.p
    arrays = (bucket[first] * width, prices[first] / 4, np.maximum.reduceat(prices, first) / 4,
              np.minimum.reduceat(prices, first) / 4, prices[last] / 4)
    return [dict(time=t, open=o, high=h, low=low, close=c)
            for t, o, h, low, c in zip(*(a.tolist() for a in arrays), strict=True)]


def dynamic_turn(stream, end, items):
    """Reveal Last and Bid in file order. Consume at first proof, then recheck at dispatch."""
    tape = TickWindow()
    left, boundary = stream.t.searchsorted([(end - 30) * S, end * S])
    stop = stream.t.searchsorted((end + formula26.MAX_AGE) * S, side="right")

    def append(i):
        at, last, bid = int(stream.t[i]) / S, int(stream.p[i]) / 4, int(stream.bid[i]) / 4
        tape.append(at, last, bid)
        return last, bid

    for i in range(max(0, left - 1), stop):
        last, bid = append(i)
        if i < boundary:
            continue
        at = int(stream.t[i])
        for item in sorted(items, key=lambda v: abs(v.level - last)):
            proof = tape.trigger(item.level, end, at / S, last, bid)
            if not proof:
                continue
            send = at + DISPATCH
            for j in range(i+1, stream.t.searchsorted(send, side="right")):
                last, bid = append(j)
            valid = tape.valid(proof, item.level, end, send / S, last, bid)
            return item, dict(stamp=at, setup="formula26", rule="dynamic_ticks_" + item.kind,
                              side="SHORT", level=item.level, confirmed_at=end,
                              reason="" if valid else "expired_turn")
    return None


def formulas(stream):
    """Reproduce the classic closed-bar rejection plus active one-touch dynamic tick confirmation."""
    minutes = candles(stream, 60)
    slow = formula26.aggregate(minutes, stream.end / S)
    short = candles(stream, 15)
    levels, used = [], {}
    seen = set()
    boundary = None
    for j in range(1, len(short)):
        end = short[j]["time"] + 15
        bucket = end // formula26.PERIOD
        if boundary != bucket:
            boundary = bucket
            levels = formula26.projections([b for b in slow if b["time"] + formula26.PERIOD <= end], end)
            used = {level: expiry for level, expiry in used.items() if expiry > end}
        if not levels or short[j]["close"] >= short[j-1]["low"]:
            continue
        eligible = [v for v in levels if (v.kind, v.impulse_at) not in seen
                    and not any(abs(v.level - level) <= formula26.ZONE for level in used)
                    and formula26.rejection(v, short[j-1:j+1], end)]
        if eligible and (result := dynamic_turn(stream, end, eligible)):
            item, candidate = result
            seen.add((item.kind, item.impulse_at))
            used[item.level] = item.impulse_at + formula26.PERIOD + formula26.LIFETIME
            yield candidate


def label(stream, day, symbol, candidate, exclusions):
    """Whitelist the eight closed-bar features. Do not condition detection on any future fills."""
    stamp, setup = candidate["stamp"], candidate["setup"]
    row = dict(**candidate, day=day, contract=symbol, source=SOURCE, session_end=stream.end,
               snapshot=stamp, send=stamp + DISPATCH, id=f"nt-detector-{day}-{stamp}-{setup}-{candidate['side']}")

    def skip(reason):
        exclusions[f"{setup}/{reason}"] += 1

    if row["reason"]:
        return skip(row["reason"])
    if not stream.start <= stamp < row["send"] < stream.end:
        return skip("outside_session")
    values = stream.features(row, None)
    if not values or not all(np.isfinite(values[k]) for k in FEATURES):
        return skip("incomplete_features")
    require(values["feature_last_tick"] < stamp, "Feature leakage")
    if reason := stream.valid(row):
        return skip(reason)
    path = stream.replay(row, slip=1)
    if path["failure"]:
        return skip(path["failure"])
    require(row["send"] < path["fill_stamp"] <= path["exit_stamp"] < stream.end, "Invalid replay clock")
    return {**row, **path, **{k: values[k] for k in (*FEATURES, "feature_last_tick")}}


def session(day, paths, start, end):
    require((start, end) == market.session(day), "Session mismatch")
    symbol = paths[0].parent.name
    require(all(p.parent.name == symbol for p in paths), "Mixed contracts")
    hashes = {p.name: market.digest(p) for p in paths}
    data = signals.load(paths)
    require(start <= data["stamp"][0] <= data["stamp"][-1] < end, "Incorrect tick partition")
    stream = market.Stream(data, start, end)
    candidates = list(absorptions(stream)) + list(formulas(stream))
    exclusions = Counter()
    completed = []
    for candidate in candidates:
        if result := label(stream, day, symbol, candidate, exclusions):
            completed.append(result)
    require(len(candidates) == len(completed) + sum(exclusions.values()), "Unaccounted candidate")
    return completed, dict(day=day, contract=symbol, ticks=len(data), gaps=len(stream.gaps),
                           candidates=len(candidates), valid=len(completed), exclusions=exclusions,
                           files=hashes)


def check(f):
    require(f.id.is_unique and f.source.eq(SOURCE).all(), "Duplicate or mixed source")
    require((f.setup + ":" + f.side).isin(["absorption:LONG", "absorption:SHORT", "formula26:SHORT"]).all(),
            "Invalid detector label")
    require(f.outcome.isin(["TP", "SL", "TIMEOUT"]).all() and
            np.isfinite(f[[*FEATURES, "net"]].to_numpy(float)).all(), "Missing result")
    require(((f.feature_last_tick < f.stamp) & (f.stamp >= f.confirmed_at * S)
             & (f.send == f.stamp + DISPATCH) & (f.send < f.fill_stamp)
             & (f.fill_stamp <= f.stamp + market.C["ttl_seconds"] * S)
             & (f.fill_stamp <= f.exit_stamp) & (f.exit_stamp < f.session_end)).all(), "Invalid timeline")
    require(f.commission.eq(market.FEE).all() and (f.slippage == np.where(f.outcome == "TP", 5, 10)).all()
            and np.allclose(f.net, f.gross - f.slippage - f.commission), "Cost mismatch")


def main(out=OUT):
    require(signals.SECOND == S == DISPATCH and market.FEE == 5.14, "Review changed execution protocol")
    out.mkdir(parents=True, exist_ok=True)
    rows, audit, skipped = [], [], []
    for day, paths, start, end, complete in signals.sessions(market.SOURCE.parent):
        if not complete:
            skipped.append(day)
            continue
        part, info = session(day, paths, start, end)
        rows.extend(part)
        audit.append(info)
        print(day, info["ticks"], info["candidates"], len(part), flush=True)
    f = pd.DataFrame(rows, columns=FIELDS).sort_values(["stamp", "id"])
    check(f)
    f.to_csv(out / "records.csv", index=False)
    summary = (f.groupby(["setup", "side"]).agg(n=("id", "size"), days=("day", "nunique"))
               .join(pd.crosstab([f.setup, f.side], f.outcome)).reset_index())
    sources = [Path(__file__).resolve(), Path(signals.__file__), Q / "market.py", Q / "protocol.json",
               market.EDGE / "2026-12-17/formula26/additional_days/source/decode_nt.py",
               market.EDGE / "2026-12-20/time-machine/replay.py",
               *(ROOT / "apps/api/aht" / f"{name}.py" for name in
                 ("absorption", "formula26", "formula26_ticks", "desktop_risk", "quant_features"))]
    meta = dict(
        source=SOURCE, sessions=audit, skipped_incomplete=skipped, pairs=summary.to_dict("records"),
        inputs={str(p.relative_to(ROOT)): market.digest(p) for p in sources},
        records_sha256=market.digest(out / "records.csv"), features=list(FEATURES),
        origin="Local NinjaTrader 8 db/tick .Last.ncd. Each session independent from prior 18:00 to 17:00 NY. "
               "One file per hour. Frozen signals.py roll from Dec 2026 to Mar 2027 on Dec 10.",
        detector="Native Python AbsorptionTracker with current maximum row delta and single-side rule. "
                 "First actual print after confirmation. Formula26 dynamic_ticks with closed same-session "
                 "projections, two closed 15s bars, first TickWindow proof, rechecked at dispatch.",
        limitations="Technical detector opportunities only. No ROI v11 indicator votes, AI approval, broker "
                    "decisions, position constraints or real fills. May overlap journal times and each other. "
                    "Bid and ask sampled on Last prints. Previously used research dates.",
        execution="market.Stream features strictly before stamp. Recheck on dispatch at +1s, first later quote "
                  "within 8s, one NQ 30/30, $5.14 fee, 1 tick adverse entry and non-target exit, 4s gap guard. "
                  "Forced liquidation 5s before session end. Drop unlabeled and incomplete paths.")
    (out / "provenance.json").write_bytes(encode(meta))
    print(summary.to_string(index=False))


if __name__ == "__main__":
    main()
