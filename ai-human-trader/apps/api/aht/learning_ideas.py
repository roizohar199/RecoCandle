"""Bounded NQ research hypotheses. No order, account or live decision dependencies."""

import asyncio
import hashlib
import json
import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any, Literal
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict

from .budgeted_openai import ASTRA_MODEL, MINI_MODEL, limited_response
from .contracts import TIMEFRAMES
from .equities import SYMBOLS
from .openai_budget import BudgetGuard

Record = dict[str, Any]
NY = ZoneInfo("America/New_York")
_MODELS = (ASTRA_MODEL, MINI_MODEL, "unknown", "prior_high_rule")
_SETUPS = {"breakout": "פריצה", "retest": "ריטסט", "pullback": "תיקון במגמה", "reversal": "היפוך",
           "range": "דשדוש", "other": "אחר", "absorption": "ספיגה", "prior_high_short": "שיא אתמול"}
_SIDE = {"BUY": "לונג", "SELL": "שורט"}
_PATTERNS = {"breakout": "פריצת טווח", "sweep": "פריצת שווא",
             "vwap_cross": "חציית VWAP", "engulfing": "נר בולע"}


def _number(x: Any) -> bool:
    return type(x) in (int, float) and -1e12 < x < 1e12


def _breadth(row: Record) -> str | None:
    values = row.get("stock_directions")
    if not isinstance(values, dict):
        return None
    known = [values[s] for s in SYMBOLS if values.get(s) in ("up", "down", "flat")]
    if len(known) >= 6:
        for side, direction in (("BUY", "up"), ("SELL", "down")):
            if 5 * known.count(direction) >= 3 * len(known):
                return side
    return None


def weaknesses(rows: list[Record]) -> list[Record]:
    """Rank net-negative cohorts of eligible resolved signals. Never infer missing P&L."""
    grouped: dict[tuple[str, str, str], list[Record]] = defaultdict(list)
    seen: set[str] = set()
    for row in rows:
        setup, side, model = row.get("setup"), row.get("side"), row.get("model")
        if (row.get("eligible") is not True or not _number(row.get("net_usd"))
                or not isinstance(setup, str) or setup not in _SETUPS
                or not isinstance(side, str) or side not in _SIDE or model not in _MODELS):
            continue
        key = row.get("decision_id")
        if isinstance(key, str) and key:
            if key in seen:
                continue
            seen.add(key)
        grouped[setup, side, model].append(row)
    result: list[Record] = []
    for (setup, side, model), group in grouped.items():
        net = round(math.fsum(row["net_usd"] for row in group), 2)
        n = len(group)
        if n < 3 or net >= 0:
            continue
        losses = sum(row["net_usd"] < 0 for row in group)
        aligned = [_breadth(row) for row in group]
        opposed = sum(v is not None and v != side for v in aligned)
        directional = len(aligned) - aligned.count(None)
        reason = f"{losses} הפסדים מתוך {n} עסקאות, תוצאה נטו שלילית"
        reason_en = f"{losses} losses in {n} trades, negative net P&L"
        if directional:
            reason += f". מתוך {directional} איתותים עם רוב מובהק במניות, {opposed} היו נגדו"
            reason_en += f". Of {directional} signals with directional breadth, {opposed} opposed it"
        result.append(dict(setup=setup, side=side, model=model, trades=n, losses=losses, net_usd=net,
                           directional=directional, opposed=opposed, reason=reason, reason_en=reason_en))
    return sorted(result, key=lambda w: (w["net_usd"], w["setup"], w["side"], w["model"]))


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    side: Literal["BUY", "SELL"]
    pattern: Literal["breakout", "sweep", "vwap_cross", "engulfing"]
    timeframe: Literal["15s", "1m", "5m"]
    trend: Literal["any", "5m", "15m"]
    breadth: Literal["any", "aligned"]
    activity: Literal["any", "range", "volume"]
    session: Literal["any", "open", "cash"]


class _Suggestion(_Rule):
    weakness_index: Literal[0, 1, 2, 3]


class _Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ideas: list[_Suggestion]


class _PriceIdea(BaseModel):
    """A constrained second opinion when the broader proposal fails validation."""
    model_config = ConfigDict(extra="forbid", strict=True)
    pattern: Literal["breakout", "sweep", "engulfing"]
    timeframe: Literal["15s", "1m", "5m"]
    trend: Literal["5m", "15m"]
    activity: Literal["any", "range"]
    session: Literal["any", "open", "cash"]


def _rule(idea: Record) -> _Rule:
    return _Rule.model_validate({k: v for k, v in idea.items() if k not in ("id", "title", "rationale")})


def idea_id(idea: Record) -> str:
    """Only predicates and their semantics identify a hypothesis, never the model or display text."""
    digest = hashlib.sha256(("v1:" + _rule(idea).model_dump_json()).encode()).hexdigest()
    return "nq_" + digest[:20]


def _idea(rule: _Rule, problem: Record | None) -> Record:
    item = rule.model_dump()
    title = f"{_PATTERNS[rule.pattern]} · {_SIDE[rule.side]} · {rule.timeframe}"
    rationale = "השערה מקומית לבדיקה ראשונית בהיעדר מדגם מספיק"
    if problem:
        setup = _SETUPS[problem["setup"]]
        rationale = (f"לבדוק אם {title} משפר את התוצאה מול {setup} באותו כיוון "
                     f"אחרי {problem['losses']} הפסדים מתוך {problem['trades']}")
        if problem.get("basis") == "historical_gross":
            rationale += " ביומן ההיסטורי לפני עמלות"
        elif problem.get("basis") == "journal_gross":
            rationale += " ביומן הביצועים היומי לפני עמלות"
    return dict(item, id=idea_id(item), title=title, rationale=rationale)


def _aggregate(items: list[Record]) -> list[Record]:
    # Re-project even caller-provided summaries. No arbitrary strings from the journal go to a model.
    result: list[Record] = []
    for r in items:
        setup, model, side = r.get("setup"), r.get("model"), r.get("side")
        n, losses = r.get("trades", 0), r.get("losses", 0)
        directional, opposed = r.get("directional", 0), r.get("opposed", 0)
        if (not isinstance(setup, str) or setup not in _SETUPS or model not in _MODELS
                or not isinstance(side, str) or side not in _SIDE
                or any(type(v) is not int for v in (n, losses, directional, opposed))
                or not 3 <= n <= 10_000_000 or not 1 <= losses <= n or not 0 <= opposed <= directional <= n):
            continue
        if r.get("basis") in ("historical_gross", "journal_gross"):
            if not _number(r.get("gross_usd")) or r["gross_usd"] >= 0:
                continue
            result.append(dict(setup=setup, model=model, side=side, trades=n, losses=losses,
                               basis=r["basis"], gross_usd=round(r["gross_usd"], 2),
                               directional=0, opposed=0))
        elif _number(r.get("net_usd")) and r["net_usd"] < 0:
            result.append(dict(setup=setup, model=model, side=side, trades=n, losses=losses,
                               net_usd=round(r["net_usd"], 2), directional=directional, opposed=opposed))
        if len(result) == 4:
            break
    return result


def local_ideas(weaknesses: list[Record]) -> list[Record]:
    """Reproducible offline controls. The caller records these as local, never model-generated."""
    problems = _aggregate(weaknesses)
    items = []
    for i in range(2):
        problem = problems[i % len(problems)] if problems else None
        side: Literal["BUY", "SELL"] = problem["side"] if problem else ("SELL" if not i else "BUY")
        rule = _Rule(side=side, pattern="sweep" if not i else "breakout", timeframe="1m" if not i else "15s",
                     trend="any" if not i else "5m", breadth="any", activity="range" if not i else "any",
                     session="any")
        items.append(_idea(rule, problem))
    return items


_PROMPT = (
    "Research only. Propose one or two distinct NQ setups to test independently, including at WAIT snapshots. "
    "Historical_gross groups describe archived entries before fees, with missing equity data. "
    "Journal_gross groups describe closed executions before fees, including those without usable replay. "
    "Never pool them with net simulated groups or use them as validation. "
    "Each must target the same side as the zero-based weakness_index in the aggregate array. "
    "These loss groups are exploratory, not causal. directional counts decisions with >=60% of >=6 "
    "stocks moving together over 15s, opposed counts those contradicting the trade. Use closed bars only. "
    "For BUY, breakout closes above the previous three highs. Sweep runs the prior three-bar low then "
    "closes back above it. Engulfing means a bullish body covers the prior bearish body. VWAP cross "
    "compares prior and current closes to their corresponding VWAP. SELL mirrors BUY. Trend compares "
    "the last two closes on that frame. Activity needs 1.5 times the prior three-bar median. Session open "
    "is 09:30 to 10:30 NY, cash is 09:30 to 16:00 NY. Include at least one non-any filter per idea. "
    "First idea must be price-only (no VWAP, no volume, breadth any). Only use aligned breadth if "
    "directional is positive for that group. No execution or risk parameters."
)


async def propose(client: AsyncOpenAI, budget: BudgetGuard, model: str,
                  weaknesses: list[Record]) -> list[Record]:
    """Make one budgeted structured request. The caller handles fallback and scheduling."""
    groups = _aggregate(weaknesses)
    if not groups:
        return []
    if model not in (ASTRA_MODEL, MINI_MODEL):
        raise ValueError("Unknown research model")
    schema = _Reply.model_json_schema()
    fields = schema["$defs"]["_Suggestion"]["properties"]
    fields["weakness_index"]["enum"] = list(range(len(groups)))
    if not any(g["directional"] for g in groups):
        fields["breadth"]["enum"] = ["any"]
    deadline = datetime.now(UTC) + timedelta(seconds=25)
    async with asyncio.timeout(25):
        response = await limited_response(
            client=client, budget=budget, model=model, instructions=_PROMPT,
            content=[{"role": "user", "content": [{"type": "input_text", "text": json.dumps(groups)}]}],
            text={"format": {"type": "json_schema", "name": "NQ_Setup_Research",
                             "schema": schema, "strict": True}},
            output_limit=1024, deadline=deadline,
        )
    if response.status != "completed" or not response.output_text:
        return []
    candidates = _Reply.model_validate_json(response.output_text).ideas
    if len(candidates) > 2:
        raise ValueError("Too many hypotheses")
    unique: dict[str, Record] = {}
    for candidate in candidates:
        index = candidate.weakness_index
        if index >= len(groups) or candidate.side != groups[index]["side"]:
            raise ValueError("Unrelated hypothesis")
        if candidate.breadth == "aligned" and not groups[index]["directional"]:
            raise ValueError("No stock observations for this group")
        if not unique and (candidate.pattern == "vwap_cross" or candidate.activity == "volume"
                           or candidate.breadth != "any"):
            raise ValueError("First hypothesis requires additional feeds")
        if candidate.trend == candidate.breadth == candidate.activity == candidate.session == "any":
            raise ValueError("Unfiltered hypothesis")
        rule = _Rule.model_validate(candidate.model_dump(exclude={"weakness_index"}))
        idea = _idea(rule, groups[index])
        unique[idea["id"]] = idea
    return list(unique.values())


async def price_idea(client: AsyncOpenAI, budget: BudgetGuard, model: str, weaknesses: list[Record]) -> list[Record]:
    groups = _aggregate(weaknesses)
    if not groups:
        return []
    group = groups[0]
    prompt = ("Design one alternative NQ setup for the given losing group. Keep the same side. "
              "Choose a closed-bar pattern and a trend filter. A breakout closes beyond the prior three-bar "
              "extreme. A sweep takes the opposite extreme and closes back inside. Engulfing covers the prior "
              "opposite body. Trend requires the last two closes on the selected frame to agree with the side. "
              "Range requires at least 1.5 times the prior three-bar median. Open means 09:30-10:30 NY, "
              "cash means 09:30-16:00 NY. Research only.")
    async with asyncio.timeout(25):
        response = await limited_response(
            client=client, budget=budget, model=model, instructions=prompt,
            content=[{"role": "user", "content": [{"type": "input_text", "text": json.dumps(group)}]}],
            text={"format": {"type": "json_schema", "name": "NQ_Price_Setup",
                             "schema": _PriceIdea.model_json_schema(), "strict": True}},
            output_limit=1024, deadline=datetime.now(UTC) + timedelta(seconds=25),
        )
    if response.status != "completed" or not response.output_text:
        return []
    selection = _PriceIdea.model_validate_json(response.output_text)
    return [_idea(_Rule(side=group["side"], breadth="any", **selection.model_dump()), group)]


def _closed(bars: Any, interval: int, as_of: float, coverage: float) -> list[Record]:
    """Keep only the contiguous closed suffix as of the original quote, never the forming bar."""
    if not isinstance(bars, list):
        return []
    end = int(as_of) // interval * interval
    result: list[Record] = []
    for bar in reversed(bars):
        if not isinstance(bar, dict) or type(bar.get("time")) is not int:
            break
        start = bar["time"]
        if start >= end and not result:
            continue
        if start != end - (len(result) + 1) * interval or start < coverage:
            break
        o, h, low, c = (bar.get(field, 0) for field in ("open", "high", "low", "close"))
        if (not all(_number(p) and p > 0 and p * 4 % 1 == 0 for p in (o, h, low, c))
                or not low <= min(o, c) <= max(o, c) <= h):
            break
        result.append(bar)
        if len(result) == 4:
            break
    return result[::-1]


def _patterns(bars: list[Record], sign: int) -> list[str]:
    # Reflect SELL prices to use exactly the same inequalities on both sides.
    upper, lower = ("high", "low") if sign == 1 else ("low", "high")
    a, b = bars[-2:]
    prior_open, prior_close = sign * a["open"], sign * a["close"]
    opening, close = sign * b["open"], sign * b["close"]
    floor = min(sign * bar[lower] for bar in bars[:-1])
    result = []
    if close > max(sign * bar[upper] for bar in bars[:-1]):
        result.append("breakout")
    if sign * b[lower] < floor < close:
        result.append("sweep")
    if opening <= prior_close < prior_open <= close:
        result.append("engulfing")
    if (all(_number(v) and v > 0 for v in (a.get("vwap", 0), b.get("vwap", 0)))
            and prior_close <= sign * a["vwap"] and close > sign * b["vwap"]):
        result.append("vwap_cross")
    return result


def _activity(bars: list[Record]) -> list[str]:
    result: list[str] = []
    spreads = [bar["high"] - bar["low"] for bar in bars]
    if spreads[-1] >= 1.5 * max(0.25, median(spreads[:-1])):
        result.append("range")
    volumes = [bar.get("volume", 0) for bar in bars]
    if (all(_number(v) and v > 0 for v in volumes)
            and volumes[-1] >= 1.5 * median(volumes[:-1])):
        result.append("volume")
    return result


def features(summary: Record, evidence: Record) -> Record:
    """Build a serializable projection from the frozen observation, irrespective of model response."""
    try:
        quote = datetime.fromisoformat(evidence["quote"]["timestamp"])
        decision = datetime.fromisoformat(summary["decided_at"])
        if (quote.tzinfo is None or decision.tzinfo is None
                or not 0 <= (decision - quote).total_seconds() <= 8):
            return {}
        chart = evidence["model_input"]["chart"]
        frames = chart["frames"]
        coverage = chart.get("coverage_started_at")
        if coverage is None:
            coverage = 0
        if not isinstance(frames, dict) or not _number(coverage):
            return {}
        local = decision.astimezone(NY)
        as_of = quote.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}

    triggers: Record = {}
    trends: Record = {}
    for frame in ("15s", "1m", "5m", "15m"):
        bars = _closed(frames.get(frame), TIMEFRAMES[frame], as_of, coverage)
        if len(bars) >= 2 and frame in ("5m", "15m"):
            change = bars[-1]["close"] - bars[-2]["close"]
            if change:
                trends[frame] = "BUY" if change > 0 else "SELL"
        if len(bars) == 4 and frame != "15m":
            triggers[frame] = {"time": bars[-1]["time"], "BUY": _patterns(bars, 1),
                               "SELL": _patterns(bars, -1), "activity": _activity(bars)}
    if not triggers:
        return {}
    return {"frames": triggers, "trends": trends, "breadth": _breadth(summary),
            "minute": 60 * local.hour + local.minute}


def matches(idea: Record, features: Record) -> bool:
    """Match only known predicates. A required missing input cannot count as confirmation."""
    try:
        rule = _rule(idea)
        if "id" in idea and idea["id"] != idea_id(idea):
            return False
        bar = features["frames"][rule.timeframe]
        if rule.pattern not in bar[rule.side]:
            return False
        if rule.session != "any" and not 570 <= features["minute"] < (630 if rule.session == "open" else 960):
            return False
        if rule.trend != "any" and features["trends"].get(rule.trend) != rule.side:
            return False
        if rule.breadth != "any" and features.get("breadth") != rule.side:
            return False
        return rule.activity == "any" or rule.activity in bar["activity"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _describe(rule: _Rule, en: bool) -> str:
    buy = rule.side == "BUY"
    edge = ("high" if buy else "low") if en else ("שיא" if buy else "שפל")
    opposite = ("low" if buy else "high") if en else ("שפל" if buy else "שיא")
    direction = ("above" if buy else "below") if en else ("מעל" if buy else "מתחת")
    if en:
        patterns = {"breakout": f"close {direction} prior 3-bar {edge}",
                    "sweep": f"breach prior 3-bar {opposite} and close back {direction} it",
                    "engulfing": "body engulfs prior opposite body (ties included)",
                    "vwap_cross": f"first close strictly {direction} VWAP after prior close on or across it"}
        parts = [rule.side, f"closed {rule.timeframe}", patterns[rule.pattern]]
    else:
        back = "מעליו" if buy else "מתחתיו"
        patterns = {"breakout": f"סגירה {direction} ל{edge} של 3 הנרות הקודמים",
                    "sweep": f"חציית ה{opposite} של 3 הנרות הקודמים וסגירה חזרה {back}",
                    "engulfing": "גוף בולע את הגוף הקודם בכיוון הפוך, כולל שוויון בקצוות",
                    "vwap_cross": f"סגירה ראשונה {direction} ל־VWAP אחרי סגירה עליו או בצדו השני"}
        parts = [_SIDE[rule.side], f"נר סגור {rule.timeframe}", patterns[rule.pattern]]
    if rule.trend != "any":
        parts.append(f"{rule.trend} last close {direction} prior" if en
                     else f"ב־{rule.trend} סגירה {direction} לסגירה הקודמת")
    if rule.activity != "any":
        volume = rule.activity == "volume"
        metric = ("volume" if volume else "range") if en else ("נפח" if volume else "טווח")
        parts.append(f"{metric} ≥ 1.5× prior 3-bar median" if en
                     else f"{metric} לפחות פי 1.5 מחציון 3 הנרות הקודמים")
        if not volume:
            parts.append("median floor 1 tick" if en else "חציון מינימלי של טיק אחד")
    if rule.breadth == "aligned":
        parts.append("≥60% of ≥6 stocks aligned over 15s" if en else "לפחות 60% מ־6 מניות ומעלה בכיוון ב־15 שניות")
    if rule.session != "any":
        end = "10:30" if rule.session == "open" else "16:00"
        parts.append(f"09:30–{end} NY (end excluded)" if en else f"09:30–{end} ניו יורק, ללא שעת הסיום")
    return " · ".join(parts)


def describe(idea: Record) -> str:
    return _describe(_rule(idea), False)


def describe_en(idea: Record) -> str:
    return _describe(_rule(idea), True)
