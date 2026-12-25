import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS

from scripts import watch_tradingview_alerts as watcher


def test_only_armed_legacy_desk():
    data = dict(instrument="NQ", expiry="2027-03", mode="desktop_continuous", desktop_enabled=True,
                status="budget_pacing")
    assert watcher.armed(data)
    for change in [dict(status="desktop_waiting_for_chart"), dict(mode="observe"), dict(mode="stopped"),
                   dict(alert_toasts={}), dict(instrument="SYMBOL"), dict(desktop_enabled=False)]:
        assert not watcher.armed({**data, **change})


def test_session_matches_layout_and_keeps_identity_only_for_same_window_and_contract():
    view = NS(page="/chart/AI/", handle=12)
    desktop = NS(auto=NS(UIAutomationInitializerInThread=nullcontext),
                 _foreground=lambda: (view.handle, object(), view.page),
                 _page=lambda url: url, _chart=lambda *_: None, _document=lambda *_: None)
    session = watcher.Session(desktop, "AI")
    session.binding = session.resolve("2027-03")
    assert session.binding.symbol == "NQH2027"
    assert session.resolve("2027-03") is session.binding
    assert session.resolve("2027-06") is not session.binding
    assert session.active() is None
    view.page = "/chart/original/"
    assert session.resolve("2027-03") is None


async def test_stops_on_handover_without_touching_chart_or_disk(monkeypatch):
    service = watcher.Session(None, "AI")
    monkeypatch.setattr(watcher, "read_state", lambda: {"alert_toasts": {}, "desktop_enabled": True, "instrument": "NQ"})
    monkeypatch.setattr(service, "publish", lambda: None)
    await asyncio.wait_for(service.run(), 1)
    assert service.service.status == "stopped"
    assert service.active() is None
    assert service.service.scans == 0


async def test_legacy_helper_pauses_on_disconnect_and_hands_over_to_integrated_worker(monkeypatch):
    state = dict(desktop_enabled=True, instrument="NQ", expiry="2027-03", mode="desktop_continuous")
    reads = iter([state, OSError(), state, {**state, "alert_toasts": {}}])
    session = watcher.Session(None, "AI")
    reports = []
    binding = object()

    def read_state():
        result = next(reads)
        if isinstance(result, OSError):
            raise result
        return result

    async def fake_worker(*_):
        await asyncio.Event().wait()

    async def no_delay(_):
        pass

    monkeypatch.setattr(watcher, "read_state", read_state)
    monkeypatch.setattr(session, "resolve", lambda expiry: binding if expiry == "2027-03" else None)
    monkeypatch.setattr(session.service, "run", fake_worker)
    monkeypatch.setattr(session, "publish", lambda: reports.append(session.active() is binding))
    monkeypatch.setattr(watcher.asyncio, "sleep", no_delay)
    await asyncio.wait_for(session.run(), 1)
    assert reports == [True, False, True, False]
    assert session.service.status == "stopped"
