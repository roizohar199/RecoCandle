import asyncio

import pytest

from aht.desktop_alerts import DesktopAlerts, fault


async def test_windows_preferences_and_test_delivery(tmp_path):
    delivered = []

    def transport(alert):
        delivered.append(alert)
        return True

    marker = tmp_path / "desktop-alerts.disabled"
    alerts = DesktopAlerts(marker, transport)
    assert await alerts.configure("enable") == {"enabled": True, "status": "active"}
    assert (await alerts.configure("test"))["sent"]
    assert delivered[-1][2] == "test"
    assert await alerts.configure("disable") == {"enabled": False, "status": "off"}
    reloaded = DesktopAlerts(marker, transport)
    assert not (await reloaded.configure("test"))["sent"]
    assert len(delivered) == 2


async def test_blocked_windows_notifications_are_not_shown_as_active(tmp_path):
    alerts = DesktopAlerts(tmp_path / "disabled", lambda _: False)
    assert await alerts.configure("enable") == {"enabled": True, "status": "blocked"}
    assert await alerts.configure("test") == {"enabled": True, "status": "blocked", "sent": False}


def test_faults_exclude_normal_waits_and_already_verified_closures():
    def read(status, result=None, *, closed=False):
        return fault(status, result, native=True, closed=closed, quantity_conflict=False)

    assert read("waiting_for_quotes") is None
    assert read("desktop_waiting_for_flat") is None
    assert read("adaptive_protection", "adaptive_protection", closed=True) is None
    assert read("adaptive_protection")[0] == "protection"
    assert read("ninja_protection_error")[0] == "orders"
    assert read("desktop_waiting_for_ticket")[-1] == 6


async def test_orders_toast_is_removed_only_after_verified_recovery(monkeypatch, tmp_path):
    sent = []
    alerts = DesktopAlerts(tmp_path / "disabled", lambda message: sent.append(message) or True)
    step = 0
    warning = fault("ninja_protection_error", None, native=True, closed=False, quantity_conflict=False)

    async def next_tick(_delay):
        nonlocal step
        step += 1
        if step == 2:
            assert [x for x in sent if x and not x[0]] == []
        if step == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr("aht.desktop_alerts.asyncio.sleep", next_tick)
    with pytest.raises(asyncio.CancelledError):
        await alerts.run(lambda: warning if step == 0 else None, lambda: step >= 2)
    assert sent[1] and sent[1][2] == "orders" and sent[1][0]
    assert sent[2:] == [("", "", "orders")]
