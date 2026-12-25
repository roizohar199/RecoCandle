"""Low-latency NQ setup/direction scoring. No broker, model APIs or pickle."""
from __future__ import annotations

import json
import math
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from .contracts import CHICAGO, trading_day
from .history import CandleHistory
from .market import Market
from .quant_features import FEATURES, compute

VERSION = "nq-pairs-v1"
GROUPS = (
    "breakout", "pullback", "reversal", "retest", "range", "other", "absorption", "roi_nq",
    "prior_high_short", "formula26", "sir", "breaker_block", "dalton_acceptance", "dalton_rejection",
)
KEYS = tuple(f"{setup}:{side}" for setup in GROUPS for side in ("LONG", "SHORT")
             if side == "SHORT" or setup not in {"prior_high_short", "formula26"})
MIN_TRAIN, MIN_CLASS, MIN_DAYS = 30, 8, 3
THRESHOLD = 0.51
Record = dict[str, Any]


def strategy(raw: str | None, model: str | None, *, formula: bool = False) -> str:
    if model == "roi_nq_v11":
        return "roi_nq"
    if formula:
        return "formula26"
    return raw or "other"


def forecast(group: Record | None, values: Record | None) -> Record:
    """Same scalar scoring in chronological replay and execution. Never infer an absent model."""
    result = dict(train_n=group["n"] if group else 0, p_tp=None, p_sl=None, p_timeout=None,
                  ev=None, accepted=True, reason="unsupported")
    if not group:
        return result
    if "coef" not in group:
        return dict(result, reason="insufficient_history")
    if not values or not all(f in values and math.isfinite(values[f]) for f in FEATURES):
        return dict(result, reason="feature_gap")
    z = [(values[f] - mu) / scale for f, mu, scale in
         zip(FEATURES, group["mean"], group["scale"], strict=True)]
    scores = [bias + math.fsum(w*x for w, x in zip(weights, z, strict=True))
              for weights, bias in zip(group["coef"], group["intercept"], strict=True)]
    if len(scores) == 1:
        scores.insert(0, 0.0)
    if not all(map(math.isfinite, scores)):
        return dict(result, reason="feature_gap")
    peak = max(scores)
    temperature = group.get("temperature", 1.0)
    weights = [math.exp((v - peak) / temperature) for v in scores]
    total = math.fsum(weights)
    p = {label: w / total for label, w in zip(group["classes"], weights, strict=True)}
    ev = math.fsum(prob * group["payoff"][label] for label, prob in p.items())
    reason = "nonpositive_ev" if ev <= 0 else "below_threshold" if p["TP"] < THRESHOLD else "accepted"
    return dict(train_n=group["n"], p_tp=p["TP"], p_sl=p["SL"], p_timeout=p.get("TIMEOUT", 0.0),
                ev=ev, accepted=reason == "accepted", reason=reason)


def _valid(group: Record) -> bool:
    n = group["n"]
    if type(n) is not int or n < 0 or not 0 <= group["days"] <= n:
        return False
    if "temperature" in group and ("coef" not in group or not .5 <= group["temperature"] <= 3):
        return False
    counts = group["counts"]
    if (not set(counts) <= {"TP", "SL", "TIMEOUT"} or
            any(type(v) is not int or v < 0 for v in counts.values()) or sum(counts.values()) != n):
        return False
    if "coef" not in group:
        return True
    labels = group["classes"]
    values = [group["mean"], group["scale"], *group["coef"]]
    return bool(n >= MIN_TRAIN and group["days"] >= MIN_DAYS and
                labels in (["SL", "TP"], ["SL", "TIMEOUT", "TP"]) and
                sum(group["counts"].values()) == n and
                min(group["counts"][x] for x in ("SL", "TP")) >= MIN_CLASS and
                all(group["counts"][x] > 0 for x in labels) and
                all(len(row) == len(FEATURES) and all(map(math.isfinite, row)) for row in values) and
                min(group["scale"]) > 0 and
                len(group["coef"]) == len(group["intercept"]) == (1 if len(labels) == 2 else 3) and
                all(map(math.isfinite, group["intercept"])) and
                all(math.isfinite(group["payoff"][label]) for label in labels))


def historical_prior(groups: dict[str, Record], key: str) -> Record | None:
    """Separate descriptive estimate for sparse cells. Cap sibling information at 16 observations."""
    group = groups.get(key, {})
    counts = group.get("counts", {})
    totals = {label: sum(g["counts"].get(label, 0) for g in groups.values())
              for label in ("TP", "SL", "TIMEOUT")}
    if not totals["TP"] or not totals["SL"]:
        return None
    siblings = sum(totals.values()) - group.get("n", 0)
    weight = min(1., 16 / siblings) if siblings else 0.
    posterior = {label: counts.get(label, 0) + .5 + (total - counts.get(label, 0)) * weight
                 for label, total in totals.items() if total}
    mass = sum(posterior.values())
    probabilities = {label: value / mass for label, value in posterior.items()}
    # Only use observed class means. Never assume a payoff for an unobserved timeout.
    means = {}
    for label in posterior:
        samples = [(g["counts"][label], g["payoff"][label]) for g in groups.values()
                   if "coef" in g and label in g["classes"]]
        if not samples:
            return None
        means[label] = sum(n * value for n, value in samples) / sum(n for n, _ in samples)
    return dict(p_tp=probabilities["TP"], p_sl=probabilities["SL"],
                p_timeout=probabilities.get("TIMEOUT", 0.0),
                ev=sum(p * means[label] for label, p in probabilities.items()),
                prior_mass=mass, prior_payoffs=means)


class QuantEngine:
    def __init__(self, marker: Path | None, expiry: str):
        self.enabled = marker is not None
        self.status = "unavailable" if self.enabled else "disabled"
        self.version = VERSION
        self.groups: dict[str, Record] = {}
        self.priors: dict[str, Record | None] = {}
        self.learning: Record | None = None
        self.archive: dict[str, Record] = {}
        self.detectors: dict[str, Record] = {}
        self.base_digest = ""
        self.snapshot = ""
        self.latest: Record | None = None
        self.cutoff = date.max
        self.last_id: str | None = None
        if marker is None:
            return
        try:
            digest = marker.read_text("ascii").strip()
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                return
            path = marker.with_name(digest + ".json")
            if path.stat().st_size > 1_000_000:
                return
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != digest:
                return
            pack = json.loads(raw)
            if (pack["version"] != VERSION or pack["scope"] != "pair" or pack["source"] != "nt"
                    or pack["instrument"] != "NQ" or pack["expiry"] != expiry or pack["ticks"] != 30
                    or pack["features"] != list(FEATURES) or pack["threshold"] != THRESHOLD
                    or set(pack["groups"]) != set(KEYS) or not all(map(_valid, pack["groups"].values()))):
                return
            self.cutoff = date.fromisoformat(pack["last_day"])
            self.base_digest = digest
            self.groups = pack["groups"]
            self.version = f"{VERSION}/{digest[:12]}+2"
            self.priors = {k: historical_prior(self.groups, k) for k in (*KEYS, "")}
            self.status = "ready"
        except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            return
        if marker.name == "nq-pairs.enabled" and not self.refresh_learning(marker):
            if (marker.resolve() == Path(__file__).resolve().parents[3] / "var/quant/nq-pairs.enabled"
                    or marker.with_name("nq-pairs.learned").exists()):
                # Never silently return to pooled estimates if the daily snapshot fails.
                self.priors.clear()

    def refresh_learning(self, marker: Path) -> bool:
        """Adopt a complete validated snapshot without disturbing a pending decision."""
        from .quant_learning import read_snapshot

        try:
            pack = read_snapshot(marker, self.base_digest, self.cutoff)
            if pack is None:
                return False
            groups, archive = pack["groups"], pack["archive"]
            priors = {k: group.get("sample_prior") for k, group in groups.items()}
            through = date.fromisoformat(pack["last_day"])
        except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            return False
        self.groups, self.priors, self.archive = groups, priors, archive
        self.detectors = pack["detectors"]
        self.learning, self.cutoff, self.snapshot = pack["learning"], through, pack["digest"]
        self.version = f"{VERSION}/{self.base_digest[:12]}+3/{self.snapshot[:12]}"
        return True

    def state(self) -> Record:
        return dict(enabled=self.enabled, version=self.version, status=self.status, registered=len(self.groups),
                    trained=sum("coef" in g for g in self.groups.values()), filters=0,
                    advisory=self.status == "ready",
                    trained_through=self.cutoff.isoformat() if self.groups else None, latest=self.latest,
                    learning=self.learning)

    def model_context(self, at: datetime, market: Market, history: CandleHistory) -> Record | None:
        """Freeze pair scores at quote time, before the model has chosen a side or setup."""
        if self.status != "ready" or at.utcoffset() is None:
            return None
        day = trading_day(at)
        if day <= self.cutoff or (self.learning and day.isoformat() <= self.learning["through"]):
            return None
        scores = {}
        for side in ("LONG", "SHORT"):
            pairs = [(key, group) for key, group in self.groups.items()
                     if key.endswith(":" + side) and "coef" in group]
            if not pairs:
                continue
            values = compute(market, at, side, history=history)
            for key, group in pairs:
                score = forecast(group, values)
                if score["p_tp"] is not None:
                    scores[key] = dict(p_tp=round(score["p_tp"], 5), ev_usd=round(score["ev"], 2),
                                       n=group["n"], calibrated="temperature" in group)
        return dict(at=at.isoformat(), version=self.version, scores=scores) if scores else None

    def evaluate(self, setup: str, action: str, at: datetime, market: Market, history: CandleHistory,
                 *, study_id: str | None = None) -> Record:
        side = {"BUY": "LONG", "SELL": "SHORT"}.get(action, "UNKNOWN")
        if (study_id and study_id == self.last_id and self.latest is not None
                and self.latest["setup"] == setup and self.latest["side"] == side):
            return self.latest
        self.last_id = study_id
        key = f"{setup}:{side}"
        group = self.groups.get(key)
        data: Record | None = None
        reason = "unavailable"
        vote = forecast(None, None)
        context: dict[str, float | str | None] = {"regime": "unknown", "volatility": "unknown"}
        estimate = "unavailable"
        auxiliary = None
        detector = None
        if self.status == "ready" and at.utcoffset() is not None and side != "UNKNOWN":
            if (trading_day(at) <= self.cutoff or
                    self.learning and trading_day(at).isoformat() <= self.learning["through"]):
                reason = "out_of_scope"
            else:
                try:
                    data = compute(market, at, side, history=history, context=context)
                    vote = forecast(group, data)
                    reason = vote["reason"]
                except Exception:
                    # A telemetry failure cannot affect dispatch or the normal risk checks.
                    reason, data, vote = "feature_gap", None, forecast(group, None)
                prior = self.priors.get(key, self.priors.get(""))
                if vote["ev"] is not None:
                    estimate = "pair"
                    reason = "unvalidated"
                elif prior is not None:
                    vote.update(prior)
                    estimate = "historical_prior"
                # Independent regular-hours comparison, never used to fill a missing NT forecast.
                proxy = self.archive.get(key)
                local = at.astimezone(CHICAGO)
                if proxy is not None and data and 510 <= local.hour * 60 + local.minute < 900:
                    try:
                        other = forecast(proxy, data)
                        if other["ev"] is not None:
                            auxiliary = dict(source="tv_1s_technical_proxy", n=proxy["n"],
                                             p_tp=other["p_tp"], ev=other["ev"],
                                             calibrated="temperature" in proxy)
                    except (ArithmeticError, ValueError, TypeError, KeyError):
                        pass
                if data and key in self.detectors and "coef" in self.detectors[key]:
                    try:
                        raw = self.detectors[key]
                        comparison = forecast(raw, data)
                        if comparison["ev"] is not None:
                            detector = dict(source="nt_detector_proxy", n=raw["n"], p_tp=comparison["p_tp"],
                                            ev=comparison["ev"], calibrated="temperature" in raw)
                    except (ArithmeticError, ValueError, TypeError, KeyError):
                        pass
        probabilities = [vote[k] for k in ("p_tp", "p_sl", "p_timeout") if vote[k]]
        entropy = -sum(p * math.log(p) for p in probabilities) / math.log(3) if probabilities else None
        self.latest = dict(**vote, setup=setup, side=side, at=at.isoformat(), action="DEFER",
                           signal_id=study_id or uuid4().hex, version=self.version, threshold=THRESHOLD,
                           calibrated=bool(estimate == "pair" and group and "temperature" in group),
                           archive=auxiliary, detector=detector,
                           features=data, estimate=estimate, uncertainty=entropy, market_context=context,
                           regime=context["regime"], volatility=context["volatility"],
                           model_reason=vote["reason"]) | {"reason": reason}
        return self.latest
