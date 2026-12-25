"""Forward-only Time Machine job. Reads local ticks and the frozen experiment, never a trading API."""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from signals import HERE, ROOT, NY, SECOND, candidates, decode, load
from execution import label, simulate, metrics
import retest_30s

FROZEN = HERE / "results"
ARCHIVE = ROOT / "var/time-machine/absorption"
WEB = ROOT / "apps/web"
SOURCE = Path.home() / "Documents/NinjaTrader 8/db/tick"
DIGESTS = {
    "model.joblib": "62f7df8bf52e6ce03e1a892df2038025d6692e31ce976f79b29064c3050f11a0",
    "freeze.json": "a452ee2009dbc35f6b27c7530b251dacbe1d6c8762f2572c0f25b4e3e7a54b19",
}
FIRST = date(2026, 12, 24)
CLOSED = {date(2026, 12, 25), date(2027, 1, 1)}
EARLY = {date(2026, 12, 24): (13, 15)}
VERSIONS = ("A", "B", "C")


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if path.exists() and path.read_text(encoding="utf-8") == payload:
        return
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as temp:
        temp.write(payload)
    Path(temp.name).replace(path)


def frozen():
    for name, digest in DIGESTS.items():
        if sha256((FROZEN / name).read_bytes()).hexdigest() != digest:
            raise ValueError("Frozen artifact changed: " + name)
    return json.loads((FROZEN / "freeze.json").read_text(encoding="utf-8"))


def evaluate(rows, tape, end, config):
    if not rows:
        return []
    from models import predict
    import joblib
    model = joblib.load(FROZEN / "model.joblib")
    scores = predict(model, config["averages"], rows)
    labeled = [{**r, **label(r, tape, end)} for r in rows]
    def permitted(row):
        stats = config["wilson"].get(row["side"], {})
        return (stats.get("tp", 0) + stats.get("sl", 0) >= 50
                and stats["lower"] > .5 and stats["net_usd"] > 0)
    return (simulate(labeled, "A", lambda _: True)
            + simulate(labeled, "B", permitted)
            + simulate(labeled, "C", lambda r: scores[r["id"]]["expected_usd"] >= config["threshold"], scores))


def summary(records):
    return [dict(version=v, **metrics([r for r in records if r["version"] == v])) for v in VERSIONS]


def symbol_for(day):
    # NQ quarterly rollover on the second Thursday of the delivery month.
    year, month = day.year, ((day.month - 1) // 3 + 1) * 3
    if day.month == month and day.day >= 8 + (3 - date(year, month, 1).weekday()) % 7:
        month += 3
    if month == 15:
        year, month = year + 1, 3
    return f"NQ {month:02d}-{year%100:02d}"


def windows(now):
    day = FIRST
    while day <= now.date():
        if day.weekday() < 5 and day not in CLOSED:
            start = datetime.combine(day - timedelta(days=1), datetime.min.time(), NY).replace(hour=18)
            hour, minute = EARLY.get(day, (17, 0))
            end = datetime.combine(day, datetime.min.time(), NY).replace(hour=hour, minute=minute)
            if now >= end + timedelta(minutes=10):
                yield day, start, end
        day += timedelta(days=1)


def collect(source, start, end, session):
    # File names are in the VM's local time. Use decoded timestamps for the session boundaries.
    local = start.astimezone()
    prefixes = {local.strftime("%Y%m%d"), end.astimezone().strftime("%Y%m%d")}
    paths = []
    hours = set()
    for prefix in sorted(prefixes):
        for path in sorted((source / session).glob(prefix + "*.Last.ncd")):
            stamp = next(decode(path)).stamp
            instant = datetime.fromtimestamp(stamp / SECOND, NY)
            if start <= instant < end:
                hours.add(instant.hour)
                paths.append(path)
    expected = set(range(18, 24)) | set(range(end.hour + int(bool(end.minute))))
    if hours != expected:
        return [], len(hours), len(expected)
    return paths, len(hours), len(expected)


def update(source=SOURCE, archive=ARCHIVE, web=WEB, now=None):
    now = (now or datetime.now(NY)).astimezone(NY)
    config = frozen()
    daily, missing, records, pairs = [], [], [], []
    for day, start, end in windows(now):
        key = day.isoformat()
        symbol = symbol_for(day)
        target = archive / (key + ".json")
        previous = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
        try:
            paths, available, expected = collect(source, start, end, symbol)
            if not paths:
                if not previous or "retest_30s" not in previous:
                    missing.append(dict(day=key, available=available, expected=expected))
                    if not previous:
                        continue
            else:
                sizes = {p.name: [p.stat().st_size, p.stat().st_mtime_ns] for p in paths}
                if not previous or sizes != previous["files"] or "retest_30s" not in previous:
                    tape = load(paths)
                    lower, upper = int(start.timestamp()) * SECOND, int(end.timestamp()) * SECOND
                    if tape["stamp"][0] < lower or tape["stamp"][-1] >= upper or upper - tape["stamp"][-1] > 60*SECOND:
                        raise ValueError("Incomplete session boundary")
                    rows = [dict(r, part="FORWARD") for r in candidates(tape, key, symbol, lower)]
                    trades = (previous["trades"] if previous and sizes == previous["files"]
                              else evaluate(rows, tape, upper, config))
                    previous = dict(day=key, symbol=symbol, files=sizes, trades=trades,
                                    retest_30s=retest_30s.compare(rows, tape, trades),
                                    freeze=DIGESTS["freeze.json"], model=DIGESTS["model.joblib"])
                    publish(target, previous)
        except (OSError, StopIteration, ValueError, IndexError) as error:
            missing.append(dict(day=key, error=type(error).__name__))
            if not previous:
                continue
        if previous["freeze"] != DIGESTS["freeze.json"] or previous["model"] != DIGESTS["model.joblib"]:
            raise ValueError("Incompatible session archive")
        records.extend(previous["trades"])
        comparison = previous.get("retest_30s")
        if comparison is not None:
            pairs.extend(comparison)
        daily.append(dict(day=key, symbol=symbol, rows=summary(previous["trades"]),
                          retest_30s=retest_30s.summarize(comparison) if comparison is not None else None))
    result = dict(threshold=config["threshold"], days=daily, missing=missing, total=summary(records),
                  retest_30s=retest_30s.summarize(pairs),
                  test=json.loads((FROZEN / "report.json").read_text(encoding="utf-8"))["summary"][:3])
    for folder in ("public", "dist"):
        publish(web / folder / "time-machine-absorption.json", result)
    return result


if __name__ == "__main__":
    report = update()
    print(json.dumps({"days": len(report["days"]), "missing": report["missing"],
                      "retest_30s": report["retest_30s"], "total": report["total"]}))
