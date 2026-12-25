import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aht.openai_budget import BudgetGuard, ReservationExceeded

ANCHOR = datetime(2026, 11, 19, tzinfo=UTC)
NOW = datetime(2026, 12, 9, tzinfo=UTC)
RENEWAL = datetime(2026, 12, 19, tzinfo=UTC)
LIMIT = 100_000_000
ALREADY_SPENT = 45_770_000


def initialize(path: Path) -> BudgetGuard:
    return BudgetGuard.initialize(
        path, monthly_limit_micros=LIMIT, renewal_anchor=ANCHOR, opening_spent_micros=ALREADY_SPENT
    )


def test_opening_spend_and_unsettled_reservations_survive_restart(tmp_path):
    path = tmp_path / "budget.sqlite3"
    guard = initialize(path)
    assert guard.snapshot(NOW).remaining_micros == 54_230_000

    request = guard.reserve(50_000_000, NOW)
    assert request is not None
    assert guard.reserve(4_230_001, NOW) is None
    reopened = BudgetGuard(path)
    assert reopened.snapshot(NOW).remaining_micros == 4_230_000

    reopened.settle(request, 10_000_000)
    reopened.settle(request, 10_000_000)
    assert guard.snapshot(NOW).remaining_micros == 44_230_000
    with pytest.raises(ValueError, match="different cost"):
        reopened.settle(request, 11_000_000)

    assert reopened.reserve(44_230_000, NOW) is not None
    assert BudgetGuard(path).snapshot(NOW).remaining_micros == 0
    assert BudgetGuard(path).reserve(1, NOW) is None


def test_new_period_needs_explicit_verification_and_old_usage_settles_separately(tmp_path):
    guard = initialize(tmp_path / "budget.sqlite3")
    request = guard.reserve(10_000_000, RENEWAL - timedelta(microseconds=1))
    assert request is not None
    first_snapshot = guard.snapshot(NOW)
    assert first_snapshot.period_start == ANCHOR
    assert first_snapshot.period_end == RENEWAL

    unverified = guard.snapshot(RENEWAL)
    assert not unverified.authorized
    assert unverified.remaining_micros == 0
    assert guard.reserve(1, RENEWAL) is None

    guard.authorize_period(RENEWAL, 500_000)
    assert guard.snapshot(RENEWAL).remaining_micros == 99_500_000
    with pytest.raises(ValueError, match="already authorized"):
        guard.authorize_period(RENEWAL, 0)
    guard.settle(request, 3_000_000)
    assert guard.snapshot(RENEWAL).remaining_micros == 99_500_000
    assert guard.snapshot(NOW).spent_micros == 48_770_000
    assert guard.reserve(1, NOW) is None


def test_timezone_boundary_uses_calendar_time_after_dst_changes(tmp_path):
    israel = ZoneInfo("Asia/Jerusalem")
    anchor = datetime(2026, 3, 19, tzinfo=israel)
    path = tmp_path / "budget.sqlite3"
    BudgetGuard.initialize(path, monthly_limit_micros=LIMIT, renewal_anchor=anchor, opening_spent_micros=0)
    guard = BudgetGuard(path)
    end = datetime(2026, 4, 18, 21, tzinfo=UTC)
    assert guard.snapshot(end - timedelta(microseconds=1)).period_end == end
    assert guard.snapshot(end).period_start == end
    assert not guard.snapshot(end).authorized


def test_concurrent_reservations_cannot_both_claim_same_balance(tmp_path):
    path = tmp_path / "budget.sqlite3"
    initialize(path)

    def reserve(_):
        return BudgetGuard(path).reserve(20_000_000, NOW)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(16)))
    assert sum(result is not None for result in results) == 2
    assert BudgetGuard(path).snapshot(NOW).remaining_micros == 14_230_000


def test_provider_usage_above_reservation_is_recorded_and_locks_new_requests(tmp_path):
    path = tmp_path / "budget.sqlite3"
    guard = initialize(path)
    request = guard.reserve(5_000, NOW)
    assert request is not None
    with pytest.raises(ReservationExceeded):
        guard.settle(request, 6_000)
    reopened = BudgetGuard(path)
    snapshot = reopened.snapshot(NOW)
    assert snapshot.spent_micros == ALREADY_SPENT + 6_000
    assert snapshot.blocked and snapshot.remaining_micros == 0
    assert reopened.reserve(1, NOW) is None


def test_verifying_lower_credit_during_generation_cannot_be_reversed_by_settlement(tmp_path):
    guard = initialize(tmp_path / "guard.db")
    pending = guard.reserve(5_000, NOW, mini=True)
    guard.tighten_remaining(NOW + timedelta(seconds=1), 1_000_000)
    guard.tighten_remaining(NOW + timedelta(seconds=2), 1_000_000)
    guard.settle(pending, 3_000)
    assert guard.snapshot(NOW).remaining_micros == 997_000


def test_missing_or_damaged_ledger_does_not_reset_the_grant(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        BudgetGuard(path)
    assert not path.exists()
    initialize(path)
    with pytest.raises(FileExistsError):
        initialize(path)
    path.write_bytes(b"damaged")
    with pytest.raises(sqlite3.DatabaseError):
        BudgetGuard(path)
