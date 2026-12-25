"""Read-only paired observations of NQ short breakouts."""

import asyncio
import json
import os
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from typing import Any

from .budgeted_openai import AnalysisDeferred
from .contracts import BridgeBatch, Source, Tick, TickBatch
from .lean import (
    FRAMES,
    MAX_DECISION_AGE,
    MAX_NQ_BREAKOUT_DISTANCE_POINTS,
    STOP_RETRY_SECONDS,
    STOP_RETRY_STREAK,
    HybridObserver,
    LeanDesk,
    LeanSettings,
    RunMode,
    SignalProvider,
)
from .setup_breakouts import SHORT_CONFIRMATION_SECONDS, ShortBreakout
from .vision import ChartInput

WEAK_SHARE = 0.25
RETEST_SECONDS = 120
BAR_SECONDS = 15
RETEST_TOUCH = 0.25
REJECTION = 0.5
RECLAIM = 1.0
DISTANCE = 7.5
TICK_SIZE = 0.25
HOLD_SECONDS = 180
ROUND_TRIP_FEE = 3.10
POINT_VALUE = 20
STUDY_TARGET = 20
INVALID_OBSERVATIONS = {
    "budget_limit", "budget_renewal", "budget_pacing", "budget_deadline",
    "missing_15s_bar", "retest_model_unavailable", "review_feed_stale",
}


@dataclass
class Short:
    opened: float
    fill: float
    stop: float
    target: float
    gross: float | None = None
    exit_type: str | None = None

    @classmethod
    def fill_at(cls, tick: Tick) -> "Short":
        assert tick.bid is not None
        return cls(tick.timestamp.timestamp(), tick.bid - TICK_SIZE, tick.bid + DISTANCE, tick.bid - DISTANCE)

    def check_exit(self, tick: Tick) -> bool:
        if self.gross is not None or tick.ask is None:
            return False
        if tick.ask >= self.stop:
            price, self.exit_type = tick.ask + TICK_SIZE, "SL"
        elif tick.ask <= self.target:
            price, self.exit_type = self.target, "TP"
        elif tick.timestamp.timestamp() >= self.opened + HOLD_SECONDS:
            price, self.exit_type = tick.ask + TICK_SIZE, "time_exit"
        else:
            return False
        self.gross = (self.fill - price) * POINT_VALUE
        return True


@dataclass
class Retest:
    support: float
    origin: int
    departed: bool
    touched: bool = False
    end_of_bar: int = 0
    bar_close: float | None = None
    rejection_at: int | None = None
    rejected: str | None = None

    def __post_init__(self) -> None:
        self.end_of_bar = self.origin + BAR_SECONDS

    def apply(self, tick: Tick) -> None:
        at = tick.timestamp.timestamp()
        if at < self.origin or self.rejected or self.rejection_at is not None:
            return
        if at >= self.end_of_bar:
            if self.bar_close is None or at >= self.end_of_bar + BAR_SECONDS:
                self.rejected = "missing_15s_bar"
                return
            if self.touched and self.bar_close <= self.support - REJECTION:
                self.rejection_at = self.end_of_bar
                return
            if self.end_of_bar >= self.origin + RETEST_SECONDS:
                self.rejected = "retest_expired"
                return
            self.end_of_bar += BAR_SECONDS
        if tick.last >= self.support + RECLAIM:
            self.rejected = "support_reclaimed"
            return
        if not self.departed:
            self.departed = tick.last <= self.support - RECLAIM
        elif tick.last >= self.support - RETEST_TOUCH:
            self.touched = True
        self.bar_close = tick.last


@dataclass
class Pair:
    snapshot: datetime
    event: ShortBreakout
    strength: float
    model: str | None
    baseline: Short
    retest: Retest | None = None
    conditional: Short | None = None
    skip: str | None = None
    review_started: bool = False
    review_model: str | None = None


class ShortRetestDesk(LeanDesk):
    def __init__(self, settings: LeanSettings, journal: Path, *, shared_observer: SignalProvider | None = None):
        if (settings.desktop_enabled or settings.entry_strategy != "chart" or settings.contract.instrument != "NQ"
                or settings.budget_path is None or not settings.api_key or not settings.budget_organization):
            raise ValueError("Observation requires the NQ chart model and a verified OpenAI budget")
        super().__init__(settings, observer=shared_observer)
        assert self.budget is not None
        self.reviewer = HybridObserver(settings.api_key, self.budget, settings.budget_organization)
        self.journal = journal
        self.rows: list[dict[str, Any]] = (
            [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()][:STUDY_TARGET]
            if journal.exists() else []
        )
        self.started = datetime.now(UTC)
        self.ticks: deque[Tick] = deque(maxlen=100_000)
        self.pair: Pair | None = None
        self.review: asyncio.Task[None] | None = None
        self.last_entry_bucket: int | None = None
        self.last_break: ShortBreakout | None = None
        self.losing_stops = 0
        self.last_stop: float | None = None
        self.tick_count = 0
        self.completed_decisions = 0
        self.accepted_short_breakouts = 0
        self._consumed_analysis: dict[str, Any] | None = None
        self.discarded = 0
        self.discarded_on_shutdown = 0
        self.journal_error: str | None = None
        self.progress_error: str | None = None
        self.progress_path = journal.with_suffix(".progress.json")
        self._restore_progress()
        self.set_mode("stopped" if self.study_complete else "observe")

    def _restore_progress(self) -> None:
        try:
            with self.progress_path.open("r", encoding="utf-8-sig") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("Oversized progress record")
            progress = json.loads(raw)
            if not isinstance(progress, dict) or type(progress.get("version")) is not int or progress["version"] != 1:
                raise ValueError("Unknown progress format")
            started = datetime.fromisoformat(progress["started_at"])
            counters = [progress[key] for key in ("ticks", "model_decisions", "model_short_breakouts",
                                                   "discarded_feed_gaps")]
            counters.append(progress.get("discarded_on_shutdown", 0))
            if (started.utcoffset() is None or any(type(n) is not int or n < 0 for n in counters)
                    or counters[2] > counters[1] or counters[4] > counters[3]):
                raise ValueError("Invalid study progress")
            self.started = started.astimezone(UTC)
            (self.tick_count, self.completed_decisions, self.accepted_short_breakouts,
             self.discarded, self.discarded_on_shutdown) = counters
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            self.progress_error = "could_not_restore_observation_counters"

    def _save_progress(self) -> None:
        progress = {"version": 1, "started_at": self.started.isoformat(), "ticks": self.tick_count,
                    "model_decisions": self.completed_decisions, "model_short_breakouts": self.accepted_short_breakouts,
                    "discarded_feed_gaps": self.discarded, "discarded_on_shutdown": self.discarded_on_shutdown}
        temporary = None
        try:
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.progress_path.parent,
                                    prefix=f".{self.progress_path.name}.", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(progress, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.progress_path)
            self.progress_error = None
        except OSError:
            self.progress_error = "could_not_save_observation_counters"
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    @property
    def study_complete(self) -> bool:
        return len(self.rows) >= STUDY_TARGET

    def set_mode(self, mode: RunMode) -> None:
        if mode == "observe" and self.study_complete:
            raise ValueError("The 20-pair short breakout study is complete")
        super().set_mode(mode)
        if mode == "stopped" and getattr(self, "pair", None) is not None:
            self._discard()

    def _discard(self) -> None:
        if self.pair is not None:
            self.discarded += 1
            self.pair = None
        if self.review is not None:
            self.review.cancel()

    def accept(self, batch: TickBatch | BridgeBatch, source: Source, nonce: str, now: datetime) -> int:
        count = super().accept(batch, source, nonce, now)
        self.consume_ticks(batch, source, now)
        return count

    def consume_ticks(self, batch: TickBatch | BridgeBatch, source: Source, now: datetime) -> None:
        """Follow an accepted batch after the owner updates the shared market and breakout context."""
        if source != Source.NINJATRADER or self.study_complete:
            return
        correction = timedelta(milliseconds=self.settings.ninjatrader_clock_correction_ms)
        if batch.continuity_lost:
            self._discard()
            self.ticks.clear()
            self.last_entry_bucket = None
            self.last_break = None
            self.losing_stops, self.last_stop = 0, None
        for original in batch.ticks:
            if not isinstance(original, Tick):
                continue
            tick = original.model_copy(update={"timestamp": original.timestamp - correction}) if correction else original
            if self.ticks and (tick.timestamp - self.ticks[-1].timestamp).total_seconds() > 10:
                self._discard()
                self.ticks.clear()
            self.ticks.append(tick)
            before = tick.timestamp - timedelta(seconds=RETEST_SECONDS + BAR_SECONDS)
            while self.ticks[0].timestamp < before:
                self.ticks.popleft()
            self.tick_count += 1
            self._on_tick(tick)
        if self.pair is not None:
            self._advance_retest(self.pair)
            self._record_if_complete()

    def _on_tick(self, tick: Tick) -> None:
        pair = self.pair
        if self.mode != "observe" or pair is None:
            return
        if pair.baseline.check_exit(tick):
            if pair.baseline.exit_type == "SL" and pair.baseline.gross is not None and pair.baseline.gross < 0:
                self.losing_stops += 1
                self.last_stop = tick.timestamp.timestamp()
            else:
                self.losing_stops, self.last_stop = 0, None
        if pair.conditional is not None and pair.conditional is not pair.baseline:
            pair.conditional.check_exit(tick)
        if pair.retest is not None and pair.skip is None and pair.conditional is None:
            pair.retest.apply(tick)

    async def observe(self) -> None:
        if self.study_complete:
            return
        prior = self.last_analysis
        await super().observe()
        if self.last_analysis is not prior:
            self.consume_analysis(self.last_analysis)

    def consume_analysis(self, analysis: dict[str, Any] | None) -> None:
        """Apply a chart decision once, whether from a standalone scan or the trading desk."""
        if self.mode != "observe" or self.study_complete or analysis is None or analysis is self._consumed_analysis:
            return
        self._consumed_analysis = analysis
        self.completed_decisions += 1
        if analysis["accepted"] and analysis["action"] == "SELL" and analysis["setup"] == "breakout":
            self.accepted_short_breakouts += 1
            self._consider(datetime.fromisoformat(analysis["snapshot_at"]), analysis["model"])

    def _consider(self, snapshot: datetime, model: str | None) -> None:
        if self.pair is not None or self.source != Source.NINJATRADER or self.short_breakout_context is None:
            return
        tick, events = self.short_breakout_context
        event = events.get("SELL")
        now = datetime.now(UTC)
        bucket = int(snapshot.timestamp()) // 60
        if (event is None or tick.bid is None or not self.fresh() or (now - snapshot).total_seconds() > MAX_DECISION_AGE
                or now.timestamp() - event.bar_closed_at > SHORT_CONFIRMATION_SECONDS
                or tick.bid < event.level - MAX_NQ_BREAKOUT_DISTANCE_POINTS or event == self.last_break
                or (self.last_entry_bucket is not None and bucket <= self.last_entry_bucket)):
            return
        if (self.losing_stops >= STOP_RETRY_STREAK and self.last_stop is not None
                and now.timestamp() - self.last_stop <= STOP_RETRY_SECONDS and event.bar_closed_at <= self.last_stop):
            return
        bars = {bar.time + BAR_SECONDS: bar for bar in self.market.bars["15s"]}
        origin = event.bar_closed_at
        times = [origin - BAR_SECONDS * i for i in range(4)]
        if any(key not in bars for key in times) or not self.ticks or self.ticks[0].timestamp.timestamp() > origin:
            return
        close = bars[origin].close
        normal = max(TICK_SIZE, median(bars[key].high - bars[key].low for key in times[1:]))
        strength = (event.level - close) / normal
        baseline = Short.fill_at(tick)
        pair = Pair(snapshot, event, strength, model, baseline)
        self.pair = pair
        self.last_entry_bucket, self.last_break = bucket, event
        if strength > WEAK_SHARE:
            pair.conditional = baseline
            return
        pair.retest = Retest(event.level, origin, close <= event.level - RECLAIM)
        for recent in self.ticks:
            pair.retest.apply(recent)
        self._advance_retest(pair)

    def _advance_retest(self, pair: Pair) -> None:
        retest = pair.retest
        if retest is None or pair.skip is not None or pair.conditional is not None:
            return
        if retest.rejected:
            pair.skip = retest.rejected
            return
        if retest.rejection_at is None or pair.review_started:
            return
        tick = self.market.tick
        assert tick is not None
        if pair.snapshot.timestamp() >= retest.rejection_at:
            self._fill_retest(pair, tick)
        else:
            pair.review_started = True
            self.review = asyncio.create_task(self._review_retest(pair, tick))

    def _fill_retest(self, pair: Pair, tick: Tick) -> None:
        assert pair.retest is not None and pair.retest.rejection_at is not None
        level = pair.event.level
        if (not self.fresh() or tick.bid is None or tick.last >= level or
                not TICK_SIZE <= level - tick.bid <= MAX_NQ_BREAKOUT_DISTANCE_POINTS):
            pair.skip = "retest_price_moved"
            return
        if any(item.timestamp.timestamp() >= pair.retest.rejection_at and item.last >= level + RECLAIM
               for item in self.ticks):
            pair.skip = "support_reclaimed_before_entry"
            return
        pair.conditional = Short.fill_at(tick)

    async def _review_retest(self, pair: Pair, tick: Tick) -> None:
        assert pair.retest is not None and pair.retest.rejection_at is not None
        started = tick.timestamp
        if started.timestamp() < pair.retest.rejection_at or not self.fresh():
            pair.skip = "review_feed_stale"
            return
        if datetime.now(UTC).timestamp() - pair.retest.rejection_at > MAX_DECISION_AGE:
            pair.skip = "review_window_expired"
            return
        anchor = self.market.coverage_started_at
        chart = ChartInput(self.market.chart_data(FRAMES, 32), f"NQ {self.settings.contract.contract_expiry}", {},
                           anchor.timestamp() if anchor is not None else None)
        quote = tick.model_dump(mode="json")
        if self.equities is not None and (context := self.equities.model_context(started)):
            quote["nasdaq_equities"] = context
        if self.filings is not None and (notices := self.filings.recent(started)):
            quote["edgar_notices"] = notices
        try:
            signal = await self.reviewer.decide(chart, quote)
        except AnalysisDeferred as error:
            pair.skip = str(error)
        except Exception:
            pair.skip = "retest_model_unavailable"
        else:
            if self.pair is not pair or self.mode != "observe":
                return
            pair.review_model = self.reviewer.last_model
            if (datetime.now(UTC) - started).total_seconds() > MAX_DECISION_AGE:
                pair.skip = "stale_retest_decision"
            elif signal.action != "SELL" or signal.setup not in {"retest", "breakout"}:
                pair.skip = "no_model_retest_approval"
            elif self.market.tick is not None:
                self._fill_retest(pair, self.market.tick)
        finally:
            if self.pair is pair:
                self._record_if_complete()

    def _record_if_complete(self) -> None:
        pair = self.pair
        if pair is None or pair.baseline.gross is None:
            return
        shadow = pair.conditional
        if (shadow is None and pair.skip is None) or (shadow is not None and shadow.gross is None):
            return
        if pair.skip in INVALID_OBSERVATIONS:
            self._discard()
            return
        row = {
            "snapshot_at": pair.snapshot.isoformat(), "model": pair.model,
            "support": pair.event.level, "strength": pair.strength, "weak": pair.retest is not None,
            "baseline_fill": pair.baseline.fill, "baseline_gross": pair.baseline.gross, "baseline_exit": pair.baseline.exit_type,
            "retest_fill": shadow.fill if shadow else None, "retest_gross": shadow.gross if shadow else None,
            "retest_exit": shadow.exit_type if shadow else None, "retest_model": pair.review_model, "skip": pair.skip,
        }
        try:
            with self.journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as error:
            self.journal_error = str(error)
            return
        self.rows.append(row)
        self.journal_error = None
        self.pair = None
        if self.study_complete:
            self.set_mode("stopped")
        self._save_progress()

    def observation_state(self) -> dict[str, Any]:
        def net(price: float | None) -> float:
            return price - ROUND_TRIP_FEE if price is not None else 0.0

        return {
            "mode": self.mode, "started_at": self.started.isoformat(),
            "source": self.source, "feed_fresh": self.fresh(), "ticks": self.tick_count,
            "model_decisions": self.completed_decisions, "model_short_breakouts": self.accepted_short_breakouts,
            "target": STUDY_TARGET, "study_complete": self.study_complete, "completed_pairs": len(self.rows),
            "discarded_feed_gaps": self.discarded,
            "discarded_on_shutdown": self.discarded_on_shutdown, "progress_error": self.progress_error,
            "active_pair": self.pair is not None, "weak_pairs": sum(r["weak"] for r in self.rows),
            "avoided_losses": sum(net(r["baseline_gross"]) < 0 and r["retest_gross"] is None for r in self.rows),
            "missed_winners": sum(net(r["baseline_gross"]) > 0 and r["retest_gross"] is None for r in self.rows),
            "winning_entries_retained": sum(net(r["baseline_gross"]) > 0 and net(r["retest_gross"]) > 0 for r in self.rows),
            "baseline_net_usd": round(sum(net(r["baseline_gross"]) for r in self.rows), 2),
            "retest_net_usd": round(sum(net(r["retest_gross"]) for r in self.rows), 2),
            "round_trip_fee_usd": ROUND_TRIP_FEE, "journal_error": self.journal_error,
            "recent_completions": self.rows[-5:],
        }

    async def close_review(self) -> None:
        if self.pair is not None:
            self.discarded_on_shutdown += 1
        self.set_mode("stopped")
        self._save_progress()
        if self.review is not None:
            self.review.cancel()
            await asyncio.gather(self.review, return_exceptions=True)
        await self.reviewer.close()
