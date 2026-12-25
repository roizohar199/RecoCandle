"""Daily NQ scoring-model updates. The subprocess cannot issue orders or enable filtering."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .quant_engine import KEYS, THRESHOLD, QuantEngine, _valid
from .quant_features import FEATURES

Record = dict[str, Any]
SCHEMA = "nq-independent-telemetry-v1"
LOG = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "research/nq-quant/pairs/learn_daily.py"


def closed_through(now: datetime) -> date:
    if now.utcoffset() is None:
        raise ValueError("The session clock must have an offset")
    local = now.astimezone(NY)
    d = local.date()
    close = time(13, 20) if d == date(2026, 12, 24) else time(17, 5)
    if local.time() < close:
        d -= timedelta(days=1)
    while d.weekday() > 4 or d == date(2026, 12, 25):
        d -= timedelta(days=1)
    return d


def validate_snapshot(pack: Record, base: str, floor: date) -> None:
    report = pack["learning"]
    groups, archive = pack["groups"], pack["archive"]
    if (
        pack["schema"] != SCHEMA
        or pack["base"] != base
        or pack["filters"] != 0
        or pack["source"] != "nt"
        or pack["archive_source"] != "tv_1s_technical_proxy"
        or pack["instrument"] != "NQ"
        or pack["expiry"] != "2027-03"
        or pack["ticks"] != 30
        or pack["threshold"] != THRESHOLD
        or pack["features"] != list(FEATURES)
        or not floor <= date.fromisoformat(pack["last_day"]) <= date.fromisoformat(report["through"])
        or datetime.fromisoformat(report["updated_at"]).utcoffset() is None
        or report["status"] != ("waiting" if report["pending_days"] else "ready")
        or set(groups) != set(KEYS)
        or set(archive) not in (set(), set(KEYS))
        or set(archive) != set(pack["archive_metrics"])
        or pack["detector_source"] != "nt_detector_proxy"
        or set(pack["detectors"]) not in (set(), set(KEYS))
        or set(pack["detectors"]) != set(pack["detector_metrics"])
        or report["trained"] != sum("coef" in v for v in groups.values())
        or report["calibrated"] != sum("temperature" in v for v in groups.values())
        or not report["trained"]
        or [row["key"] for row in report["groups"]] != list(KEYS)
    ):
        raise ValueError("Incompatible telemetry registry")
    for row in report["groups"]:
        key = row["key"]
        if row["archive_n"] != archive.get(key, {}).get("n", 0):
            raise ValueError("Archive count mismatch")
        _check_group(groups[key], row)
        prior = groups[key]["sample_prior"]
        if prior is not None:
            probabilities = [prior[k] for k in ("p_tp", "p_sl", "p_timeout")]
            if (
                not row["n"]
                or not all(0 <= p <= 1 for p in probabilities)
                or not math.isclose(sum(probabilities), 1)
                or not math.isfinite(prior["ev"])
                or set(prior) != {"p_tp", "p_sl", "p_timeout", "ev", "prior_mass", "prior_payoffs"}
            ):
                raise ValueError("Invalid per-pair sample")
        if archive:
            _check_group(archive[key], pack["archive_metrics"][key])
        if row["detector_n"] != pack["detectors"].get(key, {}).get("n", 0):
            raise ValueError("Detector count mismatch")
        if pack["detectors"]:
            _check_group(pack["detectors"][key], pack["detector_metrics"][key])


def _check_group(group: Record, row: Record) -> None:
    status = "calibrated" if "temperature" in group else "trained" if "coef" in group else "insufficient"
    if (
        not _valid(group)
        or row["state"] != status
        or group["n"] != row["n"]
        or group["days"] != row["days"]
        or any(group["counts"].get(label, 0) != row[label.lower()] for label in ("TP", "SL", "TIMEOUT"))
    ):
        raise ValueError("Group and report disagree")
    if status == "calibrated" and (
        row["reason"] != "verified"
        or row["calibration_n"] < 12
        or row["test_n"] < 12
        or row["test_start"] <= row["calibration_end"]
        or not 0 <= row["brier_calibrated"] < row["brier_raw"] <= 1
        or row["candidate_temperature"] != group["temperature"]
    ):
        raise ValueError("Invalid calibration evidence")


def read_snapshot(marker: Path, base: str, floor: date) -> Record | None:
    ref = marker.with_name("nq-pairs.learned")
    if not ref.is_file():
        return None
    digest = ref.read_text("ascii").strip()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid reference")
    path = ref.with_name(digest + ".json")
    if path.stat().st_size > 1_000_000:
        raise ValueError("Artifact too large")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Damaged artifact")
    pack: Record = json.loads(raw)
    validate_snapshot(pack, base, floor)
    if date.fromisoformat(pack["learning"]["through"]) > closed_through(datetime.now(UTC)):
        raise ValueError("Session not settled")
    pack["digest"] = digest
    return pack


async def rebuild(day: date) -> None:
    # Isolate CPU and scientific dependencies from the live loop and avoid a new console on Windows.
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0
        )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "AHT_"))}
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        str(SCRIPT),
        "--through",
        day.isoformat(),
        "--publish-telemetry",
        cwd=ROOT,
        creationflags=flags,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _, errors = await asyncio.wait_for(proc.communicate(), timeout=1800)
        if proc.returncode:
            LOG.warning("Per-pair training failed: %s", (errors or b"")[-350:].decode("utf8", "replace"))
            raise ValueError("Training unsuccessful")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def run(engine: QuantEngine, marker: Path) -> None:
    """One cumulative catch-up on startup, then after each close. No duplicate session workers."""
    retry_at = 0.0
    while True:
        due = closed_through(datetime.now(UTC))
        delay = 60
        try:
            pending = engine.learning and engine.learning.get("pending_days")
            if (
                not engine.learning
                or engine.learning["through"] < due.isoformat()
                or (pending and asyncio.get_running_loop().time() >= retry_at)
            ):
                if engine.learning:
                    engine.learning["status"] = "running"
                await rebuild(due)
                # Small verified JSON only. Swap on the event-loop thread between decisions.
                if (
                    not engine.refresh_learning(marker)
                    or not engine.learning
                    or engine.learning["through"] != due.isoformat()
                ):
                    raise ValueError("Did not receive the requested snapshot")
                retry_at = asyncio.get_running_loop().time() + 3600
        except Exception as error:
            if engine.learning:
                engine.learning["status"] = "failed"
            LOG.warning("Per-pair estimates retained, will retry (%s)", type(error).__name__)
            delay = 900
        await asyncio.sleep(delay)
