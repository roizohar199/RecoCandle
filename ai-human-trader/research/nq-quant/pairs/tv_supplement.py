"""Offline NQ technical candidates. Never a record of bot decisions or live fills.

From the project root run
    .venv/Scripts/python.exe -B research/nq-quant/pairs/tv_supplement.py
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import tv_archive as tv
import tv_check
from train import FEATURES, KEYS, encode, np, pd
from tv_check import require

from aht import formula26, prior_high, quant_features
from aht.contracts import paper_contract
from aht.dalton_value import DaltonValue, value_area

OUT = tv.HERE / "results" / "tv_supplement"
PROFILES = tv.RESEARCH / "dalton-market-profile" / "dalton-match-tv-profiles.json"
CALENDAR = tv.SOURCE.parents[1] / "short-sweep-15s" / "paired_audit.py"
SOURCE = "tv_1s_technical_proxy"
APPROX = "tv_1s_approximate_value_area_proxy"
REUSED = ("breakout", "breaker_block", "sir")
FIELDS = ["day", "id", "setup", "side", "outcome", "net", *FEATURES, "source", "rule", "contract",
          "stamp", "send", "fill_stamp", "exit_stamp", "session_end", "level", "prior_day"]

# Frozen calendar from paired_audit.py. The live prior-high calendar starts in 2026.
CLOSED = prior_high.CLOSED | set(
    "2025-01-01 2025-01-09 2025-01-20 2025-02-17 2025-04-18 2025-05-26 "
    "2025-06-19 2025-07-04 2025-09-01 2025-11-27 2025-12-25".split()
)
EARLY = prior_high.EARLY | {"2025-07-03", "2025-11-28", "2025-12-24"}


def previous(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5 or day.isoformat() in CLOSED:
        day -= timedelta(days=1)
    return day


class Signal(NamedTuple):
    sec: int
    setup: str
    action: str
    level: float
    rule: str
    shape: object | None = None
    prior_day: str | None = None
    source: str = SOURCE


def formulas(start, minutes, short):
    """Classic closed-bar variant only. No bid ticks or dynamic turn proof are available."""
    completed = [bar._asdict() for bar in minutes if bar is not None]
    seen = set()
    levels = []
    for sec in range(tv.OPEN, tv.END, 15):
        at = start + sec
        if sec % formula26.PERIOD == 0:
            levels = formula26.levels([m for m in completed if m["time"] + 60 <= at], at)
        if not levels:
            continue
        j = sec // 15
        pair = short[j-2:j]
        if None in pair:
            continue
        price = pair[-1].close
        available = [x for x in levels if (x.kind, x.impulse_at) not in seen]
        facts = formula26.candidate(available, [b._asdict() for b in pair], at, price, price)
        if facts:
            # Consume each impulse at review even if dispatch or a later quote fails.
            seen.add((facts["kind"], facts["impulse_at"]))
            yield Signal(sec, "formula26", "SELL", facts["level"], "classic_" + facts["kind"], facts)


def prior_signal(day, start, minutes, short, levels, contract):
    """Match PriorHighDetector's first qualifying minute, then call its confirmation logic."""
    if levels is None or levels.day != previous(day) or tv.lead(day) != tv.lead(levels.day):
        return
    for sec in range(tv.OPEN, tv.OPEN + 360 * 60, 60):
        candle = minutes[sec // 60]
        if candle is None or not prior_high._valid_bar(candle):
            return
        if (sec >= tv.OPEN + 5 * 60 and levels.low <= candle.open <= levels.high
                and candle.high >= levels.high + tv.TICK and candle.low >= levels.low
                and levels.low <= candle.close <= levels.high - tv.TICK):
            end = sec + 60
            at = datetime.fromtimestamp(start + end, UTC)
            bars = [b for b in short[end // 15 - 2:end // 15] if b is not None]
            detector = prior_high.PriorHighDetector(contract)
            detector._confirm(SimpleNamespace(bars={"15s": bars}), candle, levels, day, at)
            if detector.candidate(at):
                yield Signal(end, "prior_high_short", "SELL", levels.high,
                             "prior_rth_first_minute", prior_day=levels.day.isoformat())
            return  # A failed first confirmation consumes the day.


class Auction(DaltonValue):
    """Use the same audited historical cash calendar for both prior-session rules."""

    def prior(self):
        if self.area is not None and self.area.day == previous(self.day):
            return self.area
        return None


def guaranteed_volume(seconds, boundary, side):
    """Lower bound on outside volume. A straddling second contributes nothing to the numerator."""
    outside = seconds[:, 2] > boundary if side == "BUY" else seconds[:, 1] < boundary
    total = seconds[:, 4].sum()
    return total > 0 and 5 * seconds[outside, 4].sum() >= 3 * total


def auctions(day, start, short, tape, area, contract, source):
    if area is None or area.day != previous(day) or tv.lead(day) != tv.lead(area.day):
        return
    market = SimpleNamespace(contract=contract, tick=None, bars={})
    scanner = Auction(market, None)
    scanner.area, scanner.day, scanner.hours = area, day, (start + tv.OPEN, start + tv.END)
    seen = set()
    for sec in range(tv.OPEN + 45, tv.END, 15):
        at = start + sec
        bars = short[sec // 15 - 5:sec // 15]
        if None in bars:
            continue
        last = bars[-1].close
        if min(abs(last - area.low * tv.TICK), abs(last - area.high * tv.TICK)) > 8 * tv.TICK:
            continue
        # The forming bar supplies only its opening timestamp. No future OHLC is passed.
        market.tick = SimpleNamespace(last=last)
        market.bars = {"15s": [*bars, SimpleNamespace(time=at)]}
        scanner.recent = {}
        for bar in bars[-4:]:
            i = bar.time - start
            subtotal = Counter()
            for price, volume in tape[i:i+15, 3:5]:
                if volume:
                    subtotal[int(price)] += int(volume)
            if subtotal:
                scanner.recent[bar.time] = subtotal
        for entry in scanner.candidates(market):
            key = (entry.setup, entry.side, entry.formation)
            if key in seen or not entry.actionable(at, last, last, tv.TICK):
                continue
            if entry.setup == "dalton_acceptance" and not guaranteed_volume(
                    tape[sec-30:sec], round(entry.low / tv.TICK), entry.side):
                continue
            seen.add(key)
            rule = "prior_tv_footprint" if source == SOURCE else "prior_1s_close_weighted"
            yield Signal(sec, entry.setup, entry.side, entry.low, rule, entry, area.day.isoformat(), source)


def prior_levels(day, minutes, short, tape):
    cash = minutes[tv.OPEN // 60:tv.END // 60]
    if len(cash) != 390 or None in cash or not all(map(prior_high._valid_bar, cash)):
        return None, None
    levels = prior_high._Range(day, min(b.low for b in cash), max(b.high for b in cash))
    if None in short[tv.OPEN // 15:tv.END // 15]:
        return levels, None
    # This secondary study attributes each traded second's volume to its close.
    # It cannot recover native volume by price. Never combine with the principal file.
    prices, sizes = tape[tv.OPEN:tv.END, 3:5].T
    traded = prices > 0
    if not np.all(sizes[traded] > 0):
        return levels, None
    ticks = prices[traded]
    offset = int(ticks.min())
    hist = np.bincount(ticks - offset, weights=sizes[traded])
    return levels, value_area(day, Counter({offset+i: int(v) for i, v in enumerate(hist) if v}))


def record(signal, day, symbol, start, minutes, short, tape, path, contract, exclusions):
    sec, setup, action = signal.sec, signal.setup, signal.action
    at = start + sec
    sign = 1 if action == "BUY" else -1
    side = "LONG" if sign > 0 else "SHORT"
    minute = minutes[sec // 60 - 30:sec // 60]
    trigger = short[sec // 15 - 5:sec // 15]
    row = dict(day=day.isoformat(), id=f"tv-{symbol}-{at}-{setup}-{action}", setup=setup, side=side,
               source=signal.source, rule=signal.rule, contract=symbol, stamp=at * tv.S, send=(at + 1) * tv.S,
               session_end=(start + tv.LENGTH) * tv.S, level=signal.level, prior_day=signal.prior_day)

    def skip(reason):
        exclusions[f"{signal.source}/{setup}/{reason}"] += 1

    if len(minute) != 30 or len(trigger) != 5 or None in minute or None in trigger:
        return skip("incomplete_features")
    market = SimpleNamespace(contract=contract, coverage_started_at=datetime.fromtimestamp(start, UTC),
                             bars={"1m": minute, "15s": trigger})
    features = quant_features.compute(market, datetime.fromtimestamp(at, UTC), side)
    if not features:
        return skip("invalid_features")
    if not tape[sec-tv.GAP:sec, 0].any():
        return skip("stale_last")
    shape = signal.shape if setup.startswith("dalton_") else None
    if reason := tv.entry_check(row, sec, tape, sign, shape):
        return skip(reason)
    price = float(tape[sec, 3]) * tv.TICK
    if setup == "formula26" and not formula26.current(signal.shape, at + 1, price, price):
        return skip("expired_formula")
    replay = tv.replay(*path, start, sec, sign)
    if replay["failure"]:
        return skip(replay["failure"])
    if not row["send"] <= replay["fill_stamp"] < replay["exit_stamp"] <= row["session_end"]:
        return skip("outside_session")
    return {**row, **features, **replay}


def archived():
    """Use the original hash, calendar, timing, execution and fee audit unchanged."""
    frame, days = tv_check.load()
    keep = frame.setup.isin(REUSED) & frame.failure.eq("") & frame.exit_stamp.le(frame.session_end)
    rows = frame.loc[keep].copy()
    rows["rule"] = "archived_" + rows.setup
    rows["prior_day"] = None
    return rows[FIELDS].copy(), days, int(frame.setup.eq("sweep").sum())


def extract(days, exclusions):
    profiles = {item["day"]: item for item in json.loads(PROFILES.read_text("utf8"))}
    seen_days = []
    levels = approx = None
    for day, symbol, tape, quality, *_ in tv.archive():
        if not (quality == 1).all():
            continue
        label = day.isoformat()
        require(2025 <= day.year <= 2026 and label not in CLOSED | EARLY, "Review calendar")
        require(symbol == tv.lead(day) and label in days, "Unknown dated tape")
        seen_days.append(label)
        start = int(datetime.combine(day, time(tv.START), tv.NY).timestamp())
        short, minutes = (tv.bars(tape, start, width) for width in (15, 60))
        contract = paper_contract("NQ", prior_high._expiry(day))
        live = np.flatnonzero(tape[:, 0])
        path = tape[live], live, np.flatnonzero(np.diff(live) > tv.GAP) + 1
        # Earlier value areas always reference the previous cash day of this same contract.
        area, source = approx, APPROX
        if item := profiles.get(label):
            require(levels is not None and levels.day == previous(day) and
                    levels.day.isoformat() == item["previous"] and tv.lead(levels.day) == symbol,
                    "Mismatched prior profile")
            lo, hi = item["tv_low_tick"], item["tv_high_tick"]
            if levels.low <= lo * tv.TICK <= hi * tv.TICK <= levels.high:
                # No POC in the archived profile. Candidate rules read only the two boundaries.
                area = SimpleNamespace(day=levels.day, low=lo, high=hi)
                source = SOURCE
            else:
                exclusions["footprint_outside_prior_contract_range"] += 1
        for signals in (formulas(start, minutes, short),
                        prior_signal(day, start, minutes, short, levels, contract),
                        auctions(day, start, short, tape, area, contract, source)):
            for signal in signals:
                row = record(signal, day, symbol, start, minutes, short, tape, path, contract, exclusions)
                if row:
                    yield row
        levels, approx = prior_levels(day, minutes, short, tape)
    require(seen_days == days, "Replay coverage differs from audited sessions")


def check(frame, source):
    require(frame.id.is_unique and frame.source.eq(source).all(), "Mixed source or duplicate ID")
    require((frame.setup + ":" + frame.side).isin(KEYS).all(), "Inactive setup or direction")
    require(frame.outcome.isin(["TP", "SL", "TIMEOUT"]).all() and
            np.isfinite(frame[[*FEATURES, "net"]].to_numpy(float)).all(), "Missing features or labels")
    require(((frame.stamp + tv.S == frame.send) & (frame.send <= frame.fill_stamp)
             & (frame.fill_stamp <= frame.stamp + tv.GAP * tv.S) & (frame.fill_stamp < frame.exit_stamp)
             & (frame.exit_stamp <= frame.session_end)).all(), "Invalid timeline")
    prior = frame.setup.isin(["prior_high_short", "dalton_acceptance", "dalton_rejection"])
    require((frame.prior_day.notna() == prior).all() and
            (frame.loc[prior, "prior_day"] < frame.loc[prior, "day"]).all(), "Invalid reference day")


def main(out=OUT):
    out.mkdir(exist_ok=True, parents=True)
    base, days, excluded_sweeps = archived()
    exclusions = Counter()
    new = pd.DataFrame(extract(days, exclusions), columns=FIELDS)
    primary = pd.concat([base, new[new.source == SOURCE]], ignore_index=True)
    secondary = new[new.source == APPROX]
    require(not set(secondary.id).intersection(primary.id), "Reused profile opportunity")
    protocol = dict(
        source=SOURCE, first=days[0], last=days[-1], sessions=len(days),
        provenance="Dated NQ OHLCV. No decisions, broker fills, bid/ask or L2. Last as quote proxy. "
                   "Previously used research dates. Signals can overlap.",
        execution="See tv_data/provenance.json. Entry after 1s, 30/30, trading costs and gaps per tv_archive. "
                  "Unresolved, ambiguous and cross-session paths excluded.",
        exclusions=exclusions, sweep_rows_omitted=excluded_sweeps,
        methods={
            "archived": "Only original breakout, sir, breaker_block. No mapping of sweeps or model labels.",
            "formula26": "Classic closed bars from 09:00 NY, first rejection per kind and impulse. "
                         "No dynamic sub-second test or model approval.",
            "prior_high_short": "First qualifying minute, native closed 15s confirmation. Complete same-contract "
                                "prior cash day. 2025 calendar extended via paired_audit.py.",
            "dalton": "Archived TradingView continuous NQ prior footprint boundaries inside prior dated range "
                      "only. Evaluate setups independently. Acceptance requires at least 60% of 30s volume "
                      "in seconds entirely beyond the boundary. Exact intrasecond volume split unknown.",
            "approximate_dalton.csv": "Separate sensitivity only on days lacking eligible prior TV footprint. "
                                       "Prior profile assigns each second's entire volume to its closing tick. "
                                       "Do not mix with records.csv or actual bot decisions.",
        },
        sha256={str(p.relative_to(tv.RESEARCH.parent)): tv.digest(p) for p in [
            Path(__file__).resolve(), tv.HERE / "tv_check.py", tv.OUT / "provenance.json", PROFILES, CALENDAR,
            *(tv.API / "aht" / f"{mod}.py" for mod in ("prior_high", "formula26", "dalton_value",
                                                       "structure_setups", "quant_features"))]},
        files={},
    )
    for name, frame, source in (("records.csv", primary, SOURCE),
                                ("approximate_dalton.csv", secondary, APPROX)):
        check(frame, source)
        frame.sort_values(["stamp", "id"]).to_csv(out / name, index=False)
        counts = (frame.groupby(["setup", "side"]).agg(n=("id", "size"), days=("day", "nunique"))
                  .join(pd.crosstab([frame.setup, frame.side], frame.outcome)).reset_index())
        protocol["files"][name] = dict(sha256=tv.digest(out / name), n=len(frame),
                                       source=source, pairs=counts.to_dict("records"))
        print(name, len(frame), counts.to_string(index=False), sep="\n")
    (out / "provenance.json").write_bytes(encode(protocol))


if __name__ == "__main__":
    main()
