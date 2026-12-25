"""Optional description of an already confirmed ROI NQ triangle, independent of execution."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from openai import AsyncOpenAI

from .absorption import AbsorptionSignal
from .budgeted_openai import MINI_MODEL, limited_response
from .contracts import Model
from .openai_budget import BudgetGuard


class _Description(Model):
    explanation: str


_INSTRUCTIONS = (
    "Explain a confirmed ROI NQ triangle retrospectively in one short Hebrew sentence (max 180 characters). "
    "Describe the absorption retest and how the one-minute candle closed beyond the rejection extreme. "
    "Use only the supplied facts. Use Hebrew words, with digits only for supplied prices, no thousands separators. "
    "Do not select an action, offer advice, predict results, claim a fill or invent market context."
)


async def explain(client: AsyncOpenAI, budget: BudgetGuard, candidate: AbsorptionSignal, expiry: str,
                  *, location: dict[str, Any] | None = None) -> str:
    """Return prose only. Budget, timeout and invalid response errors propagate to the caller."""
    prices = (candidate.level, candidate.rejection_extreme, candidate.confirmation_close)
    if (candidate.side not in ("BUY", "SELL") or not re.fullmatch(r"20[0-9]{2}-(03|06|09|12)", expiry)
            or any(type(p) not in (int, float) or not 0 < p <= 10_000_000 or p % .25 for p in prices)
            or type(candidate.absorption_delta) is not int or candidate.absorption_delta <= 0
            or type(candidate.confirmed_at) is not int or type(candidate.retest_at) is not int
            or not 0 < candidate.retest_at < candidate.confirmed_at):
        raise ValueError("Invalid ROI NQ triangle metadata")
    facts = {
        "expiry": expiry, "side": candidate.side, "level": candidate.level,
        "absorption_delta": candidate.absorption_delta, "rejection_extreme": candidate.rejection_extreme,
        "confirmation_close": candidate.confirmation_close,
        "seconds_after_retest": candidate.confirmed_at - candidate.retest_at,
    }
    instructions = _INSTRUCTIONS
    if location is not None:
        facts["absorption_location"] = location
        instructions += (" You may mention a nearby supplied structure reference by its Hebrew name, without quoting "
                         "its price. Distinguish a value edge from a point of control and omit missing references.")
    payload = json.dumps(facts, separators=(",", ":"), allow_nan=False)
    async with asyncio.timeout(6):
        response = await limited_response(
            client=client, budget=budget, model=MINI_MODEL, instructions=instructions,
            content=[{"role": "user", "content": [{"type": "input_text", "text": payload}]}],
            text={"format": {"type": "json_schema", "name": "RoiNQExplanation",
                             "schema": _Description.model_json_schema(), "strict": True}},
            output_limit=120, deadline=datetime.now(UTC) + timedelta(seconds=6),
        )
    if response.status != "completed" or not response.output_text:
        raise ValueError("Missing ROI NQ explanation")
    text = _Description.model_validate_json(response.output_text).explanation.strip()
    if (not re.fullmatch(r"[א-ת0-9 .,־–'״׳-]{1,180}", text) or not re.search("[א-ת]", text)
            or any(float(number) not in prices for number in re.findall(r"[0-9]+(?:\.[0-9]+)?", text))):
        raise ValueError("Invalid ROI NQ explanation")
    return text
