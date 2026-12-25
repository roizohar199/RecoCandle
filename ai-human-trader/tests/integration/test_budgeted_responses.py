import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aht import budgeted_openai, lean
from aht.budgeted_openai import ASTRA_MODEL, MINI_MODEL, AnalysisDeferred, limited_response
from aht.lean import CANDLE_COLUMNS, ChartObserver, HybridObserver, Signal
from aht.openai_budget import BudgetGuard
from aht.vision import ChartInput

NOW = datetime(2026, 12, 9, 18, 5, tzinfo=UTC)
ANCHOR = datetime(2026, 11, 19, tzinfo=UTC)
CONTENT = [{"role": "user", "content": "Market snapshots"}]
INSTRUCTIONS = "Only act on a complete setup."
TEXT = {"format": {"type": "json_schema", "name": "Signal", "schema": {"type": "object"}, "strict": True}}
RESERVATION_MICROS = (1_000 + 64) * 10 + 80 * 40
ACTUAL_MICROS = 1_000 * 8 + 30 * 40


@pytest.fixture
def clock(monkeypatch):
    class FrozenDateTime(datetime):
        current = NOW

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.current.replace(tzinfo=None)
            return cls.current.astimezone(tz)

    monkeypatch.setattr(budgeted_openai, "datetime", FrozenDateTime)
    return FrozenDateTime


def ledger(path, limit=100_000_000):
    return BudgetGuard.initialize(path, monthly_limit_micros=limit, renewal_anchor=ANCHOR, opening_spent_micros=0)


def fake_client(create):
    return SimpleNamespace(
        responses=SimpleNamespace(
            input_tokens=SimpleNamespace(count=AsyncMock(return_value=SimpleNamespace(input_tokens=1_000))),
            create=create,
        ),
        close=AsyncMock(),
    )


def completed():
    return SimpleNamespace(
        status="completed",
        output_text=Signal(action="BUY", setup="breakout", reason="Breakout on 5m").model_dump_json(),
        usage=SimpleNamespace(
            input_tokens=1_000, output_tokens=30, input_tokens_details=SimpleNamespace(cache_write_tokens=0),
        ),
    )


async def test_hybrid_uses_astra_for_fresh_activity_even_after_mini_waits(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(lean, "datetime", clock)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **_: fake_client(AsyncMock()))
    router = HybridObserver("test-key", ledger(tmp_path / "budget.sqlite3"), "org-test")
    mini = AsyncMock(return_value=Signal(action="WAIT"))
    astra = AsyncMock(return_value=Signal(action="BUY", setup="breakout", reason="Breakout on 15s"))
    monkeypatch.setattr(router.mini, "decide", mini)
    monkeypatch.setattr(router.astra, "decide", astra)
    candles = [{"high": 101, "low": 99, "close": 100} for _ in range(6)]
    quiet = ChartInput({"15s": candles}, "NQ", {})
    active = ChartInput({"15s": [*candles[:-1], {"high": 108, "low": 100, "close": 107}]}, "NQ", {})
    quote = {"timestamp": NOW.isoformat(), "last": 100}

    assert (await router.decide(quiet, quote)).action == "WAIT"
    assert router.last_model == MINI_MODEL
    assert (await router.decide(active, {**quote, "last": 107})).action == "BUY"
    assert router.last_model == ASTRA_MODEL
    with pytest.raises(AnalysisDeferred, match="budget_pacing"):
        await router.decide(active, quote)
    mini.assert_awaited_once()
    astra.assert_awaited_once()
    await router.close()


@pytest.mark.parametrize(("frame", "candle_seconds"), [("5m", 300), ("15m", 900)])
async def test_hybrid_routes_a_new_higher_timeframe_breakout_once(frame, candle_seconds, tmp_path, monkeypatch, clock):
    monkeypatch.setattr(lean, "datetime", clock)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **_: fake_client(AsyncMock()))
    router = HybridObserver("test-key", ledger(tmp_path / "budget.sqlite3"), "org-test")
    mini = AsyncMock(return_value=Signal(action="WAIT"))
    astra = AsyncMock(return_value=Signal(action="BUY", setup="breakout", reason=f"Breakout on {frame}"))
    monkeypatch.setattr(router.mini, "decide", mini)
    monkeypatch.setattr(router.astra, "decide", astra)
    candles = [{"high": 101, "low": 99, "close": 100, "time": i * candle_seconds} for i in range(3)]
    forming = {**candles[-1], "high": 101.25, "close": 101.25}
    quiet = ChartInput({frame: candles}, "NQ", {})
    active = ChartInput({frame: [*candles[:-1], forming]}, "NQ", {})
    quote = {"timestamp": NOW.isoformat(), "last": 101.25}

    assert (await router.decide(quiet, quote)).action == "WAIT"
    assert (await router.decide(active, quote)).action == "BUY"
    assert router.last_model == ASTRA_MODEL and router.last_breakout_frames == (frame,)

    router.next_astra = router.next_scan = 0
    assert (await router.decide(active, quote)).action == "WAIT"
    assert router.last_model == MINI_MODEL and router.last_breakout_frames == ()
    astra.assert_awaited_once()

    new = ChartInput({frame: [*active.frames[frame], {"time": 3 * candle_seconds, "low": 101,
                                                      "high": 102, "close": 102}]}, "NQ", {})
    assert (await router.decide(new, quote)).action == "BUY"
    assert astra.await_count == 2
    await router.close()


async def test_response_counts_the_same_request_and_reserves_before_generation(tmp_path, clock):
    budget = ledger(tmp_path / "budget.sqlite3")
    expected = completed()

    async def generate(**_):
        assert budget.snapshot(NOW).spent_micros == RESERVATION_MICROS
        return expected

    client = fake_client(AsyncMock(side_effect=generate))
    answer = await limited_response(
        client, budget, ASTRA_MODEL, CONTENT, INSTRUCTIONS, TEXT, 80, NOW + timedelta(seconds=6),
    )
    assert answer is expected
    expected_input = {
        "model": ASTRA_MODEL,
        "input": CONTENT,
        "instructions": INSTRUCTIONS,
        "text": TEXT,
        "reasoning": {"effort": "low"},
    }
    client.responses.input_tokens.count.assert_awaited_once_with(**expected_input)
    client.responses.create.assert_awaited_once_with(
        **expected_input, max_output_tokens=80, store=False, service_tier="default",
        prompt_cache_options={"mode": "explicit"},
    )
    assert budget.snapshot(NOW).spent_micros == ACTUAL_MICROS


async def test_response_with_insufficient_budget_never_reaches_generation(tmp_path, clock):
    # Sufficient for an average call, one microdollar short of this specific maximum.
    budget = ledger(tmp_path / "budget.sqlite3", limit=RESERVATION_MICROS + 180_000 - 1)
    client = fake_client(AsyncMock())
    client.responses.input_tokens.count.return_value.input_tokens = 19_000
    with pytest.raises(AnalysisDeferred, match="budget_limit"):
        await limited_response(
            client, budget, ASTRA_MODEL, CONTENT, INSTRUCTIONS, TEXT, 80, NOW + timedelta(seconds=6),
        )
    client.responses.input_tokens.count.assert_awaited_once()
    client.responses.create.assert_not_awaited()
    assert budget.snapshot(NOW).spent_micros == 0


@pytest.mark.parametrize("timed_out", [False, True])
async def test_response_without_usage_keeps_full_reservation(tmp_path, clock, timed_out):
    path = tmp_path / "budget.sqlite3"
    budget = ledger(path)
    create = AsyncMock(
        side_effect=TimeoutError() if timed_out else None, return_value=SimpleNamespace(usage=None),
    )
    client = fake_client(create)
    args = (client, budget, ASTRA_MODEL, CONTENT, INSTRUCTIONS, TEXT, 80, NOW + timedelta(seconds=6))
    if timed_out:
        with pytest.raises(TimeoutError):
            await limited_response(*args)
    else:
        assert (await limited_response(*args)).usage is None
    create.assert_awaited_once()
    assert BudgetGuard(path).snapshot(NOW).spent_micros == RESERVATION_MICROS


async def test_response_defers_at_grant_boundary_before_token_count(tmp_path, clock):
    budget = ledger(tmp_path / "budget.sqlite3")
    renewal = datetime(2026, 12, 19, tzinfo=UTC)
    clock.current = renewal - timedelta(seconds=10)
    client = fake_client(AsyncMock())
    with pytest.raises(AnalysisDeferred, match="budget_pacing"):
        await limited_response(
            client, budget, ASTRA_MODEL, CONTENT, INSTRUCTIONS, TEXT, 80, renewal - timedelta(seconds=4),
        )
    client.responses.input_tokens.count.assert_not_awaited()
    client.responses.create.assert_not_awaited()
    assert budget.snapshot(clock.current).spent_micros == 0


def chart_case(tmp_path, monkeypatch, create):
    client = fake_client(create)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **_: client)
    budget = ledger(tmp_path / "budget.sqlite3")
    observer = ChartObserver("test-key", ASTRA_MODEL, astra_low=True, budget=budget)
    monkeypatch.setattr(observer.renderer, "render", lambda _: (b"png", {}))
    candle = dict(zip(CANDLE_COLUMNS, [1, 11, 12, 10, 12, 15, 11], strict=True))
    charts = ChartInput({"15s": [candle]}, "NQ", {})
    quote = {"timestamp": (NOW - timedelta(seconds=2)).isoformat(), "last": 12}
    return client, budget, observer, charts, quote


async def test_maximum_exceeding_unprotected_credit_falls_back_only_before_generation(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(lean, "datetime", clock)
    create = AsyncMock(return_value=completed())
    api = fake_client(create)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **_: api)
    # $0.15 left, Astra typical price fits. The actual upper bound does not.
    budget = ledger(tmp_path / "guard.db", limit=150_000)
    router = HybridObserver("test-key", budget, "org-test")
    for peer in (router.mini, router.astra):
        monkeypatch.setattr(peer.renderer, "render", lambda _: (b"png", {}))
    monkeypatch.setattr(lean, "strong_setup_activity", lambda _: True)
    api.responses.input_tokens.count.return_value.input_tokens = 4_000
    candle = dict(zip(CANDLE_COLUMNS, [1, 11, 12, 10, 12, 15, 11], strict=True))
    answer = await router.decide(ChartInput({"15s": [candle]}, "NQ", {}),
                                 {"timestamp": NOW.isoformat(), "last": 12})
    assert answer.action == "BUY" and router.last_model == MINI_MODEL
    assert router.routing["reason"] == "mini_reserve" and router.routing["astra_declined"]
    assert api.responses.input_tokens.count.await_count == 2
    create.assert_awaited_once()
    assert create.await_args.kwargs["model"] == MINI_MODEL
    assert budget.astra_capacity(NOW).used == 0
    assert budget.snapshot(NOW).spent_micros == 784
    await router.close()


async def test_unfunded_astra_cannot_postpone_the_next_mini_scan(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(lean, "datetime", clock)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **_: fake_client(AsyncMock()))
    monkeypatch.setattr(lean, "strong_setup_activity", lambda _: True)
    router = HybridObserver("test-key", ledger(tmp_path / "guard.db", limit=200_000), "org-test")
    router.astra.decide = AsyncMock(side_effect=AnalysisDeferred("mini_reserve"))
    router.mini.decide = AsyncMock(return_value=Signal(action="WAIT"))
    router.next_scan = original = lean.time.monotonic() + 10
    data = (ChartInput({}, "NQ", {}), {"timestamp": NOW.isoformat()})
    with pytest.raises(AnalysisDeferred, match="mini_reserve"):
        await router.decide(*data)
    assert router.next_scan == original and router.next_early_scan == 0
    assert router.routing_state(NOW)["available"] == 0
    with pytest.raises(AnalysisDeferred, match="budget_pacing"):
        await router.decide(*data)
    router.next_scan = 0
    assert (await router.decide(*data)).action == "WAIT"
    router.mini.decide.assert_awaited_once()
    router.astra.decide.assert_awaited_once()
    await router.close()


async def test_expired_before_submission_releases_slot_and_budget_together(tmp_path, clock, monkeypatch):
    budget = ledger(tmp_path / "guard.db")
    reserve = budget.reserve

    def slow_reserve(*args, **kwargs):
        result = reserve(*args, **kwargs)
        clock.current += timedelta(seconds=7)
        return result

    monkeypatch.setattr(budget, "reserve", slow_reserve)
    api = fake_client(AsyncMock())
    with pytest.raises(AnalysisDeferred, match="budget_pacing"):
        await limited_response(api, budget, ASTRA_MODEL, CONTENT, INSTRUCTIONS, TEXT, 80, NOW + timedelta(seconds=6))
    api.responses.create.assert_not_awaited()
    assert budget.snapshot(clock.current).spent_micros == 0
    assert budget.astra_capacity(clock.current).used == 0


async def test_an_expired_mini_schedule_does_not_carry_into_verified_grant(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(lean, "datetime", clock)
    monkeypatch.setattr(lean, "AsyncOpenAI", lambda **_: fake_client(AsyncMock()))
    budget = ledger(tmp_path / "guard.db", limit=100_000)
    router = HybridObserver("test-key", budget, "org-test")
    router.mini.decide = AsyncMock(return_value=Signal(action="WAIT"))
    charts = ChartInput({}, "NQ", {})
    await router.decide(charts, {"timestamp": NOW.isoformat()})
    assert router.scan_interval > 60
    clock.current = datetime(2026, 12, 21, 15, tzinfo=UTC)
    budget.authorize_period(clock.current, 0)
    await router.decide(charts, {"timestamp": clock.current.isoformat()})
    assert router.mini.decide.await_count == 2
    await router.close()


async def test_budgeted_chart_observer_counts_identical_strict_compact_schema(tmp_path, monkeypatch, clock):
    client, budget, observer, charts, quote = chart_case(tmp_path, monkeypatch, AsyncMock(return_value=completed()))
    assert (await observer.decide(charts, quote)).setup == "breakout"

    counted = client.responses.input_tokens.count.await_args.kwargs
    generated = client.responses.create.await_args.kwargs
    assert counted == {key: generated[key] for key in ("model", "input", "instructions", "text", "reasoning")}
    payload = json.loads(counted["input"][0]["content"][0]["text"])
    assert payload == {"quote": quote, "bars": {"15s": [[1, 11, 12, 10, 12, 15, 11]]},
                       "bar_columns": list(CANDLE_COLUMNS)}
    assert counted["input"][0]["content"][1]["detail"] == "low"
    assert counted["reasoning"] == {"effort": "low"}
    response_format = counted["text"]["format"]
    assert response_format["type"] == "json_schema" and response_format["strict"] is True
    assert set(response_format["schema"]["required"]) == {"action", "setup", "reason"}
    assert generated["max_output_tokens"] == 1024
    assert generated["prompt_cache_options"] == {"mode": "explicit"}
    assert budget.snapshot(NOW).spent_micros == ACTUAL_MICROS


async def test_budgeted_chart_observer_deadline_is_measured_from_quote(tmp_path, monkeypatch, clock):
    client, budget, observer, charts, quote = chart_case(tmp_path, monkeypatch, AsyncMock())

    async def slow_count(**_):
        clock.current = NOW + timedelta(seconds=5.5)
        return SimpleNamespace(input_tokens=1_000)

    client.responses.input_tokens.count.side_effect = slow_count
    with pytest.raises(AnalysisDeferred, match="budget_pacing"):
        await observer.decide(charts, quote)
    client.responses.input_tokens.count.assert_awaited_once()
    client.responses.create.assert_not_awaited()
    assert budget.snapshot(NOW).spent_micros == 0
