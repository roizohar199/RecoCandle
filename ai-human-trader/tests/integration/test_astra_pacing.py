"""Exercise the shared Astra scheduler against private SQLite ledgers, without API traffic."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from aht import astra_pacing, openai_budget
from aht.astra_pacing import REVIEW, Paced, Request, schedule
from aht.openai_budget import BudgetGuard

NOW = datetime(2026, 12, 14, 18, tzinfo=UTC)
ANCHOR = datetime(2026, 11, 19, tzinfo=UTC)
LIMIT = 100_000_000
RENEWAL = datetime(2026, 12, 19, tzinfo=UTC)
MIN_GAP = timedelta(seconds=90)
WAIT = Request(REVIEW, ("15s:BUY:123",))
NORMAL = Request("breakout", ("5m:SELL:456",))


def ledger(tmp_path, opening=0):
    return BudgetGuard.initialize(
        tmp_path / "openai-budget.sqlite3", monthly_limit_micros=LIMIT,
        renewal_anchor=ANCHOR, opening_spent_micros=opening,
    )


@pytest.mark.parametrize(("day", "start", "cash", "close", "next_start"), [
    ("2026-03-09", "2026-03-08T22:00", "2026-03-09T13:30", "2026-03-09T21:00", "2026-03-09T22:00"),
    ("2026-11-02", "2026-11-01T23:00", "2026-11-02T14:30", "2026-11-02T22:00", "2026-11-02T23:00"),
])
def test_ny_clock_anchors_survive_dst(day, start, cash, close, next_start):
    times = [datetime.fromisoformat(s).replace(tzinfo=UTC) for s in (start, cash, close, next_start)]
    first, _, _, reset = times
    session, boundaries = schedule(first)
    assert session == day
    assert list(boundaries) == times
    assert schedule(reset - timedelta(microseconds=1)) == (session, boundaries)
    assert schedule(reset)[1][0] == reset


def test_forecast_uses_verified_balance_and_fallback_costs_then_reacts_to_tightening(tmp_path):
    budget = ledger(tmp_path)
    initial = budget.astra_capacity(NOW).forecast
    assert (initial.astra_cost, initial.mini_cost) == (33_000, 4_400)
    assert initial.projected_calls_left >= initial.extra_today > 30
    assert 0 < initial.mini_reserve < LIMIT
    assert initial.projected_calls_left * initial.astra_cost <= LIMIT - initial.mini_reserve
    budget.tighten_remaining(NOW, 2_000_000)
    constrained = BudgetGuard(budget.path).astra_capacity(NOW).forecast
    assert 0 < constrained.projected_calls_left < initial.projected_calls_left
    assert 0 < constrained.extra_today < 30
    assert constrained.mini_seconds > initial.mini_seconds
    assert constrained.projected_calls_left * constrained.astra_cost <= 2_000_000 - constrained.mini_reserve


def test_cost_forecast_learns_only_tagged_settled_spend_by_model(tmp_path):
    budget = ledger(tmp_path)
    baseline = budget.astra_capacity(NOW).forecast
    untagged = budget.reserve(90_000, NOW)
    budget.settle(untagged, 85_000)
    mini = budget.reserve(10_000, NOW, mini=True)
    astra = budget.reserve(80_000, NOW, astra=WAIT)
    unknown = budget.astra_capacity(NOW).forecast
    assert unknown.remaining == LIMIT - 85_000 - 10_000 - 80_000
    assert (unknown.mini_cost, unknown.astra_cost) == (baseline.mini_cost, baseline.astra_cost)
    budget.settle(mini, 2_000)
    budget.settle(astra, 60_000)
    learned = BudgetGuard(budget.path).astra_capacity(NOW).forecast
    assert 2_000 < learned.mini_cost < baseline.mini_cost
    assert baseline.astra_cost < learned.astra_cost < 60_000
    assert learned.remaining == LIMIT - 85_000 - 2_000 - 60_000


def test_clock_weights_cash_hours_more_heavily_than_overnight(tmp_path):
    _, (start, cash, _, _) = schedule(NOW)
    intervals = []
    for name, at in (("overnight", start), ("cash", cash)):
        budget = ledger(tmp_path / name, opening=LIMIT - 24_000_000)
        assert budget.reserve(33_000, at, astra=WAIT)
        after = budget.astra_capacity(at)
        intervals.append(after.ready_at - at)
        assert after.available == 0
    assert intervals[0] > intervals[1] >= MIN_GAP


def test_forecast_sessions_roll_over_and_skip_weekend_before_renewal(tmp_path):
    budget = ledger(tmp_path)
    # The grant expires on Saturday morning UTC. Only Mon–Fri sessions can use it.
    for day in range(5):
        at = NOW + timedelta(days=day)
        assert budget.astra_capacity(at).forecast.sessions_left == 5 - day
    _, (_, _, close, reset) = schedule(NOW)
    gap = budget.astra_capacity(close + timedelta(minutes=5))
    assert gap.available == 0 and gap.block(WAIT) == "market_closed"
    assert budget.astra_capacity(reset).forecast.sessions_left == 4
    after_friday = budget.astra_capacity(RENEWAL - timedelta(minutes=30))
    assert after_friday.forecast.sessions_left == 0
    assert after_friday.forecast.projected_calls_left == 0 and after_friday.available == 0


def test_can_actually_pass_thirty_paid_calls_within_one_well_funded_session(tmp_path):
    budget = ledger(tmp_path)
    day, (_, at, close, _) = schedule(NOW)
    for used in range(31):
        cap = budget.astra_capacity(at)
        assert (cap.day, cap.used, cap.available) == (day, used, 1)
        request = budget.reserve(80_000, at, astra=Request(REVIEW))
        assert request
        budget.settle(request, 33_000)
        after = budget.astra_capacity(at)
        assert after.available == 0 and after.used == used + 1
        assert after.ready_at is not None and at + MIN_GAP <= after.ready_at < close
        at = after.ready_at
    assert BudgetGuard(budget.path).snapshot(at).spent_micros == 31 * 33_000


def test_cooldown_and_duplicates_survive_restart_then_clear_in_next_session(tmp_path):
    budget = ledger(tmp_path)
    reset = schedule(NOW)[1][-1]
    claim = budget.reserve(80_000, NOW, astra=NORMAL)
    assert claim
    budget.settle(claim, 33_000)
    reopened = BudgetGuard(budget.path)
    with pytest.raises(Paced, match="cooldown"):
        reopened.reserve(100, NOW + timedelta(seconds=89), astra=WAIT)
    next_slot = reopened.astra_capacity(NOW).ready_at
    assert next_slot >= NOW + MIN_GAP
    with pytest.raises(Paced, match="duplicate"):
        reopened.reserve(100, next_slot, astra=NORMAL)
    # A combined request can still include one fresh higher-timeframe breakout.
    assert reopened.reserve(100, next_slot, astra=Request("breakout", WAIT.events + NORMAL.events))
    assert reopened.astra_capacity(next_slot).events == frozenset(WAIT.events + NORMAL.events)
    new_day = reopened.astra_capacity(reset)
    assert new_day.used == 0 and not new_day.events
    assert reopened.reserve(100, reset, astra=WAIT)
    assert reopened.snapshot(reset).spent_micros == 33_200


def test_only_one_keyed_review_may_advance_and_the_paid_slot_survives_restart(tmp_path):
    budget = ledger(tmp_path, opening=LIMIT - 24_000_000)
    budget.settle(budget.reserve(80_000, NOW, astra=NORMAL), 33_000)
    early = NOW + MIN_GAP
    cap = budget.astra_capacity(early)
    scheduled = cap.ready_at
    assert cap.review_available and not cap.available and scheduled > early + MIN_GAP
    assert cap.block(WAIT) is None and cap.block(Request(REVIEW)) == "paced"
    assert cap.block(Request("impulse")) == "paced"
    budget.settle(budget.reserve(80_000, early, astra=WAIT), 33_000)
    later = Request(REVIEW, ("15s:BUY:124",))
    reloaded = BudgetGuard(budget.path)
    check = reloaded.astra_capacity(early + MIN_GAP)
    assert check.review_count == 1 and check.review_at == scheduled
    assert check.block(WAIT) == "duplicate" and check.block(later) == "paced"
    assert check.ready_at > scheduled + MIN_GAP
    assert reloaded.astra_capacity(scheduled).block(later) is None
    assert reloaded.reserve(80_000, scheduled, astra=later)
    assert reloaded.astra_capacity(scheduled + MIN_GAP).block(Request(REVIEW, ("other",))) == "paced"
    assert reloaded.snapshot(scheduled).remaining_micros == 24_000_000 - 66_000 - 80_000


def test_early_review_is_atomic_refundable_only_if_unsent_and_cannot_touch_mini_reserve(tmp_path):
    budget = ledger(tmp_path, opening=LIMIT - 24_000_000)
    assert budget.reserve(33_000, NOW, astra=NORMAL)
    at = NOW + MIN_GAP
    cap = budget.astra_capacity(at)
    assert cap.review_available and not cap.available
    with pytest.raises(Paced, match="mini_reserve"):
        budget.reserve(cap.forecast.remaining - cap.forecast.mini_reserve + 1, at, astra=WAIT)
    claim = budget.reserve(80_000, at, astra=WAIT)
    budget.settle(claim, 0, unsent=True)
    assert BudgetGuard(budget.path).astra_capacity(at) == cap
    with closing(sqlite3.connect(budget.path)) as db:
        assert not db.execute("SELECT 1 FROM astra_advances").fetchall()
    assert budget.reserve(80_000, at, astra=WAIT)
    assert budget.snapshot(at).spent_micros == LIMIT - 24_000_000 + 113_000
    assert budget.reserve(LIMIT - budget.snapshot(at).spent_micros, at)
    assert not budget.astra_capacity(cap.ready_at).review_available
    assert budget.reserve(1, cap.ready_at, astra=Request(REVIEW, ("other",))) is None


def test_no_advances_from_the_next_session_or_after_expiry(tmp_path):
    budget = ledger(tmp_path, opening=LIMIT - 24_000_000)
    close = schedule(NOW)[1][2]
    at = close - timedelta(minutes=3)
    assert budget.reserve(33_000, at, astra=NORMAL)
    cap = budget.astra_capacity(at + MIN_GAP)
    assert not cap.review_available and cap.review_at == cap.ready_at >= close
    assert cap.block(WAIT) == "paced"
    assert not budget.astra_capacity(RENEWAL).review_available


@pytest.mark.parametrize("take_review", [False, True])
def test_third_slot_prioritizes_quality_wait_then_returns_unused_capacity(tmp_path, take_review):
    budget = ledger(tmp_path)
    third = NOW
    for _ in range(2):
        assert budget.reserve(33_000, third, astra=Request())
        third = budget.astra_capacity(third).ready_at
    cap = budget.astra_capacity(third)
    halfway = cap.priority_until
    assert cap.block(WAIT) is None and third < halfway < schedule(NOW)[1][2]
    for purpose in ("breakout", "research", "adaptive"):
        with pytest.raises(Paced, match="paced"):
            budget.reserve(33_000, third, astra=Request(purpose))
    assert budget.astra_capacity(third).used == 2
    if take_review:
        assert budget.reserve(33_000, third, astra=WAIT)
        assert budget.astra_capacity(halfway).available == 0
    else:
        assert budget.reserve(33_000, halfway, astra=NORMAL)
    assert budget.snapshot(halfway).spent_micros == 99_000


def test_simultaneous_workers_can_claim_only_one_slot(tmp_path):
    budget = ledger(tmp_path)
    at = schedule(NOW)[1][0]
    start = Barrier(4, timeout=5)

    def claim(purpose):
        worker = BudgetGuard(budget.path)
        start.wait()
        try:
            return bool(worker.reserve(100, at, astra=Request(purpose)))
        except Paced as error:
            assert str(error) == "cooldown"
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(claim, [REVIEW, "adaptive", "research", "breakout"])) == 1
    assert budget.astra_capacity(at).used == 1
    assert budget.snapshot(at).spent_micros == 100


def test_failed_monthly_insert_rolls_back_charge_slot_and_event(tmp_path):
    budget = ledger(tmp_path)
    with closing(sqlite3.connect(budget.path)) as db, db:
        db.execute("""CREATE TRIGGER reject_test BEFORE INSERT ON reservations
            WHEN NEW.reserved_micros=100 BEGIN SELECT RAISE(ABORT, 'test conflict'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test conflict"):
        budget.reserve(100, NOW, astra=WAIT)
    reopened = BudgetGuard(budget.path)
    assert reopened.snapshot(NOW).spent_micros == 0
    cap = reopened.astra_capacity(NOW)
    assert cap.used == 0 and not cap.events
    assert reopened.reserve(99, NOW, astra=WAIT)


def test_claim_checks_the_full_reservation_against_protected_mini_balance(tmp_path):
    budget = ledger(tmp_path)
    forecast = budget.astra_capacity(NOW).forecast
    max_cost = budget.snapshot(NOW).remaining_micros - forecast.mini_reserve
    assert 0 < max_cost < LIMIT
    with pytest.raises(Paced, match="mini_reserve"):
        budget.reserve(max_cost + 1, NOW, astra=WAIT)
    reopened = BudgetGuard(budget.path)
    untouched = reopened.astra_capacity(NOW)
    assert untouched.used == 0 and not untouched.events and untouched.available == 1
    assert reopened.snapshot(NOW).spent_micros == 0
    assert reopened.reserve(max_cost, NOW, astra=WAIT)
    assert reopened.snapshot(NOW).remaining_micros == forecast.mini_reserve


def test_estimated_slot_is_not_permission_to_spend_more_than_unprotected_credit(tmp_path):
    budget = ledger(tmp_path, opening=LIMIT - 150_000)
    plan = budget.astra_capacity(NOW).forecast
    assert plan.projected_calls_left > 0
    assert plan.astra_cost <= plan.remaining - plan.mini_reserve < 80_000
    with pytest.raises(Paced, match="mini_reserve"):
        budget.reserve(80_000, NOW, astra=WAIT)
    assert not budget.astra_capacity(NOW).events
    assert budget.reserve(6_000, NOW, mini=True)
    assert budget.snapshot(NOW).remaining_micros == 144_000


def test_too_little_credit_for_astra_keeps_the_mini_path_open(tmp_path):
    budget = ledger(tmp_path, opening=LIMIT - 50_000)
    cap = budget.astra_capacity(NOW)
    assert cap.forecast.projected_calls_left == 0 and cap.ready_at is None
    assert cap.block(WAIT) == "mini_reserve"
    with pytest.raises(Paced, match="mini_reserve"):
        budget.reserve(33_000, NOW, astra=WAIT)
    assert budget.reserve(6_000, NOW, mini=True)
    assert budget.snapshot(NOW).remaining_micros == 44_000


def test_shared_monthly_ceiling_beats_wait_priority_and_survives_reset(tmp_path):
    budget = ledger(tmp_path)
    assert budget.reserve(LIMIT + 1, NOW, astra=WAIT) is None
    assert budget.astra_capacity(NOW).used == 0
    assert budget.reserve(80_000, NOW, astra=WAIT)
    # Keep a provider timeout reserved in full. Mini may consume the protected balance.
    assert budget.reserve(LIMIT - 80_000, NOW)
    tomorrow = NOW + timedelta(days=1)
    reopened = BudgetGuard(budget.path)
    assert reopened.snapshot(tomorrow).spent_micros == LIMIT
    assert reopened.reserve(1, tomorrow, astra=NORMAL) is None
    assert reopened.reserve(1, tomorrow) is None
    cap = reopened.astra_capacity(tomorrow)
    assert cap.used == 0 and cap.available == 0 and cap.forecast.projected_calls_left == 0


def test_next_grant_stays_unavailable_until_verification(tmp_path):
    budget = ledger(tmp_path)
    monday = NOW + timedelta(days=7)
    assert budget.reserve(80_000, NOW, astra=WAIT)
    before = budget.astra_capacity(monday)
    assert not budget.snapshot(monday).authorized
    assert before.available == 0 and before.forecast.projected_calls_left == 0
    assert budget.reserve(1, monday, astra=WAIT) is None
    budget.authorize_period(monday, 5_000_000)
    verified = BudgetGuard(budget.path)
    after = verified.astra_capacity(monday)
    assert verified.snapshot(monday).period_start == RENEWAL
    assert verified.snapshot(monday).remaining_micros == 95_000_000
    assert after.forecast.projected_calls_left > 0 and after.available == 1
    assert verified.reserve(80_000, monday, astra=WAIT)
    assert verified.snapshot(monday).remaining_micros == 94_920_000


def test_legacy_journal_migrated_once_without_recharging(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(openai_budget, "datetime", Clock)
    path = tmp_path / "openai-budget.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE configuration(monthly_limit_micros, renewal_anchor, timezone_key)")
        db.execute("INSERT INTO configuration VALUES (?, ?, NULL)", (LIMIT, ANCHOR.isoformat()))
        db.execute("CREATE TABLE periods(period_start PRIMARY KEY, spent_micros, blocked)")
        db.execute("INSERT INTO periods VALUES (?, 1234, 0)", (ANCHOR.isoformat(),))
        db.execute("CREATE TABLE reservations(id TEXT PRIMARY KEY, period_start TEXT, "
                   "reserved_micros INTEGER, actual_micros INTEGER)")
    first = schedule(NOW)[1][0]
    journal = tmp_path / "learning.sqlite3"
    with closing(sqlite3.connect(journal)) as db, db:
        db.execute("CREATE TABLE decisions(id TEXT PRIMARY KEY, decided_at TEXT, summary TEXT)")
        astra = json.dumps({"model": "gpt-6.2-astra"})
        rows = [(str(n), (NOW - timedelta(minutes=2*n)).isoformat(), astra) for n in range(102)]
        rows.append(("past", (first - timedelta(seconds=1)).isoformat(), astra))
        rows.append(("other", NOW.isoformat(), json.dumps({"model": "gpt-4.1-mini"})))
        db.executemany("INSERT INTO decisions VALUES (?, ?, ?)", rows)
    imported = BudgetGuard(path).astra_capacity(NOW)
    assert imported.used == 102 and imported.block(WAIT) == "cooldown"
    assert imported.ready_at is not None and imported.ready_at >= NOW + MIN_GAP
    with closing(sqlite3.connect(journal)) as db, db:
        db.execute("INSERT INTO decisions VALUES ('later', ?, ?)", (NOW.isoformat(), astra))
    reopened = BudgetGuard(path)
    assert reopened.astra_capacity(NOW).used == 102
    assert reopened.snapshot(NOW).spent_micros == 1234
    assert reopened.reserve(80_000, imported.ready_at, astra=WAIT)
    assert reopened.astra_capacity(imported.ready_at).used == 103
    assert reopened.snapshot(imported.ready_at).spent_micros == 81_234


async def test_concurrent_scans_keep_task_local_purpose_and_event():
    async def inspect(req):
        with astra_pacing.route(req.purpose, req.events):
            await asyncio.sleep(0)
            return await asyncio.to_thread(astra_pacing.request.get)

    assert await asyncio.gather(inspect(WAIT), inspect(NORMAL)) == [WAIT, NORMAL]
    assert astra_pacing.request.get() == Request()
