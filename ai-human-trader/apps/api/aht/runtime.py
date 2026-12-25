import asyncio
import secrets
from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from itertools import chain
from time import perf_counter
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .contracts import (
    Action,
    Config,
    Contract,
    Mode,
    Proposal,
    Source,
    State,
    Tick,
    TickBatch,
    paper_contract,
    trading_day,
)
from .crosstrade import CrossTradeDemo, CrossTradeError, DemoRun
from .execution import (
    Account,
    Entry,
    ExecutionProvider,
    PaperExecution,
    Side,
    close_lots,
    entry_expired,
    executable,
    validate_risk,
)
from .market import Market
from .providers import MarketDataProvider, SignedMarketData
from .reasoning import PROMPT_VERSION, OpenAIReasoner, ReasoningProvider, opportunity_score
from .replay import SPEEDS, Speed
from .settings import Settings, logger
from .storage import Event, Store
from .vision import ChartInput, ChartRenderer, OpenCVChartRenderer, archive, visual_change

CROSS_POLL_SECONDS = 5


def identifier() -> str:
    return secrets.token_hex(12)


class Runtime:
    def __init__(self, settings: Settings, reasoner: ReasoningProvider | None = None,
                 execution: ExecutionProvider | None = None,
                 data_provider: MarketDataProvider | None = None, renderer: ChartRenderer | None = None,
                 crosstrade: CrossTradeDemo | None = None):
        self.settings = settings
        self.store = Store(settings.database_url)
        self.redis: Redis | None = (Redis.from_url(settings.redis_url, socket_timeout=0.5)
                                    if settings.redis_url else None)
        self.redis_ok = False
        self.reasoner = reasoner or OpenAIReasoner(settings)
        self.execution = execution or PaperExecution()
        self.data_provider = data_provider or SignedMarketData(
            Source.EXTERNAL if settings.external_market_feed else Source.NINJATRADER
        )
        self.renderer = renderer or OpenCVChartRenderer()
        self.crosstrade = crosstrade or (CrossTradeDemo(settings.crosstrade) if settings.crosstrade else None)
        self.cross_run: DemoRun | None = None
        self.cross_task: asyncio.Task[None] | None = None
        self.cross_armed_account: str | None = None
        self.cross_checking = False
        self.lock = asyncio.Lock()
        self.config = Config.model_validate({})
        self.paper = Account()
        self.replay_account = Account()
        self.market = Market(paper_contract(self.config.instrument, self.config.contract_expiry))
        self.source: Source | None = None
        self.run_id: str | None = None
        self.replay_task: asyncio.Task[None] | None = None
        self.analysis_task: asyncio.Task[None] | None = None
        self.workers: list[asyncio.Task[None]] = []
        self.speed: Speed = "10x"
        self.replay_progress: tuple[int, int] = (0, 0)
        self.replay_ai = False
        self.running = False
        self.started = False
        self.emergency = False
        self.flatten_pending = False
        self.failed = False
        self.epoch = 0
        self.event_pending = False
        self.sequence = 0
        self.last_ai_at: datetime | None = None
        self.next_ai_wall = 0.0
        self.recent: deque[dict[str, Any]] = deque(maxlen=12)
        self.snapshots: deque[tuple[datetime, bytes]] = deque(maxlen=12)
        self.journal: deque[dict[str, Any]] = deque(maxlen=80)
        self.proposal: Proposal | None = None
        self.last_risk: str | None = None
        self.paper_budget_key: str | None = None
        self.paper_cost = self.replay_cost = 0.0
        self.provider_status = "idle" if self.reasoner.available else "unconfigured"
        self.latencies: dict[str, float] = {}

    @property
    def replaying(self) -> bool:
        return self.source in (Source.DEMO, Source.HISTORICAL)

    @property
    def active_config(self) -> Config:
        return self.config.model_copy(update={"mode": Mode.MARKET_REPLAY}) if self.replaying else self.config

    @property
    def account(self) -> Account:
        return self.replay_account if self.replaying else self.paper

    def clock(self) -> datetime:
        if self.replaying and self.market.tick:
            return self.market.tick.timestamp
        return datetime.now(UTC)

    @property
    def mode_state(self) -> State:
        if self.failed or self.emergency or self.account.circuit:
            return State.EMERGENCY_STOP
        if self.flatten_pending:
            return State.EXIT_PENDING
        if self.account.lots:
            return (State.PARTIALLY_FILLED if self.account.entry and self.account.entry.remaining
                    else State.POSITION_PROTECTED)
        if self.account.entry:
            return State.ENTRY_PENDING
        if self.started and not self.running:
            return State.PAUSED
        if not self.running:
            return State.IDLE
        if self.provider_status == "analyzing":
            return State.ANALYZING
        if self.last_risk == "cooldown":
            return State.COOLDOWN
        return State.WAITING_FOR_CONFIRMATION if self.proposal else State.OBSERVING

    async def start(self) -> None:
        await self.store.initialize()
        saved = await self.store.checkpoint()
        if saved:
            self.config = Config.model_validate(saved["config"])
            if self.config.mode in (Mode.LIVE, Mode.MARKET_REPLAY):
                raise RuntimeError("Invalid persisted operating mode")
            self.paper = Account.model_validate(saved["paper"])
            self.replay_account = Account.model_validate(saved.get("replay_account", {}))
            self.emergency = bool(saved.get("emergency"))
            self.paper_cost = float(saved.get("paper_cost", 0))
            self.paper_budget_key = saved.get("paper_budget_key")
            self.replay_cost = float(saved.get("replay_cost", 0))
            self.flatten_pending = bool(saved.get("flatten_pending"))
            if saved.get("cross_run"):
                self.cross_run = DemoRun.model_validate(saved["cross_run"])
                if self.cross_run.stage == "reserved":
                    self.cross_run.stage = "unknown"
                    self.cross_run.detail = "Submission interrupted. Verify broker records before another order."
            contract = self.paper.entry.contract if self.paper.entry else paper_contract(
                self.config.instrument, self.config.contract_expiry)
            self.market = Market(contract)
            if self.replay_account.entry and saved.get("replay_source"):
                self.source = Source(saved["replay_source"])
                self.run_id = saved["run_id"]
                self.market = Market(self.replay_account.entry.contract)
                if saved.get("replay_tick"):
                    self.market.apply(Tick.model_validate(saved["replay_tick"]))
            events: list[Event] = []
            for account in (self.paper, self.replay_account):
                if not self.execution.reconcile(account):
                    account.circuit = True
                    self.emergency = True
                    events.append(self.event("health", "Account reconciliation failed"))
                if account.entry and account.entry.remaining:
                    account.entry.remaining = 0
                    if not account.lots:
                        account.entry = None
                    events.append(self.event("execution", "Unfilled entry canceled during recovery"))
            events.append(self.event("health", "Paper account reconciled on restart"))
            await self.commit(events)
        history = await self.store.history(limit=60)
        for row in reversed(history):
            self.publish(row["id"], row["kind"], row["data"])
        self.workers = [asyncio.create_task(self.observer()), asyncio.create_task(self.cache_market())]

    async def shutdown(self) -> None:
        tasks = list(self.workers)
        tasks.extend(task for task in (self.analysis_task, self.replay_task, self.cross_task) if task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.redis:
            await self.redis.aclose()
        await self.reasoner.close()
        if self.crosstrade:
            await self.crosstrade.close()
        await self.store.close()

    def event(self, kind: str, message: str, *, event_id: str | None = None, **data: Any) -> Event:
        return event_id or identifier(), kind, {
            "timestamp": self.clock().isoformat(), "source": self.source, "run_id": self.run_id,
            "mode": self.active_config.mode, "message": message, **data,
        }

    async def commit(self, events: list[Event]) -> None:
        checkpoint = {
            "config": self.config.model_dump(mode="json"), "paper": self.paper.model_dump(mode="json"),
            "paper_budget_key": self.paper_budget_key, "paper_cost": self.paper_cost,
            "replay_account": self.replay_account.model_dump(mode="json"), "replay_cost": self.replay_cost,
            "run_id": self.run_id, "replay_source": self.source if self.replaying else None,
            "replay_tick": self.market.tick.model_dump(mode="json") if self.replaying and self.market.tick else None,
            "emergency": self.emergency, "flatten_pending": self.flatten_pending,
            "cross_run": self.cross_run.model_dump(mode="json") if self.cross_run else None,
        }
        try:
            await self.store.commit(checkpoint, events)
        except Exception:
            self.failed = True
            self.running = False
            self.last_risk = "storage_unavailable"
            logger.error("audit_commit_failed")
            raise
        for key, kind, data in events:
            self.publish(key, kind, data)

    def publish(self, key: str, kind: str, data: dict[str, Any]) -> None:
        display = {name: value for name, value in data.items()
                   if name not in ("input_context", "proposal", "trade")}
        self.journal.append({**display, "kind": kind, "id": key})

    async def configure(self, config: Config) -> None:
        if config.mode in (Mode.LIVE, Mode.MARKET_REPLAY):
            raise ValueError("LIVE is locked. Use replay controls to start historical playback.")
        async with self.lock:
            if self.running or self.paper.entry or self.replaying or self.cross_checking or self.cross_task_busy:
                raise ValueError("Stop and close the active run or order before changing configuration")
            if (config.instrument, config.contract_expiry) != (self.config.instrument, self.config.contract_expiry):
                self.market = Market(paper_contract(config.instrument, config.contract_expiry))
                self.source = None
                self.clear_context()
            self.config = config
            await self.commit([self.event("operator", "Trading configuration saved")])

    def clear_context(self) -> None:
        self.epoch += 1
        self.recent.clear()
        self.snapshots.clear()
        self.proposal = None
        self.last_risk = None
        self.last_ai_at = None
        self.event_pending = True

    async def command(self, name: str) -> None:
        if name in ("cross_demo_arm", "cross_demo_check"):
            await self.cross_demo_control(arm=name == "cross_demo_arm")
            return
        async with self.lock:
            events: list[Event] = []
            now = self.clock()
            if name in ("start", "resume"):
                if self.cross_armed_account or self.cross_task_busy or self.cross_checking:
                    raise ValueError("CrossTrade demo is already armed or checking a broker order")
                if self.emergency or self.failed or self.account.circuit or self.flatten_pending:
                    raise ValueError("Clear the emergency state after reconciliation")
                if self.replaying and (self.replay_task is None or self.replay_task.done()):
                    raise ValueError("Playback has ended")
                self.running = self.started = True
                self.event_pending = True
            elif name in ("pause", "stop", "emergency", "flatten"):
                self.cross_armed_account = None
                self.running = False
                self.started = name == "pause"
                self.epoch += 1
                self.cancel_remaining(events, name)
                if name in ("flatten", "emergency"):
                    self.emergency |= name == "emergency"
                    if self.account.lots:
                        self.flatten_pending = True
                        tick = self.market.tick
                        if tick and self.fresh_quote(tick, now):
                            await self.apply_exits(tick, events)
            elif name == "reset":
                if self.running or self.account.entry or self.flatten_pending or self.failed:
                    raise ValueError("Stop and reconcile all orders before resetting")
                self.emergency = self.account.circuit = False
                self.clear_context()
            elif name == "close_replay":
                if not self.replaying or self.replay_account.entry or self.flatten_pending:
                    raise ValueError("Flatten the replay account before closing the run")
                self.stop_playback()
                self.clear_context()
                self.source = None
                self.run_id = None
                self.market = Market(paper_contract(self.config.instrument, self.config.contract_expiry))
            else:
                raise ValueError("Unknown control")
            events.append(self.event("operator", name, state=self.mode_state))
            await self.commit(events)

    def fresh_quote(self, tick: Tick, now: datetime) -> bool:
        return (0 <= (now - tick.timestamp).total_seconds() <= self.config.max_data_age_s
                and tick.bid is not None and tick.ask is not None)

    async def bridge(self, batch: TickBatch) -> None:
        async with self.lock:
            if self.replaying:
                raise ValueError("Close historical playback before connecting a real-time feed")
            self.data_provider.validate(batch, self.config, datetime.now(UTC))
            if self.paper.entry and self.paper.entry.contract != batch.contract:
                raise ValueError("Instrument metadata disagrees with recovered open paper order")
            first_connection = self.source is None
            if first_connection:
                self.market = Market(batch.contract)
                self.source = self.data_provider.source
                await self.commit([self.event("health", f"{self.data_provider.source} connected")])
            if batch.contract != self.market.contract:
                raise ValueError("Unexpected change in market contract metadata")
            if self.market.tick and batch.ticks[0].timestamp < self.market.tick.timestamp:
                raise ValueError("Out-of-order market batch")
            if batch.continuity_lost:
                self.running = False
                self.cross_armed_account = None
                self.clear_context()
                self.market = Market(batch.contract)
                events = [self.event("health", "Data feed gap detected. Entries paused.")]
                self.cancel_remaining(events, "feed_continuity_lost")
                await self.commit(events)
            if first_connection:
                await self.restore_observations(batch.ticks[0])
            for tick in batch.ticks:
                await self.on_tick(tick, self.clock())

    async def restore_observations(self, first: Tick) -> None:
        for row in reversed(await self.store.history("decision", 30)):
            data = row["data"]
            if (data.get("source") != self.data_provider.source or data.get("risk_result") in
                ("invalid_snapshot_identity_or_validity", "operating_context_changed", "stale_decision")):
                continue
            proposal = Proposal.model_validate(data["proposal"])
            if ((proposal.instrument, proposal.contract_expiry) == (self.market.contract.instrument,
                    self.market.contract.contract_expiry) and proposal.timestamp_utc < first.timestamp
                    and trading_day(proposal.timestamp_utc) == trading_day(first.timestamp)):
                self.recent.append(self.observation(proposal))

    @staticmethod
    def observation(proposal: Proposal) -> dict[str, Any]:
        return {"time": proposal.timestamp_utc.isoformat(), "action": proposal.action,
                "reason": proposal.decision_reason[:360], "hypothesis": proposal.next_observation[:260],
                "regime": proposal.market_regime[:120]}

    async def on_tick(self, tick: Tick, now: datetime) -> None:
        significant = self.market.apply(tick)
        self.event_pending |= significant
        self.sequence += 1
        self.latencies["market_data_ms"] = max(0, (now - tick.timestamp).total_seconds() * 1000)
        account = self.account
        events: list[Event] = []
        account.roll(tick.timestamp)
        if account.entry is None:
            return
        if self.fresh_quote(tick, now):
            await self.apply_exits(tick, events)
        unrealized = account.mark(tick) if self.fresh_quote(tick, now) else None
        if unrealized is not None and account.realized + unrealized <= -self.config.max_daily_loss:
            if not account.circuit:
                account.circuit = True
                self.running = False
                self.flatten_pending = bool(account.lots)
                events.append(self.event("risk", "Daily loss circuit breaker activated"))
                self.cancel_remaining(events, "daily_loss")
                if self.fresh_quote(tick, now):
                    await self.apply_exits(tick, events)
        entry = account.entry
        if entry and entry.remaining:
            if (not self.running or self.failed or self.emergency or not self.execution.connected
                    or entry_expired(entry, tick, now)):
                self.cancel_remaining(events, "entry_conditions_changed")
            else:
                start = perf_counter()
                lot = self.execution.fill(entry, tick, self.sequence)
                if lot:
                    if not account.lots and not account.closes:
                        account.trades += 1
                    entry.remaining -= lot.quantity
                    account.lots.append(lot)
                    self.latencies["execution_ms"] = (tick.timestamp - entry.submitted).total_seconds() * 1000
                    self.latencies["fill_processing_ms"] = (perf_counter() - start) * 1000
                    self.latencies["decision_to_fill_ms"] = (
                        tick.timestamp - entry.proposal.timestamp_utc).total_seconds() * 1000
                    events.append(self.event("execution", "Paper fill and OCO protection recorded",
                                             state=self.mode_state, side=entry.side,
                                             remaining=entry.remaining, fill=lot.model_dump(mode="json")))
        if events:
            await self.commit(events)

    def cancel_remaining(self, events: list[Event], reason: str) -> None:
        entry = self.account.entry
        if entry and entry.remaining:
            entry.remaining = 0
            events.append(self.event("execution", "Remaining paper quantity canceled", reason=reason))
            if not self.account.lots and not self.account.closes:
                self.account.entry = None

    async def apply_exits(self, tick: Tick, events: list[Event]) -> None:
        account = self.account
        entry = account.entry
        if entry is None:
            return
        closed = close_lots(account, tick, flatten=self.flatten_pending)
        if not closed:
            return
        self.cancel_remaining(events, "exit_started")
        events.extend(self.event("execution", "Paper exit confirmed", reason=close.reason,
                                 exit_price=close.price, quantity=close.lot.quantity) for close in closed)
        if account.lots:
            return
        account.last_exit = tick.timestamp
        closes = account.closes
        net = sum(close.net for close in closes)
        account.losses = 0 if net >= 0 else account.losses + 1
        snapshot_images: list[str] = []
        try:
            charts = ChartInput.capture(self.market, self.config.timeframes, "Exit")
            _, images = await asyncio.to_thread(self.renderer.render, charts)
            snapshot_images = await archive(self.settings.artifact_dir, identifier(), images)
        except (RuntimeError, OSError):
            events.append(self.event("health", "Could not archive exit charts"))
        total_quantity = sum(close.lot.quantity for close in closes)
        opened = min(close.lot.opened for close in closes)
        trade = {
            "id": entry.proposal.decision_id, "instrument": entry.contract.instrument,
            "contract_expiry": entry.contract.contract_expiry, "side": entry.side,
            "status": State.POSITION_CLOSED, "quantity": total_quantity, "session": entry.config.session,
            "entry_at": opened.isoformat(), "exit_at": tick.timestamp.isoformat(),
            "duration_s": (tick.timestamp - opened).total_seconds(), "tp_ticks": entry.config.tp_ticks,
            "sl_ticks": entry.config.sl_ticks, "pnl": round(net, 6),
            "entry_price": sum(c.lot.price * c.lot.quantity for c in closes) / total_quantity,
            "exit_price": sum(c.price * c.lot.quantity for c in closes) / total_quantity,
            "gross": sum(c.gross for c in closes), "commissions": sum(c.commission for c in closes),
            "mae_ticks": min(c.lot.mae_ticks for c in closes), "mfe_ticks": max(c.lot.mfe_ticks for c in closes),
            "entry_slippage_ticks": sum(c.lot.slippage_ticks * c.lot.quantity for c in closes) / total_quantity,
            "entry_latency_ms": (opened - entry.submitted).total_seconds() * 1000,
            "decision_latency_ms": (entry.submitted - entry.proposal.timestamp_utc).total_seconds() * 1000,
            "fills": [c.model_dump(mode="json") for c in closes],
            "entry_images": entry.evidence, "exit_images": snapshot_images,
            "regime": entry.proposal.market_regime, "structure": entry.proposal.market_structure,
            "setup": entry.proposal.setup_type, "confidence": entry.proposal.confidence_score,
            "model": entry.model, "prompt": entry.prompt, "result": "WIN" if net > 0 else "LOSS" if net < 0 else "EVEN",
            "exit_reason": ",".join(dict.fromkeys(c.reason for c in closes)),
            "review": "Fixed protection evaluated on chronological executable quotes",
        }
        events.append(self.event("trade", "Paper trade closed", event_id="trade-" + entry.proposal.decision_id, trade=trade))
        account.entry = None
        account.closes = []
        self.flatten_pending = False

    async def observe(self) -> None:
        async with self.lock:
            tick = self.market.tick
            if (not self.running or self.emergency or self.failed or self.cross_task_busy or not self.reasoner.available
                or tick is None or self.source is None or self.source == Source.DEMO
                or not self.settings.provider_ai_allowed):
                return
            if self.replaying and not self.replay_ai:
                return
            now = self.clock()
            if (now - tick.timestamp).total_seconds() > self.config.max_data_age_s or (
                not self.replaying and perf_counter() < self.next_ai_wall
            ):
                return
            interval = self.config.ai_interval_s
            if self.last_ai_at is not None:
                elapsed = (now - self.last_ai_at).total_seconds()
                if elapsed < (max(2, interval / 2) if self.event_pending else interval):
                    return
            budget_key = trading_day(now).isoformat()
            if not self.replaying:
                if self.paper_budget_key != budget_key:
                    self.paper_budget_key = budget_key
                    self.paper_cost = 0
            budget = self.replay_cost if self.replaying else self.paper_cost
            reserve = self.reasoner.max_request_budget
            if budget + reserve > self.config.max_ai_cost:
                self.provider_status = "budget_exhausted"
                return
            self.account.roll(now)
            if self.replaying:
                self.replay_cost += reserve
            else:
                self.paper_cost += reserve
            self.last_ai_at = now
            self.event_pending = False
            self.provider_status = "analyzing"
            self.next_ai_wall = perf_counter() + max(2, self.config.ai_interval_s / 2)
            epoch, run_id, is_replay = self.epoch, self.run_id, self.replaying
            frames = self.config.timeframes
            contract = self.market.contract
            snapshot_id = identifier()
            label = f"{contract.instrument} {contract.contract_expiry} {tick.timestamp:%H:%M:%S} {tick.timestamp:%z}"
            charts = ChartInput.capture(self.market, frames, label)
            previous_frames = [image for _, image in list(self.snapshots)[-2:]]
            bounds = min(self.config.max_decision_age_s, 12)
            market_time = tick.timestamp.astimezone(UTC)
            context: dict[str, Any] = {
                "decision_id": identifier(), "snapshot_id": snapshot_id,
                "timestamp_utc": market_time.isoformat(), "deadline_utc": (market_time + timedelta(seconds=bounds)).isoformat(),
                "instrument": contract.instrument, "contract_expiry": contract.contract_expiry,
                "tick_size": contract.tick_size, "tick_value": contract.tick_value,
                "snapshot_sequence": self.market.sequence, "source": self.source,
                "latest_tick": tick.model_dump(mode="json"),
                "session": self.config.session, "trading_day": str(self.market.day),
                "tp_ticks": self.config.tp_ticks, "sl_ticks": self.config.sl_ticks,
                "confidence_floor": self.config.confidence,
                "position": [{"quantity": lot.quantity, "fill": lot.price, "tp": lot.tp, "sl": lot.sl}
                             for lot in self.account.lots],
                "remaining_daily_loss_allowance": max(
                    0, self.config.max_daily_loss + self.account.realized + (self.account.mark(tick) or 0)),
                "intelligence": self.market.intelligence(frames),
                "market_levels": charts.levels, "recent_observations": list(self.recent)[-6:],
                "bars_include_forming_last": True,
                "earlier_image_times": [moment.isoformat() for moment, _ in list(self.snapshots)[-2:]],
            }
            request = self.proposal.next_observation if self.proposal else ""
            if request.startswith("[older_snapshot]") and len(self.snapshots) > 2:
                oldest_time, oldest_image = self.snapshots[0]
                previous_frames[0] = oldest_image
                context["earlier_image_times"][0] = oldest_time.isoformat()
            if request.startswith("[profile]"):
                context["additional_price_volume_bins"] = [
                    [i * contract.tick_size, volume] for i, volume in self.market.profile.most_common(64)
                ]
            context["candles"] = self.market.chart_data(frames, 35 if request.startswith("[expanded_bars]") else 16)
            await self.commit([])
        try:
            render_start = perf_counter()
            composite, images = await asyncio.to_thread(self.renderer.render, charts)
            context["visual_change"] = await asyncio.to_thread(
                visual_change, previous_frames[-1], composite) if previous_frames else None
            render_ms = (perf_counter() - render_start) * 1000
            analysis = await self.reasoner.analyze(context, [*previous_frames, composite])
        except Exception as error:
            async with self.lock:
                if epoch == self.epoch:
                    self.provider_status = "error"
                    self.cancel_remaining(errors := [], "ai_unavailable")
                    errors.append(self.event("health", "AI analysis unavailable", error=type(error).__name__))
                    await self.commit(errors)
            logger.warning("analysis_unavailable type=%s", type(error).__name__)
            return
        async with self.lock:
            if is_replay == self.replaying and run_id == self.run_id and (
                is_replay or self.paper_budget_key == budget_key
            ):
                if is_replay:
                    self.replay_cost += analysis.cost_usd - reserve
                else:
                    self.paper_cost += analysis.cost_usd - reserve
            current = self.market.tick
            proposal = analysis.proposal
            invalid = (proposal.decision_id != context["decision_id"] or proposal.snapshot_id != snapshot_id
                       or proposal.instrument != contract.instrument or proposal.contract_expiry != contract.contract_expiry
                       or proposal.timestamp_utc != market_time
                       or proposal.valid_until_utc > market_time + timedelta(seconds=bounds))
            reject: str | None = None
            if invalid:
                reject = "invalid_snapshot_identity_or_validity"
            elif epoch != self.epoch or not self.running or current is None:
                reject = "operating_context_changed"
            elif proposal.valid_until_utc <= self.clock():
                reject = "stale_decision"
            elif proposal.action in (Action.LONG, Action.SHORT):
                reject = ("execution_adapter_disconnected" if not self.execution.connected and not self.cross_armed_account else
                          validate_risk(self.active_config, self.account, contract, current, proposal, self.clock()))
            evidence: list[str] = []
            if not invalid and epoch == self.epoch:
                self.proposal = proposal
                self.last_risk = reject
                self.provider_status = "ready"
                self.snapshots.append((market_time, composite))
                self.latencies.update(ai_ms=analysis.latency_ms, snapshot_ms=render_ms,
                                      decision_ms=(perf_counter() - render_start) * 1000)
                self.recent.append(self.observation(proposal))
                if reject is None and proposal.action in (Action.LONG, Action.SHORT):
                    try:
                        prior_evidence = {f"prior{index}": image for index, image in enumerate(previous_frames, 1)}
                        evidence = await archive(self.settings.artifact_dir, snapshot_id, {**images, **prior_evidence})
                    except OSError:
                        reject = self.last_risk = "entry_evidence_unavailable"
            events = [self.event(
                "decision", proposal.decision_reason, event_id="ai-" + context["decision_id"],
                proposal=proposal.model_dump(mode="json"), input_context=context,
                action=proposal.action, risk_result=reject, model=analysis.model, prompt=PROMPT_VERSION,
                opportunity_score=opportunity_score(proposal), images=evidence, source=context["source"],
                run_id=run_id, api_cost_usd=analysis.cost_usd, latency_ms=analysis.latency_ms,
            )]
            if current and reject is None and proposal.action in (Action.LONG, Action.SHORT) and self.cross_armed_account:
                await self.commit(events)
                self.cross_task = asyncio.create_task(self.submit_cross_demo(proposal, contract, epoch))
                return
            if current and reject is None and proposal.action in (Action.LONG, Action.SHORT):
                now = self.clock()
                late_reject = validate_risk(self.active_config, self.account, contract, current, proposal, now)
                if late_reject is None:
                    side: Side = "LONG" if proposal.action == Action.LONG else "SHORT"
                    reference = executable(current, side)
                    if reference is not None:
                        self.account.entry = Entry(
                            proposal=proposal, contract=contract, config=self.active_config.model_copy(deep=True),
                            remaining=self.config.contracts, submitted=now, reference=reference, evidence=evidence,
                            input_context={"decision_event_id": events[0][0]}, model=analysis.model, prompt=PROMPT_VERSION,
                        )
                        self.latencies["decision_to_order_ms"] = (now - market_time).total_seconds() * 1000
                        self.account.recent_ids = [*self.account.recent_ids[-255:], proposal.decision_id]
                        events.append(self.event("execution", "Risk-approved paper entry submitted",
                                                 state=State.ENTRY_PENDING, decision_id=proposal.decision_id))
                else:
                    self.last_risk = late_reject
                    events[0][2]["risk_result"] = late_reject
            await self.commit(events)

    @property
    def cross_task_busy(self) -> bool:
        return self.cross_task is not None and not self.cross_task.done()

    def ensure_demo_can_arm(self) -> None:
        if self.config.mode != Mode.SIMULATION or self.replaying or self.config.contracts != 1:
            raise ValueError("Select one contract in SIMULATION with replay closed")
        if (self.running or self.paper.entry or self.paper.lots or self.failed or self.emergency
            or self.flatten_pending or self.paper.circuit):
            raise ValueError("Stop paper execution and resolve outstanding orders or emergency state")
        if self.cross_run and self.cross_run.stage != "rejected":
            raise ValueError("A demo order was already attempted. Reconcile it in the broker account.")
        if not self.reasoner.available or not self.settings.provider_ai_allowed:
            raise ValueError("Enable OpenAI and authorized data sharing before arming")
        if self.source not in (Source.NINJATRADER, Source.EXTERNAL) or not self.market.tick or (
            not self.fresh_quote(self.market.tick, self.clock())
        ):
            raise ValueError("Connect an authorized real-time feed with a fresh bid and ask")

    async def cross_demo_control(self, arm: bool) -> None:
        gateway = self.crosstrade
        if gateway is None:
            raise ValueError("Configure the CrossTrade Demo account and CrossTrade REST bearer token")
        async with self.lock:
            if self.cross_task_busy or self.cross_checking or self.cross_armed_account:
                raise ValueError("A CrossTrade demo operation is already running")
            if arm:
                self.ensure_demo_can_arm()
            epoch = self.epoch
            self.cross_checking = True
            current_run = self.cross_run
        try:
            if arm or current_run is None:
                account_id = await gateway.preflight()
                async with self.lock:
                    if arm:
                        if self.epoch != epoch:
                            raise ValueError("Operating state changed during the broker check")
                        self.ensure_demo_can_arm()
                        self.clear_context()
                        self.cross_armed_account = account_id
                        self.running = self.started = True
                    await self.commit([self.event("operator", "CrossTrade demo armed for one AI-approved entry" if arm
                                                  else "CrossTrade verified the dedicated demo account")])
            else:
                confirmed = await self.record_cross_evidence(current_run)
                if not confirmed:
                    async with self.lock:
                        await self.commit([self.event("operator", "CrossTrade checked for broker proof")])
        finally:
            async with self.lock:
                self.cross_checking = False

    async def submit_cross_demo(self, proposal: Proposal, contract: Contract, epoch: int) -> None:
        gateway = self.crosstrade
        if gateway is None:
            return
        try:
            broker_account_id = await gateway.preflight()
        except CrossTradeError as error:
            async with self.lock:
                if self.epoch == epoch:
                    self.cross_armed_account = None
                    self.running = self.started = False
                    await self.commit([self.event("risk", "CrossTrade entry blocked", reason=str(error))])
            return
        async with self.lock:
            if (not self.running or self.epoch != epoch or self.replaying or self.failed or self.emergency
                or not self.cross_armed_account):
                return
            if self.cross_armed_account != broker_account_id:
                self.cross_armed_account = None
                self.running = self.started = False
                await self.commit([self.event("risk", "CrossTrade demo account identity changed")])
                return
            current, now = self.market.tick, self.clock()
            rejection = validate_risk(self.config, self.account, contract, current, proposal, now) if current else (
                "missing_market_quote"
            )
            if rejection:
                self.last_risk = rejection
                await self.commit([self.event("risk", "CrossTrade entry expired or moved before submission",
                                              reason=rejection, decision_id=proposal.decision_id)])
                return
            side: Side = "LONG" if proposal.action == Action.LONG else "SHORT"
            reference = executable(current, side) if current else None
            if reference is None:
                return
            step = contract.tick_size
            direction = 1 if side == "LONG" else -1
            limit = round(reference / step + direction * self.config.sim_slippage_ticks) * step
            run = DemoRun(decision_id=proposal.decision_id, account=gateway.settings.account,
                          account_id=broker_account_id, contract=contract, side="Buy" if side == "LONG" else "Sell",
                          tp_ticks=self.config.tp_ticks, sl_ticks=self.config.sl_ticks, limit_price=limit,
                          reserved_at=now)
            self.cross_run = run
            self.cross_armed_account = None
            self.running = self.started = False
            await self.commit([self.event("execution", "CrossTrade demo entry reserved",
                                          event_id="cross-" + run.decision_id, decision_id=run.decision_id)])
            if not self.market.tick or not self.fresh_quote(self.market.tick, self.clock()) or (
                proposal.valid_until_utc <= self.clock()
            ):
                run.stage = "rejected"
                run.detail = "Quote or proposal expired before the order was sent."
                await self.commit([self.event("risk", "CrossTrade order expired before sending")])
                return
        stage, strategy_id = await gateway.submit(run)
        async with self.lock:
            run.stage = stage
            run.strategy_id = strategy_id
            await self.commit([self.event("execution", f"CrossTrade demo submission {stage}",
                                          decision_id=run.decision_id, strategy_id=strategy_id)])
        if stage == "rejected":
            return
        for _ in range(6):
            await asyncio.sleep(CROSS_POLL_SECONDS)
            try:
                if await self.record_cross_evidence(run):
                    return
            except CrossTradeError:
                logger.warning("crosstrade_broker_read_unavailable")
        async with self.lock:
            active = self.cross_run
            if active is None or active.decision_id != run.decision_id:
                return
            if active.stage != "filled_protection_unconfirmed":
                active.stage = "not_confirmed"
            active.detail = "Inspect the order and working protections in CrossTrade and TradingView."
            await self.commit([self.event("health", "CrossTrade broker proof requires reconciliation")])

    async def record_cross_evidence(self, run: DemoRun) -> bool:
        gateway = self.crosstrade
        if gateway is None:
            return False
        evidence = await gateway.evidence(run)
        if not evidence:
            return False
        async with self.lock:
            active = self.cross_run
            if active is None or active.decision_id != run.decision_id:
                return False
            if active.stage == "filled_protected":
                return True
            updated = DemoRun.model_validate({**active.model_dump(), **evidence})
            if updated != active:
                self.cross_run = updated
                await self.commit([self.event("execution", f"CrossTrade demo {updated.stage}",
                                              decision_id=updated.decision_id, entry_order_id=updated.entry_order_id,
                                              stop_order_id=updated.stop_order_id,
                                              target_order_id=updated.target_order_id)])
            return updated.stage == "filled_protected"

    async def observer(self) -> None:
        while True:
            await asyncio.sleep(0.35)
            if self.replaying:
                continue
            async with self.lock:
                tick = self.market.tick
                if self.paper.entry and self.paper.entry.remaining and (
                    tick is None or entry_expired(self.paper.entry, tick, self.clock())
                    or not self.execution.connected
                ):
                    events: list[Event] = []
                    self.cancel_remaining(events, "quote_or_order_expired")
                    try:
                        await self.commit(events)
                    except Exception:
                        logger.error("order_watchdog_commit_failed")
            if self.running and (self.analysis_task is None or self.analysis_task.done()):
                self.analysis_task = asyncio.create_task(self.guarded_observe())

    async def guarded_observe(self) -> None:
        try:
            await self.observe()
        except Exception as error:
            logger.error("observer_fault type=%s", type(error).__name__)
            self.running = False
            self.cross_armed_account = None
            self.provider_status = "error"

    async def cache_market(self) -> None:
        while True:
            await asyncio.sleep(1)
            if self.redis:
                try:
                    from json import dumps

                    await self.redis.set("aht:active-market", dumps(self.view()), ex=5)
                    self.redis_ok = True
                except RedisError:
                    self.redis_ok = False

    async def start_replay(self, ticks: Iterable[Tick], total: int, speed: Speed,
                           source: Source, analyze: bool) -> None:
        replay_ticks = iter(ticks)
        first = next(replay_ticks, None)
        if first is None:
            raise ValueError("Playback requires at least one tick")
        async with self.lock:
            if self.running or self.paper.entry or self.replay_account.entry or self.replaying:
                raise ValueError("Stop the bot and close active orders or replay before starting")
            if self.emergency or self.failed or self.flatten_pending:
                raise ValueError("Reconcile and reset the emergency state before starting replay")
            if self.analysis_task is not None and not self.analysis_task.done():
                raise ValueError("Wait for the outstanding market analysis before starting replay")
            self.clear_context()
            self.source = source
            self.run_id = identifier()
            self.market = Market(paper_contract(self.config.instrument, self.config.contract_expiry))
            self.replay_account = Account()
            self.replay_cost = 0
            self.speed = speed
            self.replay_progress = (0, total)
            self.replay_ai = analyze and source == Source.HISTORICAL
            self.started = self.running = True
            title = "Synthetic playback started" if source == Source.DEMO else "Historical playback started"
            await self.commit([self.event("replay", title, timestamp=first.timestamp.isoformat(),
                                          speed=speed, total=total)])
            self.replay_task = asyncio.create_task(self.play(chain((first,), replay_ticks), total))

    async def play(self, ticks: Iterable[Tick], total: int) -> None:
        prior: datetime | None = None
        try:
            for index, tick in enumerate(ticks, 1):
                multiplier = SPEEDS[self.speed]
                if prior is not None and multiplier:
                    await asyncio.sleep((tick.timestamp - prior).total_seconds() / multiplier)
                elif index % 64 == 0:
                    await asyncio.sleep(0.001)
                prior = tick.timestamp
                async with self.lock:
                    self.replay_progress = (index, total)
                    await self.on_tick(tick, tick.timestamp)
                await self.guarded_observe()
            async with self.lock:
                self.running = self.started = False
                events: list[Event] = []
                self.cancel_remaining(events, "replay_completed")
                events.append(self.event("replay", "Playback completed", total=total))
                await self.commit(events)
        except Exception as error:
            logger.error("replay_failed type=%s", type(error).__name__)
            async with self.lock:
                self.running = False
                events = []
                self.cancel_remaining(events, "replay_fault")
                await self.commit([*events, self.event("health", "Playback stopped due to a fault")])

    def stop_playback(self) -> None:
        if self.replay_task is not None:
            self.replay_task.cancel()
        self.running = self.started = False
        self.replay_progress = (0, 0)

    def view(self) -> dict[str, Any]:
        tick, account = self.market.tick, self.account
        data_age = (self.clock() - tick.timestamp).total_seconds() if tick else None
        result = {
            "configuration": self.config.model_dump(mode="json"), "mode": self.active_config.mode,
            "state": self.mode_state, "running": self.running, "source": self.source,
            "run_id": self.run_id, "replay": self.replay_progress,
            "contract": self.market.contract.model_dump(mode="json"),
            "data_status": "disconnected" if data_age is None else
            "stale" if data_age > self.config.max_data_age_s else "historical" if self.replaying else "connected",
            "broker_status": "paper" if self.execution.connected else "disconnected",
            "cross_demo": {"configured": self.crosstrade is not None, "armed": self.cross_armed_account is not None,
                           "busy": self.cross_checking or self.cross_task_busy,
                           "run": self.cross_run.model_dump(mode="json") if self.cross_run else None},
            "ai_status": ("provider_permission_required" if self.reasoner.available and
                          not self.settings.provider_ai_allowed else self.provider_status),
            "tick": tick.model_dump(mode="json") if tick else None,
            "market_day": str(self.market.day) if self.market.day else None,
            "features": self.market.intelligence(self.config.timeframes), "levels": self.market.levels(),
            "charts": self.market.chart_data(self.config.timeframes, 140),
            "decision": self.proposal.model_dump(mode="json") if self.proposal else None,
            "opportunity_score": opportunity_score(self.proposal) if self.proposal else None,
            "risk_reason": self.last_risk, "position": [lot.model_dump(mode="json") for lot in account.lots],
            "position_side": account.entry.side if account.entry and account.lots else None,
            "pending_quantity": account.entry.remaining if account.entry else 0,
            "realized": account.realized, "unrealized": account.mark(tick),
            "trades_today": account.trades, "loss_streak": account.losses,
            "ai_cost": round(self.replay_cost if self.replaying else self.paper_cost, 6),
            "latencies": self.latencies, "redis_ok": self.redis_ok, "live_locked": True,
            "journal": list(self.journal)[-24:],
        }
        return result
