from datetime import UTC, datetime

import pytest

from aht.entry_drift_observation import entry_drift_observation
from aht.entry_review import EntryReview

START = datetime(2026, 12, 12, 12, tzinfo=UTC)


def book(bid, ask, sec, **changes):
    at = f"2026-12-12T12:00:{sec:02d}+00:00"
    return {"instrument": "NQ", "expiry": "2026-12", "source": "NinjaTrader 8",
            "bid": bid, "ask": ask, "quote_at": at, "observed_at": at, **changes}


def record(order, side, click, *, gross=None, qty=1, **changes):
    snapshot = book(100, 100.25, 1)
    fill = click["ask" if side == "BUY" else "bid"] if click else 100
    closed = gross is not None
    return {"order_id": order, "dispatch_id": "dispatch-" + order, "decided_at": snapshot["quote_at"],
            "symbol": "CME_MINI:NQZ2026", "side": side, "setup": "breakout", "quantity": qty,
            "entry_fill_price": fill, "exit_order_id": "exit-" + order if closed else None,
            "exit_fill_price": (fill + (1 if side == "BUY" else -1) * gross / (qty * 20)) if closed else None,
            "closed": closed, "gross_pnl_usd": gross,
            "execution_observation": {"version": 1, "snapshot": snapshot, "decision": book(100, 100.25, 2),
                                      "click": click}, **changes}


def test_forward_comparison_uses_the_executable_side_and_net_of_fees(tmp_path):
    path = tmp_path / "review.db"
    journal = EntryReview(path)
    # Only the ask moves for this buy. The decision-return book already contains most of that move.
    loser = record("a", "BUY", book(100, 101.50, 6), gross=-20, qty=2)
    loser["execution_observation"]["decision"] = book(100, 101, 5)
    # Only the bid moves for these short fills. Exactly one point is kept.
    winner = record("b", "SELL", book(98.75, 100.25, 5), gross=20)
    equal = record("c", "SELL", book(99, 100.25, 4), gross=50)
    fee_loser = record("d", "BUY", book(101, 102, 4), gross=5, qty=2)
    good_move = record("e", "BUY", book(97, 98, 4), gross=-5)
    journal.save({"loser": loser, "winner": winner, "equal": equal, "duplicate": winner,
                  "fee-loss": fee_loser, "good-move": good_move})
    report = entry_drift_observation(path, START)
    stats = report["chart"]
    assert report["capture_started_at"] == START.isoformat()
    assert report["fee_per_contract_usd"] == 3.10 and report["threshold_points"] == 1
    assert stats["observed_entries"] == stats["closed_compared"] == 5
    assert stats["would_skip_entries"] == 3
    assert (stats["avoided_losses"], stats["missed_winners"], stats["retained_winners"]) == (2, 1, 1)
    assert (stats["avoided_loss_usd"], stats["missed_profit_usd"]) == (27.40, 16.90)
    assert (stats["baseline_net_usd"], stats["filtered_net_usd"], stats["delta_net_usd"]) == (28.30, 38.80, 10.50)
    trades = {r["order_id"]: r for r in stats["recent_entries"]}
    assert trades["a"]["adverse_points"] == 1.25 and trades["a"]["decision_to_click_points"] == 0.5
    assert stats["after_decision_return"]["delta_net_usd"] == -15.70
    assert trades["c"]["would_skip"] is False and trades["e"]["adverse_points"] == -2.25


def test_incomplete_evidence_is_isolated_and_never_substituted(tmp_path):
    path = tmp_path / "review.db"
    journal = EntryReview(path)
    legacy = record("legacy", "BUY", book(100, 101, 6))
    del legacy["execution_observation"]
    rows = [
        legacy, record("open", "BUY", book(100, 102, 4)),
        record("unknown", "BUY", book(100, 102, 4), closed=True),
        record("roi", "BUY", book(100, 102, 4), gross=-30, absorption_confirmation={"side": "BUY"}),
        record("stale", "BUY", book(100, 102, 3, observed_at="2026-12-12T12:00:08Z")),
        record("future", "BUY", book(100, 102, 4, quote_at="2026-12-12T12:00:06Z")),
        record("absent", "SELL", None), record("half", "BUY", book(100, None, 4)),
        record("crossed", "BUY", book(103, 102, 4)),
        record("expiry", "BUY", book(100, 102, 4, expiry="2027-03")),
        record("source", "BUY", book(100, 102, 4, source="simulated")),
        record("before-start", "BUY", book(100, 102, 4, observed_at="2026-12-12T11:55:06Z")),
        record("micro", "BUY", book(100, 102, 4), symbol="MNQZ2026"),
        record("no-id", "BUY", book(100, 102, 4), order_id=""),
        record("inverted", "BUY", book(100, 102, 0)),
        record("no-price", "BUY", book(100, 102, 4), gross=-20, entry_fill_price=None),
    ]
    journal.save({str(i): row for i, row in enumerate(rows)})
    report = entry_drift_observation(path, START)
    stats = report["chart"]
    assert (stats["observed_entries"], stats["ungradeable_entries"], stats["measurable_entries"]) == (11, 8, 3)
    assert (stats["closed_compared"], stats["pending_exits"], stats["unknown_outcomes"]) == (0, 1, 2)
    assert stats["avoided_losses"] == 0 and stats["delta_net_usd"] == 0
    assert report["roi"]["avoided_losses"] == 1 and report["roi"]["delta_net_usd"] == 33.10
    journal.save({"1": record("open", "BUY", book(100, 102, 4), gross=-10)})
    stats = entry_drift_observation(path, START)["chart"]
    assert stats["avoided_losses"] == 1 and stats["pending_exits"] == 0 and stats["delta_net_usd"] == 13.10


def test_conflicting_duplicates_and_unmatched_clicks_are_not_scored_as_losses(tmp_path):
    path = tmp_path / "review.db"
    journal = EntryReview(path)
    first = record("one", "BUY", book(101, 102, 5), gross=-100)
    conflict = record("one", "BUY", book(101, 101.25, 5), gross=-100)
    uncertain_net = record("two", "BUY", book(101, 102, 5), gross=50)
    journal.save_dispatches({r["dispatch_id"]: r for r in
                             [first, record("no-fill", "SELL", book(100, 101, 4))]})
    journal.save({"1": first, "2": conflict, "3": uncertain_net, "4": {**uncertain_net, "quantity": 3}})
    report = entry_drift_observation(path, START)
    stats = report["chart"]
    assert report["unmatched_dispatches"] == 1
    assert stats["observed_entries"] == 2 and stats["ungradeable_entries"] == 1
    assert stats["unknown_outcomes"] == 1 and stats["closed_compared"] == 0
    assert stats["avoided_losses"] == stats["missed_winners"] == stats["delta_net_usd"] == 0
    journal.save({"5": record("no-fill", "SELL", book(100, 101, 4))})
    assert entry_drift_observation(path, START)["unmatched_dispatches"] == 0


def test_read_only_missing_journal_and_no_naive_marker(tmp_path):
    path = tmp_path / "empty" / "review.db"
    report = entry_drift_observation(path)
    assert report["capture_started_at"] is None and report["unmatched_dispatches"] == 0
    assert report["chart"]["observed_entries"] == report["roi"]["closed_compared"] == 0
    assert not path.parent.exists()
    with pytest.raises(ValueError, match="time zone"):
        entry_drift_observation(path, START.replace(tzinfo=None))
