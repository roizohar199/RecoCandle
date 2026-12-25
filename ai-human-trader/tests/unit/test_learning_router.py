import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from openai import AsyncOpenAI

from aht import lean, learning
from aht import learning_router as router
from aht.budgeted_openai import ASTRA_MODEL as ASTRA
from aht.budgeted_openai import MINI_MODEL as MINI
from aht.openai_budget import BudgetGuard
from aht.vision import ChartInput

Record = dict[str, Any]


def _day(number: int) -> str:
    return f"2026-12-{number:02d}"


def _rows(day: int, *, winner: str = ASTRA, setup: str = "breakout") -> list[Record]:
    result = []
    for i, (model, net, agrees) in enumerate((
        (winner, 120.25, False), (router.OTHER[winner], -100, False),
        (winner, 20, True), (router.OTHER[winner], 20, True),
    )):
        at = datetime.fromisoformat(f"{_day(day)}T15:{i:02d}:00Z")
        side = "SELL" if i % 2 else "BUY"
        answer = {"model": router.OTHER[model], "action": side if agrees else "WAIT",
                  "setup": setup if agrees else None, "reason": "example" if agrees else None, "elapsed_ms": 123}
        result.append({"decision_id": f"{setup}-{day}-{i}", "day": _day(day), "decided_at": at.isoformat(),
                       "closed_at": (at + timedelta(seconds=10)).isoformat(), "setup": setup,
                       "model": model, "side": side, "eligible": True, "net_usd": net, "challenger": answer})
    return result


def _score(rows: list[Record]) -> Record:
    scores: list[Record] = router.evaluate(rows, through_day=_day(12))["per_setup"]
    return next(item for item in scores if item["setup"] == "breakout")


def test_sampling_is_deterministic_stratified_and_outcome_blind() -> None:
    rows = [r for setup in ("breakout", "range") for r in _rows(1, setup=setup)]
    for row in rows:
        del row["challenger"], row["closed_at"], row["net_usd"]
    rows.extend([{**rows[0], "decision_id": "excluded", "eligible": False},
                 {**rows[1], "decision_id": "future", "day": _day(2), "decided_at": "2026-12-02T12:00:00Z"},
                 _rows(3)[0], {**_rows(1)[0], "decision_id": "scored"}, rows[2]])
    batch = router.sample(rows, through_day=_day(1), limit=4)
    assert {(r["setup"], r["model"]) for r in batch} == {
        ("range", MINI), ("range", ASTRA), ("breakout", MINI), ("breakout", ASTRA)}
    dirty = [{**r, "closed_at": "future", "net_usd": i * 100} for i, r in enumerate(reversed(rows))]
    assert [r["decision_id"] for r in router.sample(dirty, through_day=_day(1), limit=4)] == [
        r["decision_id"] for r in batch]
    assert len(router.sample(rows, through_day=_day(1), limit=30)) == 8
    assert not router.sample(rows, through_day=_day(1), limit=0)


def test_no_flips_or_setup_substitution() -> None:
    row = {"setup": "absorption", "side": "SELL"}
    assert router.confirms(row, {"action": "SELL", "setup": "retest"})
    assert not router.confirms(row, {"action": "BUY", "setup": "retest"})
    assert not router.confirms(row, {"action": "SELL", "setup": "range"})
    assert not router.confirms({"setup": "other", "side": "WAIT"}, {"action": "WAIT", "setup": "other"})
    rows = _rows(1)
    rows[0]["challenger"].update(action="SELL", reason="opposite", setup="breakout")
    rows[1]["challenger"].update(action="SELL", reason="different", setup="range")
    score = _score(rows)
    assert score["mini_net_usd"] == -60
    assert score["astra_net_usd"] == 160.25
    assert score["pairs"] == 4 and score["disagreements"] == 2


def test_separate_validation_per_setup_then_drift_rollback() -> None:
    rows = [r for day in range(1, 10) for r in (
        *_rows(day, winner=ASTRA if day <= 6 else MINI), *_rows(day, winner=MINI, setup="range"))]
    assert not router.evaluate(rows, through_day=_day(5))["policy"]
    assert _score(_rows(1) + _rows(2) + _rows(3))["status"] == "validating"
    six = router.evaluate(rows, through_day=_day(6))
    assert six["policy"] == {"range": MINI, "breakout": ASTRA}
    assert six == router.evaluate(rows[::-1] * 2, through_day=_day(6))
    nine = router.evaluate(rows, through_day=_day(9))
    assert nine["policy"] == {"range": MINI}
    assert _score(rows)["status"] == "rolled_back"
    assert {r["setup"] for r in nine["per_setup"]} == set(router.SETUPS)


def test_conflicts_invalid_labels_and_late_or_missing_responses_do_not_count_as_wait() -> None:
    row = _rows(1)[0]
    bad: list[Record] = [{"model": "unknown"}, {"side": "WAIT"}, {"eligible": False}, {"net_usd": float("nan")},
           {"closed_at": "2026-12-02T15:00:00Z"}, {"closed_at": "2026-12-01T11:00:00Z"},
           {"challenger": None}, {"challenger": {**row["challenger"], "model": row["model"]}},
           {"challenger": {**row["challenger"], "elapsed_ms": 8001}}]
    rows = [{**row, **changes, "decision_id": str(i)} for i, changes in enumerate(bad)]
    assert _score([*rows, row, {**row, "net_usd": 200}])["pairs"] == 0


def test_source_bias_one_outlier_and_lost_validation_do_not_promote() -> None:
    rows = [r for day in range(1, 7) for r in _rows(day)]
    assert _score([r for r in rows if r["model"] == ASTRA])["status"] == "gathering"
    failed = [r for day in range(1, 7) for r in _rows(day, winner=MINI if day > 3 else ASTRA)]
    assert _score(failed)["model"] is None
    for r in rows:
        # Winning total due solely to day one is insufficient.
        if r["day"] != _day(1):
            r["net_usd"] *= -0.1
    assert _score(rows)["model"] is None


@pytest.mark.parametrize("source", [ASTRA, MINI])
async def test_exact_recorded_prompt_and_png_replayed_without_labels_or_retries(
    monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    client = Mock(spec=AsyncOpenAI)
    budget = Mock(spec=BudgetGuard)
    monkeypatch.setattr(lean, "AsyncOpenAI", Mock(return_value=client))
    response = SimpleNamespace(status="completed", output_text='{"action":"WAIT","setup":null,"reason":null}')
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(lean, "limited_response", request)
    monkeypatch.setattr(router, "limited_response", request)
    source_observer = lean.ChartObserver("unused", source, astra_low=source == ASTRA, budget=budget)
    at = datetime(2026, 12, 1, 16, tzinfo=UTC)
    chart = ChartInput({"15s": [{"time": int(at.timestamp()) - t, "open": 21000, "close": 21001,
                                 "high": 21002, "low": 20999, "volume": 55, "vwap": 21000.5}
                                for t in (30, 15, 0)]}, "NQ", {}, at.timestamp() - 60)
    quote = {"timestamp": at.isoformat(), "last": 21001.0, "volume": 2, "bid": 21001, "ask": 21001.25,
             "nasdaq_equities": {"stocks": {"TSLA": {"15s": "up"}}}}
    with learning.recording(True) as trace:
        await source_observer.decide(chart, quote)
    evidence = {"model_input": json.loads(json.dumps(trace)), "output": {"reason": "RESULT"},
                "anchors": {"outcome": "RESULT"}, "net_usd": 150, "context": {"note": "RESULT"}}
    deadline = datetime.now(UTC) + timedelta(seconds=20)
    answer = await router.challenge(client, budget, evidence, deadline=deadline)
    assert answer["model"] == router.OTHER[source] and answer["action"] == "WAIT"
    first, second = [call.args for call in request.await_args_list]
    assert second[1] is budget and second[2] == router.OTHER[source]
    assert second[3:6] == first[3:6] and "RESULT" not in str(second[3:6])
    assert second[6] == (1024 if source == MINI else 220)
    assert second[7] <= datetime.now(UTC) + timedelta(seconds=8)
    client.with_options.assert_called_once_with(timeout=7, max_retries=0)

    for bad in ({"image_sha256": "tampered"}, {"data": {**trace["data"], "future": "RESULT"}}):
        with pytest.raises(ValueError):
            await router.challenge(client, budget, {"model_input": {**trace, **bad}}, deadline=deadline)
    later = deepcopy(evidence)
    later["model_input"]["chart"]["frames"]["15s"][-1]["time"] += 1
    with pytest.raises(ValueError):
        await router.challenge(client, budget, later, deadline=deadline)
    with pytest.raises(TimeoutError):
        await router.challenge(client, budget, evidence, deadline=datetime.now(UTC))
    assert request.await_count == 2
    request.return_value = SimpleNamespace(status="incomplete")
    with pytest.raises(ValueError):
        await router.challenge(client, budget, evidence, deadline=deadline)

