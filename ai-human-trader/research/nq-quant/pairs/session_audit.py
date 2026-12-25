"""Read-only report of a single NQ session. No re-scoring with later data or order routing."""
import argparse
import json
import math
import sqlite3
import sys
import zlib
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# isort: split
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "apps/api"))
from aht.fill_quality import measure  # noqa: E402

NY = ZoneInfo("America/New_York")


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA query_only=ON")
    return closing(db)


def window(day):
    start = datetime.combine(day - timedelta(days=1), time(18), NY)
    close = datetime.combine(day, time(13, 15) if day == date(2026, 12, 24) else time(17), NY)
    return start.astimezone(UTC), close.astimezone(UTC)


def native(context):
    return (context.get("execution_venue") in ("ninjatrader", "ninjatrader_sim101")
            and context.get("execution_account", "Sim101") == "Sim101"
            and context.get("execution_quantity", 1) == 1)


def decisions(db, start, close):
    result = {}
    excluded = Counter()
    has_skips = db.execute("SELECT 1 FROM sqlite_master WHERE name='execution_skips'").fetchone()
    joins = "LEFT JOIN execution_skips s ON s.decision_id=d.id" if has_skips else ""
    detail = "s.detail" if has_skips else "NULL"
    for key, raw, data, skip in db.execute(f"""
            SELECT d.id,d.summary,d.evidence,{detail} FROM decisions d {joins}
            WHERE d.day BETWEEN ? AND ? AND json_extract(d.summary,'$.side') IN ('BUY','SELL')
            ORDER BY d.decided_at,d.id""", (start.astimezone(NY).date().isoformat(), close.date().isoformat())):
        summary = json.loads(raw)
        at = datetime.fromisoformat(summary["decided_at"])
        if not start <= at < close:
            continue
        context = json.loads(zlib.decompress(data))["context"]
        if not native(context) or summary["expiry"] != "2027-03":
            excluded["other_scope"] += 1
            continue
        if "execution_account" not in context or "execution_quantity" not in context:
            excluded["unconfirmed_scope"] += 1
        result[key] = dict(at=at.isoformat(), setup=summary["setup"], side=summary["side"],
                           block=json.loads(skip)["reason"] if skip else summary.get("block"),
                           vote=context.get("quant_engine"))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='quant_ideas'").fetchone():
        for key, raw in db.execute("""SELECT q.id, q.detail FROM quant_ideas q JOIN decisions d ON d.id=q.id
                                     WHERE julianday(d.decided_at)>=julianday(?) AND julianday(d.decided_at)<julianday(?)
                                     AND json_extract(d.summary,'$.expiry')='2027-03'
                                     AND json_extract(d.summary,'$.side')='WAIT'""",
                                   (start.isoformat(), close.isoformat())):
            context = json.loads(raw)
            if context["execution_account"] != "Sim101" or context["execution_quantity"] != 1:
                continue
            score = context["vote"]
            result[key] = dict(at=score["at"], setup=score["setup"],
                               side={"LONG": "BUY", "SHORT": "SELL"}[score["side"]], block=None, vote=score)
    return result, excluded


def advisory_report(db, start, close, fills, detail):
    """Compare the input actually sent to each model with the recorded explanation."""
    counts = Counter()
    examples = {}
    issues = []
    rows = []
    has_peers = db.execute("SELECT 1 FROM sqlite_master WHERE name='lab_confirmations'").fetchone()
    join = "LEFT JOIN lab_confirmations c ON c.id=d.id" if has_peers else ""
    peer = "c.answer" if has_peers else "NULL"
    for key, raw, blob, confirmation in db.execute(f"""
            SELECT d.id,d.summary,d.evidence,{peer} FROM decisions d {join}
            WHERE julianday(d.decided_at)>=julianday(?) AND julianday(d.decided_at)<julianday(?)
            ORDER BY d.decided_at,d.id""", (start.isoformat(), close.isoformat())):
        summary = json.loads(raw)
        evidence = json.loads(zlib.decompress(blob))
        context = evidence["context"]
        if (not native(context) or summary["expiry"] != "2027-03"
                or context.get("execution_account") != "Sim101" or context.get("execution_quantity") != 1):
            continue
        prompt = evidence.get("model_input", {}).get("data", {}).get("quote", {}).get("quant_context")
        if not prompt:
            if summary.get("model", "").startswith("gpt-"):
                counts["no_input"] += 1
            continue
        decision = summary.get("quant_decision")
        if confirmation:
            answer = json.loads(confirmation)
            if answer.get("reviewed_at"):
                decision = answer.get("quant_decision")
        if not decision or not decision.get("effect"):
            issues.append([key, "missing_attribution"])
            continue
        score = prompt["scores"].get(decision.get("key"))
        if (decision.get("score") != score or decision.get("at") != prompt["at"]
                or decision.get("version") != prompt["version"]):
            issues.append([key, "advice_mismatch"])
            continue
        if key in fills:
            obs = fills[key]["execution_observation"]
            field = "prior_model_wait_quant" if decision["action"] == "WAIT" else "quant_decision"
            if obs.get(field) != decision:
                issues.append([key, "entry_advice_mismatch"])
        counts[decision["action"]] += 1
        if score is None:
            counts["no_matching_pair"] += 1
        item = dict(id=key, **decision)
        examples.setdefault(decision["action"], item)
        if detail:
            rows.append(item)
    report = dict(counts=counts, examples=examples, issues=issues)
    if detail:
        report["decisions"] = rows
    return report


def entries(db, start, close):
    rows = {}
    for key, raw in db.execute("""SELECT id,payload FROM entries
              WHERE julianday(decided_at)>=julianday(?) AND julianday(decided_at)<julianday(?)
              ORDER BY decided_at,id""", (start.isoformat(), close.isoformat())):
        row = json.loads(raw)
        context = row.get("execution_observation") or {}
        if (row.get("symbol") == "NQH2027" and row.get("quantity") == 1
                and row.get("execution_account", context.get("execution_account")) == "Sim101"
                and row.get("execution_venue", context.get("execution_venue")) in
                ("ninjatrader", "ninjatrader_sim101")):
            rows[key] = row
    return rows


def classify(vote):
    if not vote or not all(isinstance(vote.get(k), (float, int)) and math.isfinite(vote[k])
                           for k in ("p_tp", "ev")):
        return "missing"
    if not 0 <= vote["p_tp"] <= 1 or vote.get("threshold") != .51:
        return "invalid"
    if vote.get("estimate") == "historical_prior":
        return "prior"
    return "keep" if vote["p_tp"] >= .51 and vote["ev"] > 0 else "skip"


def totals(rows):
    outcomes = Counter(r["exit"] for r in rows)
    complete = all(r["net"] is not None for r in rows)
    return dict(trades=len(rows), TP=outcomes["TP"], SL=outcomes["SL"], other=outcomes["other"],
                net=round(sum(r["net"] for r in rows), 2) if complete else None,
                estimated_fees=sum(not r["reported_fee"] for r in rows),
                missing_net=sum(r["net"] is None for r in rows))


def summarize(signals, fills, exclusions, detail=False):
    counts = Counter()
    examples = {}
    orders = []
    problems = []
    for key, signal in signals.items():
        vote = signal["vote"]
        kind = classify(vote)
        counts[kind] += 1
        if signal.get("block") == "quant_filter" or (vote and vote.get("action") == "REJECT"):
            problems.append([key, "quant_block"])
        if vote and vote.get("action") != "DEFER":
            problems.append([key, "unexpected_action"])
        if kind in ("missing", "invalid"):
            problems.append([key, "missing_score"])
        if vote:
            for field in ("uncertainty", "regime", "signal_id"):
                if vote.get(field) is None:
                    counts["missing_" + field] += 1
            if vote.get("signal_id") not in (key, None):
                problems.append([key, "signal_id_mismatch"])
        examples.setdefault(kind, dict(id=key, at=signal["at"], setup=signal["setup"], side=signal["side"],
                                       p_tp=(vote or {}).get("p_tp"), ev=(vote or {}).get("ev"),
                                       block=signal.get("block"), filled=key in fills))
    for key, row in fills.items():
        signal = signals.get(key)
        vote = (row.get("execution_observation") or {}).get("quant_engine")
        kind = classify(vote)
        if signal is None:
            problems.append([key, "no_matching_decision"])
            kind = "missing"
        elif signal["vote"] != vote or row["side"] != signal["side"]:
            problems.append([key, "decision_fill_mismatch"])
            kind = "missing"
        if not row.get("closed"):
            counts["open"] += 1
            continue
        quality = measure(row, None) or {}
        exit_kind = {"Take Profit": "TP", "Stop Loss": "SL"}.get(row.get("exit_kind"), "other")
        orders.append(dict(id=key, exit=exit_kind, net=quality.get("net_usd"),
                           reported_fee=quality.get("fees_reported", False), score=kind))
    kept = [r for r in orders if r["score"] != "skip"]
    omitted = [r for r in orders if r["score"] == "skip"]
    comparison = dict(actual=totals(orders), filtered_same_fills=totals(kept), omitted=totals(omitted))
    comparison["scored_fills"] = sum(r["score"] in ("skip", "keep") for r in orders)
    comparison["unscored_fills"] = len(orders) - comparison["scored_fills"]
    a, b = comparison["actual"]["net"], comparison["filtered_same_fills"]["net"]
    comparison["net_difference"] = round(b - a, 2) if a is not None and b is not None else None
    if not comparison["scored_fills"]:
        comparison["filtered_same_fills"] = None
        comparison["net_difference"] = None
    output = dict(signals=len(signals), scores=dict(counts), scope=exclusions, examples=examples,
                  issues=problems, trades_by_score=Counter(r["score"] for r in orders), **comparison)
    if detail:
        output.update(decisions=signals, closed_orders=orders)
    return output


def audit(day, directory=ROOT / "var", detail=False):
    start, close = window(day)
    with readonly(directory / "learning.sqlite3") as lab, readonly(directory / "entry-review.sqlite3") as journal:
        signals, excluded = decisions(lab, start, close)
        fills = entries(journal, start, close)
        advisory = advisory_report(lab, start, close, fills, detail)
    return dict(day=day.isoformat(), open_utc=start.isoformat(), close_utc=close.isoformat(),
                advisory=advisory,
                **summarize(signals, fills, excluded, detail))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--detail", action="store_true")
    args = parser.parse_args()
    print(json.dumps(audit(args.day, detail=args.detail), allow_nan=False, indent=2))
