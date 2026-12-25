"""Apply prior cash-session value-area gates to archived, simulated NQ outcomes."""

import csv
import hashlib
import io
import json
import sqlite3
import zlib
from collections import Counter
from datetime import datetime, time
from pathlib import Path

from profile_diagnostic import NY, PROJECT, session

PREVIOUS_CASH_DAY = {
    "2026-12-15": "2026-12-14",
    "2026-12-16": "2026-12-15",
    "2026-12-17": "2026-12-16",
    "2026-12-18": "2026-12-17",
}
VARIANTS = ("baseline_same_candidates", "tpo", "volume", "both")


def prior_profiles():
    directory = PROJECT / "var/backtest-structure-setups/sir-new-sessions"
    archive = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    manifest = {row["day"]: row for row in archive["included"]}
    profiles = {}
    for day in PREVIOUS_CASH_DAY.values():
        row = manifest[day]
        tape = directory / f"{day}.npz"
        if row["contract"] != "NQ 03-27" or hashlib.sha256(tape.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"Unexpected contract or archive checksum for {day}")
        profiles[day] = list(session(day, tape, None, include_value_area=True))[-1]
    return profiles


def outside(side, last, band):
    low, high = band
    return last > high if side == "BUY" else last < low


def collect():
    profiles = prior_profiles()
    uri = (PROJECT / "var/learning.sqlite3").as_uri() + "?mode=ro"
    rows = []
    excluded = Counter()
    with sqlite3.connect(uri, uri=True) as db:
        records = db.execute(
            "SELECT summary, evidence, outcome FROM decisions "
            "WHERE day BETWEEN ? AND ? ORDER BY decided_at, id",
            (min(PREVIOUS_CASH_DAY), max(PREVIOUS_CASH_DAY)),
        )
        for summary, evidence, outcome in records:
            candidate = json.loads(summary)
            if (candidate["expiry"] != "2027-03" or candidate["setup"] != "breakout"
                    or candidate["side"] not in ("BUY", "SELL") or candidate["eligible"] is not True):
                continue
            at = datetime.fromisoformat(candidate["decided_at"]).astimezone(NY)
            if not time(9, 30) <= at.time() < time(16):
                continue
            result = json.loads(outcome) if outcome else {}
            fixed = result.get("fixed")
            if result.get("status") != "closed" or not fixed:
                excluded[candidate["day"]] += 1
                continue
            source_day = PREVIOUS_CASH_DAY[candidate["day"]]
            profile = profiles[source_day]
            quote = json.loads(zlib.decompress(evidence))["quote"]
            side, last = candidate["side"], quote["last"]
            tpo = outside(side, last, profile["tpo_value_area"])
            volume = outside(side, last, profile["volume_value_area"])
            rows.append({
                "decided_at_et": at.isoformat(), "day": candidate["day"], "source_day": source_day,
                "side": side, "signal_last": last, "simulated_entry_price": result["entry_price"],
                "exit_kind": fixed["exit_kind"], "simulated_net_usd": fixed["net_usd"],
                "baseline_same_candidates": True, "tpo": tpo, "volume": volume, "both": tpo and volume,
            })
    return rows, excluded


def metrics(rows):
    exit_counts = Counter(row["exit_kind"] for row in rows)
    net = [row["simulated_net_usd"] for row in rows]
    return {
        "candidates": len(rows), "exit_counts": dict(exit_counts),
        "wins": sum(value > 0 for value in net), "losses": sum(value < 0 for value in net),
        "simulated_net_usd": round(sum(net), 2),
    }


def main():
    rows, excluded = collect()
    output = {
        "source": "Recorded lab simulations for eligible NQ 03-27 breakouts in RTH",
        "notes": "Exploratory gate ablation. Strictly outside prior RTH VA in signal direction. "
                 "Frozen decisions, possible overlap, no broker fills. Not a holdout.",
        "excluded_no_valid_fixed_result": dict(excluded),
        "all": {variant: {
            "retained": metrics([row for row in rows if row[variant]]),
            "removed": metrics([row for row in rows if not row[variant]]),
        } for variant in VARIANTS},
        "by_day": {day: {variant: metrics([row for row in rows if row["day"] == day and row[variant]])
                         for variant in VARIANTS} for day in PREVIOUS_CASH_DAY},
    }
    target = Path(__file__).resolve().parent
    (target / "profile-ablation.json").write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    with io.StringIO(newline="") as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        (target / "profile-ablation.csv").write_text(stream.getvalue(), encoding="utf-8", newline="")
    print(json.dumps(output["all"], indent=2))


if __name__ == "__main__":
    main()
