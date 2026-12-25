import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from openai import AsyncOpenAI

from aht import learning_ideas as ideas
from aht.budgeted_openai import ASTRA_MODEL, MINI_MODEL, AnalysisDeferred
from aht.equities import SYMBOLS
from aht.openai_budget import BudgetGuard

Row = dict[str, Any]
AT = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)  # 10:00 New York
RULE: Row = dict(side="BUY", pattern="breakout", timeframe="1m", trend="any",
                 breadth="any", activity="range", session="any")


def _stocks() -> Row:
    return dict(zip(SYMBOLS, 6 * ["up"] + 4 * ["down"], strict=False))


def _inputs() -> tuple[Row, Row]:
    end = int(AT.timestamp())
    bars: list[Row] = [
        dict(time=end - 240, open=101, high=102, low=100, close=101, volume=4),
        dict(time=end - 180, open=101, high=102, low=100, close=101, volume=8),
        dict(time=end - 120, open=102, high=102, low=100, close=101, volume=6, vwap=101),
        dict(time=end - 60, open=101, high=103, low=99, close=103, volume=9, vwap=101),
        dict(time=end, open=103, high=104, low=10, close=11, volume=999, vwap=99),
    ]
    trend = [dict(bars[2], time=end - 600), dict(bars[3], time=end - 300)]
    summary = dict(side="WAIT", eligible=None, decided_at=(AT + timedelta(seconds=8)).isoformat(),
                   stock_directions=_stocks())
    evidence = dict(quote={"timestamp": AT.isoformat()},
                    model_input={"chart": {"frames": {"1m": bars, "5m": trend}}})
    return summary, evidence


def _group() -> list[Row]:
    group = dict(eligible=True, model=MINI_MODEL, setup="breakout", side="BUY")
    return [dict(group, net_usd=net, decision_id=str(i)) for i, net in enumerate((-60, 20, -90))]


def test_only_eligible_closed_signals_with_known_costs_contribute() -> None:
    rows = _group()
    other = [dict(r, model=ASTRA_MODEL, decision_id=f"astra{i}", stock_directions=_stocks(),
                  net_usd=-100) for i, r in enumerate(rows)]
    for change in ({"eligible": False}, {"side": "WAIT"}, {"setup": "sensitive text"},
                   {"net_usd": float("nan")}, {"net_usd": None}, {"model": "sensitive text"}):
        rows.append({**rows[0], "decision_id": None, **change})
    positive = [dict(r, setup="pullback", net_usd=10, decision_id=None) for r in other]
    few = [dict(r, setup="absorption", decision_id=None) for r in other[:2]]
    result = ideas.weaknesses([*rows, *other, rows[0], *few, *positive])
    assert [w["model"] for w in result] == [ASTRA_MODEL, MINI_MODEL]
    assert result[0]["directional"] == 3
    assert result[0]["opposed"] == 0
    assert result[1]["net_usd"] == -130
    assert result[1]["trades"] == 3
    assert result[1]["losses"] == 2
    assert result[1]["directional"] == 0
    assert result[1]["reason"] and result[1]["reason_en"]


def test_wait_snapshot_uses_closed_bars_only_and_no_outcome() -> None:
    summary, evidence = _inputs()
    signal = ideas.features(summary, evidence)
    assert signal["frames"]["1m"]["time"] == AT.timestamp() - 60
    assert signal["minute"] == 600
    assert ideas.matches(dict(RULE, trend="5m", breadth="aligned", session="open"), signal)
    assert ideas.matches(dict(RULE, pattern="engulfing", activity="volume"), signal)
    assert ideas.matches(dict(RULE, pattern="vwap_cross", session="cash"), signal)
    assert ideas.matches(dict(RULE, pattern="sweep"), signal)
    assert not ideas.matches(dict(RULE, side="SELL"), signal)
    assert not ideas.matches(dict(RULE, trend="15m"), signal)
    evidence["model_input"]["chart"]["frames"]["1m"][-1]["close"] = 103
    assert signal == ideas.features(dict(summary, net_usd=500, side="SELL"), evidence)


def test_price_only_history_and_sell_mirror() -> None:
    summary, evidence = _inputs()
    summary.pop("stock_directions")
    for bar in evidence["model_input"]["chart"]["frames"]["1m"]:
        bar["high"], bar["low"] = 200 - bar["low"], 200 - bar["high"]
        bar["open"], bar["close"] = 200 - bar["open"], 200 - bar["close"]
        bar.pop("volume")
        bar.pop("vwap", None)
    sell = dict(RULE, side="SELL")
    signal = ideas.features(summary, evidence)
    assert ideas.matches(sell, signal)
    assert ideas.matches(ideas.local_ideas([])[0], signal)
    assert not ideas.matches(dict(sell, activity="volume"), signal)
    assert not ideas.matches(dict(sell, pattern="vwap_cross"), signal)
    assert not ideas.matches(dict(sell, breadth="aligned"), signal)
    assert not ideas.matches(dict(sell, session="open"), dict(signal, minute=630))
    assert not ideas.matches(dict(sell, session="cash"), dict(signal, minute=960))


def test_missing_or_flat_stocks_do_not_confirm() -> None:
    summary, evidence = _inputs()
    stock_rule = dict(RULE, breadth="aligned")
    for stocks in ({s: "up" for s in SYMBOLS[:5]}, {s: "flat" for s in SYMBOLS},
                   {**_stocks(), SYMBOLS[-1]: "down"}):
        summary["stock_directions"] = {**stocks, "FAKE": "up"}
        signal = ideas.features(summary, evidence)
        assert ideas.matches(RULE, signal)
        assert not ideas.matches(stock_rule, signal)
        assert not ideas.matches(dict(stock_rule, side="SELL"), signal)


def test_no_lookahead_across_candle_boundary_or_feed_gap() -> None:
    summary, evidence = _inputs()
    assert not ideas.features(dict(summary, decided_at=AT.replace(tzinfo=None).isoformat()), evidence)
    assert not ideas.features(dict(summary, decided_at=(AT + timedelta(seconds=8.1)).isoformat()), evidence)
    assert not ideas.features(dict(summary, decided_at=(AT - timedelta(seconds=1)).isoformat()), evidence)
    # Even if a close happens before the model returns, it was not visible at the quote.
    evidence["quote"]["timestamp"] = (AT - timedelta(milliseconds=1)).isoformat()
    assert not ideas.features(dict(summary, decided_at=AT.isoformat()), evidence)
    evidence["quote"]["timestamp"] = AT.isoformat()
    chart = evidence["model_input"]["chart"]
    chart["coverage_started_at"] = AT.timestamp() - 239.9
    assert not ideas.features(summary, evidence)
    chart["coverage_started_at"] = None
    bars = chart["frames"]["1m"]
    bars[1]["low"] = 102
    assert not ideas.features(summary, evidence)
    bars.pop(1)
    assert not ideas.features(summary, evidence)


def test_offline_rules_are_stable_and_never_evaluate_unknown_fields() -> None:
    rules = ideas.local_ideas(ideas.weaknesses(_group()))
    assert len({idea["id"] for idea in rules}) == 2
    assert all(r["side"] == "BUY" and r["breadth"] == "any" for r in rules)
    signal = ideas.features(*_inputs())
    first = rules[0]
    assert ideas.matches(first, signal)
    assert ideas.idea_id(dict(first, title="other")) == first["id"]
    assert not ideas.matches(dict(first, id="tampered"), signal)
    assert not ideas.matches(dict(first, code="untrusted"), signal)
    assert not ideas.matches(dict(RULE, pattern="bad"), signal)
    assert not ideas.matches(first, {})
    assert "1m" in ideas.describe(first)
    assert "3-bar low" in ideas.describe_en(first)


async def _call(groups: list[Row]) -> list[Row]:
    return await ideas.propose(cast(AsyncOpenAI, object()), cast(BudgetGuard, object()), ASTRA_MODEL, groups)


async def test_propose_only_sends_sanitized_aggregates(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[Row] = []

    async def response(**kwargs: Any) -> SimpleNamespace:
        requests.append(kwargs)
        first = dict(RULE, weakness_index=0)
        second = dict(first, pattern="vwap_cross", breadth="aligned")
        return SimpleNamespace(status="completed", output_text=json.dumps({"ideas": [first, second]}))

    monkeypatch.setattr(ideas, "limited_response", response)
    group = ideas.weaknesses([dict(r, stock_directions=_stocks()) for r in _group()])[0]
    actual = await _call([dict(group, model="secret"), dict(group, reason="secret", account="secret")])
    assert len(requests) == 1
    request = requests[0]
    assert request["model"] == ASTRA_MODEL
    assert request["output_limit"] == 1024
    assert request["text"]["format"]["strict"]
    assert 0 < (request["deadline"] - datetime.now(UTC)).total_seconds() <= 25
    assert "secret" not in str(request)
    payload = json.loads(request["content"][0]["content"][0]["text"])
    assert len(payload) == 1 and payload[0]["net_usd"] == -130
    assert len(actual) == 2
    assert all(ideas.matches(rule, ideas.features(*_inputs())) for rule in actual)
    assert all(idea["title"] and idea["rationale"] for idea in actual)


@pytest.mark.parametrize("bad", [{"action": "trade"}, {"weakness_index": 3}, {"session": "anytime"},
                                  {"side": "SELL"}, {"breadth": "aligned"}, {"pattern": "vwap_cross"},
                                  {"activity": "any"}])
async def test_model_cannot_extend_the_grammar(monkeypatch: pytest.MonkeyPatch, bad: Row) -> None:
    async def response(**kwargs: Any) -> SimpleNamespace:
        proposal = {**RULE, "weakness_index": 0, **bad}
        return SimpleNamespace(status="completed", output_text=json.dumps({"ideas": [proposal]}))

    monkeypatch.setattr(ideas, "limited_response", response)
    with pytest.raises(ValueError):
        await _call(ideas.weaknesses(_group()))


async def test_no_model_call_without_weakness_or_retry_on_budget_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def reject(**kwargs: Any) -> None:
        calls.append(kwargs)
        raise AnalysisDeferred("budget_limit")

    monkeypatch.setattr(ideas, "limited_response", reject)
    assert await _call([]) == []
    with pytest.raises(AnalysisDeferred, match="budget_limit"):
        await _call(ideas.weaknesses(_group()))
    assert len(calls) == 1
