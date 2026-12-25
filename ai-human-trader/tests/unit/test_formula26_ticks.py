"""Deterministic trade and book snapshots. No broker, model or filesystem access."""

import json
from threading import Thread

import pytest

from aht.formula26_ticks import DYNAMIC_DISTANCE, TickWindow, proof_valid

END = 1_797_542_100
LEVEL = 100.0
PAIR = [(-30, 99.50, 99.25), (-20, 100, 99.75), (-15, 99, 98.75), (-1, 96, 95.75)]


def feed(*points):
    ticks = TickWindow()
    for offset, last, bid in points:
        ticks.append(END + offset, last, bid)
    return ticks


def trigger(ticks, offset=0, last=94, bid=93.75):
    return ticks.trigger(LEVEL, END, END + offset, last, bid)


def test_turn_detected_beyond_four_and_up_to_ten_points_inclusive():
    assert DYNAMIC_DISTANCE == 10
    ticks = feed(*PAIR, (0, 90.25, 90))
    turn = trigger(ticks, last=90.25, bid=90.25)
    assert turn["trigger_bid"] == 90 and turn["snapshot_bid"] == 90.25
    assert turn["prior_rise_ticks"] == 2 and turn["peak"] == turn["initial_high"] == LEVEL
    assert turn["drop_last_ticks"] == turn["drop_bid_ticks"] == 39
    assert turn["decline_last_ticks"] == turn["decline_bid_ticks"] == 23
    saved = json.loads(json.dumps(turn))
    assert proof_valid(saved, LEVEL, END, END, 90.25, 90.25)
    assert ticks.valid(saved, LEVEL, END, END, 90.25, 90.25)
    assert not proof_valid(saved, LEVEL, END, END, 90.25, 90)
    assert not TickWindow().valid(saved, LEVEL, END, END, 90.25, 90.25)


@pytest.mark.parametrize("points", [
    PAIR[1:],  # first evidence strictly later than the start of the pair
    [(-30, 99.75, 99.5), *PAIR[1:]],  # only one tick up
    [(-30, 99, 98.75), (-30, 100, 99.75), *PAIR[2:]],  # same timestamp
    [PAIR[0], (-20, 100.75, 100.5), *PAIR[2:]],  # above resistance
    [(-30, 98, 97.75), (-20, 99.25, 99), *PAIR[2:]],  # no touch
    [PAIR[0], (-20, 100, None), *PAIR[2:]],  # no Bid at the high
    [*PAIR[:-1], (-4.001, 96, 95.75)],  # last comparison too old
    [*PAIR, (-1, 95, None)],  # missing last Bid at the cutoff cannot be skipped
    [*PAIR, (-1, 94.25, 93.75)],  # Last did not fall two ticks
    [*PAIR, (-1, 95, 94)],  # Bid did not fall two ticks
    [*PAIR, (-.249, 100, 99.75)],  # too little time at the peak
])
def test_incomplete_or_weak_initial_reversal(points):
    assert trigger(feed(*points, (0, 94, 93.75))) is None


@pytest.mark.parametrize("last,trade_bid,book", [
    (94, 93.75, None), (94, None, 93.75), (94, 95.5, 93.75), (94, 93.75, 95.5),
    (89.75, 90, 90), (90, 89.75, 90), (90, 90, 89.75),
    (94, 93.75, 100), (94, 93.75, float("nan")), (94, 93.75, 93.7),
])
def test_only_a_trade_with_qualifying_trade_and_snapshot_bid_can_trigger(last, trade_bid, book):
    assert trigger(feed(*PAIR, (0, last, trade_bid)), last=last, bid=book) is None


def test_latest_equal_high_restarts_clock_and_uses_its_own_bid():
    ticks = feed(*PAIR, (0, 100, 99.25), (.1, 100, 99), (.349, 94, 93.75))
    assert not trigger(ticks, .349)
    assert not trigger(ticks, .35)  # timer alone cannot invent a new trade
    ticks.append(END + .35, 94, 93.75)
    turn = trigger(ticks, .35)
    assert turn["quiet_ms"] == 250 and turn["peak_bid"] == 99
    assert turn["peak_at"] == END + .1


def test_later_new_high_can_confirm_a_fresh_turn_unless_resistance_broken():
    ticks = feed(*PAIR, (0, 100.5, 100.25), (.25, 94, 93.75))
    assert trigger(ticks, .25)["peak"] == 100.5
    ticks.append(END + .3, 100.75, 100.5)
    ticks.append(END + .9, 93, 92.75)
    assert not trigger(ticks, .9, 93, 92.75)


def test_second_bar_down_then_rise_and_equal_timestamp_does_not_fake_the_rise():
    ticks = feed((-30, 99.75, 99.5), (-15, 99, 98.75), (-15, 100, 99.75), (-1, 96, 95.75), (0, 94, 93.75))
    assert not trigger(ticks)
    ticks = feed((-30, 99.75, 99.5), (-15, 99, 98.75), (-14, 100, 99.75), (-1, 96, 95.75), (0, 94, 93.75))
    assert trigger(ticks)["rise_from_at"] == END - 15


def test_valid_rechecks_one_second_decline_and_latest_eligible_reference():
    ticks = feed(*PAIR, (0, 94, 93.75))
    turn = trigger(ticks)
    assert ticks.valid(turn, LEVEL, END, END + .1, 94, 93.5)
    assert not ticks.valid(turn, LEVEL, END, END + .1, 94, 95.5)
    assert not ticks.valid(turn, LEVEL, END, END + 1, 94, 93.5)
    ticks.append(END + 1.1, 93.75, 93.25)
    assert not ticks.valid(turn, LEVEL, END, END + 1.1, 93.75, 93.25)
    ticks.append(END + 1.2, 93.5, 93.25)
    assert not ticks.valid(turn, LEVEL, END, END + 1.1, 93.5, 93.25)  # future trade
    assert ticks.valid(turn, LEVEL, END, END + 1.2, 93.5, 93.25)
    assert not ticks.valid(turn, LEVEL, END, END + 1.2, 93.5, 93.5)
    assert not ticks.valid(turn, LEVEL, END, END + 1.2, 93.5, 89.75)
    assert not ticks.valid(turn, LEVEL, END, END + 1.2, 94, 93.25)  # stale Last
    assert not ticks.valid(turn, LEVEL + .25, END, END + 1.2, 93.5, 93.25)


def test_live_retouch_requires_quiet_again_but_a_higher_high_invalidates_original():
    ticks = feed(*PAIR, (0, 94, 93.75))
    turn = trigger(ticks)
    ticks.append(END + .1, 100, 99.75)
    ticks.append(END + .2, 94, 93.75)
    assert not ticks.valid(turn, LEVEL, END, END + .2, 94, 93.75)
    assert ticks.valid(turn, LEVEL, END, END + .35, 94, 93.75)
    ticks.append(END + .4, 100.25, 100)
    ticks.append(END + .8, 94, 93.75)
    assert not ticks.valid(turn, LEVEL, END, END + .8, 94, 93.75)


def test_expiry_measured_from_closed_pair_not_trigger():
    ticks = feed(*PAIR, (6, 95, 94.75), (8, 94, 93.75))
    turn = trigger(ticks, 8)
    assert ticks.valid(turn, LEVEL, END, END + 8, 94, 93.75)
    assert not ticks.valid(turn, LEVEL, END, END + 8.001, 94, 93.75)
    ticks.append(END + 8.001, 94, 93.75)
    assert not trigger(ticks, 8.001)


@pytest.mark.parametrize("key,value", [
    ("peak", 100.25), ("rise_from_at", END), ("prior_at", END - .99), ("quiet_ms", 500),
    ("drop_bid_ticks", -1), ("decline_last_ticks", 1), ("trigger_last", 94.5), ("trigger_at", END + 1),
    ("prior_rise_ticks", 3), ("level", 101), ("snapshot_bid", None), ("peak_at", float("nan")),
])
def test_replay_and_live_reject_corrupted_measurements(key, value):
    ticks = feed(*PAIR, (0, 94, 93.75))
    turn = trigger(ticks)
    turn[key] = value
    assert not proof_valid(turn, LEVEL, END, END, 94, 93.75)
    assert not ticks.valid(turn, LEVEL, END, END, 94, 93.75)


def test_reset_and_out_of_order_print_invalidate_pending_evidence():
    ticks = feed(*PAIR, (0, 94, 93.75))
    turn = trigger(ticks)
    assert ticks.ready(END)
    assert not ticks.ready(END + 4.1)
    ticks.append(END - .1, 95, 94.75)
    assert not ticks.ready(END)
    assert not ticks.valid(turn, LEVEL, END, END, 94, 93.75)
    ticks = feed(*PAIR, (0, 94, 93.75))
    turn = trigger(ticks)
    worker = Thread(target=ticks.reset)
    worker.start()
    worker.join(timeout=1)
    assert not worker.is_alive() and not ticks.ready(END)
    assert not ticks.valid(turn, LEVEL, END, END, 94, 93.75)
    assert not trigger(ticks)
