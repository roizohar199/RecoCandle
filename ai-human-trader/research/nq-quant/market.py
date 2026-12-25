"""Local, single-contract simulation. No connection to a running platform."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import zlib
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EDGE = HERE.parent / "nq-mnq-bot-edge"
sys.path[:0] = [str(ROOT / "apps/api"), str(EDGE / "2026-12-20/time-machine")]
from replay import SECOND as S, GAP, TICK_DTYPE, decode, timestamp
from aht.setup_breakouts import short_breakout_confirmations
from aht.desktop_risk import plan, prices
from aht.contracts import paper_contract
from aht.structure_setups import StructureEntry
from aht.absorption import AbsorptionSignal

C = json.loads((HERE / "protocol.json").read_text(encoding="utf-8"))
DAYS = C["sessions"]
FEATURES = sum(C["feature_groups"].values(), [])
NY = ZoneInfo(C["timezone"])
IL = ZoneInfo("Asia/Jerusalem")
FEE = round(sum(C["fee_usd"].values()), 2)
SOURCE = Path.home() / "Documents/NinjaTrader 8/db/tick" / C["instrument"]
RISK = plan(paper_contract("NQ", C["expiry"]), str(C["quantity"]), None, nq_fixed_30=True)
assert RISK and RISK["stop_ticks"] == RISK["target_ticks"] == C["bracket_ticks"] == 30
assert GAP == C["max_gap_seconds"] * S and C["tick"] == 0.25 and C["tick_usd"] == 5
assert C["enabled"] is False and C["mode"] == "offline" and C["quantity"] == 1


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def iso(t):
    return datetime.fromtimestamp(int(t) / S, UTC).isoformat(timespec="microseconds")


def session(day):
    d = date.fromisoformat(day)
    a = datetime.combine(d - timedelta(days=1), time(18), NY)
    b = datetime.combine(d, time.fromisoformat(C["early_close"].get(day, "17:00")), NY)
    return int(a.timestamp()) * S, int(b.timestamp()) * S


def sources(day):
    a, b = session(day)
    dates = sorted({datetime.fromtimestamp(s / S, IL).strftime("%Y%m%d") for s in (a, b - 1)})
    paths = []
    for prefix in dates:
        for p in sorted(SOURCE.glob(prefix + "*.Last.ncd")):
            t = next(decode(p)).stamp
            if a <= t < b:
                paths.append((t, p))
    if [t // (3600 * S) for t, p in paths] != list(range(a // (3600 * S), (b + 3600 * S - 1) // (3600 * S))):
        raise ValueError(f"Incomplete hourly inventory {day}")
    return [p for t, p in paths]


def read_decisions():
    rows = []
    tally = Counter()
    uri = (ROOT / "var" / "learning.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for key, text, blob in db.execute(
            "SELECT id,summary,evidence FROM decisions WHERE day BETWEEN '2026-12-13' AND '2026-12-24' ORDER BY decided_at,id"
        ):
            s = json.loads(text)
            if s["expiry"] != C["expiry"]:
                continue
            if not s["eligible"]:
                tally["wait" if s["side"] == "WAIT" else "preblocked"] += 1
                continue
            assert s["side"] in ("BUY", "SELL") and s["decision_id"] == key and s["policy"] == "baseline"
            ev = json.loads(zlib.decompress(blob))
            at = timestamp(s["decided_at"])
            t = datetime.fromtimestamp(at / S, NY)
            day = (t.date() + timedelta(days=int(t.hour >= 18))).isoformat()
            if day not in DAYS:
                continue
            snap = timestamp(ev["quote"]["timestamp"])
            assert snap <= at
            setup = s["setup"]
            if ev["output"].get("formula26") and ev["quote"].get("formula26"):
                setup = "formula26"
            ctx = ev["context"]
            evt = ctx.get("confirmation") or {}
            if evt:
                assert evt["bar_closed_at"] * S <= at
            send = at + C["dispatch_ms"] * S // 1000
            dt = datetime.fromtimestamp(send / S, NY)
            reason = ""
            if s["mode"] != "desktop_continuous":
                reason = "observation_mode"
            elif (
                s["model"] in ("gpt-4.1-mini-2025-04-14", "gpt-6.2-astra")
                and setup in ("breakout", "other")
                and (dt.hour >= 18 or dt.hour * 60 + dt.minute < 570)
            ):
                reason = "overnight_gate"
            elif send >= snap + C["ttl_seconds"] * S:
                reason = "expired"
            elif not session(day)[0] <= at <= send < session(day)[1]:
                reason = "outside_session"
            rows.append(
                dict(
                    id=key,
                    at=iso(at),
                    day=day,
                    stamp=at,
                    send=send,
                    snapshot=snap,
                    side="LONG" if s["side"] == "BUY" else "SHORT",
                    setup=setup,
                    hour=t.hour,
                    level=evt.get("level"),
                    venue=ctx.get("execution_venue", "unrecorded"),
                    reason=reason,
                    structure=ctx.get("structure_setup"),
                    absorption=ev["quote"].get("absorption_setup"),
                )
            )
    return rows, dict(tally)


def prereg(out):
    rows, tally = read_decisions()
    files = {d: sources(d) for d in DAYS}
    all_files = {p.name: digest(p) for lst in files.values() for p in lst}
    write(
        out / "design.json",
        dict(
            config=C,
            base_sha256=digest(ROOT / "apps/api/aht/lean.py"),
            excluded_before_eligibility=tally,
            eligible=len(rows),
            by_day=dict(Counter(r["day"] for r in rows)),
            eligible_sha256=hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
            hourly=all_files,
        ),
    )
    pd.DataFrame(rows).to_csv(out / "inventory.csv", index=False)
    return rows, files


def ratio(a, b):
    return float(a / b) if b else np.nan


class Stream:
    def __init__(self, tape, start, end):
        self.start, self.end = start, end
        a, b = tape["stamp"].searchsorted([start, end])
        data = tape[a:b]
        t = self.t = data["stamp"].copy()
        self.p, self.bid, self.ask, self.v = (data[k] for k in ("last", "bid", "ask", "size"))
        if (
            not len(t)
            or (np.diff(t) < 0).any()
            or (self.bid > self.ask).any()
            or (self.bid <= 0).any()
            or (self.v <= 0).any()
        ):
            raise ValueError("Invalid NinjaTrader series")
        self.gaps = np.flatnonzero(np.diff(t) > GAP) + 1
        self.cum = np.cumsum(self.v)
        self.pv = np.cumsum(self.p * self.v)
        self.p2v = np.cumsum(self.p.astype(float) ** 2 * self.v)
        self.flow = np.where(
            (self.p >= self.ask) & (self.ask > self.bid),
            self.v,
            np.where((self.p <= self.bid) & (self.ask > self.bid), -self.v, 0),
        )
        self.cvd = self.flow.cumsum()

    def bars(self, cut, width, n):
        boundary = cut // (width * S) * width
        edges = np.arange(boundary - width * n, boundary + 1, width, dtype=np.int64)
        idx = self.t.searchsorted(edges * S)
        return [
            SimpleNamespace(
                time=int(tm),
                open=self.p[i] / 4,
                close=self.p[j - 1] / 4,
                low=self.p[i:j].min() / 4,
                high=self.p[i:j].max() / 4,
                size=self.v[i:j].sum(),
            )
            for tm, i, j in zip(edges, idx, idx[1:])
            if j > i
        ]

    def valid(self, r):
        send = r["send"]
        i = int(self.t.searchsorted(send, side="right")) - 1
        if i < 0 or send - self.t[i] > GAP:
            return "missing_dispatch_quote"
        is_long = r["side"] == "LONG"
        side = "BUY" if is_long else "SELL"
        ask, bid = float(self.ask[i] / 4), float(self.bid[i] / 4)
        if prices(side, bid, ask, RISK) is None:
            return "risk"
        if r["setup"] in ("sir", "breaker_block"):
            if not r.get("structure"):
                return "missing_structure"
            shape = StructureEntry(**r["structure"])
            assert shape.side == side and shape.setup == r["setup"] and shape.confirmed_at * S <= r["stamp"]
            left = self.t.searchsorted(self.t[i] // (15 * S) * (15 * S))
            prices_in_bar = self.p[left : i + 1] / 4
            invalid = (
                prices_in_bar.min() <= shape.invalidation
                if is_long
                else prices_in_bar.max() >= shape.invalidation
            )
            if invalid or not shape.actionable(send / S, self.p[i] / 4, ask if is_long else bid, 0.25):
                return "structure_expired"
        if r["setup"] == "absorption":
            if not r.get("absorption"):
                return "missing_absorption"
            absorption = AbsorptionSignal(**r["absorption"])
            assert absorption.side == side and absorption.confirmed_at * S <= r["stamp"]
            if not absorption.actionable(SimpleNamespace(last=self.p[i] / 4), send / S):
                return "absorption_expired"
        event = short_breakout_confirmations(
            self.bars(int(self.t[i]), 15, 8), self.t[i] / S, self.p[i] / 4, 0.25
        ).get(side)
        if event and send / S - event.bar_closed_at > 45:
            event = None
        r["event"] = event.bar_closed_at * S if event else -1
        if r["setup"] == "breakout":
            if not event:
                return "breakout_no_longer_held"
            if (ask - event.level if is_long else event.level - bid) > 4.0:
                return "breakout_extended"
        return ""

    def features(self, r, previous):
        # Strictly pre-decision Last records. No label, order observation, future bid or bars.
        at = r["stamp"]
        t = datetime.fromtimestamp(at / S, NY)
        idx = int(self.t.searchsorted(at)) - 1
        if idx < 0 or at - self.t[idx] > GAP:
            return None
        i = idx
        p = self.p
        q = p[i] / 4
        sign = 1 if r["side"] == "LONG" else -1
        x = {name: np.nan for name in FEATURES}
        x.update(
            weekday=t.weekday(),
            session_minute=(at - self.start) // (60 * S),
            hour_sin=np.sin(2 * np.pi * t.hour / 24),
            hour_cos=np.cos(2 * np.pi * t.hour / 24),
            rth=int(570 <= t.hour * 60 + t.minute < 960),
            snapshot_age=(at - r["snapshot"]) / S,
            spread=int(self.ask[i] - self.bid[i]),
        )
        if previous is not None:
            x.update(prev_high_dist=previous[0] - q, prev_low_dist=q - previous[1])
        opening = self.start + 930 * 60 * S
        if at >= opening + 1800 * S:
            a, b = self.t.searchsorted([opening, opening + 1800 * S])
            if b > a:
                x.update(or_high_dist=p[a:b].max() / 4 - q, or_low_dist=q - p[a:b].min() / 4)
        vw = self.pv[i] / self.cum[i]
        sd = np.sqrt(max(0, self.p2v[i] / self.cum[i] - vw * vw))
        x.update(vwap_dist=q - vw / 4, vwap_z=ratio(p[i] - vw, sd), cvd=int(self.cvd[i]))
        j, k, l, m = self.t.searchsorted(at - np.array([15, 30, 60, 300]) * S)
        for n, a in zip(("ret_15s", "ret_1m", "ret_5m"), (j, l, m)):
            if a > 0:
                x[n] = ratio(p[i], p[a - 1]) - 1
        if k > 0 and j <= i:
            v = self.v[j : i + 1].sum()
            x.update(
                accel=(p[i] - 2 * p[j - 1] + p[k - 1]) / 4,
                volume_accel=v - self.v[k:j].sum(),
                imbalance_15s=ratio(self.flow[j : i + 1].sum(), v),
                unclassified=1 - ratio(np.abs(self.flow[j : i + 1]).sum(), v),
                tick_rate=(i + 1 - j) / 15,
                trade_intensity=v / 15,
                side_move=sign * (p[i] - p[j - 1]) / 4,
            )
        if m > 0:
            cross = p[m : i + 1] > self.pv[m : i + 1] / self.cum[m : i + 1]
            x.update(
                vwap_slope=(vw - self.pv[m - 1] / self.cum[m - 1]) / 20,
                vwap_cross=np.count_nonzero(np.diff(cross)),
            )
        b = self.bars(at, 60, 30)
        if len(b) >= 3:
            last = b[-1]
            body = last.close - last.open
            hi = max(a.high for a in b[:-1])
            lo = min(a.low for a in b[:-1])
            x.update(
                body=body,
                wick_ratio=(last.high - last.low - abs(body)) / max(0.25, abs(body)),
                high_dist=hi - q,
                low_dist=q - lo,
                room=hi - q if sign > 0 else q - lo,
                vwap_reject=int(last.low <= vw / 4 <= last.high and sign * (last.close - vw / 4) > 0),
                fvg=max(0, last.low - b[-3].high if sign == 1 else b[-3].low - last.high),
            )
            if len(b) >= 15:
                c = np.array([a.close for a in b])
                h = np.array([a.high for a in b])
                low = np.array([a.low for a in b])
                ret = np.diff(np.log(c))
                tr = np.maximum(h[1:], c[:-1]) - np.minimum(low[1:], c[:-1])
                path = np.diff(c[-11:])
                x.update(
                    atr=tr[-14:].mean(),
                    rv=ret.std(),
                    rv_5=ret[-5:].std(),
                    vol_ratio=ratio(ret[-5:].std(), ret.std()),
                    expansion=ratio(tr[-1], tr[-14:].mean()),
                    compression=ratio(h[-5:].max() - low[-5:].min(), h.max() - low.min()),
                    slope=np.polyfit(np.arange(10), c[-10:], 1)[0],
                    efficiency=ratio(abs(path.sum()), np.abs(path).sum()),
                    rel_volume=ratio(b[-1].size, np.mean([a.size for a in b[-15:-1]])),
                )
        short = self.bars(at, 15, 5)
        if len(short) >= 4:
            bar = short[-1]
            top = max(z.high for z in short[-4:-1])
            bottom = min(z.low for z in short[-4:-1])
            ref = top if sign > 0 else bottom
            level = r.get("level") or ref
            x.update(
                break_strength=sign * (bar.close - ref),
                level_dist=sign * (q - level),
                retest_dist=abs((bar.low if sign > 0 else bar.high) - level),
                sweep=max(
                    0,
                    bottom - bar.low
                    if sign > 0 and bar.close >= bottom
                    else bar.high - top
                    if sign < 0 and bar.close <= top
                    else 0,
                ),
                mss=sign * (bar.close - (short[-2].high if sign > 0 else short[-2].low)),
            )
        v = x["vol_ratio"]
        vol = "unknown" if not np.isfinite(v) else "high" if v >= 1.3 else "low" if v < 0.7 else "normal"
        regime = (
            "unknown"
            if not np.isfinite(x["efficiency"])
            else "expanding"
            if x["expansion"] > 1.5 and abs(x["side_move"]) > 0.5 * x["atr"]
            else "trend"
            if x["efficiency"] >= 0.55
            else "mean_reverting"
            if abs(x["vwap_z"]) > 1 and x["ret_1m"] * x["vwap_dist"] < 0
            else "choppy"
            if x["efficiency"] < 0.18
            else "range"
        )
        return dict(**x, regime=regime, volatility=vol, feature_last_tick=int(self.t[i]))

    def replay(self, r, slip=1):
        # No position crosses a session. Both barriers are measured from the actual simulated fill.
        i = int(self.t.searchsorted(r["send"], side="right"))
        if i <= 0 or i >= len(self.t) or self.t[i] - self.t[i - 1] > GAP:
            return dict(failure="entry_gap")
        if self.t[i] > r["snapshot"] + S * C["ttl_seconds"]:
            return dict(failure="late_fill")
        close = self.end - S * C["liquidate_seconds_before_close"]
        if self.t[i] >= close:
            return dict(failure="too_late")
        sign = 1 if r["side"] == "LONG" else -1
        raw = int(self.ask[i] if sign > 0 else self.bid[i])
        entry = raw + sign * slip
        quotes = self.bid if sign > 0 else self.ask
        gap = int(self.gaps.searchsorted(i, side="right"))
        last = int(self.gaps[gap]) if gap < len(self.gaps) else len(self.t)
        final = int(self.t.searchsorted(close))
        end = min(last, final + 1)
        moves = sign * (quotes[i:end] - entry)
        hits = np.flatnonzero(np.abs(moves) >= 30)
        if len(hits):
            j = i + int(hits[0])
            event = "TP" if moves[hits[0]] >= 30 else "SL"
        elif final < last:
            j, event = final, "TIMEOUT"
        else:
            return dict(
                failure="exit_gap" if last < len(self.t) else "missing_close",
                fill_stamp=int(self.t[i]),
                entry_price=entry / 4,
            )
        exit_ref = entry + sign * 30 if event == "TP" else int(quotes[j])
        exit_price = exit_ref if event == "TP" else exit_ref - sign * slip
        gross = sign * (exit_ref - raw) * 5
        costs = (1 + int(event != "TP")) * slip * 5
        net = round(gross - costs - FEE, 2)
        assert abs(net - (sign * (exit_price - entry) * 5 - FEE)) < 1e-7
        return dict(
            failure="",
            entry_price=entry / 4,
            exit_price=exit_price / 4,
            fill_stamp=int(self.t[i]),
            exit_stamp=int(self.t[j]),
            stop=(entry - 30 * sign) / 4,
            target=(entry + 30 * sign) / 4,
            outcome=event,
            gross=gross,
            slippage=costs,
            commission=FEE,
            net=net,
        )


def prepare(out):
    rows, files = prereg(out)
    complete = []
    ledger = []
    audit = []
    previous = None
    for day, paths in files.items():
        start, end = session(day)
        ticks = np.concatenate([np.fromiter(decode(p), dtype=TICK_DTYPE) for p in paths])
        tm = Stream(ticks, start, end)
        audit.append(
            dict(
                day=day,
                files=len(paths),
                ticks=len(tm.t),
                gaps=len(tm.gaps),
                first=iso(tm.t[0]),
                last=iso(tm.t[-1]),
            )
        )
        for r in rows:
            if r["day"] != day:
                continue
            if not r["reason"]:
                r["reason"] = tm.valid(r)
            if not r["reason"]:
                x = tm.features(r, previous)
                if x is None:
                    r["reason"] = "missing_predecision_tick"
                else:
                    complete.append({**r, **x})
                    for slip in C["slips"]:
                        ledger.append(dict(id=r["id"], day=day, slip=slip, **tm.replay(r, slip)))
        previous = (tm.p.max() / 4, tm.p.min() / 4)
        del tm, ticks
    pd.DataFrame(audit).to_csv(out / "tick_coverage.csv", index=False)
    pd.DataFrame(rows).to_csv(out / "eligibility.csv", index=False)
    pd.DataFrame(complete).to_csv(out / "features.csv", index=False)
    ledger_df = pd.DataFrame(ledger)
    for field in ("exit_stamp", "fill_stamp"):
        ledger_df[field] = pd.array([r.get(field) for r in ledger], dtype="Int64")
    ledger_df.to_csv(out / "paths.csv", index=False)
    print("Prepared", len(complete), "opportunities across", len(files), "sessions", flush=True)
