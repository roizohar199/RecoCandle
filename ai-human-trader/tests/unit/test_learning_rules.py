from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aht.learning_rules import evaluate, simulate


def _signal(day: int, index: int, **options: Any) -> dict[str, Any]:
    at = datetime(2026, 12, day, 15, 0, tzinfo=UTC) + timedelta(minutes=index)
    return {
        "decision_id": f"{day}/{index}", "day": at.date().isoformat(),
        "decided_at": at.isoformat(), "closed_at": (at + timedelta(seconds=15)).isoformat(),
        "setup": "breakout", "side": "SELL", "eligible": True, "model": "test",
        "stock_breadth": None, "adverse_points": 1.25 if index < 2 else 1,
        "net_usd": -20.25 if index < 2 else 10, "tight_net_usd": None, **options,
    }


def _days(count: int, *, reverse_from: int = 99) -> list[dict[str, Any]]:
    return [_signal(day, i, net_usd=20.25) if i < 2 and day >= reverse_from else _signal(day, i)
            for day in range(1, count + 1) for i in range(6)]


def _rule(report: dict[str, Any], key: str) -> dict[str, Any]:
    return next(r for r in report["rules"] if r["id"] == key)


def test_future_is_ignored_and_frozen_rule_changes_only_next_session() -> None:
    rows = _days(15, reverse_from=11)
    screened = evaluate(rows, through_day="2026-12-05")
    assert screened == evaluate(_days(5), through_day="2026-12-05")
    assert screened["active"] == "baseline" and _rule(screened, "drift")["status"] == "passed"
    assert screened["baseline"] == screened["adaptive"]
    assert not evaluate(rows, through_day="2026-12-09")["events"]
    confirmed = evaluate(rows, through_day="2026-12-10")
    assert confirmed["active"] == "drift" and confirmed["version"] == 2
    assert confirmed["baseline"] == confirmed["adaptive"]
    assert confirmed["baseline"]["net_usd"] == -5
    assert confirmed["events"][0]["evidence"]["sample"] == 30
    live_sim = evaluate(rows, through_day="2026-12-11")
    assert live_sim["adaptive"]["net_usd"] == 35
    assert live_sim["adaptive"]["trades"] == 64
    assert live_sim["baseline"]["net_usd"] == 75.50
    result = evaluate(rows[::-1], through_day="2026-12-15")
    assert result == evaluate(rows, through_day="2026-12-15")
    assert [e["action"] for e in result["events"]] == ["promote", "rollback"]
    assert [e["day"] for e in result["events"]] == ["2026-12-10", "2026-12-15"]
    assert result["version"] == 3 and result["active"] == "baseline"
    assert _rule(result, "drift")["status"] == "rolled_back"
    assert result["adaptive"]["net_usd"] == 195
    assert _rule(result, "drift")["missed_winners"] == 10
    assert _rule(result, "drift")["avoided_losses"] == 20


def test_screen_cannot_substitute_a_different_winner_in_validation() -> None:
    rows = _days(10, reverse_from=6)
    for row in rows:
        row["tight_net_usd"] = row["net_usd"] + (3 if row["day"] <= "2026-12-05" else 50)
    report = evaluate(rows, through_day="2026-12-10")
    assert report["active"] == "baseline" and not report["events"]
    assert _rule(report, "drift")["status"] == "rejected"
    assert _rule(report, "tight")["window_sample"] == 0


def test_single_day_or_trade_cannot_drive_promotion() -> None:
    rows = _days(5)
    # One huge near miss creates a positive aggregate even though four days deteriorate.
    for row in rows:
        if row["adverse_points"] > 1:
            row["net_usd"] = -125 if row["decision_id"] == "1/0" else 4
    report = evaluate(rows, through_day="2026-12-05")
    assert _rule(report, "drift")["delta_usd"] > 0
    assert _rule(report, "drift")["status"] == "rejected"
    # Three better days, still dependent on the single largest helpful trade.
    for row in rows:
        if row["decision_id"] in ("2/0", "3/0"):
            row["net_usd"] = -6
    result = _rule(evaluate(rows, through_day="2026-12-05"), "drift")
    assert result["improved_days"] == 3 and result["status"] == "rejected"


def test_larger_drawdown_blocks_profitable_candidate() -> None:
    rows = _days(5)
    for row in rows:
        row["tight_net_usd"] = -60 if row["decision_id"] == "3/0" else 15
    report = evaluate(rows, through_day="2026-12-05")
    tight = _rule(report, "tight")
    assert tight["net_usd"] > 0 and tight["delta_usd"] > 0
    assert tight["drawdown_usd"] > report["baseline"]["drawdown_usd"]
    assert tight["status"] == "rejected"


def test_duplicates_conflicts_rejected_and_unresolved_are_not_training_rows() -> None:
    base = _signal(1, 0)
    rows = [base, base.copy(), _signal(1, 1), _signal(1, 1, net_usd=1000),
            _signal(1, 2, eligible=False), _signal(1, 3, net_usd=float("nan")),
            _signal(1, 4, closed_at="2026-12-01T21:00:00"),
            _signal(1, 5, closed_at="2026-12-02T05:01:00+00:00"),
            _signal(1, 6, closed_at="2026-12-01T14:00:00+00:00")]
    report = evaluate(rows, through_day="2026-12-01")
    assert report["baseline"]["trades"] == 1 and report["baseline"]["net_usd"] == -20.25
    assert report["excluded"] == dict(invalid_rows=3, duplicates=1, conflicting_ids=1, cross_day=1, ineligible=1)
    assert simulate(rows, "baseline") == {"1/0": -20.25}
    assert not evaluate([], through_day="2026-12-01")["events"]
    with pytest.raises(ValueError):
        simulate(rows, "unknown")


def test_coverage_missing_data_and_exact_thresholds() -> None:
    rows = [_signal(1, 0, side="BUY", stock_breadth=.25, tight_net_usd=5),
            _signal(1, 1, stock_breadth=.75, tight_net_usd=-10),
            _signal(1, 2, stock_breadth=.74), _signal(1, 3, stock_breadth=2, adverse_points=None)]
    assert simulate(rows, "breadth") == {"1/0": 0, "1/1": 0, "1/2": 10, "1/3": 10}
    assert simulate(rows, "drift") == {"1/0": 0, "1/1": 0, "1/2": 10, "1/3": 10}
    assert simulate(rows, "tight") == {"1/0": 5, "1/1": -10, "1/2": 10, "1/3": 10}
    result = evaluate(rows, through_day="2026-12-01")
    assert _rule(result, "tight")["sample"] == 2 and _rule(result, "tight")["net_usd"] == 15
    assert _rule(result, "breadth")["sample"] == 3 and _rule(result, "drift")["sample"] == 3
    assert _rule(result, "pullback_repeat")["sample"] == 0


def test_repeated_identical_scores_do_not_pass_the_changed_or_day_minimum() -> None:
    rows = _days(12)
    unchanged = [dict(r, adverse_points=1, tight_net_usd=r["net_usd"]) for r in rows]
    for sample in (unchanged, [_signal(1, i, adverse_points=2) for i in range(600)]):
        report = evaluate(sample, through_day="2026-12-12")
        assert all(r["status"] == "gathering" for r in report["rules"])
        assert report["adaptive"] == report["baseline"]
    # The NY date of this outcome is still December 1.
    evening = _signal(1, 2, decided_at="2026-12-02T04:00:00Z", closed_at="2026-12-02T04:01:00Z")
    assert evaluate([evening], through_day="2026-12-01")["baseline"]["trades"] == 1


def test_pullback_repeat_orders_by_decision_not_close_and_excludes_ineligible() -> None:
    rows = [_signal(1, 1, setup="pullback", eligible=False), _signal(1, 2, setup="pullback", side="BUY"),
            _signal(1, 3, setup="pullback", closed_at="2026-12-01T15:04:59+00:00"),
            _signal(1, 4, setup="pullback"), _signal(1, 5, setup="pullback")]
    assert simulate(rows[::-1], "pullback_repeat") == {"1/2": 10, "1/3": 10, "1/4": 0, "1/5": 10}
    result = _rule(evaluate(rows, through_day="2026-12-01"), "pullback_repeat")
    assert result["sample"] == 3 and result["changed"] == 1 and result["missed_winners"] == 1


def test_decision_time_pullback_flag_survives_a_missing_or_late_first_outcome() -> None:
    first = _signal(1, 1, setup="pullback", repeat_pullback=False, closed_at="2026-12-01T15:04:30+00:00")
    repeat = _signal(1, 2, setup="pullback", repeat_pullback=True)
    assert simulate([repeat], "pullback_repeat") == {"1/2": 0.0}
    assert simulate([repeat, first], "pullback_repeat") == {"1/1": -20.25, "1/2": 0.0}
    outcome = _rule(evaluate([repeat], through_day="2026-12-01"), "pullback_repeat")
    assert outcome["net_usd"] == 0 and outcome["missed_winners"] == 1
