import base64
import json
from dataclasses import dataclass
from importlib.resources import files
from time import perf_counter
from typing import Any, Protocol

from openai import AsyncOpenAI
from openai.types.responses import ResponseInputParam

from .contracts import Proposal
from .settings import Settings

PROMPT_VERSION = "aht-market-v1"
PROMPT = files("aht").joinpath("market-v1.txt").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Analysis:
    proposal: Proposal
    model: str
    latency_ms: float
    cost_usd: float


class ReasoningProvider(Protocol):
    available: bool
    max_request_budget: float
    name: str

    async def analyze(self, context: dict[str, Any], charts: list[bytes]) -> Analysis: ...
    async def close(self) -> None: ...


class OpenAIReasoner:
    def __init__(self, settings: Settings):
        self.name = settings.model
        self.client = (AsyncOpenAI(api_key=settings.openai_key, timeout=8.0, max_retries=0)
                       if settings.openai_key and settings.pricing else None)
        self.available = self.client is not None
        self.pricing = settings.pricing or (0.0, 0.0)
        # The context has a 64 KiB cap and contains three bounded-size low-detail images at most.
        self.max_request_budget = (self.pricing[0] * 72_000 + self.pricing[1] * 1600) / 1_000_000

    async def analyze(self, context: dict[str, Any], charts: list[bytes]) -> Analysis:
        if self.client is None:
            raise RuntimeError("OpenAI key and model pricing are required")
        payload = json.dumps(context, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        if len(payload) > 65_536 or len(charts) > 3:
            raise ValueError("Analysis context exceeds its configured bound")
        content: list[Any] = [{"type": "input_text", "text": payload}]
        content.extend({"type": "input_image", "detail": "low",
                        "image_url": "data:image/png;base64," + base64.b64encode(chart).decode("ascii")}
                       for chart in charts)
        inputs: ResponseInputParam = [{"role": "user", "content": content}]
        start = perf_counter()
        response = await self.client.responses.parse(
            model=self.name, instructions=PROMPT, input=inputs,
            text_format=Proposal, max_output_tokens=1600, store=False,
        )
        if response.status != "completed" or response.output_parsed is None or response.usage is None:
            raise ValueError("No complete structured response with usage")
        usage = response.usage
        cost = (usage.input_tokens * self.pricing[0] + usage.output_tokens * self.pricing[1]) / 1_000_000
        return Analysis(response.output_parsed, response.model, (perf_counter() - start) * 1000, cost)

    async def close(self) -> None:
        if self.client:
            await self.client.close()


def opportunity_score(proposal: Proposal) -> float:
    evidence = len(proposal.supporting_evidence)
    conflict = len(proposal.conflicting_evidence)
    agreement = evidence / max(1, evidence + conflict)
    return round(100 * (0.75 * proposal.confidence_score + 0.25 * agreement), 1)
