"""Freeze the candidate universe before looking at any exits."""
import hashlib
import json
from pathlib import Path

from signals import candidates, load, sessions, iso


def prepare(source, output):
    all_days = list(sessions(source))
    days = [d for d in all_days if d[-1]]
    if len(days) < 5:
        raise ValueError("Too few complete trading days")
    result = {"excluded_days": [r[0] for r in all_days if not r[-1]], "sessions": []}
    signals = []
    for i, (day, paths, start, end, _) in enumerate(days):
        part = "TRAIN" if i < len(days)*3//5 else "VALIDATION" if i < len(days)*4//5 else "TEST"
        tape = load(paths)
        symbol = paths[0].parent.name
        found = list(candidates(tape, day, symbol, start))
        signals.extend({**r, "part": part} for r in found)
        result["sessions"].append(dict(day=day, part=part, symbol=symbol, start=iso(start), end=iso(end),
                                      prints=len(tape), candidates=len(found),
                                      files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}))
        print(day, part, len(found), flush=True)
    for part in ("TRAIN", "VALIDATION", "TEST"):
        group = [d for d in result["sessions"] if d["part"] == part]
        result[part] = dict(start=group[0]["start"], end=group[-1]["end"], days=len(group),
                            candidates=sum(d["candidates"] for d in group))
    output.mkdir(parents=True, exist_ok=False)
    (output / "candidates.json").write_text(json.dumps(signals, indent=2), encoding="utf-8")
    (output / "split.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result, signals
