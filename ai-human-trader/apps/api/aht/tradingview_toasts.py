"""Dismiss only TradingView market-alert cards on the bound chart.

Use a separate scan from the model and order loops. No physical clicks, keyboard
shortcuts, alert edits, or persistent references to browser controls.
"""
import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .tradingview_desktop import ChartBinding, ChartNotForeground, TradingViewDesktop, visible

POLL_SECONDS = 0.35
STACK_POLL_SECONDS = 0.10
REVEAL_SECONDS = 1.20
# Leave margin within three seconds for polling, UI Automation and the fade-out.
DISPLAY_SECONDS = 1.25
EDIT = "Edit alert"
CLOSE = frozenset({"Close", "Dismiss", "Close notification", "Dismiss notification",
                   "Close alert notification", "Close toast", "Dismiss toast"})
HEADER = re.compile(r"Alert on(?:\s+[^\r\n]+)?", re.IGNORECASE)
CLOCK = re.compile(r"\d\d?:\d\d:\d\d(?:\s?[AP]M)?", re.IGNORECASE)
LOG = logging.getLogger(__name__)
Token = tuple[int, ...]


def _edit_links(desktop: TradingViewDesktop, root: Any) -> list[Any]:
    # Chrome can expose both a link and its child text with the same name.
    links = []
    for item in desktop._named(root, EDIT):
        if not visible(item):
            continue
        if item.ControlType == desktop.auto.ControlType.TextControl:
            parent = item.GetParentControl()
            if parent is not None and parent.Name.strip() == EDIT:
                continue
        links.append(item)
    return links


def _close_for(desktop: TradingViewDesktop, edit: Any) -> Any | None:
    """Require a single card with its own header, clock, edit action and close."""
    types = desktop.auto.ControlType
    if not visible(edit) or edit.Name.strip() != EDIT:
        return None
    parent = edit
    for _ in range(7):
        parent = parent.GetParentControl()
        if parent is None or parent.ControlType in (types.DocumentControl, types.WindowControl):
            return None
        rect = parent.BoundingRectangle
        height, width = rect.bottom - rect.top, rect.right - rect.left
        if width > 1050 or height > 800:
            return None
        if width < 150 or height < 52 or not visible(parent):
            continue
        items = desktop._typed(parent, types.TextControl, types.ButtonControl, types.HyperlinkControl,
                               types.EditControl, types.MenuControl, types.DataGridControl)
        if len(items) > 45 or any(node.ControlType in (types.EditControl, types.MenuControl, types.DataGridControl)
                                  for node in items):
            return None
        if any(node.Name.strip().casefold().startswith("show more") for node in items):
            return None
        texts = [node for node in items if node.ControlType == types.TextControl and visible(node)]
        titles = [node for node in texts if HEADER.fullmatch(node.Name.strip())]
        clocks = [node for node in texts if CLOCK.fullmatch(node.Name.strip())]
        if not titles or not clocks:
            continue
        if len(titles) != 1 or len(clocks) != 1 or len(_edit_links(desktop, parent)) != 1:
            return None
        actions = [node for node in items if node.ControlType in (types.ButtonControl, types.HyperlinkControl)
                   and node.Name.strip() != EDIT]
        if not actions:
            # The inner text container can be a sibling of the card's close button.
            continue
        if len(actions) != 1:
            return None
        close = actions[0]
        if (close.ControlType != types.ButtonControl or close.Name.strip() not in CLOSE
                or not visible(close) or not close.IsEnabled):
            return None
        # The control must belong to this compact notification, above its Edit link.
        button = close.BoundingRectangle
        heading = titles[0].BoundingRectangle
        if (button.left >= rect.left + width * 0.65 and button.right <= rect.right + 2
                and button.top < heading.bottom and button.bottom > heading.top
                and button.top >= rect.top - 2 and button.bottom <= edit.BoundingRectangle.top):
            return close
        return None
    return None


@dataclass
class AlertToasts:
    first_seen: dict[Token, float] = field(default_factory=dict)
    invoked: dict[Token, float] = field(default_factory=dict)
    dismissed: int = 0
    status: str = "idle"
    reveal_until: float = 0.0
    last_elapsed_ms: int | None = None
    scans: int = 0

    def clear(self, status: str) -> None:
        self.first_seen.clear()
        self.invoked.clear()
        self.reveal_until = 0.0
        self.status = status

    def scan(self, desktop: TradingViewDesktop, binding: ChartBinding, current: Callable[[], bool]) -> None:
        with desktop.auto.UIAutomationInitializerInThread():
            if not current() or desktop.auto.GetForegroundWindow() != binding.window:
                self.clear("idle")
                return
            window = desktop.auto.ControlFromHandle(binding.window)
            if window is None or window.ClassName != "Chrome_WidgetWin_1":
                self.clear("idle")
                return
            self.scans += 1
            # Cheap path on most polls. Limit the expensive chart checks to a candidate or a pending dismissal.
            if not desktop._named(window, EDIT) and not self.first_seen:
                self.status = "watching"
                return
            if not desktop._chart_matches(binding):
                self.clear("idle")
                return
            doc = desktop._document(window, binding.page)
            edits = _edit_links(desktop, doc)
            candidates = {tuple(edit.GetRuntimeId()): edit for edit in edits}
            if len(candidates) != len(edits) or any(not key for key in candidates):
                self.clear("ambiguous")
                return
            now = time.monotonic()
            removed = self.invoked.keys() - candidates.keys()
            if removed:
                self.dismissed += len(removed)
                self.last_elapsed_ms = round(1000 * max(now - self.first_seen[key] for key in removed))
                # A collapsed stack may only expose its top card. Do not restart the
                # full display timer for each card revealed by a verified dismissal.
                self.reveal_until = max(self.invoked[key] for key in removed) + REVEAL_SECONDS
            self.invoked = {key: stamp for key, stamp in self.invoked.items() if key in candidates}
            self.first_seen = {key: self.first_seen.get(key, now) for key in candidates}
            self.status = "watching" if not edits else "visible"
            for key, edit in candidates.items():
                if now >= self.reveal_until and now - self.first_seen[key] < DISPLAY_SECONDS:
                    continue
                if key in self.invoked and now - self.invoked[key] < 1:
                    continue
                close = _close_for(desktop, edit)
                if close is None:
                    self.status = "unverified"
                    continue
                desktop._chart(doc, binding.symbol)
                invoke = close.GetInvokePattern()
                if (invoke is None or close.Name.strip() not in CLOSE or not visible(close) or not close.IsEnabled
                        or not desktop._chart_matches(binding) or not current()):
                    self.status = "unverified"
                    return
                if invoke.Invoke(waitTime=0):
                    self.invoked[key] = time.monotonic()
                    self.status = "closing"
                    # All controls from this scan may have moved or been detached.
                    return
                else:
                    self.status = "unverified"

    async def run(self, desktop: TradingViewDesktop, layout: str,
                  active: Callable[[], ChartBinding | None]) -> None:
        previous = None
        last_log = float("-inf")
        while True:
            started = time.monotonic()
            binding = active()
            if binding is not previous:
                self.clear("idle")
                previous = binding
            if binding is not None and (not layout or urlsplit(binding.page).path.rstrip("/") == "/chart/" + layout):
                def still_bound(captured: ChartBinding = binding) -> bool:
                    return active() is captured

                try:
                    await asyncio.to_thread(self.scan, desktop, binding, still_bound)
                except ChartNotForeground:
                    self.clear("idle")
                except Exception:
                    # A stale UIA element must never stop the quote/model or order loop.
                    self.status = "unavailable"
                    if time.monotonic() - last_log > 60:
                        LOG.warning("TradingView alert card unavailable. Will rescan.")
                        last_log = time.monotonic()
            now = time.monotonic()
            interval = STACK_POLL_SECONDS if self.first_seen or now < self.reveal_until else POLL_SECONDS
            await asyncio.sleep(max(0.04, started + interval - now))
