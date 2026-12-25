"""Causal pre-attached offset tests on synthetic candles, quotes and paired exits."""
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aht.contracts import Tick
from aht.learning_brackets import Pair, evaluate, plan

AT = datetime(2026, 12, 15, 15, tzinfo=UTC)
EXPIRY = "2027-03"
ANCHORS = dict(version=1, quantity=1, instrument="NQ", expiry=EXPIRY, cutoff_s=int(AT.timestamp()),
               high_ticks=412, low_ticks=396, pivot_high_ticks=[420, 432], pivot_low_ticks=[364, 372])
Record = dict[str, Any]


def _plan(side: str = "BUY") -> Record:
    result = plan(ANCHORS, side, 100, 100.25, EXPIRY, AT)
    assert result is not None
    return result


def _quote(second: float, bid: float, ask: float | None = None) -> Tick:
    return Tick(timestamp=AT + timedelta(seconds=second), last=bid, bid=bid,
                ask=ask if ask is not None else bid + 0.25, volume=1)


@pytest.mark.parametrize("side,entry,stop,tp", [("BUY", 100.5, 7, 18), ("SELL", 99.75, 14, 27)])
def test_no_future_fill_or_fallback(side: str, entry: float, stop: int, tp: int) -> None:
    result = _plan(side)
    assert result["entry_reference"] == entry
    assert (result["stop_ticks"], result["target_ticks"]) == (stop, tp)
    assert result["planned_risk_usd"] == (stop + 1) * 5 + 3.10
    assert result["target_basis"] == result["stop_basis"] == "structure"


@pytest.mark.parametrize("update", [
    {"instrument": "MNQ"}, {"expiry": "2026-12"}, {"quantity": 2},
    {"cutoff_s": int(AT.timestamp()) - 15}, {"cutoff_s": int(AT.timestamp()) + 15},
    {"pivot_high_ticks": []}, {"pivot_high_ticks": [399]}, {"low_ticks": 401},
    {"low_ticks": None, "high_ticks": None}, {"pivot_low_ticks": None, "pivot_high_ticks": None},
])
def test_bad_or_incomplete_anchors_rejected(update: Record) -> None:
    assert plan({**ANCHORS, **update}, "BUY", 100, 100.25, EXPIRY, AT) is None


@pytest.mark.parametrize("bid,ask", [(101,100), (100,100.2), (98.75,100), (100,float("nan"))])
def test_invalid_quote_or_stop_already_crossed(bid: float, ask: float) -> None:
    assert plan(ANCHORS, "BUY", bid, ask, EXPIRY, AT) is None


def test_risk_is_bounded_only_in_the_plan() -> None:
    proposal = plan({**ANCHORS, "low_ticks": 190, "pivot_high_ticks": [600]}, "BUY", 100, 100.25, EXPIRY, AT)
    assert proposal and proposal["stop_ticks"] == proposal["target_ticks"] == 48
    assert proposal["planned_risk_usd"] == 248.10 and proposal["stop_clipped"]
    pair = Pair(AT, "BUY", proposal)
    assert pair.update(_quote(1, 100)) is None
    result = pair.update(_quote(2, 85))
    assert result is not None and result["dynamic_net_usd"] == result["net_usd"] == -318.10
    assert not result["changed"]


def test_actual_fill_shifts_both_offsets_and_freezes_first_exit() -> None:
    ticket = _plan()
    pair = Pair(AT, "BUY", ticket)
    ticket["target_ticks"] = 35
    assert pair.update(_quote(0, 105)) is None
    assert pair.update(_quote(1, 101)) is None  # entry 101.5 rather than 100.5
    assert pair.update(_quote(2, 105)) is None
    assert pair.update(_quote(3, 107)) is None  # actual target 106 at limit
    result = pair.update(_quote(4, 93))  # fixed stop slips one tick past executable bid
    assert result and result["status"] == "closed" and result["changed"]
    assert result["dynamic"]["target_price"] == 106
    assert result["dynamic_net_usd"] == 86.90 and result["dynamic_exit_kind"] == "TP"
    assert result["net_usd"] == -178.10 and result["exit_kind"] == "SL"
    assert pair.interrupt("shutdown") == result == pair.update(_quote(7, 109))


def test_short_uses_ask_and_does_not_force_exit_after_180_seconds() -> None:
    pair = Pair(AT, "SELL", _plan("SELL"))
    for i in range(1, 206, 4):
        assert pair.update(_quote(i, 100)) is None
    assert pair.update(_quote(206, 93, 93.25)) is None
    assert pair.update(_quote(207, 103)) is None
    result = pair.update(_quote(208, 92))
    assert result is not None and result["entry_price"] == 99.75
    assert result["dynamic_exit_kind"] == "SL" and result["dynamic_net_usd"] == -78.10
    assert result["exit_kind"] == "TP" and result["net_usd"] == 146.90


@pytest.mark.parametrize("reason", ["entry_timeout", "feed_gap", "out_of_order", "shutdown"])
def test_unsettled_pair_is_not_counted_as_a_win_or_loss(reason: str) -> None:
    pair = Pair(AT, "BUY", _plan())
    if reason == "entry_timeout":
        result = pair.update(_quote(4.01, 100))
    else:
        assert pair.update(_quote(1, 100)) is None
        assert pair.update(_quote(2, 105)) is None
        result = (pair.interrupt("shutdown") if reason == "shutdown"
                  else pair.update(_quote(1 if reason == "out_of_order" else 6.01, 109)))
    assert result and result["status"] == "invalid" and result["reason"] == reason
    assert result["net_usd"] is result["dynamic_net_usd"] is None
    assert not result["changed"]


@pytest.mark.parametrize("update", [{"stop_ticks":0}, {"target_ticks":49}, {"side":"SELL"}])
def test_tampered_ticket_fails_before_first_tick(update: Record) -> None:
    with pytest.raises(ValueError):
        Pair(AT, "BUY", {**_plan(), **update})


def _sample(days: int, per_day: int = 6) -> list[Record]:
    rows = []
    for i in range(days):
        for j in range(per_day):
            at = AT + timedelta(days=i, minutes=j)
            net, alt = (-158.10, 86.90) if i < 10 else (146.90, -43.10)
            rows.append(dict(decision_id=f"{i}/{j}", day=at.date().isoformat(), decided_at=at.isoformat(),
                             closed_at=(at+timedelta(seconds=3)).isoformat(), eligible=True, status="closed",
                             side="BUY", net_usd=net, dynamic_net_usd=alt, changed=True))
    return rows


def _evaluate(rows: list[Record], days: int = 20) -> Record:
    return evaluate(rows, through_day=(AT + timedelta(days=days-1)).date().isoformat())


def test_disjoint_samples_and_later_rollback() -> None:
    rows = _sample(15)
    assert _evaluate(rows, 4)["status"] == "gathering"
    assert _evaluate(rows, 5)["status"] == "validating"
    assert _evaluate(rows, 9)["active"] is False
    valid = _evaluate(rows, 10)
    assert valid["active"] and valid["version"] == 2 and valid["pairs"] == 60
    assert valid["delta_usd"] == 60 * 245 and valid["dynamic_net_usd"] == 60 * 86.90
    assert valid == _evaluate(list(reversed(rows)), 10)
    final = _evaluate(rows)
    assert not final["active"] and final["status"] == "rolled_back" and final["version"] == 3
    assert [event["evidence"]["days"] for event in final["events"]] == [5, 5, 5]


def test_invalid_duplicates_and_future_outcomes_do_not_validate() -> None:
    rows = _sample(10)
    last = rows.pop()
    for sample in [dict(last, eligible=False), dict(last, status="invalid"),
                   dict(last, closed_at=(AT+timedelta(days=10)).isoformat()),
                   dict(last, dynamic_net_usd=None), dict(last, side="WAIT"), rows[0]]:
        assert not _evaluate([*rows, sample])["active"]
    assert not _evaluate([*rows, last, dict(last, net_usd=100)])["active"]
    assert _evaluate([*rows, last, last])["pairs"] == 60


def test_limits_on_changed_signals_and_improvement_concentration() -> None:
    rows = _sample(10)
    for row in rows:
        row.update(net_usd=86.9, dynamic_net_usd=86.9, changed=True)
    assert _evaluate(rows)["changed"] == 0
    for day in [0, 5]:
        for i in range(day*6, day*6+12):
            rows[i]["net_usd"] = -158.10
    assert _evaluate(rows)["changed"] == 24
    assert not _evaluate(rows)["active"]  # improvements concentrated over only two days in each phase


def _interruptions(index: int, n: int) -> list[Record]:
    rows = []
    for j in range(n):
        at = AT + timedelta(days=index, minutes=10 + j)
        rows.append(dict(decision_id=f"gap/{index}/{j}", day=at.date().isoformat(), decided_at=at.isoformat(),
                         eligible=True, side="BUY", status="invalid", reason="restart" if j % 2 else "feed_gap"))
    return rows


@pytest.mark.parametrize("day, phase", [(3, 0), (7, 1)])
def test_gaps_cannot_be_diluted_by_a_separate_successful_phase(day: int, phase: int) -> None:
    rows = _sample(10) + _interruptions(day, 4)
    result = _evaluate(rows)
    assert result["pairs"] == 60 and result["missing"] == 4
    assert result["excluded"]["invalid"] == result["excluded"]["interruptions"] == 4
    assert result["coverage_ok"] and not result["active"]
    assert result["events"][phase]["status"] == "gathering"
    evidence = result["events"][phase]["evidence"]
    assert evidence["sample"] == 30 and evidence["missing"] == 4 and not evidence["coverage_ok"]
    assert result == _evaluate(list(reversed(rows)))


def test_one_missing_per_ten_is_allowed_and_duplicates_and_ineligible_are_ignored() -> None:
    gaps = _interruptions(2, 3) + _interruptions(6, 3)
    ignored = dict(gaps[0], decision_id="not-a-candidate", eligible=False)
    result = _evaluate(_sample(10) + gaps + gaps + [ignored])
    assert result["active"] and result["missing"] == 6
    assert all(e["evidence"]["coverage_ok"] and e["evidence"]["missing"] == 3 for e in result["events"])
    assert result["delta_usd"] == 60 * 245


def test_monitor_rolls_back_even_if_no_pair_can_finish_and_future_gaps_are_invisible() -> None:
    rows = _sample(10)
    interrupted = rows + _interruptions(10, 100)
    assert _evaluate(interrupted, 10) == _evaluate(rows, 10)
    result = _evaluate(interrupted, 11)
    assert result["status"] == "rolled_back" and result["version"] == 3
    event = result["events"][-1]
    assert event["evidence"]["sample"] == 0 and event["evidence"]["missing"] == 100
    assert not event["evidence"]["coverage_ok"] and result["pairs"] == 60


def test_cross_day_fills_and_incomplete_pairs_stay_missing_without_future_pnl() -> None:
    rows = _sample(10)
    late = dict(rows[-1], decision_id="late", closed_at=(AT + timedelta(days=10)).isoformat())
    broken = dict(rows[-1], decision_id="broken", dynamic_net_usd=None)
    result = _evaluate(rows + [late, broken], 10)
    assert result == _evaluate(rows + [dict(late, dynamic_net_usd=-5000), broken], 10)
    assert result["missing"] == 2 and result["excluded"]["cross_day"] == 1
    assert result["events"][-1]["evidence"]["missing"] == 2

