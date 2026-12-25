"""Timing only. A timer belongs to one attempt and never grants or vetoes a dispatch."""

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, ParamSpec, TypeVar

_P = ParamSpec("_P")
_R = TypeVar("_R")
_active: ContextVar["TicketTiming | None"] = ContextVar("ticket_timing", default=None)


def mark(stage: str) -> None:
    if (timer := _active.get()) is not None:
        try:
            timer.stamps[stage] = perf_counter()
        except Exception:
            # Never let a timing failure become a failed or ambiguous native action.
            timer.unavailable = True


def bump(counter: str) -> None:
    if (timer := _active.get()) is not None:
        timer.counts[counter] = timer.counts.get(counter, 0) + 1


class TicketTiming:
    def __init__(self, started: float, decision: float | None = None) -> None:
        self.unavailable = False
        self.origin = "decision" if decision is not None else "attempt"
        self.start = started if decision is None else decision
        self.stamps = {"attempt_start": started}
        self.counts: dict[str, int] = {}

    async def to_thread(self, fn: Callable[_P, _R], /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        # asyncio.to_thread propagates the context to just this job in the shared worker pool.
        def run() -> _R:
            mark("worker_start")
            return fn(*args, **kwargs)

        token = _active.set(self)
        try:
            mark("queued")
            return await asyncio.to_thread(run)
        finally:
            _active.reset(token)

    def finish(self, outcome: str, side: str, quantity: str) -> dict[str, Any]:
        # Called after the worker has settled, including cancellation and uncertain native calls.
        if self.unavailable:
            return {"outcome": outcome, "timing_unavailable": True}
        self.stamps["finished"] = perf_counter()
        elapsed: dict[str, float] = {}
        stages: dict[str, float] = {}
        previous = self.start
        for stage, at in self.stamps.items():
            elapsed[stage] = round((at - self.start) * 1000, 3)
            stages[stage] = round((at - previous) * 1000, 3)
            previous = at
        return {
            "origin": self.origin,
            "outcome": outcome,
            "side": side,
            "quantity": quantity,
            "observed_at": datetime.now(UTC).isoformat(),
            "elapsed_ms": elapsed,
            "stage_ms": stages,
            "counts": self.counts.copy(),
        }
