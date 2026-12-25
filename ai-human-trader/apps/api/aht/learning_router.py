"""Conditional model confirmation over identical recorded NQ proposals.

This measures agreement as a filter on the source model's candidates. It cannot
estimate either model's unrestricted trading P&L, new trades on WAIT, or fills
at the challenger's latency. Only the caller applies a policy on later days.
"""

import asyncio
import base64
import hashlib
import json
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import groupby
from typing import Any, Literal
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI
from openai.types.responses import ResponseInputParam, ResponseTextConfigParam
from pydantic import Field, StrictBool, model_validator

from . import es_context, formula26
from .budgeted_openai import ASTRA_MODEL, MINI_MODEL, limited_response
from .contracts import Candle, Model, Tick
from .openai_budget import BudgetGuard
from .opportunity_scan import SCANNER_INSTRUCTION, scanner_context
from .quant_engine import KEYS
from .vision import ChartInput, OpenCVChartRenderer

Record = dict[str, Any]
NY = ZoneInfo("America/New_York")
OTHER = {ASTRA_MODEL: MINI_MODEL, MINI_MODEL: ASTRA_MODEL}
SETUPS = ("breakout", "retest", "pullback", "reversal", "range", "other", "absorption")
MIN_DAYS, MIN_PAIRS, MIN_DIFFERENCES = 3, 8, 3
MAX_SECONDS = 8
REASONS = {
    "gathering": ("בכל שלב נדרשים 8 זוגות ב־3 ימים, 3 הבדלים וייצוג לשני מקורות האיתות",
                  "Each stage needs 8 pairs over 3 days, 3 disagreements and both signal sources"),
    "inconclusive": ("לא נמצא יתרון עקבי בשני מקורות האיתות. המסלול הקיים נשמר",
                     "No consistent advantage across both signal sources. Existing routing retained"),
    "validating": ("עבר סינון ראשוני. האימות ייעשה על ימים חדשים",
                   "Screen passed. Validating on later days"),
    "active": ("היתרון אומת בימים חדשים. לאחר אימות הדוח המודל נבחר לאישור כניסות בסטאפ הזה",
               "Validated on later days. The verified report selects this model to confirm future entries."),
    "rolled_back": ("היתרון לא נשמר. הבחירה חזרה לברירת המחדל",
                    "The edge did not hold. Default routing restored."),
}


# Keep the paper worker independent of the desktop execution module. A test
# verifies the schema against the source Signal contract.
class Signal(Model):
    action: Literal["WAIT", "BUY", "SELL"]
    setup: Literal["breakout", "retest", "pullback", "reversal", "range", "other"] | None = None
    reason: str | None = None


class FormulaSignal(Signal):
    """Extra explicit attribution only on requests actually containing a level."""
    formula26: StrictBool

    @model_validator(mode="after")
    def check_side(self) -> "FormulaSignal":
        if self.formula26 and (self.action != "SELL" or self.setup != "reversal"):
            raise ValueError("A resistance rejection must be a short reversal")
        return self


class EsSignal(Signal):
    es_effect: str = Field(min_length=1, max_length=140)


class EsFormulaSignal(FormulaSignal, EsSignal):
    pass


QUANT_INSTRUCTION = (
    " quote.quant_context.scores gives estimates by setup:side on closed NQ bars. "
    "p_tp is the probability of hitting the 30-tick target, ev_usd is expected net USD per contract "
    "with a 30-tick stop and costs, n is sample size. Treat small or uncalibrated samples cautiously. "
    "Weigh only the matching pair alongside price action. No automatic threshold or veto. "
    "For BUY, SELL and WAIT return quant_key (one supplied key for the setup and direction considered, "
    "or null if none fits) and quant_effect (one short Hebrew sentence explaining how probability and "
    "expected value supported, weakened or did not affect the decision and why). "
    "For WAIT use the closest candidate if applicable. For absorption use absorption, for formula26 use "
    "formula26. Never invent a score. Keep the ordinary reason focused on observed market evidence."
)


class QuantSignal(Signal):
    quant_key: str | None
    quant_effect: str = Field(min_length=1, max_length=140)


class QuantEsSignal(QuantSignal, EsSignal):
    pass


class QuantFormulaSignal(QuantSignal, FormulaSignal):
    pass


class QuantEsFormulaSignal(QuantSignal, EsFormulaSignal):
    pass


def quant_decision(quote: Record, answer: Record, model: str | None) -> Record | None:
    """Bind the model's attribution to the actual input, never to a later score."""
    context = quote.get("quant_context")
    if not context:
        return None
    key = answer.get("quant_key")
    action = answer["action"]
    score = context["scores"].get(key)
    if action != "WAIT":
        setup = ("absorption" if "absorption_setup" in quote else
                 "formula26" if answer.get("formula26") else answer.get("setup"))
        if key != f"{setup}:{'LONG' if action == 'BUY' else 'SHORT'}":
            score = None
    effect = (answer.get("quant_effect") or "").strip()
    valid = bool(effect) and (score is not None or key is None)
    return dict(model=model, action=action, at=context["at"], version=context["version"],
                key=key if score else None, score=score, effect=effect if valid else None)


def signal_type(instructions: str) -> type[Signal]:
    if QUANT_INSTRUCTION in instructions:
        if es_context.INSTRUCTION in instructions:
            return QuantEsFormulaSignal if formula26.INSTRUCTION in instructions else QuantEsSignal
        return QuantFormulaSignal if formula26.INSTRUCTION in instructions else QuantSignal
    if es_context.INSTRUCTION in instructions:
        return EsFormulaSignal if formula26.INSTRUCTION in instructions else EsSignal
    return FormulaSignal if formula26.INSTRUCTION in instructions else Signal


WAIT_INSTRUCTION = ("For WAIT, return null setup and a short factual Hebrew reason naming the timeframe "
                    "and the missing confirmation, conflicting evidence, or missing data. "
                    "Use one observable fact, not a trade recommendation.")


def signal_schema(instructions: str) -> Record:
    """Keep pre-upgrade replays faithful while requiring a reason on new responses."""
    schema = signal_type(instructions).model_json_schema()
    for prop in schema["properties"].values():
        prop.pop("default", None)
    if WAIT_INSTRUCTION in instructions:
        schema["properties"]["reason"] = {"type": "string", "minLength": 1, "maxLength": 350}
    schema["required"] = list(schema["properties"])
    return schema


def _input(trace: Record) -> ResponseInputParam:
    """Recreate only the saved request. Refuse changed or unreproducible charts."""
    data = trace["data"]
    quote = data["quote"]
    chart = ChartInput(**trace["chart"])
    extras = {"nasdaq_equities", "edgar_notices", "absorption_setup", "book_at", "scanner_context", "formula26",
              "es_context", "absorption_location", "quant_context"}
    if (trace["image_detail"] != "low" or not trace["instructions"].strip()
            or set(data) - {"quote", "bars", "candle_coverage", "bar_columns", "equity_horizon_unit"}
            or set(quote) - set(Tick.model_fields) - extras
            or not chart.frames or set(chart.frames) - {"1h", "15m", "5m", "1m", "15s"}
            or set(chart.frames) != set(data["bars"])):
        raise ValueError("Unsupported saved model input")
    as_of = Tick.model_validate({k: v for k, v in quote.items() if k not in extras}).timestamp.timestamp()
    if "quant_context" in quote or QUANT_INSTRUCTION in trace["instructions"]:
        context = quote.get("quant_context")
        if (QUANT_INSTRUCTION not in trace["instructions"] or not chart.label.startswith("NQ ")
                or not isinstance(context, dict) or set(context) != {"at", "version", "scores"}
                or context["at"] != quote["timestamp"] or not isinstance(context["version"], str)
                or not isinstance(context["scores"], dict) or not context["scores"]):
            raise ValueError("Invalid recorded quantitative context")
        for key, score in context["scores"].items():
            if (key not in KEYS or not isinstance(score, dict)
                    or set(score) != {"n", "p_tp", "ev_usd", "calibrated"}
                    or type(score["n"]) is not int or score["n"] < 1
                    or not isinstance(score["calibrated"], bool)
                    or not 0 <= score["p_tp"] <= 1 or not -1e6 <= score["ev_usd"] <= 1e6):
                raise ValueError("Invalid recorded pair score")
    if "es_context" in quote or es_context.INSTRUCTION in trace["instructions"]:
        info = es_context.EsContext.model_validate(quote.get("es_context"))
        if (es_context.INSTRUCTION not in trace["instructions"] or not chart.label.startswith("NQ ")
                or not 0 <= as_of - info.at.timestamp() <= es_context.MAX_AGE.total_seconds()
                or (info.change_15s_ticks is None and info.change_60s_ticks is None)):
            raise ValueError("Invalid ES evidence for the recorded chart")
    if "book_at" in quote:
        at = datetime.fromisoformat(quote["book_at"])
        if at.utcoffset() is None or not 0 <= at.timestamp() - as_of <= 4:
            raise ValueError("Invalid decision-time quote timestamp")
    columns = data.get("bar_columns")
    if columns is not None and tuple(columns) != tuple(Candle.model_fields):
        raise ValueError("Unexpected column order")
    for frame, bars in chart.frames.items():
        if len(bars) > 32 or any(Candle.model_validate(bar).time > as_of for bar in bars):
            raise ValueError("Invalid candle history")
        expected = [[bar[c] for c in columns] for bar in bars[-16:]] if columns else bars[-16:]
        if expected != data["bars"][frame]:
            raise ValueError("Candle history and prompt disagree")
    if "scanner_context" in quote or SCANNER_INSTRUCTION in trace["instructions"]:
        facts = quote.get("scanner_context")
        if (not isinstance(facts, dict) or "absorption_setup" in quote
                or SCANNER_INSTRUCTION not in trace["instructions"]
                or not {"setup", "side", "frame", "bar_time", "level"} <= facts.keys()):
            raise ValueError("Missing or incompatible scanner context")
        rebuilt = scanner_context(chart, quote, setup=facts["setup"], frame=facts["frame"],
                                  side=facts["side"], bar_time=facts["bar_time"], level=facts["level"])
        if rebuilt is None or facts != rebuilt:
            raise ValueError("Scanner context and recorded chart disagree")
    dynamic_turn = formula26.DYNAMIC_INSTRUCTION in trace["instructions"]
    if "formula26" in quote or formula26.INSTRUCTION in trace["instructions"] or dynamic_turn:
        info = quote.get("formula26")
        if (not isinstance(info, dict) or "absorption_setup" in quote
                or dynamic_turn != ("turn" in info)
                or formula26.INSTRUCTION not in trace["instructions"] or not chart.label.startswith("NQ ")
                or not formula26.matches(info, chart.frames, as_of, quote["last"], quote.get("bid"))):
            raise ValueError("Invalid 2.6 evidence for the recorded chart")
    picture, _ = OpenCVChartRenderer().render(chart)
    if hashlib.sha256(picture).hexdigest() != trace["image_sha256"]:
        raise ValueError("Recorded chart checksum mismatch")
    encoded = base64.b64encode(picture).decode("ascii")
    return [{"role": "user", "content": [
        {"type": "input_text", "text": json.dumps(data, separators=(",", ":"), allow_nan=False)},
        {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}", "detail": "low"},
    ]}]


async def challenge(client: AsyncOpenAI, budget: BudgetGuard, evidence: Record, *, deadline: datetime,
                    same_model: bool = False) -> Record:
    """One budgeted replay. Failures are missing pairs, never simulated WAITs."""
    start = time.monotonic()
    now = datetime.now(UTC)
    deadline = min(deadline, now + timedelta(seconds=MAX_SECONDS))
    if deadline <= now:
        raise TimeoutError("Replay deadline elapsed")
    async with asyncio.timeout((deadline - now).total_seconds()):
        try:
            trace = evidence["model_input"]
            source_model = trace["model"]
            if source_model not in OTHER:
                raise ValueError("Unsupported recorded model")
            model = source_model if same_model else OTHER[source_model]
            content = await asyncio.to_thread(_input, trace)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("Missing or malformed saved model input") from exc
        schema = signal_schema(trace["instructions"])
        text: ResponseTextConfigParam = {
            "format": {"type": "json_schema", "name": "Signal", "schema": schema, "strict": True},
        }
        limit = (1024 if model == ASTRA_MODEL else 420 if QUANT_INSTRUCTION in trace["instructions"]
                 else 280 if es_context.INSTRUCTION in trace["instructions"] else 220)
        if same_model:
            saved_limit = trace["max_output_tokens"]
            if saved_limit not in (220, 280, 420, 1024) or (model == ASTRA_MODEL) != (saved_limit == 1024):
                raise ValueError("Unsupported recorded output limit")
            limit = saved_limit
        response = await limited_response(
            client.with_options(timeout=7, max_retries=0), budget, model, content, trace["instructions"],
            text, limit, deadline,
        )
        if response.status != "completed":
            raise ValueError("Incomplete paper review")
        signal = signal_type(trace["instructions"]).model_validate_json(response.output_text)
        if signal.action != "WAIT" and (not signal.setup or not (signal.reason or "").strip()):
            raise ValueError("Missing paper review rationale or setup")
        elapsed = time.monotonic() - start
        if datetime.now(UTC) >= deadline or elapsed > MAX_SECONDS:
            raise TimeoutError("Replay deadline elapsed")
        return {"model": model, **signal.model_dump(), "elapsed_ms": round(elapsed * 1000, 1)}


def confirms(row: Record, answer: Record) -> bool:
    """Never open an opposite position or borrow confirmation from another setup."""
    setup = "retest" if row.get("setup") == "absorption" else row.get("setup")
    return (setup in SETUPS and row.get("side") in ("BUY", "SELL")
            and row.get("formula26", False) is answer.get("formula26", False)
            and answer.get("action") == row["side"] and answer.get("setup") == setup)


def _candidates(rows: list[Record], through: str) -> list[Record]:
    if date.fromisoformat(through).isoformat() != through:
        raise ValueError("Expected YYYY-MM-DD")
    candidates = []
    for row in rows:
        try:
            if (row["day"] > through or row["eligible"] is not True or row["side"] not in ("BUY", "SELL")
                    or row["setup"] not in SETUPS or row["model"] not in OTHER
                    or not isinstance(row["decision_id"], str) or not row["decision_id"].strip()):
                continue
            at = datetime.fromisoformat(row["decided_at"])
            if at.utcoffset() is not None and at.astimezone(NY).date().isoformat() == row["day"]:
                candidates.append(row)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return candidates


def sample(rows: list[Record], *, through_day: str, limit: int) -> list[Record]:
    """Stratify by setup and alternate sources without reading outcomes."""
    if limit <= 0:
        return []

    def priority(key: str) -> bytes:
        return hashlib.sha256(f"{through_day}/{key}".encode()).digest()

    groups: dict[str, dict[str, list[Record]]] = defaultdict(lambda: defaultdict(list))
    candidates = _candidates(rows, through_day)
    seen = {r["decision_id"] for r in candidates if r.get("challenger") is not None}
    for row in sorted(candidates, key=lambda r: priority(r["decision_id"])):
        if row["decision_id"] not in seen:
            seen.add(row["decision_id"])
            groups[row["setup"]][row["model"]].append(row)
    ranked: list[tuple[int, bytes, str, Record]] = []
    for setup, sources in groups.items():
        balanced = sorted((i, priority(setup + source), row["decision_id"], row)
                          for source, batch in sources.items() for i, row in enumerate(batch))
        ranked.extend((i, priority(setup), key, row) for i, (_, _, key, row) in enumerate(balanced))
    return [row for _, _, _, row in sorted(ranked)[:limit]]


@dataclass(frozen=True)
class _Pair:
    day: str
    source: str
    cents: int
    agrees: bool

    def net(self, model: str) -> int:
        return self.cents if self.source == model or self.agrees else 0


def _pairs(rows: list[Record], through: str) -> dict[str, list[_Pair]]:
    seen: dict[str, tuple[str, _Pair] | None] = {}
    for row in _candidates(rows, through):
        try:
            answer, net = row["challenger"], row["net_usd"]
            closed = datetime.fromisoformat(row["closed_at"])
            elapsed = answer["elapsed_ms"]
            if (answer["model"] != OTHER[row["model"]] or type(elapsed) not in (int, float)
                    or not 0 <= elapsed <= MAX_SECONDS * 1000 or type(net) not in (int, float)
                    or not -1e12 < net < 1e12 or closed <= datetime.fromisoformat(row["decided_at"])
                    or closed.astimezone(NY).date().isoformat() != row["day"]):
                continue
            signal = Signal.model_validate({k: answer[k] for k in Signal.model_fields})
            if signal.action != "WAIT" and (not signal.setup or not (signal.reason or "").strip()):
                continue
            key = row["decision_id"]
            pair = _Pair(row["day"], row["model"], round(net * 100), confirms(row, answer))
            item = (row["setup"], pair)
            seen[key] = item if seen.get(key, item) == item else None
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    groups: dict[str, list[_Pair]] = defaultdict(list)
    for value in seen.values():
        if value is not None:
            groups[value[0]].append(value[1])
    return groups


def _winner(block: list[_Pair]) -> str | None:
    # The source always accepts its own proposals. Require the same winner
    # regardless of which model proposed, and after dropping the strongest day or pair.
    for model, other in OTHER.items():
        by_source: dict[str, int] = defaultdict(int)
        by_day: dict[str, int] = defaultdict(int)
        best_pair = 0
        for p in block:
            delta = p.net(model) - p.net(other)
            best_pair = max(delta, best_pair)
            by_source[p.source] += delta
            by_day[p.day] += delta
        if (all(by_source[s] > 0 for s in OTHER)
                and sum(by_day.values()) > max(best_pair, max(by_day.values()))
                and sum(p.net(model) for p in block) > 0):
            return model
    return None


def _score(setup: str, pairs: list[_Pair]) -> Record:
    """Freeze a screening winner. Require a disjoint block to validate it."""
    pairs.sort(key=lambda p: p.day)
    block: list[_Pair] = []
    stage, reason = "gathering", "gathering"
    candidate: str | None = None
    days = 0
    for _, group in groupby(pairs, key=lambda p: p.day):
        block.extend(group)
        days += 1
        if days < MIN_DAYS or len(block) < MIN_PAIRS:
            continue
        ready = sum(not p.agrees for p in block) >= MIN_DIFFERENCES and len({p.source for p in block}) == 2
        if stage != "active" and not ready:
            continue
        winner = _winner(block) if ready else None
        if stage == "active" and winner != candidate:
            stage, reason, candidate = "rolled_back", "rolled_back", None
        elif stage == "validating":
            if winner == candidate:
                stage = reason = "active"
            else:
                stage, reason, candidate = "gathering", "inconclusive", None
        elif stage != "active":
            candidate = winner
            stage = "validating" if winner else "gathering"
            reason = "validating" if winner else "inconclusive"
        days, block = 0, []
    return {"setup": setup, "model": candidate if stage == "active" else None,
            "candidate": candidate, "status": stage, "reason": REASONS[reason][0], "reason_en": REASONS[reason][1],
            "pairs": len(pairs), "days": len({p.day for p in pairs}),
            "disagreements": sum(not p.agrees for p in pairs),
            "mini_net_usd": sum(p.net(MINI_MODEL) for p in pairs) / 100,
            "astra_net_usd": sum(p.net(ASTRA_MODEL) for p in pairs) / 100}


def evaluate(rows: list[Record], *, through_day: str) -> Record:
    groups = _pairs(rows, through_day)
    scores = [_score(setup, groups[setup]) for setup in SETUPS]
    return {"policy": {r["setup"]: r["model"] for r in scores if r["model"]}, "per_setup": scores}

