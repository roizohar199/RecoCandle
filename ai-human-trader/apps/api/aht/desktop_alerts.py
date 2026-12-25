"""Deliver workstation alerts from the Windows process that monitors the bot."""

import asyncio
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from time import monotonic


_TOAST = r"""
$ErrorActionPreference = 'Stop'
$message = [Console]::In.ReadToEnd() | ConvertFrom-Json
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app)
$setting = [int]$notifier.Setting
if ($message.tag -and -not $message.title) {
    [Windows.UI.Notifications.ToastNotificationManager]::History.Remove($message.tag, 'AHT', $app)
}
elseif ($setting -eq 0 -and $message.title) {
    $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
        [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
    $lines = $xml.GetElementsByTagName('text')
    $lines.Item(0).AppendChild($xml.CreateTextNode($message.title)) > $null
    $lines.Item(1).AppendChild($xml.CreateTextNode($message.detail)) > $null
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $toast.Group = 'AHT'
    $toast.Tag = $message.tag
    $notifier.Show($toast)
}
[Console]::WriteLine($setting)
"""

_TEST = ("בדיקת התראות · AI Human Trader", "התראות הבוט נשלחות ישירות ל־Windows.", "test")
Alert = tuple[str, str, str]


def _windows_toast(alert: Alert | None) -> bool:
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    title, detail, tag = alert or ("", "", "")
    result = subprocess.run(
        [str(executable), "-NoProfile", "-NonInteractive", "-Command", _TOAST],
        input=json.dumps(dict(title=title, detail=detail, tag=tag)), text=True,
        capture_output=True, timeout=8, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return result.stdout.strip() == "0"


_FAULTS: dict[str, tuple[str, str, int]] = {
    "analysis_unavailable": ("ניתוח הבוט אינו זמין", "בדוק את החיבור ואת הזמינות של OpenAI.", 0),
    "budget_limit": ("מכסת הניתוח נוצלה", "כניסות חדשות דורשות יתרת קרדיט מאומתת.", 0),
    "budget_renewal": ("נדרש אימות יתרת קרדיט", "בדוק את יתרת הקרדיט במסוף הבוט.", 0),
    "desktop_blocked": ("TradingView חוסם את הבוט", "בדוק את הגרף וכפתורי הקנייה והמכירה.", 0),
    "desktop_waiting_for_ticket": ("חלונית הפקודה עדיין פתוחה", "בדוק את החלונית ב־TradingView.", 6),
    "desktop_waiting_for_orders_panel": ("טבלת הפקודות אינה זמינה", "פתח Orders ובחר All ב־TradingView.", 16),
    "ninja_account_changed": ("חיבור הביצוע של NinjaTrader השתנה", "בדוק את החשבון והכמות במסוף.", 3),
    "ninja_waiting_for_bridge": ("גשר הביצוע של NinjaTrader אינו זמין", "בדוק את החיבור של NinjaTrader.", 8),
    "quantity_conflict": ("הכמות השתנתה בזמן הכנת הפקודה", "בדוק את הטיוטה והכמות ב־TradingView.", 0),
    "risk_limit": ("הכניסה נחסמה בתקרת הסיכון", "בדוק את הכמות ואת פרטי החסימה במסוף.", 0),
    "adaptive_bracket": ("לא ניתן לאמת את הסטופ והיעד", "בדוק את כרטיס הפקודה והחשבון.", 0),
}


def fault(status: str, result: str | None, *, native: bool, closed: bool,
          quantity_conflict: bool) -> tuple[str, str, str, int] | None:
    if status == "ninja_protection_error" or result == "desktop_uncertain":
        return ("orders", "נדרש אימות פוזיציה ופקודות",
                "בדוק את החשבון, הכמות, הסטופ והיעד ב־Control Center של NinjaTrader."
                if native else "בדוק את הפוזיציה ואת הפקודות בטבלת Orders → All ב־TradingView.", 0)
    if status == "adaptive_protection" or result == "adaptive_protection":
        return None if closed else ("protection", "הבוט השהה כניסות לצורך אימות",
                                    "בדוק את הפוזיציה ואת פקודות הסטופ והיעד במסוף הביצוע.", 0)
    code = "quantity_conflict" if quantity_conflict else result if result == "desktop_blocked" else status
    if code in _FAULTS:
        return (code, *_FAULTS[code])
    return None


class DesktopAlerts:
    def __init__(self, disabled_marker: Path, transport: Callable[[Alert | None], bool] = _windows_toast) -> None:
        self.marker = disabled_marker
        self.transport = transport
        self.enabled = not disabled_marker.exists()
        self.status = "checking" if self.enabled else "off"
        self._operation = asyncio.Lock()
        self._next_probe = 0.0

    def state(self) -> dict[str, bool | str]:
        return {"enabled": self.enabled, "status": self.status}

    async def _deliver(self, alert: Alert | None) -> bool:
        if not self.enabled:
            return False
        try:
            allowed = await asyncio.to_thread(self.transport, alert)
        except (OSError, KeyError, subprocess.SubprocessError):
            self.status = "error"
            return False
        self.status = "active" if allowed else "blocked"
        return allowed

    async def configure(self, action: str) -> dict[str, bool | str]:
        async with self._operation:
            if action == "disable":
                await asyncio.to_thread(self.marker.touch)
                self.enabled, self.status = False, "off"
            elif action == "enable":
                await asyncio.to_thread(self.marker.unlink, missing_ok=True)
                self.enabled = True
                await self._deliver(None)
            elif action == "test":
                return {**self.state(), "sent": await self._deliver(_TEST), "status": self.status}
            return self.state()

    async def run(self, read_fault: Callable[[], tuple[str, str, str, int] | None],
                  orders_resolved: Callable[[], bool] = lambda: False) -> None:
        previous, sent, since = None, False, 0.0
        orders_cleared = False
        while True:
            current = read_fault() if self.enabled else None
            now = monotonic()
            if current != previous:
                since, sent, previous = now, False, current
            async with self._operation:
                if self.enabled and now >= self._next_probe:
                    await self._deliver(None)
                    self._next_probe = now + 60
                if current and not sent and self.status == "active" and now - since >= current[3]:
                    code, title, detail, _ = current
                    sent = await self._deliver(("AI Human Trader · " + title, detail, code[:16]))
                    if code == "orders" and sent:
                        orders_cleared = False
                if (self.enabled and not orders_cleared and (not current or current[0] != "orders")
                        and orders_resolved()):
                    orders_cleared = await self._deliver(("", "", "orders"))
            await asyncio.sleep(1)
