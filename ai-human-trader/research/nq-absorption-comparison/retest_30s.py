"""Paired ROI comparison on the original fills. A skipped trade frees no extra entries."""
from datetime import UTC, datetime
from types import SimpleNamespace

from signals import SECOND
from aht.absorption import AbsorptionSignal, RetestFlow


def evidence(row, tape):
    """Replay only the retest, including its boundary prints, using the live journal rule."""
    end = row["retest_at"] * SECOND
    start, stop = tape["stamp"].searchsorted([end - 60 * SECOND, end])
    if not start or stop >= len(tape) or tape["stamp"][stop] > row["stamp"]:
        return {"status": "unavailable"}
    event = AbsorptionSignal(row["side"], row["level"], row["retest_at"], row["delta"],
                             row["rejection"], row["confirmed_at"], row["close"])
    flow = RetestFlow(.25)
    for stamp, last, size, bid, ask in tape[start - 1:stop + 1].tolist():
        flow.apply(SimpleNamespace(timestamp=datetime.fromtimestamp(stamp / SECOND, UTC),
                                   last=last / 4, volume=size, bid=bid / 4, ask=ask / 4))
    return flow.evidence(event)


def compare(rows, tape, trades):
    candidates = {row["id"]: row for row in rows}
    pairs = []
    for trade in trades:
        if trade["version"] != "A" or trade["decision"] != "OPEN":
            continue
        row = candidates[trade["id"]]
        flow = evidence(row, tape)
        held = flow["halves"][1]["held"] if flow["status"] == "observed" else None
        pairs.append(dict(id=row["id"], side=row["side"], level=row["level"],
                          retest_at=row["retest_at"], held=held, flow=flow,
                          outcome=trade["outcome"], net_usd=trade["net_usd"]))
    return pairs


def summarize(pairs):
    matched = [p for p in pairs if p["outcome"] and p["held"] is not None]
    kept = [p for p in matched if p["held"]]
    skipped = [p for p in matched if not p["held"]]

    def results(records):
        return dict(closed=len(records), TP=sum(p["outcome"] == "TP" for p in records),
                    SL=sum(p["outcome"] == "SL" for p in records),
                    TIMEOUT=sum(p["outcome"] == "TIMEOUT" for p in records),
                    net_usd=sum(round(p["net_usd"] * 100) for p in records) / 100)

    baseline, confirmed = results(matched), results(kept)
    return dict(opened=len(pairs), missing_exit=sum(not p["outcome"] for p in pairs),
                missing_flow=sum(p["held"] is None and bool(p["outcome"]) for p in pairs),
                baseline=baseline, confirmed=confirmed,
                sl_saved=sum(p["outcome"] == "SL" for p in skipped),
                tp_missed=sum(p["outcome"] == "TP" for p in skipped),
                delta_usd=round(confirmed["net_usd"] - baseline["net_usd"], 2))
