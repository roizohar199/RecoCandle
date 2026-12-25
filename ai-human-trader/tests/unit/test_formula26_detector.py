"""Frozen chart, model attribution and causal timing for the optional NQ short."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from aht import formula26 as f
from aht import learning_router as router
from aht.vision import ChartInput, OpenCVChartRenderer

END = int(datetime(2026, 12, 16, 15, tzinfo=UTC).timestamp())


def bar(t, o, h, low, c):
    return dict(time=t, open=o, high=h, low=low, close=c, volume=10, vwap=0.0)


def minutes():
    base = [bar(t, 201, 203, 199, 201) for t in range(END-9*900, END-900, 60)]
    return base + [bar(t, 200, 200, 187, 188) for t in range(END-900, END, 60)]


def rejection():
    return [bar(END, 204, 205, 203, 204), bar(END+15, 204, 204.5, 202, 202.75)]


def test_only_minutes_known_at_close_define_large_bearish_impulse():
    data = minutes()
    assert f.levels(data, END-.01) == []
    assert f.levels(data + [bar(END, 188, 888, 1, 2)], END+30) == [
        f.Level("candle", 200, 187, 205, END-900, END)
    ]
    # Destroy a minute in the calibration window or in the impulse itself.
    for idx in (3, 130):
        for replacement in ([], [data[idx-1]], [dict(data[idx], time=data[idx]["time"]+1)]):
            assert not f.levels(data[:idx] + replacement + data[idx+1:], END)
    assert not f.levels([dict(b, close=200) for b in data], END)
    assert not f.levels([dict(b, low=192) for b in data[:120]] + data[120:], END)


def test_swing_does_not_appear_until_higher_low_and_never_moves_backward():
    data = minutes()
    for i, low in enumerate([185, 186, 180]):
        data += [bar(t, 188, 192, low, 187) for t in range(END+i*900, END+(i+1)*900, 60)]
    assert [v.kind for v in f.levels(data, END+1799)] == ["candle"]
    expected = f.Level("swing", 203, 185, 210, END-900, END+1800)
    assert f.levels(data, END+1800)[1] == expected
    assert f.levels(data, END+2700)[1] == expected
    assert not f.candidate([expected], rejection(), END+30, 208, 208)


def test_projection_expires_on_break_or_elapsed_hours():
    history = minutes()
    up = [bar(t, 203, 207, 202, 206) for t in range(END, END+900, 60)]
    assert not any(x.kind == "candle" for x in f.levels(history+up, END+900))
    later = [bar(t, 199, 200, 198, 199) for t in range(END, END+f.LIFETIME, 60)]
    assert any(x.kind == "candle" for x in f.levels(history+later, END+f.LIFETIME-1))
    assert not f.levels(history+later, END+f.LIFETIME)


@pytest.mark.parametrize("age,last,bid", [(8.001, 203, 202.75), (0, 205, 204.75), (2, 203, None),
                                           (2, 204, 205), (0, 201, 200.75), (15, 203, 203)])
def test_rejection_needs_a_timely_nearby_executable_bid(age, last, bid):
    assert not f.candidate(f.levels(minutes(), END), rejection(), END+30+age, last, bid)


def test_pair_requires_closed_consecutive_touch_and_break():
    items, pair = f.levels(minutes(), END), rejection()
    assert f.candidate(items, pair + [bar(END+30, 203, 222, 200, 201)], END+38, 203, 202.75)
    assert not f.candidate(items, pair, END+29.99, 203, 202.75)
    for bars in (pair[1:], [pair[0], dict(pair[1], time=END+16)], [pair[0], dict(pair[1], close=203)],
                 [dict(pair[0], high=206), pair[1]], [dict(b, high=204) for b in pair]):
        assert not f.candidate(items, bars, END+30, 203, 202.75)


def test_saved_request_replays_exactly_and_rejects_changed_formula():
    at = END+31
    bars = [dict(b, volume=150, vwap=0.0) for b in f.aggregate(minutes(), at)]
    chart = ChartInput({"15m": bars, "15s": rejection()}, "NQ 2027-03", {})
    image, _ = OpenCVChartRenderer().render(chart)
    facts = f.candidate(f.levels(minutes(), at), rejection(), at, 203, 202.75)
    quote = dict(timestamp=datetime.fromtimestamp(at, UTC).isoformat(), volume=1, last=203, ask=203.25,
                 bid=202.75, formula26=facts)
    trace = dict(chart=vars(chart), data=dict(quote=quote, bars=chart.frames), image_detail="low",
                 instructions=router.WAIT_INSTRUCTION+f.INSTRUCTION, image_sha256=hashlib.sha256(image).hexdigest())
    assert json.loads(router._input(trace)[0]["content"][0]["text"]) == trace["data"]
    for key in ("kind", "ready_at", "level", "confirmed_at", "high", "low"):
        changed = deepcopy(trace)
        changed["data"]["quote"]["formula26"][key] = 0
        with pytest.raises(ValueError, match="2.6 evidence"):
            router._input(changed)
    with pytest.raises(ValueError, match="2.6 evidence"):
        router._input(dict(trace, instructions=router.WAIT_INSTRUCTION))


def test_explicit_agreement_is_scoped_to_requests_with_evidence():
    assert "formula26" not in router.signal_schema(router.WAIT_INSTRUCTION)["properties"]
    assert "formula26" in router.signal_schema(router.WAIT_INSTRUCTION+f.INSTRUCTION)["required"]
    fields = dict(action="SELL", setup="reversal", reason="example")
    for override in ({"action": "WAIT"}, {"action": "BUY"}, {"setup": "other"}, {"formula26": 1}):
        with pytest.raises(ValidationError):
            router.FormulaSignal(**{**fields, "formula26": True, **override})
    with pytest.raises(ValidationError):
        router.FormulaSignal(**fields)
    row = dict(side="SELL", setup="reversal", formula26=True)
    assert router.confirms(row, dict(fields, formula26=True))
    assert not router.confirms(row, fields)
    assert not router.confirms(row, dict(fields, formula26=False))


def test_early_wakeup_waits_for_both_last_and_bid_and_consumes_at_most_one_per_bar():
    scanner = f.Scanner(True)
    scanner.items = f.levels(minutes(), END)
    assert not scanner.wake(END+30, 201, 200.75)
    assert scanner.wake(END+31.48, 201, 201)
    assert not scanner.wake(END+32, 202, 201.75)
    assert not scanner.wake(END+54, 202, 201.75)
    scanner.reset()
    assert not scanner.items and not scanner.wake(END+60, 201, 201)


def test_dynamic_replay_checks_the_original_turn_and_cannot_be_downgraded():
    at = END+30
    tape = f.TickWindow()
    for sec, price in [(0, 204), (7, 205), (15, 204), (29, 202.75), (30, 197.5)]:
        tape.append(END+sec, price, price-.25)
    proof = tape.trigger(205, at, at, 197.5, 197.25)
    assert proof
    item, = f.levels(minutes(), END)
    bars = [dict(b, volume=150, vwap=0.0) for b in f.aggregate(minutes(), at)]
    chart = ChartInput({"15m": bars, "15s": rejection()}, "NQ 2027-03", {})
    image, _ = OpenCVChartRenderer().render(chart)
    facts = dict(vars(item), confirmed_at=at, turn=proof)
    quote = dict(timestamp=datetime.fromtimestamp(at, UTC).isoformat(), volume=1, last=197.5,
                 ask=197.75, bid=197.25, formula26=facts)
    trace = dict(chart=vars(chart), data=dict(quote=quote, bars=chart.frames), image_detail="low",
                 instructions=router.WAIT_INSTRUCTION+f.INSTRUCTION+f.DYNAMIC_INSTRUCTION,
                 image_sha256=hashlib.sha256(image).hexdigest())
    assert json.loads(router._input(trace)[0]["content"][0]["text"]) == trace["data"]
    for key in ("peak", "trigger_at", "initial_high", "snapshot_bid", "drop_last_ticks", "prior_at"):
        changed = deepcopy(trace)
        changed["data"]["quote"]["formula26"]["turn"][key] = 0
        with pytest.raises(ValueError, match="2.6 evidence"):
            router._input(changed)
    with pytest.raises(ValueError, match="2.6 evidence"):
        router._input(dict(trace, instructions=router.WAIT_INSTRUCTION+f.INSTRUCTION))
