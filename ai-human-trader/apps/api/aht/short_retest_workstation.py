"""Run the normal workstation and the prospective short-breakout comparison on one feed."""

import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from starlette.routing import Mount

from .contracts import BridgeBatch, Source, TickBatch
from .lean import DesktopOrders, LeanDesk, LeanSettings, SignalProvider
from .lean import create_app as create_workstation
from .pullback_observation import pullback_observation
from .short_retest_observation import ShortRetestDesk

log = logging.getLogger(__name__)
JOURNAL = Path("var/live-short-retest-observation.jsonl")


class CombinedDesk(LeanDesk):
    def __init__(self, settings: LeanSettings, journal: Path, *,
                 observer: SignalProvider | None = None, desktop: DesktopOrders | None = None):
        super().__init__(settings, observer=observer, desktop=desktop)
        # Separate scans while the main desk waits must never resubmit a 2.6 review.
        study_settings = replace(settings, desktop_enabled=False, entry_strategy="chart", formula26_enabled=False,
                                 entry_review_path=None, equity_settings=None, sec_user_agent=None)
        self.study = ShortRetestDesk(study_settings, journal, shared_observer=self.observer)
        self.study.market = self.market
        self.study.history = self.history
        self.study.equities = self.equities
        self.study.filings = self.filings
        self.study_error: str | None = None
        self.on_chart_analysis = self._share_chart_analysis

    def _study_failed(self) -> None:
        log.exception("Short-retest observation paused")
        self.study_error = "observation_error"
        self.study.set_mode("stopped")

    def _share_chart_analysis(self, analysis: dict[str, Any]) -> None:
        if self.study.mode == "observe":
            try:
                self.study.consume_analysis(analysis)
            except Exception:
                self._study_failed()

    def accept(self, batch: TickBatch | BridgeBatch, source: Source, nonce: str, now: datetime) -> int:
        accepted = super().accept(batch, source, nonce, now)
        if self.study.mode == "observe":
            try:
                if self.study.market is not self.market:
                    # Invalidate pending model answers when the bridge starts a new stream.
                    self.study.epoch += 1
                    self.study.last_analysis = None
                    self.study.market = self.market
                    self.study.history = self.history
                self.study.source = self.source
                self.study.short_breakout_context = self.short_breakout_context
                self.study.consume_ticks(batch, source, now)
            except Exception:
                self._study_failed()
        return accepted

    async def observe(self) -> None:
        before = self.last_analysis
        await super().observe()
        if self.study.mode != "observe" or self.last_analysis is not before:
            return
        # When regular trading is paused or waiting on TradingView, the same model scheduler
        # continues to scan for the study. A completed regular scan is never submitted twice.
        if self.mode == "stopped" or self.status.startswith("desktop_") or self.settings.entry_strategy == "absorption":
            try:
                await self.study.observe()
            except Exception:
                self._study_failed()

    def observation_state(self) -> dict[str, Any]:
        return {**self.study.observation_state(), "shared_feed": True,
                "regular_mode": self.mode, "study_error": self.study_error}


def create_app(settings: LeanSettings | None = None, desk: CombinedDesk | None = None) -> FastAPI:
    if desk is None:
        desk = CombinedDesk(settings or LeanSettings.from_env(), JOURNAL)
    app = create_workstation(desk.settings, desk)
    app.add_api_route("/api/lean/short-retest-observation", desk.observation_state, methods=["GET"])
    marker = desk.study.journal.parent / "observe-short-pullbacks.from"
    review_path = desk.settings.entry_review_path

    @app.get("/api/lean/pullback-observation")
    def pullbacks() -> dict[str, Any]:
        if review_path is None or not marker.is_file():
            raise HTTPException(404, "Pullback observation is not enabled")
        try:
            start = datetime.fromisoformat(marker.read_text(encoding="utf-8").strip())
            return pullback_observation(review_path, start)
        except (OSError, ValueError, sqlite3.Error) as error:
            raise HTTPException(503, "Could not read pullback observations") from error

    static_at = next((i for i, route in enumerate(app.router.routes)
                      if isinstance(route, Mount) and route.name == "workspace"), None)
    if static_at is not None:
        app.router.routes.append(app.router.routes.pop(static_at))
    base_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        async with base_lifespan(application):
            try:
                yield
            finally:
                await desk.study.close_review()

    app.router.lifespan_context = lifespan
    return app
