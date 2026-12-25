"""Replay recorded NQ setups by direction and reconcile verified NinjaTrader fills."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from replay import dump, freeze_tapes, metrics, read_tapes, timestamp, write_csv
from weak_8s import TickConfirmation, evaluate, snapshot_rows

from aht.entry_review import EntryReview
from aht.fill_quality import measure
from aht.learning_replay import ROUND_TURN_FEE_USD
from aht.time_machine_report import SESSION_REPORTS


def journal_setup(entry):
    evidence = entry.get("execution_observation") or {}
    if idea := evidence.get("promoted_idea"):
        return idea.get("id") or idea.get("setup") or entry.get("setup")
    if entry.get("formula26_confirmation"):
        return "formula26"
    if entry.get("decision_model") == "roi_nq_v11":
        return "roi_nq"
    if entry.get("absorption_confirmation"):
        return "absorption"
    return entry.get("setup")


def actual_pair(trial, entry):
    if not entry or trial["status"] != "matched":
        return None
    if (entry.get("side") != trial["side"] or entry.get("symbol", "").split(":")[-1] != "NQH2027"
            or journal_setup(entry) != trial["setup"] or entry.get("closed") is not True):
        return None
    evidence = entry.get("execution_observation") or {}
    protection = evidence.get("native_protection") or {}
    kinds = [leg.get("exit_kind") for leg in protection.get("legs") or []]
    if not kinds:
        kinds = [entry.get("exit_kind")]
    quantity = entry.get("quantity")
    if (protection.get("verified") is not True or quantity != len(kinds)
            or any(kind not in ("Take Profit", "Stop Loss") for kind in kinds)):
        return None
    fill = measure(entry, None)
    if not fill or fill["net_usd"] is None:
        return None
    fees = fill["fees_usd"]
    confirmed = trial["confirm_kind"] in ("TP", "SL", "TIME")
    simulated_fee = ROUND_TURN_FEE_USD * quantity
    return {
        "quantity": quantity, "actual_TP": kinds.count("Take Profit"), "actual_SL": kinds.count("Stop Loss"),
        "actual_account": entry.get("execution_account") or evidence.get("execution_account"),
        "actual_net_usd": fill["net_usd"], "actual_fill_price": fill["fill_price"],
        "decision_to_actual_ticks": fill["decision_to_fill_ticks"], "submit_to_actual_ticks": fill["submit_to_fill_ticks"],
        # Give both Replay entries the actual trade's fee schedule when it is known.
        "now_net_usd": round(trial["now_net_cents"] * quantity / 100 + simulated_fee - fees, 2),
        "confirm_net_usd": round(trial["confirm_net_cents"] * quantity / 100 + simulated_fee - fees, 2)
        if confirmed else 0.0,
        "SL_saved_vs_actual_contracts": kinds.count("Stop Loss") if trial["confirm_kind"] != "SL" else 0,
        "TP_missed_vs_actual_contracts": kinds.count("Take Profit") if trial["confirm_kind"] != "TP" else 0,
        "actual_fees_reported": fill["fees_reported"],
    }


def run(tape, rows, entries):
    trials = [trial for row in rows if (trial := evaluate(tape, row)) is not None]
    for trial in trials:
        pair = actual_pair(trial, entries.get(trial["id"]))
        if pair:
            trial.update({f"paired_{key}": value for key, value in pair.items()})
    return trials


def summarize(trials):
    groups = defaultdict(list)
    for trial in trials:
        groups[trial["setup"], trial["side"], trial["cohort"]].append(trial)
    for (setup, side, cohort), rows in sorted(groups.items()):
        matched = [r for r in rows if r["status"] == "matched"]
        pairs = [r for r in matched if "paired_quantity" in r]
        yield {
            "setup": setup, "side": side, "cohort": cohort, "observed": len(rows), "matched": len(matched),
            "days": len({r["day"] for r in matched}),
            "weak": sum(r["weak"] for r in matched),
            "deadline_skips": sum(r["confirm_kind"] == "deadline" for r in matched),
            "SL_saved": sum(r["now_kind"] == "SL" and r["confirm_kind"] != "SL" for r in matched),
            "TP_missed": sum(r["now_kind"] == "TP" and r["confirm_kind"] != "TP" for r in matched),
            "SL_new": sum(r["now_kind"] != "SL" and r["confirm_kind"] == "SL" for r in matched),
            "TP_new": sum(r["now_kind"] != "TP" and r["confirm_kind"] == "TP" for r in matched),
            **{f"{arm}_{key}": value for arm in ("now", "confirm")
               for key, value in metrics(matched, arm).items()},
            "actual_paired_trades": len(pairs),
            "actual_accounts": ",".join(sorted({r["paired_actual_account"] for r in pairs
                                                if r.get("paired_actual_account")})),
            **{key: round(sum(r[key] for r in pairs), 2) if pairs else None for key in (
                "paired_quantity", "paired_actual_TP", "paired_actual_SL", "paired_actual_net_usd",
                "paired_now_net_usd", "paired_confirm_net_usd",
                "paired_SL_saved_vs_actual_contracts", "paired_TP_missed_vs_actual_contracts",
            )},
            "exclusions": dict(Counter(r["status"] for r in rows if r["status"] != "matched")),
        }


def matchable_rows(rows, entries):
    for row in rows:
        # Indicator-backed ROI decisions are recorded under the generic absorption family.
        if row.get("model") == "roi_nq_v11":
            row = {**row, "setup": "roi_nq"}
        entry = entries.get(row["id"])
        evidence = (entry or {}).get("execution_observation") or {}
        # A WAIT that was superseded by a validated new setup has its own executable
        # direction and decision book in the journal. Keep the original WAIT as well.
        if (row["cohort"] == "wait" and evidence.get("promoted_idea")
                and entry.get("side") in ("BUY", "SELL") and entry.get("symbol", "").split(":")[-1] == "NQH2027"
                and (decided := (evidence.get("decision") or {}).get("observed_at"))):
            yield {**row, "at": decided, "snapshot": entry["decided_at"], "setup": journal_setup(entry),
                   "side": entry["side"], "cohort": "approved"}
        yield row


def publish_session(session, metadata, summary):
    SESSION_REPORTS.mkdir(parents=True, exist_ok=True)
    report = {**metadata, "session_day": session.isoformat(), "published": datetime.now(UTC).isoformat(),
              "rows": summary}
    with NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp", dir=SESSION_REPORTS,
                            delete=False) as stream:
        staging = Path(stream.name)
        json.dump(report, stream, ensure_ascii=False, allow_nan=False)
    try:
        staging.replace(SESSION_REPORTS / f"{session.isoformat()}.json")
    finally:
        staging.unlink(missing_ok=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ledger", type=Path, required=True)
    cli.add_argument("--entries", type=Path, required=True)
    cli.add_argument("--tick-dir", type=Path, required=True)
    cli.add_argument("--days", nargs="+", type=lambda value: date.fromisoformat(value).isoformat(), required=True)
    cli.add_argument("--from-at", default="2026-12-20T23:00:00+00:00")
    cli.add_argument("--before-at", help="End of the evaluation window, with timezone")
    cli.add_argument("--setup", help="Restrict to one journal setup; by default include every recorded setup")
    cli.add_argument("--session-day", type=date.fromisoformat, help="Publish this completed session to the workstation")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    if args.tick_dir.name != "NQ 03-27":
        cli.error("Expected the dated NinjaTrader NQ 03-27 cache")
    if args.session_day and (args.setup or not args.before_at or args.session_day.isoformat() not in args.days):
        cli.error("Publish only an all-setup session with an explicit end and matching session date")
    if args.session_day and timestamp(args.before_at) > timestamp(datetime.now(UTC).isoformat()):
        cli.error("Wait until the session ends before publishing its report")
    start = timestamp(args.from_at)
    end = timestamp(args.before_at) if args.before_at else float("inf")
    entries = {row["id"]: row for row in EntryReview(args.entries).native_entries()}
    rows = [row for row in matchable_rows(snapshot_rows(args.ledger, args.days), entries)
            if start <= timestamp(row["at"]) < end and (not args.setup or row["setup"] == args.setup)]
    if not rows:
        cli.error("No recorded decisions in the requested forward evaluation window")
    directional = [row for row in rows if row["side"] in ("BUY", "SELL")]
    if not directional:
        cli.error(f"{len(rows)} decisions recorded without an attributable direction")
    args.output.mkdir(parents=True)
    files = freeze_tapes(args.tick_dir, directional, args.output)
    tape = TickConfirmation(read_tapes(args.output / "ncd", files))
    trials = run(tape, directional, entries)
    metadata = {
        "days": args.days, "from_at": args.from_at, "before_at": args.before_at,
        "contract": "NQ 03-27", "recorded_decisions": len(rows), "unattributed_wait": len(rows) - len(directional),
        "coverage_by_setup": dict(Counter(row["setup"] for row in directional)),
        "missing_snapshot_by_setup": dict(Counter(row["setup"] for row in directional if not row.get("snapshot"))),
        "ninja_entries_with_decision_id": len({row["id"] for row in directional} & entries.keys()),
    }
    summary = list(summarize(trials))
    dump(args.output / "run.json", {**metadata, "ncd_sha256": files})
    write_csv(args.output / "trials.csv", trials)
    write_csv(args.output / "by-setup-and-side.csv", summary)
    if args.session_day:
        publish_session(args.session_day, metadata, summary)


if __name__ == "__main__":
    main()
