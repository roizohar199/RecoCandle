"""Closed NQ sessions only. Read the decision journal and NT Last ticks without a broker.

Examples are independent hypothetical 30/30 fills, never account P&L. The frozen
archive supplies the original eligible cohort. Preblocked proposals get a separate
counterfactual ledger, never included in the return value of collect().
"""
import argparse
import csv
import hashlib
import io
import json
import math
import sqlite3
import struct
import zlib
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile

from train import FEATURES, HERE, KEYS, ROOT, Q, encode, np

# isort: split
# train configures the offline replay dependency paths.
import market
from market import DAYS, FEE, NY, C, S, Stream, session, timestamp

from aht.contracts import trading_day
from aht.quant_engine import strategy

ARCHIVE = Q / "results"
JOURNAL = ROOT / "var/learning.sqlite3"
DEFAULT = HERE / "results/daily_examples"
FIELDS = ("day", "id", "setup", "side", "outcome", "net", *FEATURES, "source", "stamp",
          "feature_last_tick", "fill_stamp", "exit_stamp", "gross", "slippage", "commission",
          "snapshot", "send", "cohort", "block")
DISPATCH = C["dispatch_ms"] * S // 1000
TTL = C["ttl_seconds"] * S
TAPE_ERRORS = (OSError, ValueError, IndexError, StopIteration, struct.error)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    Path(tmp.name).replace(path)


def _csv(path, rows):
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    _write(path, out.getvalue().encode("utf-8"))


def _example(r, features, path):
    # Keep 100 ns integer clocks exact even for sparse path columns.
    return dict(day=r["day"], id=r["id"], setup=r["setup"], side=r["side"],
                source="nt", cohort=r["cohort"], block=r.get("block", ""),
                stamp=int(r["stamp"]), snapshot=int(r["snapshot"]), send=int(r["send"]),
                feature_last_tick=int(features["feature_last_tick"]),
                fill_stamp=int(path["fill_stamp"]), exit_stamp=int(path["exit_stamp"]),
                outcome=path["outcome"], net=float(path["net"]), gross=float(path["gross"]),
                slippage=float(path["slippage"]), commission=float(path["commission"]),
                **{k: float(features[k]) for k in FEATURES})


def _validate(row, through):
    a, b = session(row["day"])
    event = row["outcome"]
    if (row["day"] > through or event not in ("TP", "SL", "TIMEOUT")
            or f"{row['setup']}:{row['side']}" not in KEYS or row["source"] != "nt"
            or row["cohort"] not in ("archive", "replay", "blocked")
            or bool(row["block"]) != (row["cohort"] == "blocked")
            or not all(math.isfinite(row[k]) for k in (*FEATURES, "net", "gross"))):
        raise ValueError(f"Invalid example {row['id']}")
    if not (a <= row["feature_last_tick"] < row["stamp"] < row["send"]
            < row["fill_stamp"] <= row["exit_stamp"] < b
            and a <= row["snapshot"] <= row["stamp"]
            and row["send"] == row["stamp"] + DISPATCH and row["fill_stamp"] <= row["snapshot"] + TTL):
        raise ValueError(f"Invalid chronology {row['id']}")
    if (row["commission"] != FEE or row["slippage"] != (1 if event == "TP" else 2) * C["tick_usd"]
            or row["net"] != round(row["gross"] - row["slippage"] - FEE, 2)):
        raise ValueError(f"Invalid replay costs {row['id']}")


def _archived(through, skipped):
    # Pin the two input files to the frozen pair study independently of mutable
    # reports or deployed artifacts. The dates, contract and slip differ elsewhere.
    manifest = json.loads((HERE / "results/manifest.json").read_bytes())
    expected = {PureWindowsPath(k).as_posix(): v for k, v in manifest.items()}
    for file in (ARCHIVE / "features.csv", ARCHIVE / "paths.csv"):
        if market.digest(file) != expected[file.relative_to(ROOT).as_posix()]:
            raise ValueError(f"Changed frozen input {file.name}")
    with (ARCHIVE / "features.csv").open(encoding="utf-8-sig", newline="") as file:
        features = {r["id"]: r for r in csv.DictReader(file) if r["day"] <= through}
    rows = []
    with (ARCHIVE / "paths.csv").open(encoding="utf-8-sig", newline="") as file:
        for p in csv.DictReader(file):
            if p["day"] > through or p["slip"] != "1":
                continue
            x = features.pop(p["id"])
            if x["day"] != p["day"] or x["day"] not in DAYS or x["reason"]:
                raise ValueError("Mismatched archived replay")
            if p["failure"]:
                skipped["archive_" + p["failure"]] += 1
            else:
                rows.append(_example(dict(x, cohort="archive"), x, p))
    if features:
        raise ValueError("Missing one-tick path in archive")
    return rows


def _stamp(value):
    if datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError("Missing time zone")
    return timestamp(value)


def _candidate(key, s, evidence):
    quote, context = evidence["quote"], evidence["context"]
    side = {"BUY": "LONG", "SELL": "SHORT"}[s["side"]]
    formula = s.get("formula26") is True or evidence["output"].get("formula26") is True
    setup = strategy(s.get("setup"), s["model"], formula=formula)
    at = _stamp(s["decided_at"])
    snap = _stamp(quote["timestamp"])
    day = trading_day(datetime.fromisoformat(s["decided_at"])).isoformat()
    send = at + DISPATCH
    start, end = session(day)
    if key != s["decision_id"] or f"{setup}:{side}" not in KEYS:
        raise ValueError("Unknown decision or pair")
    if not start <= snap <= at <= send < end or send >= snap + TTL:
        raise ValueError("Stale or out-of-session decision")
    vote = context.get("quant_engine")
    if vote and (vote.get("signal_id") != key or vote.get("setup") != setup or vote.get("side") != side):
        raise ValueError("Captured vote does not match decision")
    if formula and (not quote.get("formula26") or s["setup"] != "reversal"):
        raise ValueError("Unconfirmed formula")
    confirmations = [context.get("structure_setup"), quote.get("absorption_setup")]
    if formula:
        confirmations.append(quote["formula26"])
    if (any(item and item["confirmed_at"] * S > at for item in confirmations)
            or (context.get("confirmation") or {}).get("bar_closed_at", 0) * S > at
            or (context.get("prior_high") and _stamp(context["prior_high"]["closed_at"]) > at)):
        raise ValueError("Future confirmation")
    blocked = s["eligible"] is False
    return dict(id=key, day=day, stamp=at, send=send, snapshot=snap, side=side, setup=setup,
                model=s["model"], structure=context.get("structure_setup"),
                absorption=quote.get("absorption_setup"), cohort="blocked" if blocked else "replay",
                block=(s.get("block") or "unspecified") if blocked else "")


def _pending(through, skipped):
    by_day = defaultdict(list)
    # The journal's day is the New York calendar date, not the session date.
    first = date.fromisoformat(DAYS[0]) - timedelta(days=1)
    sql = """SELECT id,summary,evidence FROM decisions WHERE day BETWEEN ? AND ? AND json_valid(summary)
             AND json_extract(summary,'$.side') IN ('BUY','SELL') ORDER BY decided_at,id"""
    with closing(sqlite3.connect(JOURNAL.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        for key, raw, blob in db.execute(sql, (first.isoformat(), through)):
            try:
                s = json.loads(raw)
                day = trading_day(datetime.fromisoformat(s["decided_at"]))
                if day.isoformat() > through or day.isoformat() < DAYS[0] or day.weekday() >= 5:
                    continue
                if s["eligible"] is True and day.isoformat() in DAYS:
                    continue  # Keep the entire frozen cohort, including its exclusions, fixed.
                if (s["expiry"] != C["expiry"] or s.get("instrument", "NQ") != "NQ"
                        or s["mode"] != "desktop_continuous" or type(s["eligible"]) is not bool):
                    skipped["outside_scope"] += 1
                    continue
                row = _candidate(key, s, json.loads(zlib.decompress(blob)))
            except (KeyError, ValueError, TypeError, AttributeError, zlib.error):
                skipped["invalid_or_stale_decision"] += 1
                continue
            when = datetime.fromtimestamp(row["send"] / S, NY)
            if (not row["block"] and s["model"] in ("gpt-4.1-mini-2025-04-14", "gpt-6.2-astra")
                    and row["setup"] in ("breakout", "other")
                    and (when.hour >= 18 or when.hour * 60 + when.minute < 570)):
                skipped["overnight_gate"] += 1
                continue
            by_day[row["day"]].append(row)
    return by_day


def _dispatch_check(stream, r):
    # ROI uses the absorption check, while the two Dalton patterns use the same
    # StructureEntry validity window and bar invalidation test as SIR and breaker.
    gate = dict(r, setup="absorption") if r["setup"] == "roi_nq" else dict(r)
    reason = stream.valid(gate)
    if reason or r["setup"] not in ("dalton_acceptance", "dalton_rejection"):
        return reason
    entry = market.StructureEntry(**r["structure"])
    buy = r["side"] == "LONG"
    if (entry.side != ("BUY" if buy else "SELL") or entry.setup != r["setup"]
            or entry.confirmed_at * S > r["stamp"]):
        return "invalid_confirmation"
    i = int(stream.t.searchsorted(r["send"], side="right")) - 1
    left = stream.t.searchsorted(stream.t[i] // (15 * S) * (15 * S))
    bar = stream.p[left:i + 1] / 4
    breached = bar.min() <= entry.invalidation if buy else bar.max() >= entry.invalidation
    quote = (stream.ask[i] if buy else stream.bid[i]) / 4
    if breached or not entry.actionable(r["send"] / S, bar[-1], quote, C["tick"]):
        return "structure_expired"
    return ""


def _replay(stream, proposals):
    rows, skipped = [], Counter()
    for r in proposals:
        # A blocked candidate is strictly a what-if and bypasses the rejected gate.
        if not r["block"]:
            try:
                reason = _dispatch_check(stream, r)
            except (AssertionError, TypeError, KeyError, ValueError):
                reason = "invalid_confirmation"
            if reason:
                skipped[reason] += 1
                continue
        prefix = "blocked_" if r["block"] else ""
        x = stream.features(r, previous=None)
        if x is None or not all(math.isfinite(x[k]) for k in FEATURES):
            skipped[prefix + "feature_gap"] += 1
            continue
        path = stream.replay(r, slip=1)
        if path["failure"]:
            skipped[prefix + path["failure"]] += 1
            continue
        rows.append(_example(r, x, path))
    return rows, skipped


def _verified_cache(cache, fingerprint, proposals):
    """Require identical decisions and replay rules, including for missing tapes."""
    if not cache.is_file():
        return None
    try:
        prior = json.loads(cache.read_bytes())
        checksum = prior.pop("checksum")
        if (prior["fingerprint"] != fingerprint or checksum != hashlib.sha256(encode(prior)).hexdigest()
                or not prior["tapes"] or len(prior["rows"]) + sum(prior["skipped"].values()) != len(proposals)):
            return None
        expected = {p["id"]: p for p in proposals}
        for row in prior["rows"]:
            p = expected.pop(row["id"])
            if any(row[k] != p[k] for k in ("day", "setup", "side", "stamp", "snapshot", "send", "block", "cohort")):
                return None
            _validate(row, p["day"])
        return prior
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return None


def _session_rows(day, proposals, dest):
    # Separate decision identity from tick provenance. NT can age out old hourly
    # files. Only previously resolved rows from a verified replay may survive that.
    fingerprint = hashlib.sha256(encode([day, proposals, C, market.digest(Path(__file__)),
                                         market.digest(Path(market.__file__))])).hexdigest()
    cache = dest / "sessions" / (day + ".json")
    prior = _verified_cache(cache, fingerprint, proposals)
    try:
        paths = market.sources(day)
        tapes = {p.name: market.digest(p) for p in paths}
    except TAPE_ERRORS as exc:
        if prior is None:
            raise
        # An observed correction invalidates the old result, even when some
        # other hour is missing. Retry once the complete session is available.
        for name, digest in prior["tapes"].items():
            path = market.SOURCE / name
            if Path(name).name != name or (path.is_file() and market.digest(path) != digest):
                raise
        return prior["rows"], prior["skipped"], str(exc) or type(exc).__name__
    if prior and prior["tapes"] == tapes:
        return prior["rows"], prior["skipped"], None
    ticks = np.concatenate([np.fromiter(market.decode(p), dtype=market.TICK_DTYPE) for p in paths])
    stream = Stream(ticks, *session(day))
    rows, skipped = _replay(stream, proposals)
    if any(market.digest(p) != tapes[p.name] for p in paths):
        raise ValueError("NT tick files changed during replay")
    payload = dict(fingerprint=fingerprint, tapes=tapes, rows=rows, skipped=skipped)
    _write(cache, encode(dict(payload, checksum=hashlib.sha256(encode(payload)).hexdigest())))
    return rows, skipped, None


def collect(as_of: date, dest: Path = DEFAULT) -> Path:
    """Return the eligible-only CSV through the last closed session on or before as_of."""
    now = datetime.now(UTC)
    through = min(as_of, now.astimezone(NY).date())
    if now.timestamp() * S < session(through.isoformat())[1]:
        through -= timedelta(days=1)
    cutoff = through.isoformat()
    skipped, unavailable = Counter(), {}
    blocked_unavailable, cached_unavailable = {}, {}
    rows = _archived(cutoff, skipped)
    for day, proposals in _pending(cutoff, skipped).items():
        try:
            resolved, missing, cache_reason = _session_rows(day, proposals, dest)
        except TAPE_ERRORS as exc:
            eligible = sum(not p["block"] for p in proposals)
            target = unavailable if eligible else blocked_unavailable
            target[day] = dict(candidates=len(proposals), eligible=eligible, reason=str(exc) or type(exc).__name__)
            continue
        if cache_reason:
            cached_unavailable[day] = dict(candidates=len(proposals), resolved=len(resolved), reason=cache_reason)
        rows.extend(resolved)
        skipped.update(missing)
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate decision IDs across replay ledgers")
    rows.sort(key=lambda r: (r["stamp"], r["id"]))
    for row in rows:
        _validate(row, cutoff)
    examples = [r for r in rows if not r["block"]]
    blocked = [r for r in rows if r["block"]]
    counts = Counter(f"{r['setup']}:{r['side']}" for r in examples)
    audit = dict(as_of=as_of.isoformat(), through=cutoff, instrument=C["instrument"], slip=1, fee=FEE,
                 eligible=len(examples), blocked=len(blocked), skipped=skipped, unavailable=unavailable,
                 blocked_unavailable=blocked_unavailable, cached_unavailable=cached_unavailable,
                 by_pair={k: counts[k] for k in KEYS}, by_day=Counter(r["day"] for r in examples))
    _csv(dest / "blocked.csv", blocked)
    _write(dest / "audit.json", encode(audit))
    _csv(dest / "examples.csv", examples)
    return dest / "examples.csv"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    print(collect(parser.parse_args().as_of))
