"""Reserve standard Responses API costs before sending a model request."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from openai import AsyncOpenAI, omit
from openai.types.responses import Response, ResponseInputParam, ResponseTextConfigParam
from openai.types.shared_params import Reasoning

from . import astra_pacing
from .openai_budget import BudgetGuard

ASTRA_MODEL = "gpt-6.2-astra"
MINI_MODEL = "gpt-4.1-mini-2025-04-14"
MAX_COUNTED_INPUT = 20_000
TOKEN_COUNT_HEADROOM = 64


class AnalysisDeferred(Exception):
    """The workstation deliberately skipped this model call."""


@dataclass(frozen=True)
class TokenPrices:
    # Tenths of a microdollar per token, equivalent to tenths of USD per million tokens.
    input: int
    output: int
    cache_write: int

    def micros(self, input_tokens: int, output_tokens: int, cache_writes: int = 0) -> int:
        units = ((input_tokens - cache_writes) * self.input + cache_writes * self.cache_write
                 + output_tokens * self.output)
        return (units + 9) // 10


PRICES = {ASTRA_MODEL: TokenPrices(80, 400, 100), MINI_MODEL: TokenPrices(7, 28, 7)}


async def limited_response(
    client: AsyncOpenAI,
    budget: BudgetGuard,
    model: str,
    content: ResponseInputParam,
    instructions: str,
    text: ResponseTextConfigParam,
    output_limit: int,
    deadline: datetime,
) -> Response:
    prices = PRICES[model]
    now = datetime.now(UTC)
    snapshot = await asyncio.to_thread(budget.snapshot, now)
    if not snapshot.authorized:
        raise AnalysisDeferred("budget_renewal")
    if not snapshot.remaining_micros or snapshot.blocked:
        raise AnalysisDeferred("budget_limit")
    if now >= deadline or snapshot.period_end <= deadline + timedelta(seconds=8):
        raise AnalysisDeferred("budget_pacing")

    astra = astra_pacing.request.get() if model == ASTRA_MODEL else None
    if astra is not None:
        cap = await asyncio.to_thread(budget.astra_capacity, now)
        if reason := cap.block(astra):
            raise AnalysisDeferred(reason)

    effort: Reasoning = {"effort": "low"}
    reasoning = effort if model == ASTRA_MODEL else omit
    counted = await client.responses.input_tokens.count(
        model=model, input=content, instructions=instructions, text=text, reasoning=reasoning,
    )
    if not 0 < counted.input_tokens <= MAX_COUNTED_INPUT:
        raise ValueError("Unexpected OpenAI input token count")
    input_bound = counted.input_tokens + TOKEN_COUNT_HEADROOM
    # Reserve the higher write rate on all input as a buffer. Requests opt out of Astra prompt caching.
    maximum = prices.micros(input_bound, output_limit, input_bound)
    if datetime.now(UTC) >= deadline:
        raise AnalysisDeferred("budget_pacing")
    try:
        reservation = await asyncio.to_thread(budget.reserve, maximum, datetime.now(UTC),
                                              astra=astra, mini=model == MINI_MODEL)
    except astra_pacing.Paced as error:
        raise AnalysisDeferred(str(error)) from error
    if reservation is None:
        raise AnalysisDeferred("budget_limit")
    if datetime.now(UTC) >= deadline:
        await asyncio.to_thread(budget.settle, reservation, 0, unsent=True)
        raise AnalysisDeferred("budget_pacing")

    # Preserve the entire reservation if the provider times out or omits usage.
    response = await client.responses.create(
        model=model, input=content, instructions=instructions, text=text, reasoning=reasoning,
        max_output_tokens=output_limit, store=False, service_tier="default",
        prompt_cache_options={"mode": "explicit"} if model == ASTRA_MODEL else omit,
    )
    usage = response.usage
    if usage is not None:
        writes = getattr(usage.input_tokens_details, "cache_write_tokens", None)
        if writes is None:
            writes = usage.input_tokens if model == ASTRA_MODEL else 0
        if not 0 <= writes <= usage.input_tokens:
            raise ValueError("Unexpected OpenAI cache-write token count")
        # Price reads at the standard input rate, so the ledger upper-bounds the charge.
        charged = prices.micros(usage.input_tokens, usage.output_tokens, writes)
        await asyncio.to_thread(budget.settle, reservation, charged)
    return response
