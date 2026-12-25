import csv
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aht.contracts import Tick, paper_contract
from aht.market import Market
from aht.prior_high import MARCH_SEED, PriorHighDetector

NY = ZoneInfo("America/New_York")
MARCH = paper_contract("NQ", "2027-03")
MON = datetime(2026, 12, 14, 9, 30, tzinfo=NY)
TUE = MON + timedelta(days=1)
HI, LO = 26_797.00, 26_236.75


def trade(market, at, last):
    market.apply(Tick(timestamp=at.astimezone(UTC), last=last, bid=last - .25, ask=last, volume=1))


def minutes(market, start, count, price=26_500, skip=None):
    for i in range(count):
        if i != skip:
            trade(market, start + timedelta(minutes=i), price)


def sweep(market, start, high=HI, *, opening=None, low=None, close=None, missing=None):
    prints = [(0, opening if opening is not None else high - 1),
              (10, high + .25), (30, high), (44, low if low is not None else high - .25),
              (45, high - .25), (59, close if close is not None else high - .5)]
    for second, price in prints:
        if second // 15 != missing:
            trade(market, start + timedelta(seconds=second), price)
    return start + timedelta(minutes=1)


def first_minute(market, day=MON, **kwargs):
    minutes(market, day, 5)
    return sweep(market, day + timedelta(minutes=5), **kwargs)


def test_march_seed_is_the_verified_dated_rth_export():
    folder = Path(__file__).resolve().parents[2] / "research/nq-mnq-bot-edge/2026-12-12/forward-sweep/seeds"
    source = folder / "NQ_03-27_2026-12-11.csv"
    meta = json.loads(source.with_suffix(".json").read_text(encoding="utf-8-sig"))
    assert meta["symbol"] == "CME_MINI:NQH2027" and meta["session"] == MARCH_SEED.day.isoformat()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == meta["sha256"] == (
        "6aac26bbb806e65cf509f3b7c8bd6dd0ba8ee1be609a6de15ba2b6dc411fbe7a")
    bars = list(csv.DictReader(source.read_text(encoding="utf-8-sig").splitlines()))
    opening = int(datetime(2026, 12, 11, 9, 30, tzinfo=NY).timestamp())
    assert [int(row["epoch"]) for row in bars] == list(range(opening, opening + 390 * 60, 60))
    assert MARCH_SEED.high == max(float(row["high"]) for row in bars) == HI
    assert MARCH_SEED.low == min(float(row["low"]) for row in bars) == LO


def test_confirm_at_boundary_ignores_forming_15s_and_expires_at_original_signal_time():
    market, detector = Market(MARCH), PriorHighDetector(MARCH)
    close = first_minute(market)
    detector.update(market)
    assert detector.status == "watching" and detector.candidate(close) is None
    trade(market, close, HI + 8)
    detector.update(market)
    signal = detector.candidate(close)
    assert signal and signal.closed_at == datetime(2026, 12, 14, 14, 36, tzinfo=UTC)
    assert signal.session == "2026-12-14" and detector.status == "confirmed"
    assert (signal.previous_low, signal.previous_high, signal.sweep_high) == (LO, HI, HI + .25)
    assert signal.prior_15s_low - signal.close == .25 and "26797.00" in signal.reason
    assert detector.candidate(close - timedelta(microseconds=1)) is None
    trade(market, close + timedelta(seconds=7), HI - 5)
    detector.update(market)
    assert detector.candidate(close + timedelta(seconds=8)) == signal
    assert detector.candidate(close + timedelta(seconds=8, microseconds=1)) is None
    assert detector.status == "expired"
    later = sweep(market, close + timedelta(minutes=1))
    trade(market, later, HI)
    detector.update(market)
    assert detector.candidate(later) is None


@pytest.mark.parametrize(("kwargs", "status"), [
    ({"low": HI - .50}, "rejected"),
    ({"missing": 2}, "missing_confirmation"),
    ({"missing": 3}, "missing_confirmation"),
])
def test_failed_first_sweep_consumes_session_even_when_next_one_confirms(kwargs, status):
    market, detector = Market(MARCH), PriorHighDetector(MARCH)
    close = first_minute(market, **kwargs)
    trade(market, close, HI - 1)
    detector.update(market)
    assert detector.status == status and detector.candidate(close) is None
    later = sweep(market, close)
    trade(market, later, HI - 1)
    detector.update(market)
    assert detector.candidate(later) is None


@pytest.mark.parametrize("kwargs", [
    {"opening": HI + .25}, {"opening": LO - .25}, {"close": HI},
    {"high": HI - .25}, {"low": LO - .25}, {"close": LO - .25},
])
def test_invalid_sweep_is_not_a_first_attempt(kwargs):
    market, detector = Market(MARCH), PriorHighDetector(MARCH)
    close = first_minute(market, **kwargs)
    trade(market, close, HI - 1)
    detector.update(market)
    assert detector.status == "watching"
    later = sweep(market, close)
    trade(market, later, HI - 1)
    detector.update(market)
    assert detector.candidate(later)


@pytest.mark.parametrize(("minute", "expected"), [(4, "watching"), (359, "confirmed"), (360, "no_signal")])
def test_new_york_scan_limits(minute, expected):
    market, detector = Market(MARCH), PriorHighDetector(MARCH)
    minutes(market, MON, minute)
    close = sweep(market, MON + timedelta(minutes=minute))
    trade(market, close, HI - .75)
    detector.update(market)
    assert detector.status == expected


@pytest.mark.parametrize("gap", [0, 2, 5, 6])
def test_missing_rth_minute_never_selects_later_sweep(gap):
    market, detector = Market(MARCH), PriorHighDetector(MARCH)
    minutes(market, MON, 7, skip=gap)
    close = sweep(market, MON + timedelta(minutes=7))
    trade(market, close, HI - 1)
    detector.update(market)
    assert detector.status == "incomplete_session" and detector.candidate(close) is None


def test_continuity_reset_invalidates_live_and_does_not_rearm():
    market, detector = Market(MARCH), PriorHighDetector(MARCH)
    close = first_minute(market)
    trade(market, close, HI - .75)
    detector.update(market)
    assert detector.candidate(close)
    reset = Market(MARCH)
    trade(reset, close + timedelta(seconds=1), HI - 1)
    detector.update(reset)
    assert detector.candidate(close + timedelta(seconds=1)) is None
    later = sweep(reset, close + timedelta(seconds=2))
    trade(reset, later, HI - 1)
    detector.update(reset)
    assert detector.candidate(later) is None


def finish_session(day, path, *, contract=MARCH, count=390, gap=None):
    market, detector = Market(contract), PriorHighDetector(contract, state_path=path)
    trade(market, day - timedelta(seconds=1), HI + 100)
    minutes(market, day, count, skip=gap)
    trade(market, day + timedelta(minutes=count - 1, seconds=5), 26_600)
    trade(market, day + timedelta(minutes=count), HI + 200)
    detector.update(market)
    return detector


def test_after_restart_reuse_only_complete_regular_hours_of_same_contract(tmp_path):
    path = tmp_path / "prior.json"
    finish_session(MON, path)
    market, detector = Market(MARCH), PriorHighDetector(MARCH, state_path=path)
    close = first_minute(market, TUE, high=26_600)
    trade(market, close, 26_599)
    detector.update(market)
    signal = detector.candidate(close)
    assert signal and (signal.previous_low, signal.previous_high) == (26_500, 26_600)
    stale = Market(MARCH)
    close = first_minute(stale, TUE + timedelta(days=1), high=26_600)
    trade(stale, close, 26_599)
    detector.update(stale)
    assert detector.status == "insufficient_previous" and detector.candidate(close) is None


def test_partial_day_does_not_create_a_seed_and_corrupt_cache_fails_closed(tmp_path):
    path = tmp_path / "prior.json"
    finish_session(MON, path, gap=150)
    assert not path.exists()
    finish_session(MON, path)
    path.write_text(path.read_text().replace("26600", "26650"))
    detector, market = PriorHighDetector(MARCH, state_path=path), Market(MARCH)
    close = first_minute(market, TUE, high=26_650)
    trade(market, close, 26_649)
    detector.update(market)
    assert detector.status == "cache_error" and detector.candidate(close) is None


def test_early_close_excludes_last_minute_and_supplies_next_session_after_holiday(tmp_path):
    path = tmp_path / "prior.json"
    early = datetime(2026, 12, 24, 9, 30, tzinfo=NY)
    finish_session(early - timedelta(days=1), path)
    detector, market = PriorHighDetector(MARCH, state_path=path), Market(MARCH)
    minutes(market, early, 209)
    close = sweep(market, early + timedelta(minutes=209), high=26_600)
    trade(market, close, 26_599)
    detector.update(market)
    assert detector.candidate(close) is None
    following = Market(MARCH)
    close = first_minute(following, early + timedelta(days=4), high=26_600.25)
    trade(following, close, 26_599)
    detector.update(following)
    assert detector.candidate(close)


@pytest.mark.parametrize("wrong", [
    paper_contract("NQ", "2026-12"), paper_contract("MNQ", "2027-03"),
    paper_contract("NQ", "2027-06"),
])
def test_only_dated_front_nq_uses_march_seed(wrong):
    market = Market(wrong)
    close = first_minute(market)
    trade(market, close, HI - .75)
    for contract in (wrong, MARCH):
        detector = PriorHighDetector(contract)
        detector.update(market)
        assert detector.status == "wrong_contract" and detector.candidate(close) is None
