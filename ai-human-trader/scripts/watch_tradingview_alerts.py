"""Run only the toast worker for an already-running, pre-upgrade local desk.

Exits on desk shutdown or handover to the built-in worker. The only HTTP
operation is reading the local desk state. Does not start or arm a desk.
"""
import asyncio
import json
import os
import re
import time
from contextlib import suppress
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aht.contracts import paper_contract
from aht.tradingview_desktop import ChartBinding, DesktopBlocked, TradingViewDesktop, dated_symbol
from aht.tradingview_toasts import AlertToasts

PROJECT = Path(__file__).resolve().parents[1]
STATUS = PROJECT / "var" / "tradingview-alerts-session.json"


def read_state() -> dict[str, Any]:
    conn = HTTPConnection("127.0.0.1", 8765, timeout=1.25)
    try:
        conn.request("GET", "/api/lean/state")
        response = conn.getresponse()
        if response.status != 200:
            raise OSError("Desk unavailable")
        data = json.loads(response.read(2_000_000))
        if not isinstance(data, dict):
            raise ValueError("Unexpected desk state")
        return data
    finally:
        conn.close()


def compatible(data: dict[str, Any]) -> bool:
    return "alert_toasts" not in data and data.get("desktop_enabled") is True and data.get("instrument") == "NQ"


def armed(data: dict[str, Any]) -> bool:
    return (compatible(data) and data.get("mode") in ("desktop", "desktop_continuous")
            and data.get("status") not in ("desktop_waiting_for_chart", "desktop_arming", "desktop_uncertain",
                                           "adaptive_protection", "stopped")
            and isinstance(data.get("expiry"), str))


def configured_layout() -> str:
    with (PROJECT / ".env").open(encoding="utf-8-sig") as src:
        for line in src:
            if line.startswith("AHT_PRIOR_HIGH_LAYOUT="):
                value = line.partition("=")[2].strip().strip("\"'")
                if re.fullmatch("[A-Za-z0-9_-]+", value):
                    return value
    raise ValueError("A designated AI chart layout is required")


class Session:
    def __init__(self, desktop: TradingViewDesktop, layout: str) -> None:
        self.desktop = desktop
        self.layout = layout
        self.service = AlertToasts()
        self.binding: ChartBinding | None = None
        self.valid_until = 0.0

    def active(self) -> ChartBinding | None:
        return self.binding if time.monotonic() < self.valid_until else None

    def resolve(self, expiry: str) -> ChartBinding | None:
        symbol = dated_symbol(paper_contract("NQ", expiry))
        with self.desktop.auto.UIAutomationInitializerInThread():
            hwnd, window, address = self.desktop._foreground()
            page = self.desktop._page(address)
            if urlsplit(page).path.rstrip("/") != "/chart/" + self.layout:
                return None
            if self.binding and (self.binding.window, self.binding.page, self.binding.symbol) == (hwnd, page, symbol):
                return self.binding
            self.desktop._chart(self.desktop._document(window, page), symbol)
            # No order preset or quantity is read or used by this worker.
            return ChartBinding(hwnd, page, symbol, "", "")

    def publish(self) -> None:
        service = self.service
        value = dict(pid=os.getpid(), updated_at=datetime.now(UTC).isoformat(), status=service.status,
                     bound=self.active() is not None, scans=service.scans, visible=len(service.first_seen),
                     dismissed=service.dismissed, elapsed_ms=service.last_elapsed_ms)
        temporary = STATUS.with_suffix(".tmp")
        with suppress(OSError):
            temporary.write_text(json.dumps(value), encoding="utf-8")
            temporary.replace(STATUS)

    async def run(self) -> None:
        worker = asyncio.create_task(self.service.run(self.desktop, self.layout, self.active))
        failures = 0
        last = None
        report_at = 0.0
        try:
            while not worker.done():
                try:
                    state = await asyncio.to_thread(read_state)
                except (OSError, HTTPException, ValueError):
                    self.binding = None
                    failures += 1
                    if failures >= 3:
                        print("Bot no longer available. Closing helper.")
                        return
                else:
                    failures = 0
                    if not compatible(state):
                        print("The bot has its own alert worker or is not a compatible session. Closing helper.")
                        return
                    try:
                        self.binding = await asyncio.to_thread(self.resolve, state["expiry"]) if armed(state) else None
                    except DesktopBlocked:
                        self.binding = None
                    except Exception:
                        # The browser can replace a UIA tree during navigation.
                        self.binding = None
                    self.valid_until = time.monotonic() + 1.5
                signature = (self.service.status, self.service.dismissed, self.active() is not None)
                if signature != last or time.monotonic() >= report_at:
                    if signature != last:
                        status = self.service.status if self.active() else "waiting for the armed AI BOT chart"
                        print(f"Alert popups: {status} | Dismissed: {self.service.dismissed}")
                    self.publish()
                    report_at = time.monotonic() + 10
                    last = signature
                await asyncio.sleep(0.6)
        finally:
            self.binding = None
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            self.service.clear("stopped")
            self.publish()


def main() -> None:
    import msvcrt

    # A process lock is released by Windows even on an unclean shutdown.
    with STATUS.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("Alert helper is already running.")
            return
        try:
            asyncio.run(Session(TradingViewDesktop(), configured_layout()).run())
        except KeyboardInterrupt:
            print("Alert helper stopped.")


if __name__ == "__main__":
    main()
