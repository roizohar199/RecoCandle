"""Run from the repository root. All outputs stay in this research directory."""
import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
from pathlib import Path

from signals import HERE, SECOND, load, sessions
from prepare import prepare
from execution import label, metrics, simulate, usable
from models import FEATURES, OUTCOMES, fit, predict, choose, wilson_source, wilson


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def write(path, records):
    keys = list(dict.fromkeys(key for row in records for key in row))
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=keys)
        writer.writeheader()
        writer.writerows(records)


def labeled(source, split, rows, part):
    by_day = defaultdict(list)
    for row in rows:
        if row["part"] == part:
            by_day[row["day"]].append(row)
    for session in split["sessions"]:
        if session["part"] != part or not by_day[session["day"]]:
            continue
        paths = [source / session["symbol"] / name for name in session["files"]]
        for path in paths:
            if hashlib.sha256(path.read_bytes()).hexdigest() != session["files"][path.name]:
                raise ValueError(f"Source changed since freeze: {path.name}")
        tape = load(paths)
        end = int(datetime.fromisoformat(session["end"]).timestamp()) * SECOND
        for row in by_day[session["day"]]:
            result = label(row, tape, end)
            if result.get("outcome") and result["exit_stamp"] >= end:
                raise ValueError("Exit crosses session boundary")
            yield {**row, **result}


def summarize(rows):
    return dict(candidates=len(rows), **dict(Counter(r.get("outcome") or r.get("block") for r in rows)))


def run(source, output, wilson_path, prepared=False):
    if prepared:
        split = json.loads((output / "split.json").read_text(encoding="utf-8"))
        rows = json.loads((output / "candidates.json").read_text(encoding="utf-8"))
    else:
        split, rows = prepare(source, output)
    if len(set(r["id"] for r in rows)) != len(rows):
        raise ValueError("Duplicate candidates")
    for part in ("TRAIN", "VALIDATION", "TEST"):
        print(part, split[part], flush=True)
    def boundary(part):
        return int(datetime.fromisoformat(split[part]["end"]).timestamp()) * SECOND

    train = list(labeled(source, split, rows, "TRAIN"))
    history = usable(train, boundary("TRAIN"))
    model, averages = fit(history)
    module = wilson_source(wilson_path)
    _, frozen = wilson(module, history, [])
    validation = list(labeled(source, split, rows, "VALIDATION"))
    valid = [r for r in validation if r.get("exit_stamp", 0) < boundary("VALIDATION")]
    threshold, base, trials = choose(valid, predict(model, averages, valid))
    classifier = model.named_steps["classifier"]
    freeze = dict(features=FEATURES, classes=classifier.classes_.tolist(), averages=averages,
                  coefficients=classifier.coef_.tolist(), intercept=classifier.intercept_.tolist(),
                  preprocessing=model.named_steps["features"].get_feature_names_out().tolist(),
                  threshold=threshold, validation_A=base, validation_thresholds=trials, wilson=frozen,
                  wilson_sha256=hashlib.sha256(wilson_path.read_bytes()).hexdigest(),
                  training_count=len(history), training_outcomes=dict(Counter(r["outcome"] for r in history)))
    save(output / "freeze.json", freeze)
    import joblib
    joblib.dump(model, output / "model.joblib")
    print("Frozen", threshold, len(history), frozen, flush=True)

    # Score the untouched test features before reading any test exit.
    test_features = [r for r in rows if r["part"] == "TEST"]
    scores = predict(model, averages, test_features)
    test = list(labeled(source, split, rows, "TEST"))
    b, _ = wilson(module, history, test_features)
    rolling, _ = wilson(module, history + usable(valid, boundary("VALIDATION")), test, update=True)
    decisions = [
        simulate(test, "A", lambda _: True),
        simulate(test, "B", lambda r: r["id"] in b),
        simulate(test, "C", lambda r: scores[r["id"]]["expected_usd"] >= threshold, scores),
        simulate(test, "B_rolling", lambda r: r["id"] in rolling),
    ]
    write(output / "signals.csv", [r for group in decisions for r in group])
    write(output / "labels.csv", train + validation + test)
    days = [d["day"] for d in split["sessions"] if d["part"] == "TEST"]
    daily = [dict(day=day, version=group[0]["version"], **metrics([r for r in group if r["day"] == day]))
             for day in days for group in decisions]
    write(output / "daily.csv", daily)
    summary = [dict(version=group[0]["version"], **metrics(group)) for group in decisions]
    write(output / "summary.csv", summary)
    ordered = sorted(usable(test, boundary("TEST")), key=lambda r: scores[r["id"]]["p_TP"])
    bins = []
    for i in range(3):
        group = ordered[i*len(ordered)//3:(i+1)*len(ordered)//3]
        bins.append(dict(group=i+1, n=len(group), predicted=sum(scores[r["id"]]["p_TP"] for r in group)/len(group),
                         realized=sum(r["outcome"] == "TP" for r in group)/len(group),
                         counts=dict(Counter(r["outcome"] for r in group))))
    result = dict(coverage={k: summarize(v) for k, v in zip(("TRAIN","VALIDATION","TEST"), (train, validation, test))},
                  summary=summary, tp_score_tertiles=bins)
    save(output / "report.json", result)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, default=Path.home() / "Documents/NinjaTrader 8/db/tick")
    cli.add_argument("--wilson", type=Path, default=Path.home() / "OneDrive/שולחן העבודה/nq_tp_sl_filter.py")
    cli.add_argument("--output", type=Path, default=HERE / "results")
    cli.add_argument("--prepared", action="store_true", help="Resume a previously frozen candidate scan")
    args = cli.parse_args()
    run(args.source, args.output, args.wilson, args.prepared)
