from datetime import UTC, datetime
from pathlib import Path

import pytest

from aht.entry_review import EntryReview
from aht.pullback_observation import pullback_observation

START = datetime(2026, 12, 11, 12, 41, tzinfo=UTC)


def entry(order, wall_time, **extra):
    return {
        "order_id": order, "decided_at": "2026-12-11T12:41:01+00:00",
        "entry_placed_at": wall_time, "symbol": "CME_MINI:NQZ2026", "side": "SELL",
        "setup": "pullback", "quantity": 1, "closed": False, **extra,
    }


def test_fill_clock_and_fees_do_not_depend_on_exit_or_row_order(tmp_path):
    path = tmp_path / "review.sqlite3"
    journal = EntryReview(path)
    first = entry("first", "2026-12-11 14:41:05")
    second = entry("second", "2026-12-11 14:44:50", closed=True, gross_pnl_usd=5, quantity=2)
    winner = entry("winner", "2026-12-11 14:44:55", closed=True, gross_pnl_usd=20)
    next_candle = entry("next", "2026-12-11 14:45:00", closed=True, gross_pnl_usd=100)
    journal.save({"four": next_candle, "two": second, "three": winner, "one": first, "copy": second})
    state = pullback_observation(path, START)
    assert state["eligible_fills"] == 4 and state["blocked_fills"] == 2
    assert state["kept_fills"] == 2 and state["pending_fills"] == 1 and state["completed_fills"] == 3
    assert state["avoided_losses"] == state["missed_winners"] == 1
    assert (state["baseline_net_usd"], state["filtered_net_usd"], state["difference_usd"]) == (112.6, 96.9, -15.7)
    rows = {r["order_id"]: r for r in state["recent_entries"]}
    assert rows["first"]["submitted_at"] == "2026-12-11T12:41:05+00:00"
    assert rows["second"]["previous_kept_order_id"] == rows["winner"]["previous_kept_order_id"] == "first"
    assert rows["next"]["blocked"] is False
    # The previously pending first order settled later; its original acceptance stays put.
    journal.save({"one": {**first, "closed": True, "gross_pnl_usd": -10}})
    settled = pullback_observation(path, START)
    assert settled["pending_fills"] == 0 and settled["completed_fills"] == 4
    assert settled["difference_usd"] == state["difference_usd"]


def test_scope_and_incomplete_records(tmp_path):
    path = tmp_path / "review.sqlite3"
    at = "2026-12-11 14:41:10"
    rows = [
        entry("before", "2026-12-11 14:40:59"),
        entry("good", at, symbol="NQZ2026", closed=True, gross_pnl_usd=0),
        entry("missing-quantity", at, closed=True, gross_pnl_usd=-100, quantity=None),
        entry("missing-gross", at, closed=True),
        entry("pending", at, gross_pnl_usd=99),
        entry("missing-time", None, closed=True, gross_pnl_usd=20),
        entry("old-missing", None, decided_at="2026-12-10T12:00:00+00:00"),
        entry("roi", at, absorption_confirmation={"side": "SELL"}), entry("wrong-side", at, side="BUY"),
        entry("micro", at, symbol="CME_MINI:MNQZ2026"), entry("wrong-setup", at, setup="breakout"),
        entry("wrong-symbol", at, symbol="NASDAQ:NQZ2026"), entry("", at),
    ]
    EntryReview(path).save({str(i): row for i, row in enumerate(rows)})
    result = pullback_observation(path, START)
    assert result["eligible_fills"] == 4 and result["ungradable_submissions"] == 1
    assert result["pending_fills"] == 1 and result["unknown_outcomes"] == 2
    assert result["completed_fills"] == 1 and result["baseline_net_usd"] == -3.1
    assert result["filtered_net_usd"] == -3.1 and result["avoided_losses"] == result["missed_winners"] == 0


def test_conflicting_duplicates_and_dst_fold_are_ungradable(tmp_path):
    path = tmp_path / "review.sqlite3"
    start = datetime(2026, 10, 1, tzinfo=UTC)
    EntryReview(path).save({
        "a": entry("same", "2026-12-11 14:41:01"), "b": entry("same", "2026-12-11 14:46:01"),
        "ambiguous": entry("fold", "2026-10-25 01:30:00"),
        "known-offset": entry("utc-clock", "2026-10-24T22:31:00Z"),
    })
    result = pullback_observation(path, start)
    assert result["eligible_fills"] == result["pending_fills"] == 1
    assert result["ungradable_submissions"] == 2
    assert result["recent_entries"][0]["order_id"] == "utc-clock"


def test_read_only_empty_journal_and_aware_opt_in_required(tmp_path):
    path: Path = tmp_path / "missing" / "review.sqlite3"
    assert pullback_observation(path, START)["eligible_fills"] == 0
    assert not path.parent.exists()
    with pytest.raises(ValueError, match="time zone"):
        pullback_observation(path, START.replace(tzinfo=None))
