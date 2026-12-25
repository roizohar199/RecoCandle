"""Import an audited snapshot once, outside the live decisions and forward-test tables."""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/api"))
from aht import learning_history as archive  # noqa: E402

Record = dict[str, Any]


def _check(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _unique(pairs: list[tuple[str, Any]]) -> Record:
    record = dict(pairs)
    _check(len(record) == len(pairs), "Duplicate field or entry")
    return record


def load(study: Path) -> list[Record]:
    def read(name: str) -> Record:
        data = json.loads((study / name).read_text(encoding="utf8"), object_pairs_hook=_unique)
        if not isinstance(data, dict):
            raise ValueError("Expected a keyed archive")
        return data

    fills = read("fills.json")
    markets = read("market.json")
    journal = study / "sources/entry-review.sqlite3"
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        logged = {key: json.loads(payload) for key, payload in db.execute("SELECT id,payload FROM entries")}
    _check(bool(fills) and logged.keys() == fills.keys() == markets.keys(), "Incomplete entry reconciliation")
    rows = []
    for key in sorted(fills):
        source, row, market = logged[key], fills[key], markets[key]
        setup = "absorption" if source.get("absorption_confirmation") else source["setup"]
        stamp = datetime.fromisoformat(source["decided_at"])
        _check(
            stamp.utcoffset() is not None
            and key == row["id"] == source["id"]
            and row["order_id"] == str(source["order_id"])
            and row["setup"] == setup
            and row["side"] == source["side"]
            and row["side"] in {"BUY", "SELL"}
            and row["symbol"] == source["symbol"] == "CME_MINI:NQZ2026"
            and row["model"] == source.get("decision_model")
            and row["journal_closed"] is source["closed"]
            and stamp == datetime.fromisoformat(row["decided_at"]),
            "Mismatched archived entry",
        )
        if source["closed"]:
            _check(
                row["closed"] and round(source["gross_pnl_usd"] * 100) == row["gross_cents"],
                "Conflicting journal result",
            )
        elif row["closed"]:
            _check(
                row["origin"] == "broker"
                and bool(row.get("exit_order_id"))
                and row["fee_basis"] == "observed",
                "Missing exit evidence",
            )
        else:
            _check(
                all(row[k] is None for k in ("gross_cents", "net_cents", "fee_cents", "exit_price")),
                "Unresolved order must not be scored",
            )
        if row["net_cents"] is not None:
            quantity = row["quantity"]
            _check(
                row["closed"]
                and type(quantity) is int
                and quantity > 0
                and row["fee_basis"] in ("modeled", "observed")
                and type(row["fee_cents"]) is int
                and row["fee_cents"] >= 0
                and (row["fee_basis"] != "modeled" or row["fee_cents"] == 310 * quantity)
                and row["net_cents"] == row["gross_cents"] - row["fee_cents"]
                and row["gross_cents"]
                == (row["exit_price"] - row["entry_price"])
                * quantity
                * (2000 if row["side"] == "BUY" else -2000),
                "Unverified net amount",
            )
        else:
            _check(
                row["fee_cents"] is None
                and row["fee_basis"] is None
                and (not row["closed"] or row["quantity"] is None),
                "Unexplained missing fee",
            )
        for clock in ("shifted", "raw"):
            variant = market[clock]
            _check(variant["lag_ms"] is None or variant["lag_ms"] >= 0, "Future price")
            for length, field in ((15, "bars_15s"), (60, "bars_1m")):
                for bar in variant[field]:
                    if bar is not None:
                        _check(bar["start_utc_s"] + length <= stamp.timestamp(), "Unclosed candle")
        rows.append(
            dict(
                row,
                market=market,
                reason=source.get("reason"),
                stocks=None,
                model_input=None,
                recorded_breakout=source.get("breakout_confirmation"),
                recorded_absorption=source.get("absorption_confirmation"),
            )
        )
    _check(len({r["order_id"] for r in rows}) == len(rows), "Reused order ID")
    return rows


def install(lab: Path, rows: list[Record]) -> Record:
    target = archive.archive_path(lab)
    checksum = archive.digest(rows)
    if target.exists():
        current = archive.report(lab)
        _check(
            current is not None and current.get("sha256") == checksum,
            "Existing archive differs. No overwrite.",
        )
        return current or {}
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with closing(sqlite3.connect(tmp)) as db, db:
            db.execute(
                "CREATE TABLE archived_entries(id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE,"
                " decided_at TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE manifest(version INTEGER PRIMARY KEY, entries INTEGER NOT NULL,"
                " sha256 TEXT NOT NULL, as_of TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT INTO archived_entries VALUES(?,?,?,?)",
                [(r["id"], r["order_id"], r["decided_at"], archive.canonical(r)) for r in rows],
            )
            db.execute(
                "INSERT INTO manifest VALUES(1,?,?,?)",
                (len(rows), checksum, datetime.now(archive.NY).date().isoformat()),
            )
            _check(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "Damaged database")
        archive._read(tmp, tmp.stat().st_mtime_ns, tmp.stat().st_size)
        # Link the fully verified database atomically. Never replace an existing archive.
        os.link(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    result = archive.report(lab)
    if not result or result["sha256"] != checksum:
        raise ValueError("Could not verify installed history")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("study", type=Path)
    parser.add_argument("--lab", type=Path, default=ROOT / "var/learning.sqlite3")
    parser.add_argument(
        "--install", action="store_true", help="Install the verified history in a separate database"
    )
    args = parser.parse_args()
    rows = load(args.study)
    result = install(args.lab, rows) if args.install else archive.summarize(rows)
    print(json.dumps({k: v for k, v in result.items() if k not in ("groups", "weaknesses")}))
