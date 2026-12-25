"""Pair the same recorded model and NQ snapshot with and without ES, offline."""

import argparse
import asyncio
import json
import os
import sqlite3
import zlib
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from openai import APIError, AsyncOpenAI

from aht import es_context, learning_router
from aht.budgeted_openai import AnalysisDeferred
from aht.openai_budget import BudgetGuard
from replay import SECOND, timestamp, write_csv
from replay_es_confirmation import OUTCOMES, compare, read_tape
from weak_8s import DEADLINE, ORDER_DELAY, TickConfirmation


def without_es(trace):
    data = trace["data"]
    return {**trace, "instructions": trace["instructions"].replace(es_context.INSTRUCTION, "", 1),
            "data": {**data, "quote": {key: value for key, value in data["quote"].items() if key != "es_context"}}}


def candidates(db, start, end):
    sql = "SELECT summary,evidence FROM decisions WHERE decided_at>=? AND decided_at<? ORDER BY decided_at,id"
    for raw, blob in db.execute(sql, (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())):
        row = json.loads(raw)
        if row["expiry"] != "2027-03" or row["model"] not in learning_router.OTHER:
            continue
        evidence = json.loads(zlib.decompress(blob))
        trigger = evidence.get("context", {}).get("local_trigger") or {}
        if row["setup"] != "breakout" and trigger.get("setup") != "breakout":
            continue
        side = trigger.get("side") if trigger.get("setup") == "breakout" else row["side"]
        if side in ("BUY", "SELL"):
            yield row, evidence, side


async def run(args):
    coverage = Counter()
    rows = []
    tape = None
    days = {(args.start.date() + timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range(-1, (args.end.date() - args.start.date()).days + 2)}
    load_dotenv(".env")
    client = budget = None
    if args.run_models:
        if os.getenv("AHT_ALLOW_PROVIDER_AI") != "true" or not os.getenv("AHT_OPENAI_BENEFIT_ORG"):
            raise ValueError("A verified workstation OpenAI grant is required")
        budget = BudgetGuard(Path("var/openai-budget.sqlite3"))
        client = AsyncOpenAI(organization=os.environ["AHT_OPENAI_BENEFIT_ORG"], max_retries=0, timeout=7)
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    calls = 0
    try:
        with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db, closing(
            sqlite3.connect(args.cache)
        ) as cache:
            cache.execute("CREATE TABLE IF NOT EXISTS answers_v1 (id TEXT, arm TEXT, answer TEXT, PRIMARY KEY(id, arm))")
            for row, evidence, side in candidates(db, args.start, args.end):
                trace = evidence.get("model_input") or {}
                quote = (trace.get("data") or {}).get("quote") or {}
                if not quote.get("es_context") or es_context.INSTRUCTION not in trace.get("instructions", ""):
                    coverage["missing_saved_es_input"] += 1
                    continue
                if trace.get("model") != row["model"]:
                    coverage["different_recorded_model"] += 1
                    continue
                if tape is None:
                    try:
                        tape = read_tape(args.nq, days, TickConfirmation)
                    except (OSError, ValueError):
                        coverage["nq_tick_files_missing_or_invalid"] += 1
                        break
                snapshot, at = timestamp(quote["timestamp"]), timestamp(row["decided_at"])
                sign = 1 if side == "BUY" else -1
                if not snapshot <= at < snapshot + DEADLINE - ORDER_DELAY or at + 181 * SECOND > timestamp(args.end.isoformat()):
                    coverage["outside_decision_or_exit_window"] += 1
                    continue
                strength = tape.weak(snapshot)
                if strength is None:
                    coverage["weakness_ticks_missing"] += 1
                    continue
                opening, close_price, normal = strength
                if 4 * sign * (close_price - opening) > normal:
                    coverage["not_weak"] += 1
                    continue
                fill = tape.bounded_trade(at, snapshot + DEADLINE, sign)
                if fill["kind"] not in OUTCOMES:
                    coverage["nq_" + fill["kind"]] += 1
                    continue
                identity = row["decision_id"]
                results = dict(cache.execute("SELECT arm,answer FROM answers_v1 WHERE id=?", (identity,)))
                traces = {"es": trace, "without_es": without_es(trace)}
                if int(identity[-1], 16) % 2:
                    traces = dict(reversed(traces.items()))
                for arm, model_input in traces.items():
                    if arm in results or client is None or calls >= args.max_calls:
                        continue
                    try:
                        calls += 1
                        answer = await learning_router.challenge(
                            client, budget, {"model_input": model_input},
                            deadline=datetime.now(UTC) + timedelta(seconds=8), same_model=True,
                        )
                    except AnalysisDeferred as exc:
                        coverage[str(exc)] += 1
                        calls = args.max_calls
                        break
                    except (APIError, ValueError, TimeoutError):
                        coverage["model_replay_incomplete"] += 1
                        break
                    results[arm] = json.dumps(answer)
                    cache.execute("INSERT INTO answers_v1 VALUES (?,?,?)", (identity, arm, results[arm]))
                    cache.commit()
                if len(results) != 2:
                    coverage["eligible_pair_pending"] += 1
                    continue
                trial = {"id": identity, "side": side, "decided_at": row["decided_at"], "model": row["model"]}
                for label, arm in (("baseline", "without_es"), ("with_es", "es")):
                    answer = json.loads(results[arm])
                    outcome = fill if answer["action"] == side and answer["setup"] == "breakout" else {
                        "kind": "no_confirmation", "net_cents": 0}
                    trial.update({f"{label}_action": answer["action"], f"{label}_setup": answer["setup"],
                                  f"{label}_kind": outcome["kind"], f"{label}_net_cents": outcome["net_cents"]})
                rows.append(trial)
    finally:
        if client is not None:
            await client.close()
    summary = [{"side": side, **compare(selected, "with_es")} for side, selected in (
        ("all", rows), ("BUY", [r for r in rows if r["side"] == "BUY"]),
        ("SELL", [r for r in rows if r["side"] == "SELL"]),
    ) if selected]
    report = {"start": args.start.isoformat(), "end": args.end.isoformat(), "coverage": dict(coverage),
              "requested_model_calls": calls, "summary": summary}
    args.output.mkdir(parents=True, exist_ok=False)
    write_csv(args.output / "trials.csv", rows)
    write_csv(args.output / "summary.csv", summary)
    (args.output / "coverage.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("ledger", "nq", "cache", "output"):
        parser.add_argument(f"--{flag}", required=True, type=Path)
    for flag in ("start", "end"):
        parser.add_argument(f"--{flag}", required=True, type=datetime.fromisoformat)
    parser.add_argument("--run-models", action="store_true")
    parser.add_argument("--max-calls", type=int, choices=range(1, 25), default=12, metavar="1..24")
    args = parser.parse_args()
    if args.start.utcoffset() is None or args.end.utcoffset() is None or args.start >= args.end:
        parser.error("Use an increasing window with explicit time zones")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
