import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aht import roi_explanation
from aht.absorption import AbsorptionSignal
from aht.budgeted_openai import MINI_MODEL, AnalysisDeferred

TRIANGLE = AbsorptionSignal("BUY", 26625, 1797247560, 12, 26630, 1797247680, 26635.75)
TEXT = "לאחר ספיגה בבדיקה חוזרת של 26625, נר הדקה נסגר מעל 26630."


async def test_compact_budgeted_description_only(monkeypatch):
    reply = SimpleNamespace(status="completed", output_text=json.dumps({"explanation": TEXT}))
    call = AsyncMock(return_value=reply)
    monkeypatch.setattr(roi_explanation, "limited_response", call)
    client, budget = object(), object()
    assert await roi_explanation.explain(client, budget, TRIANGLE, "2027-03") == TEXT
    call.assert_awaited_once()
    args = call.await_args.kwargs
    assert args["client"] is client and args["budget"] is budget and args["model"] == MINI_MODEL
    assert args["output_limit"] <= 150
    message, = args["content"]
    fragment, = message["content"]
    assert fragment["type"] == "input_text"
    assert json.loads(fragment["text"]) == dict(
        expiry="2027-03", side="BUY", level=26625, absorption_delta=12,
        rejection_extreme=26630, confirmation_close=26635.75, seconds_after_retest=120,
    )
    fmt = args["text"]["format"]
    assert fmt["strict"] and not fmt["schema"]["additionalProperties"]
    assert list(fmt["schema"]["properties"]) == ["explanation"]


async def test_budget_denial_never_retried(monkeypatch):
    call = AsyncMock(side_effect=AnalysisDeferred("budget_limit"))
    monkeypatch.setattr(roi_explanation, "limited_response", call)
    with pytest.raises(AnalysisDeferred, match="budget_limit"):
        await roi_explanation.explain(object(), object(), TRIANGLE, "2027-03")
    call.assert_awaited_once()


@pytest.mark.parametrize(("status", "body"), [
    ("incomplete", {"explanation": TEXT}), ("completed", {"action": "BUY", "explanation": TEXT}),
    ("completed", {"explanation": "WAIT"}), ("completed", {"explanation": "המחיר נסגר מעל 513."}),
    ("completed", {"explanation": "א" * 181}), ("completed", {"explanation": ""}),
])
async def test_unusable_outputs_raise(monkeypatch, status, body):
    reply = SimpleNamespace(status=status, output_text=json.dumps(body))
    monkeypatch.setattr(roi_explanation, "limited_response", AsyncMock(return_value=reply))
    with pytest.raises(ValueError):
        await roi_explanation.explain(object(), object(), TRIANGLE, "2027-03")


async def test_invalid_metadata_never_sent(monkeypatch):
    call = AsyncMock()
    monkeypatch.setattr(roi_explanation, "limited_response", call)
    for candidate, expiry in ((TRIANGLE, "SECRET"), (replace(TRIANGLE, side="PRIVATE"), "2027-03"),
                              (replace(TRIANGLE, level=float("nan")), "2027-03")):
        with pytest.raises(ValueError):
            await roi_explanation.explain(object(), object(), candidate, expiry)
    call.assert_not_awaited()
