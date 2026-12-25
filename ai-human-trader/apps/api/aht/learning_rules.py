"""Deterministic day-by-day selection of one shadow rule. No execution dependencies.

Rebuild from the same immutable completed sessions on every run. Decisions can
overlap, so sums and drawdowns describe independent paired simulations. They
are not the equity curve of an account. All dollar arithmetic uses cents.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import groupby
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
MIN_DAYS, MIN_SAMPLE, MIN_CHANGED = 5, 30, 10
TITLES = {
    "drift": ("ויתור כשהמחיר הורע ביותר מנקודה", "Skip adverse moves over one point"),
    "breadth": ("דילוג על לונג כשעד 25% מהמניות עולות ועל שורט כש־75% ומעלה עולות",
                "Skip longs at ≤25% advancing stocks and shorts at ≥75%"),
    "pullback_repeat": ("שורט אחד בתיקון בכל נר של 5 דקות", "One short pullback per 5-minute bar"),
    "tight": ("יציאה לפי מבנה השוק מול 30/30", "Structure exits vs. 30/30"),
}
REQUIREMENTS = (
    f"בכל שלב נדרשים לפחות {MIN_DAYS} ימים, {MIN_SAMPLE} מקרים מתאימים ו־{MIN_CHANGED} שינויים. "
    "לאחר הסינון נבדק כלל אחד בימים חדשים. נדרשים נטו חיובי, שיפור בשלושה ימים לפחות "
    "ויתרון שנשמר גם בלי היום או העסקה הטובים ביותר, ללא הגדלת ההפסדים והירידה מהשיא. "
    "בכל מקטע מעקב חדש הסימולציה חוזרת לבסיס אם הנטו או היתרון אינם חיוביים, "
    "או אם ההפסדים או הירידה מהשיא גדלו. כשחסר נתון לכלל, נשמרת תוצאת הבסיס.",
    f"Each stage needs at least {MIN_DAYS} days, {MIN_SAMPLE} applicable signals and {MIN_CHANGED} changes. "
    "One candidate is checked on later days. Both stages require positive net, improvement on at least "
    "three days and an edge excluding the best day or trade, with no increase in losses or drawdown. "
    "Each subsequent monitoring block reverts the simulation to baseline if net or improvement is nonpositive "
    "or if losses or drawdown increase. Missing inputs keep the baseline outcome.",
)
REASONS = {
    "gathering": ("נאספים נתונים לסינון ראשוני", "Collecting screening data"),
    "rejected": ("הכלל לא עבר את הסינון האחרון", "Failed the last screen"),
    "passed": ("עבר סינון וממתין לאימות בימים חדשים", "Screen passed, awaiting independent validation"),
    "failed_confirmation": ("היתרון לא אומת בימים חדשים", "Improvement did not hold up in validation"),
    "active": ("עבר אימות ונבחר לסימולציה מהיום שאחרי האימות", "Selected for simulation after validation"),
    "rolled_back": ("התוצאות הידרדרו. הסימולציה חזרה לגרסת הבסיס", "Performance deteriorated. Simulation reverted to baseline"),
    "waiting": ("ההשוואה ממשיכה בזמן שנבדק כלל אחר", "Comparison continues while another rule is being tested"),
}


def _number(value: Any) -> float | None:
    if type(value) not in (int, float) or not -1e12 < value < 1e12 or not isfinite(value):
        return None
    return float(value)


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Missing offset")
    return stamp.astimezone(UTC)


@dataclass(frozen=True)
class _Signal:
    key: str
    day: str
    decided: datetime
    closed: datetime
    side: str
    setup: str
    eligible: bool
    net: int
    drift: float | None
    breadth: float | None
    tight: int | None
    repeat_pullback: bool | None


def _read(rows: list[dict[str, Any]], through: str) -> tuple[list[_Signal], dict[str, int]]:
    if date.fromisoformat(through).isoformat() != through:
        raise ValueError("Expected YYYY-MM-DD")
    counts = dict(invalid_rows=0, duplicates=0, conflicting_ids=0, cross_day=0, ineligible=0)
    seen: dict[str, _Signal | None] = {}
    for row in rows:
        try:
            day = row["day"]
            if day > through:
                continue
            decided, closed = _utc(row["decided_at"]), _utc(row["closed_at"])
            key, side, eligible = row["decision_id"], row["side"], row["eligible"]
            net, tight = _number(row.get("net_usd")), _number(row.get("tight_net_usd"))
            if (not isinstance(key, str) or not key.strip() or side not in ("BUY", "SELL")
                    or type(eligible) is not bool or net is None or closed < decided
                    or decided.astimezone(NY).date().isoformat() != day):
                raise ValueError("Invalid shadow signal")
            # Never use tomorrow's outcome to evaluate today's decision.
            if closed.astimezone(NY).date().isoformat() != day:
                counts["cross_day"] += 1
                continue
            breadth = _number(row.get("stock_breadth"))
            repeat = row.get("repeat_pullback")
            signal = _Signal(
                key, day, decided, closed, side, str(row.get("setup")), eligible, round(net * 100),
                _number(row.get("adverse_points")), breadth if breadth is not None and 0 <= breadth <= 1 else None,
                round(tight * 100) if tight is not None else None,
                repeat if type(repeat) is bool else None,
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            counts["invalid_rows"] += 1
            continue
        if key not in seen:
            seen[key] = signal
        elif seen[key] == signal:
            counts["duplicates"] += 1
        elif seen[key] is not None:
            counts["conflicting_ids"] += 1
            seen[key] = None
    counts["ineligible"] = sum(s is not None and not s.eligible for s in seen.values())
    signals = [s for s in seen.values() if s is not None and s.eligible]
    return sorted(signals, key=lambda s: (s.decided, s.key)), counts


@dataclass
class _Curve:
    trades: int = 0
    net: int = 0
    losses: int = 0
    peak: int = 0
    drawdown: int = 0

    def add(self, value: int) -> None:
        self.trades += 1
        self.net += value
        self.losses += max(0, -value)
        self.peak = max(self.peak, self.net)
        self.drawdown = max(self.drawdown, self.peak - self.net)

    def report(self) -> dict[str, Any]:
        return {"trades": self.trades, "net_usd": self.net / 100, "drawdown_usd": self.drawdown / 100,
                "losses_usd": self.losses / 100}


@dataclass(frozen=True)
class _Outcome:
    key: str
    base: int
    value: int
    applicable: bool
    skip: bool


def _day(signals: list[_Signal]) -> dict[str, list[_Outcome]]:
    # Prefer the decision-time flag. The fallback is for complete historical
    # replays whose earlier rows cannot be pending or lost to a feed gap.
    first: dict[int, str] = {}
    for s in signals:
        if s.setup == "pullback" and s.side == "SELL":
            first.setdefault(int(s.decided.timestamp()) // 300, s.key)
    result: dict[str, list[_Outcome]] = {key: [] for key in ("baseline", *TITLES)}
    for s in sorted(signals, key=lambda x: (x.closed, x.decided, x.key)):
        result["baseline"].append(_Outcome(s.key, s.net, s.net, True, False))
        pullback = s.setup == "pullback" and s.side == "SELL"
        repeat = s.repeat_pullback
        if repeat is None:
            repeat = pullback and first[int(s.decided.timestamp()) // 300] != s.key
        filters = {
            "drift": (s.drift is not None, s.drift is not None and s.drift > 1),
            "breadth": (s.breadth is not None, s.breadth is not None and
                        (s.breadth <= 0.25 if s.side == "BUY" else s.breadth >= 0.75)),
            "pullback_repeat": (pullback, pullback and repeat),
        }
        for key, (applies, skip) in filters.items():
            result[key].append(_Outcome(s.key, s.net, 0 if skip else s.net, applies, skip))
        result["tight"].append(_Outcome(s.key, s.net, s.net if s.tight is None else s.tight,
                                        s.tight is not None, False))
    return result


def simulate(rows: list[dict[str, Any]], active: str) -> dict[str, float]:
    """Apply an already chosen rule to a separate set of settled signals without learning."""
    if active not in ("baseline", *TITLES):
        raise ValueError("Unknown simulated rule")
    signals, _ = _read(rows, date.max.isoformat())
    return {p.key: p.value / 100 for _, group in groupby(signals, key=lambda s: s.day)
            for p in _day(list(group))[active]}


@dataclass
class _Window:
    base: _Curve = field(default_factory=_Curve)
    alt: _Curve = field(default_factory=_Curve)
    days: int = 0
    sample: int = 0
    changed: int = 0
    avoided: int = 0
    missed: int = 0
    improved_days: int = 0
    best_day: int = 0
    best_trade: int = 0

    @property
    def delta(self) -> int:
        return self.alt.net - self.base.net

    def add_day(self, pairs: list[_Outcome]) -> None:
        prior = self.delta
        self.days += int(any(p.applicable for p in pairs))
        for p in pairs:
            self.base.add(p.base)
            if not p.skip:
                self.alt.add(p.value)
            self.sample += int(p.applicable)
            self.changed += int(p.skip or p.value != p.base)
            self.avoided += int(p.base < 0 <= p.value)
            self.missed += int(p.base > 0 >= p.value)
            self.best_trade = max(self.best_trade, p.value - p.base)
        change = self.delta - prior
        self.best_day = max(self.best_day, change)
        self.improved_days += int(change > 0)

    def ready(self) -> bool:
        return self.days >= MIN_DAYS and self.sample >= MIN_SAMPLE and self.changed >= MIN_CHANGED

    def improves(self) -> bool:
        return (self.alt.net > 0 and self.delta > 0 and self.alt.drawdown <= self.base.drawdown
                and self.alt.losses <= self.base.losses)

    def robust(self) -> bool:
        return self.improves() and self.improved_days >= 3 and self.delta > max(self.best_trade, self.best_day)

    def report(self) -> dict[str, Any]:
        return {**self.alt.report(), "days": self.days, "sample": self.sample, "changed": self.changed,
                "avoided_losses": self.avoided, "missed_winners": self.missed, "delta_usd": self.delta / 100,
                "base_net_usd": self.base.net / 100, "base_drawdown_usd": self.base.drawdown / 100,
                "base_losses_usd": self.base.losses / 100, "improved_days": self.improved_days}


def evaluate(rows: list[dict[str, Any]], *, through_day: str) -> dict[str, Any]:
    """Replay completed NY decision days. Changes take effect on the next day only.

    The supplied close must cover both outcomes. Conflicting IDs and cross-day
    outcomes are excluded. No rule benefits from dropping missing features.
    """
    signals, excluded = _read(rows, through_day)
    totals = {key: _Window() for key in TITLES}
    windows = {key: _Window() for key in TITLES}
    reasons = dict.fromkeys(TITLES, "gathering")
    baseline, adaptive = _Curve(), _Curve()
    events: list[dict[str, Any]] = []
    active = "baseline"
    selected: str | None = None
    days = 0
    for day, group in groupby(signals, key=lambda s: s.day):
        days += 1
        paired = _day(list(group))
        for key in TITLES:
            totals[key].add_day(paired[key])
        for p in paired[active]:
            baseline.add(p.base)
            if not p.skip:
                adaptive.add(p.value)

        # Select on screening outcomes alone. A single frozen rule then gets
        # a fresh block of subsequent days. Never re-rank on confirmation data.
        if selected is None:
            candidates: list[str] = []
            for key, window in windows.items():
                window.add_day(paired[key])
                if window.ready():
                    if window.robust():
                        candidates.append(key)
                    else:
                        reasons[key] = "rejected"
                        windows[key] = _Window()
            if candidates:
                selected = max(candidates, key=lambda k: windows[k].delta)
                reasons[selected] = "passed"
                windows = {key: _Window() for key in TITLES}
            continue

        window = windows[selected]
        window.add_day(paired[selected])
        if not window.ready():
            continue
        windows[selected] = _Window()
        if active == "baseline":
            if not window.robust():
                reasons[selected] = "failed_confirmation"
                selected = None
                continue
            action = "promote"
            active = selected
            reasons[selected] = "active"
        elif window.improves():
            continue
        else:
            action = "rollback"
            active = "baseline"
            reasons[selected] = "rolled_back"
        reason, english = REASONS[reasons[selected]]
        events.append({"day": day, "version": len(events) + 2, "action": action, "rule": selected,
                       "reason": reason, "reason_en": english, "evidence": window.report()})
        if action == "rollback":
            selected = None

    rules = []
    for key, total in totals.items():
        stage = ("screen" if selected is None else "waiting" if selected != key
                 else "monitor" if active == key else "confirm")
        label = reasons[key]
        description = "waiting" if stage == "waiting" and label == "gathering" else label
        current = windows[key]
        rules.append({"id": key, "title": TITLES[key][0], "title_en": TITLES[key][1],
                      "status": "rejected" if label == "failed_confirmation" else label,
                      "reason": REASONS[description][0], "reason_en": REASONS[description][1],
                      "stage": stage, "window_days": current.days, "window_sample": current.sample,
                      "window_changed": current.changed, **total.report()})
    return {"through_day": through_day, "days": days, "baseline": baseline.report(),
            "adaptive": adaptive.report(), "excluded": excluded, "active": active, "version": len(events) + 1,
            "rules": rules, "events": events, "requirements": REQUIREMENTS[0], "requirements_en": REQUIREMENTS[1],
            "minimum_days": MIN_DAYS, "minimum_sample": MIN_SAMPLE, "minimum_changed": MIN_CHANGED}
