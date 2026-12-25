"""One explicit stopped-workstation timing check. Never submit, schedule or retry an order."""

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from . import desktop_risk, ticket_timing
from .contracts import Source
from .tradingview_desktop import (
    BracketUnavailable,
    ChartBinding,
    DesktopBlocked,
    ObservedClick,
    TradingViewDesktop,
    dated_symbol,
    ticket_symbols,
)
from .tradingview_ticket import discard_draft, prepare

if TYPE_CHECKING:
    from .lean import LeanDesk


def _idle(desk: "LeanDesk", epoch: int | None = None) -> bool:
    return (
        desk.mode == "stopped"
        and (epoch is None or desk.epoch == epoch)
        and desk.ticket_probe_busy
        and not desk.ticket_probe_cancelled
        and not desk.desktop_click_pending
        and desk.pending_entry is None
    )


def _chart(desk: "LeanDesk", binding: ChartBinding) -> bool:
    layout = desk.settings.prior_high_layout
    return (
        bool(layout)
        and urlsplit(binding.page).path.rstrip("/") == "/chart/" + layout
        and binding.symbol == dated_symbol(desk.settings.contract)
    )


def _preflight(
    desk: "LeanDesk", desktop: TradingViewDesktop, binding: ChartBinding, epoch: int, started: float
) -> dict[str, Any]:
    from .lean import MAX_DECISION_AGE

    contract = desk.settings.contract
    fixed = desk.settings.nq_fixed_30
    plan = desktop_risk.plan(contract, binding.quantity, None, nq_fixed_30=fixed)
    if (
        not _idle(desk, epoch)
        or not _chart(desk, binding)
        or contract.instrument != "NQ"
        or plan is None
        or plan["stop_ticks"] != 30
        or plan["target_ticks"] != 30
    ):
        return {"result": "invalid_plan_or_chart"}
    result: dict[str, Any] = {
        "result": "blocked",
        "quantity": plan["quantity"],
        "stop_ticks": 30,
        "target_ticks": 30,
        "limit_usd": plan["limit_usd"],
        "planned_risk_usd": plan["planned_risk_usd"],
    }

    def current() -> bool:
        if (
            not _idle(desk, epoch)
            or desk.source is not Source.NINJATRADER
            or not desk.fresh()
            or not 0 <= time.perf_counter() - started <= MAX_DECISION_AGE
        ):
            result["reason"] = "stale_or_cancelled"
            return False
        book = desk.market.book
        levels = desktop_risk.prices("SELL", book.bid, book.ask, plan) if book is not None else None
        if levels is None or desk._entry_gate(datetime.now(UTC), "SELL", False, None)[0] is not None:
            result["reason"] = "price_or_entry_guard"
            return False
        plan.update(levels)
        if not desktop_risk.quotes_within_limit(contract, plan, nq_fixed_30=fixed):
            result["reason"] = "risk_limit"
            return False
        return True

    guard = ObservedClick(
        current,
        lambda: ticket_timing.mark("marker"),
        risk_plan=plan,
        cleanup_current=lambda: _idle(desk, epoch),
    )
    # Only the preflight functions are reachable here. No call to either click path.
    with desktop.auto.UIAutomationInitializerInThread():
        prepared = None
        try:
            if not current():
                return result
            prepared = prepare(desktop, binding, "SELL", guard, 30, 30)
            if prepared is None:
                return result
            _, button, expected, refresh, final_check = prepared
            allowed = ticket_symbols(binding.symbol)
            if not (prepared[0].empty_placeholder or prepared[0].id_columns):
                allowed = allowed[:1]
            if expected not in {f"Sell {binding.quantity} {s} MARKET" for s in allowed}:
                result["reason"] = "symbol"
                return result
            point = desktop._verified_point(binding, button, guard, expected, refresh, final_check)
            if point is not None and plan.get("ticket_reference_price") is not None:
                ticket_timing.mark("verified_no_submit")
                result["result"] = "verified"
            else:
                result.setdefault("reason", "final_guard")
        except DesktopBlocked as error:
            result.setdefault(
                "reason", error.issue if isinstance(error, BracketUnavailable) else type(error).__name__
            )
        finally:
            if prepared is not None:
                discard_draft(desktop, binding, guard, prepared[0], prepared[2])
            result.update(
                quote_gap_ticks=plan.get("quote_gap_ticks"),
                stress_risk_usd=plan.get("stress_risk_usd"),
                opened=guard.ticket.runtime_id is not None,
                close_requested=guard.ticket.close_requested,
            )
    return result


async def run_once(desk: "LeanDesk") -> None:
    """Only the explicit startup option schedules this, during a stopped session."""
    desktop = desk.desktop
    desk.ticket_probe = {"result": "waiting_for_feed_and_chart", "no_submit": True}
    try:
        if not isinstance(desktop, TradingViewDesktop) or not desk.settings.prior_high_layout:
            desk.ticket_probe = {"result": "layout_unavailable", "no_submit": True}
            return
        deadline = time.monotonic() + 120
        while _idle(desk) and time.monotonic() < deadline:
            if desk.source is Source.NINJATRADER and desk.fresh():
                # The bridge can begin with a continuity reset after a restart.
                # Pin the feed generation before binding, never across initial warmup.
                epoch = desk.epoch
                try:
                    binding = await asyncio.to_thread(desktop.bind, desk.settings.contract)
                except DesktopBlocked:
                    binding = None
                if binding is not None and _chart(desk, binding) and _idle(desk, epoch):
                    desk.ticket_probe = {"result": "checking", "no_submit": True}
                    started = time.perf_counter()
                    timer = ticket_timing.TicketTiming(started)
                    result = await timer.to_thread(_preflight, desk, desktop, binding, epoch, started)
                    report = timer.finish(result["result"], "SELL", binding.quantity)
                    desk.ticket_probe = {**result, "no_submit": True, "timing": report}
                    return
            await asyncio.sleep(0.5)
        desk.ticket_probe = {"result": "cancelled_or_timeout", "no_submit": True}
    except Exception as exc:
        desk.ticket_probe = {"result": "unavailable", "reason": type(exc).__name__, "no_submit": True}
    finally:
        desk.ticket_probe_busy = False
        print("TradingView ticket preflight (no submit)", desk.ticket_probe, flush=True)
