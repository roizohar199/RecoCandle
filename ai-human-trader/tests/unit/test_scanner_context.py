"""Evidence for the model is derived only from the frozen scanner snapshot."""
from datetime import UTC, datetime

import pytest

from aht.opportunity_scan import scanner_context
from aht.vision import ChartInput

START = int(datetime(2026, 12, 16, 14, 15, tzinfo=UTC).timestamp())


def context(*, age=0, frame="15s", offset=-30, setup="breakout", side="SELL", coverage=None):
    def bar(seconds, value):
        return {"time": START + seconds, "close": value}

    chart = ChartInput({
        "15s": [bar(-45, 102), bar(-30, 99.5), bar(-15, 99), bar(0, 222)],
        "5m": [bar(-600, 101), bar(-300, 102), bar(0, 222)],
    }, "NQ", {}, coverage)
    quote = {"timestamp": datetime.fromtimestamp(START + age, UTC).isoformat(), "bid": 98.75, "ask": 99.25}
    return scanner_context(chart, quote, setup=setup, side=side, level=100, frame=frame, bar_time=START + offset)


def test_trigger_close_is_distinct_from_latest_and_not_the_forming_close():
    facts = context()
    assert facts == dict(setup="breakout", frame="15s", side="SELL", bar_time=START-30,
                         level=100, bar_state="closed", trigger_close=99.5, last_closed_15s=99,
                         closed_5m_old_to_new=[101, 102], bid_minus_level_points=-1.25)
    assert context(age=15, offset=-45) is not None  # Inclusive 45s from close.
    assert context(age=15.001, offset=-45) is None


@pytest.mark.parametrize("frame", ["1m", "5m", "15m"])
def test_higher_frame_in_progress_does_not_claim_confirmation(frame):
    facts = context(frame=frame, offset=0, age=1)
    assert facts["bar_state"] == "forming" and "trigger_close" not in facts
    assert facts["last_closed_15s"] == 99


def test_sweep_and_missing_coverage_are_explicit():
    facts = context(setup="sweep", offset=-15, coverage=START-45)
    assert facts["trigger_close"] == 99 and facts["setup"] == "sweep"
    assert "closed_5m_old_to_new" not in facts
    assert context(frame="5m", offset=-300)["trigger_close"] == 102
    assert context(frame="5m", offset=-300, age=8) is None


@pytest.mark.parametrize("change", [{"frame": "2m"}, {"side": "text"}, {"offset": 0},
                                    {"offset": 15}, {"offset": -17}, {"setup": "text"}])
def test_invalid_hint_is_never_forwarded(change):
    assert context(**change) is None
