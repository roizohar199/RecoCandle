"""Rebuild the NQ telemetry snapshot from completed local signals. No order or API calls."""

import argparse
import hashlib
import io
import json
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from train import FEATURES, HERE, KEYS, ROOT, THRESHOLD, encode, fit_one, np, pd

# isort: split
import daily_examples
from market import session
from scipy.optimize import minimize_scalar
from scipy.special import softmax

from aht.quant_learning import SCHEMA, closed_through, validate_snapshot

DATA = HERE / "results/daily_examples"
OUT = HERE / "results/independent"
TV = HERE / "results/tv_supplement/records.csv"
DETECTOR = HERE / "results/nt_supplement/records.csv"
MARKER = ROOT / "var/quant/nq-pairs.enabled"
LABELS = ("SL", "TIMEOUT", "TP")
TV_SOURCE = "tv_1s_technical_proxy"
DETECTOR_SOURCE = "nt_detector_proxy"


def atomic(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(raw)
    Path(tmp.name).replace(path)


def sample_prior(data):
    """No pooling. One fixed symmetric pseudocount for a 30/30 bracket (half each side)."""
    if not len(data):
        return None
    n = len(data)
    p = {k: (int(data.outcome.eq(k).sum()) + (0 if k == "TIMEOUT" else 0.5)) / (n + 1) for k in LABELS}
    # At the simulated fill a TP pays 150-5.14, a stop with one adverse tick costs 155+5.14.
    means = {"TP": 144.86, "SL": -160.14, "TIMEOUT": 0.0}
    means.update({k: float(v) for k, v in data.groupby("outcome").net.mean().items()})
    return dict(
        p_tp=p["TP"],
        p_sl=p["SL"],
        p_timeout=p["TIMEOUT"],
        ev=sum(p[k] * means[k] for k in LABELS),
        prior_mass=n + 1,
        prior_payoffs=means,
    )


def held_out(model, test):
    matrix = test[list(FEATURES)].to_numpy(dtype=float)
    z = (matrix - model["mean"]) / model["scale"]
    logits = z @ np.array(model["coef"]).T + model["intercept"]
    if logits.shape[1] == 1:
        logits = np.column_stack((np.zeros(len(test)), logits[:, 0]))
    # Do not add a synthetic timeout logit if the training fold has never seen one.
    return logits


def calibrate(group, data):
    """Pair-only expanding folds. Use out-of-time forecasts from strictly older sessions."""
    detail = dict(
        calibration_n=0,
        test_n=0,
        brier_raw=None,
        brier_calibrated=None,
        brier_frequency=None,
        candidate_temperature=None,
        reason="need_calibration",
    )
    sessions = sorted(data.day.unique())
    predictions = []
    # At most 20 blocks per large archive. Each model sees only strictly earlier sessions.
    for days in np.array_split(sessions, min(20, len(sessions))):
        earlier = data[data.day < days[0]]
        if len(earlier) < 30 or earlier.day.nunique() < 3:
            continue
        fold = fit_one(earlier)
        if "coef" not in fold:
            continue
        test = data[data.day.isin(days)]
        if int(earlier.exit_stamp.max()) >= int(test.stamp.min()):
            raise ValueError("Exit label crosses a chronological boundary")
        # An unobserved outcome cannot get a learned logit from a later session.
        scores = np.full((len(test), len(LABELS)), -np.inf)
        scores[:, [LABELS.index(cls) for cls in fold["classes"]]] = held_out(fold, test)
        predictions.append((test, scores, np.full(len(test), earlier.outcome.eq("TP").mean())))
    if not predictions:
        return detail
    frame = pd.concat([p[0] for p in predictions], ignore_index=True)
    logits = np.concatenate([p[1] for p in predictions])
    prior = np.concatenate([p[2] for p in predictions])
    days = sorted(frame.day.unique())
    # Fixed chronological rule. First half of out-of-fold sessions fits temperature.
    # Final half verifies it without using those outcomes for optimization.
    boundary = days[(len(days) - 1) // 2]
    n = int(frame.day.le(boundary).sum())
    detail.update(
        calibration_n=n,
        test_n=len(frame) - n,
        calibration_end=boundary,
        test_start=days[(len(days) + 1) // 2] if len(days) > 1 else None,
    )

    def adequate(part):
        return len(part) >= 12 and part.day.nunique() >= 2 and {"SL", "TP"} <= set(part.outcome)

    if not adequate(frame.iloc[:n]):
        return detail
    y = np.array([LABELS.index(x) for x in frame.outcome])

    def loss(t):
        p = softmax(logits[:n] / t, axis=1)[np.arange(n), y[:n]]
        return float(-np.log(p.clip(1e-15, 1)).mean())

    result = minimize_scalar(loss, bounds=(0.5, 3), method="bounded")
    if not result.success:
        raise ValueError("Calibration did not converge")
    t = float(result.x)
    detail.update(candidate_temperature=t, reason="need_test")
    if not adequate(frame.iloc[n:]):
        return detail
    actual = frame.iloc[n:].outcome.eq("TP").to_numpy(dtype=float)

    def brier(p):
        return float(np.mean((p - actual) ** 2))

    raw, adjusted = [softmax(logits[n:] / v, axis=1)[:, LABELS.index("TP")] for v in (1.0, t)]
    a, b = brier(raw), brier(adjusted)
    detail.update(
        brier_raw=a, brier_calibrated=b, brier_frequency=brier(prior[n:]), reason="calibration_not_better"
    )
    # This checks probability error only. It never authorizes a veto or an entry.
    if b + 1e-9 < a:
        group["temperature"] = t
        detail.update(reason="verified")
    return detail


def learn(frame, source, through):
    if (
        source not in ("nt", TV_SOURCE, DETECTOR_SOURCE)
        or not frame.source.eq(source).all()
        or frame.id.duplicated().any()
        or frame.id.isna().any()
        or not frame.outcome.isin(LABELS).all()
        or not frame.day.le(through).all()
        or not np.isfinite(frame[[*FEATURES, "net"]].to_numpy(dtype=float)).all()
        or not ((frame.stamp < frame.fill_stamp) & (frame.fill_stamp <= frame.exit_stamp)).all()
    ):
        raise ValueError("Unknown, duplicate, unresolved or future examples")
    if source == "nt" and (frame.block.notna().any() or not (frame.feature_last_tick < frame.stamp).all()):
        raise ValueError("Blocked sample or future features")
    if source != "nt" and not (frame.exit_stamp <= frame.session_end).all():
        raise ValueError("Incomplete auxiliary exit")
    for day, sample in frame.groupby("day"):
        start, end = session(day)
        if sample.stamp.min() < start or sample.exit_stamp.max() > end:
            raise ValueError("Example outside the declared session")
    frame = frame.sort_values(["day", "stamp", "id"]).copy()
    frame["key"] = frame.setup + ":" + frame.side
    if set(frame.key) - set(KEYS):
        raise ValueError("Unknown setup/side")
    groups, rows = {}, {}
    for key in KEYS:
        x = frame[frame.key == key]
        group = fit_one(x)
        groups[key] = group
        if source == "nt":
            group["sample_prior"] = sample_prior(x)
        row = dict(
            key=key,
            n=len(x),
            days=group["days"],
            state="insufficient",
            reason="no_samples",
            calibration_n=0,
            test_n=0,
            brier_raw=None,
            brier_calibrated=None,
            **{k.lower(): group["counts"].get(k, 0) for k in LABELS},
        )
        if len(x):
            row.update(reason="insufficient_history", last_sample=x.day.max())
        if "coef" in group:
            row.update(calibrate(group, x))
            row["state"] = "calibrated" if "temperature" in group else "trained"
        rows[key] = row
    return groups, rows


def build(examples, tv_path, through, base, out=OUT, *, detector=None, pending=()):
    raw = examples.read_bytes()
    batch = pd.read_csv(io.BytesIO(raw), dtype={"day": str, "id": str})
    groups, rows = learn(batch, "nt", through)
    archive, aux, detectors, sensor = {}, {}, {}, {}
    hashes = {"nt": hashlib.sha256(raw).hexdigest()}
    if tv_path.is_file():
        encoded = tv_path.read_bytes()
        hashes["archive"] = hashlib.sha256(encoded).hexdigest()
        audit = tv_path.with_name("provenance.json")
        tv = pd.read_csv(io.BytesIO(encoded), dtype={"day": str, "id": str})
        if audit.is_file() or tv_path == TV:
            receipt = json.loads(audit.read_bytes())["files"][tv_path.name]
            if receipt["sha256"] != hashes["archive"] or receipt["n"] != len(tv):
                raise ValueError("TradingView archive digest mismatch")
        archive, aux = learn(tv[tv.day <= through], TV_SOURCE, through)
    if detector and detector.is_file():
        encoded = detector.read_bytes()
        sim = pd.read_csv(io.BytesIO(encoded), dtype={"day": str, "id": str})
        hashes["detector"] = hashlib.sha256(encoded).hexdigest()
        if detector == DETECTOR:
            receipt = json.loads(detector.with_name("provenance.json").read_bytes())
            if (
                receipt["records_sha256"] != hashes["detector"]
                or sum(p["n"] for p in receipt["pairs"]) != len(sim)
                or not (sim.feature_last_tick < sim.stamp).all()
            ):
                raise ValueError("Detector archive mismatch")
        detectors, sensor = learn(sim[sim.day <= through], DETECTOR_SOURCE, through)
    for key, row in rows.items():
        row["archive_n"] = aux.get(key, {}).get("n", 0)
        row["archive_state"] = aux.get(key, {}).get("state", "insufficient")
        row["detector_n"] = sensor.get(key, {}).get("n", 0)
        row["detector_state"] = sensor.get(key, {}).get("state", "insufficient")
    stamp = datetime.now(UTC).isoformat()
    summary = dict(
        through=through,
        updated_at=stamp,
        status="waiting" if pending else "ready",
        pending_days=sorted(pending),
        groups=list(rows.values()),
        trained=sum("coef" in g for g in groups.values()),
        calibrated=sum("temperature" in g for g in groups.values()),
    )
    pack = dict(
        schema=SCHEMA,
        base=base,
        source="nt",
        instrument="NQ",
        expiry="2027-03",
        ticks=30,
        features=list(FEATURES),
        threshold=THRESHOLD,
        filters=0,
        input_sha256=hashes,
        last_day=batch.day.max(),
        groups=groups,
        learning=summary,
        archive=archive,
        archive_source=TV_SOURCE,
        archive_metrics=aux,
        detector_source=DETECTOR_SOURCE,
        detectors=detectors,
        detector_metrics=sensor,
    )
    validate_snapshot(pack, base, date.min)
    for source, items in (("ninjatrader", rows), ("tradingview", aux), ("detectors", sensor)):
        if items:
            data = pd.DataFrame(items.values()).to_csv(index=False, float_format="%.8g")
            atomic(out / (source + ".csv"), data.encode("utf-8-sig"))
    atomic(out / "snapshot.json", encode(pack))
    return pack


def publish(pack, marker):
    base = marker.read_text(encoding="ascii").strip()
    validate_snapshot(pack, base, date.min)
    if len(base) != 64 or any(c not in "0123456789abcdef" for c in base):
        raise ValueError("Bad base marker")
    base_bytes = marker.with_name(base + ".json").read_bytes()
    if hashlib.sha256(base_bytes).hexdigest() != base:
        raise ValueError("Bad base artifact")
    original = json.loads(base_bytes)
    if (
        original["expiry"] != pack["expiry"]
        or original["last_day"] > pack["last_day"]
        or any(pack["groups"][k]["n"] < v["n"] for k, v in original["groups"].items())
    ):
        raise ValueError("Training coverage regressed")
    ref = marker.with_name("nq-pairs.learned")
    if ref.is_file():
        from aht.quant_learning import read_snapshot

        try:
            old = read_snapshot(marker, base, date.min)
        except (ValueError, OSError, TypeError, KeyError):
            old = None
        if old and (
            old["learning"]["through"] > pack["learning"]["through"]
            or any(pack["groups"][k]["n"] < v["n"] for k, v in old["groups"].items())
            or old["archive"]
            and not pack["archive"]
            or old["detectors"]
            and not pack["detectors"]
        ):
            raise ValueError("Preserving more complete previous snapshot")
        if (
            old
            and all(old[k] == pack[k] for k in ("input_sha256", "groups", "archive", "detectors"))
            and (
                old["learning"]["through"] == pack["learning"]["through"]
                and old["learning"]["pending_days"] == pack["learning"]["pending_days"]
            )
        ):
            return old["digest"]
    raw = encode(pack)
    digest = hashlib.sha256(raw).hexdigest()
    target = ref.with_name(digest + ".json")
    atomic(target, raw)
    if target.read_bytes() != raw:
        raise ValueError("Incomplete artifact")
    atomic(ref, (digest + "\n").encode("ascii"))
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--through", type=date.fromisoformat)
    parser.add_argument("--publish-telemetry", action="store_true")
    args = parser.parse_args()
    closed = closed_through(datetime.now(UTC))
    day = args.through or closed
    if day > closed:
        parser.error("Only completed sessions can be processed")
    examples = daily_examples.collect(day, DATA)
    audit = json.loads((DATA / "audit.json").read_bytes())
    base = MARKER.read_text(encoding="ascii").strip()
    pack = build(examples, TV, audit["through"], base, detector=DETECTOR, pending=audit["unavailable"])
    if args.publish_telemetry:
        print("Telemetry", publish(pack, MARKER))
    for field in ("groups", "archive", "detectors"):
        values = list(pack[field].values())
        print(
            field,
            sum(g["n"] for g in values),
            "examples",
            sum("coef" in g for g in values),
            "trained",
            sum("temperature" in g for g in values),
            "calibrated",
        )


if __name__ == "__main__":
    main()
