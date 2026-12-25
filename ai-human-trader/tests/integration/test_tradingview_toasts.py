import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

from aht import tradingview_toasts as toasts
from aht.tradingview_desktop import ChartBinding, ChartNotForeground, TradingViewDesktop

types = NS(TextControl=1, EditControl=2, DocumentControl=3, WindowControl=4, ButtonControl=5,
           MenuControl=6, HyperlinkControl=7, DataGridControl=8)
chart = ChartBinding(12, "/chart/AI/", "NQH2027", "1", "preset")


def rect(left, top, right, bottom):
    return NS(left=left, top=top, right=right, bottom=bottom)


def node(name, kind, box):
    return NS(Name=name, ControlType=kind, BoundingRectangle=box, IsOffscreen=False, IsEnabled=True)


@pytest.fixture()
def setup(monkeypatch):
    service = toasts.AlertToasts()
    fake = TradingViewDesktop.__new__(TradingViewDesktop)
    window = NS(ClassName="Chrome_WidgetWin_1", ControlType=types.WindowControl)
    doc = NS(ControlType=types.DocumentControl)
    state = NS(now=0, foreground=12, valid=True, active=True, cards=[], calls=[], service=service, desktop=fake)
    monkeypatch.setattr(toasts, "time", NS(monotonic=lambda: state.now))
    fake.auto = NS(UIAutomationInitializerInThread=nullcontext, GetForegroundWindow=lambda: state.foreground,
                   ControlFromHandle=lambda _: window, ControlType=types)
    fake._document = lambda *_: doc
    fake._chart_matches = lambda b: state.valid and b == chart
    fake._chart = lambda *args: True

    def card(key):
        group = node("", 90, rect(10, 10, 410, 170))
        group.GetParentControl = lambda: doc
        header = node("Alert on", 1, rect(40, 15, 110, 37))
        edit = node("Edit alert", 7, rect(60, 130, 141, 150))
        edit.GetParentControl = lambda: group
        edit.GetRuntimeId = lambda: (100, key)
        close = node("Close", 5, rect(373, 16, 398, 41))
        close.GetInvokePattern = lambda: NS(Invoke=lambda waitTime: state.calls.append((key, state.now)) is None)
        group.items = [header, node("NQ1!", 1, rect(112, 15, 180, 37)), edit, close,
                       node("08:53:00", 1, rect(280, 130, 390, 150))]
        group.edit, group.close, group.header = edit, close, header
        state.cards.append(group)
        return group

    fake._typed = lambda root, *_: root.items

    def named(root, name):
        nodes = root.items if hasattr(root, "items") else [el for group in state.cards for el in group.items]
        return [control for control in nodes if control.Name == name]

    fake._named = named
    state.add = card
    state.first = card(1)

    def poll(stamp):
        state.now = stamp
        service.scan(fake, chart, lambda: state.active)

    state.poll = poll
    return state


def test_cards_have_separate_deadlines_and_disappearance_is_confirmed(setup):
    s = setup
    s.poll(0.35)
    s.add(2)
    s.poll(0.7)
    s.poll(1.4)
    assert not s.calls
    s.poll(1.75)
    assert s.calls == [(1, 1.75)] and s.service.dismissed == 0
    s.cards.pop(0)
    s.poll(2.1)
    assert s.calls == [(1, 1.75), (2, 2.1)] and s.service.dismissed == 1
    s.cards.clear()
    s.poll(2.45)
    assert s.service.dismissed == 2


def test_nested_edit_link_text_is_one_card(setup):
    child = node("Edit alert", 1, setup.first.edit.BoundingRectangle)
    child.GetParentControl = lambda: setup.first.edit
    setup.first.items.append(child)
    setup.poll(0)
    setup.poll(1.5)
    assert setup.calls == [(1, 1.5)]


def test_collapsed_stack_rechecks_each_revealed_card_without_restarting_timer(setup):
    s = setup
    s.poll(.35)
    s.poll(1.75)
    for i in range(2, 5):
        s.cards.clear()
        s.add(i)
        s.poll(1.75 + (i - 1) * .20)
    s.cards.clear()
    s.poll(2.55)
    assert [key for key, _ in s.calls] == [1, 2, 3, 4]
    assert s.service.dismissed == 4
    assert s.service.last_elapsed_ms == 200
    s.add(5)
    s.poll(5)
    assert len(s.calls) == 4


def test_content_inside_card_closes_only_its_header_button(setup):
    s = setup
    c = s.first
    content = node("", 90, rect(10, 10, 410, 170))
    content.items = [item for item in c.items if item is not c.close]
    content.GetParentControl = lambda: c
    c.edit.GetParentControl = lambda: content
    s.poll(0)
    s.poll(1.5)
    assert s.calls == [(1, 1.5)]


@pytest.mark.parametrize("risk", ["close_all", "show_more", "another_alert", "outside_header"])
def test_no_stack_wide_close(setup, risk):
    s = setup
    c = s.first
    if risk == "close_all":
        c.close.Name = "Close all"
    if risk == "show_more":
        c.items.append(node("Show more 3", 1, rect(80, 0, 99, 13)))
    if risk == "another_alert":
        c.items.append(c.header)
    if risk == "outside_header":
        c.close.BoundingRectangle = rect(380, 10, 396, 14)
    s.poll(0)
    s.poll(1.5)
    assert not s.calls


@pytest.mark.parametrize("case", ["disabled", "hidden", "missing_clock", "order", "dialog", "edit", "two_close",
                                  "wrong_corner", "other_tab", "other_window", "expired", "missing_pattern",
                                  "trade_close", "anonymous", "no_chart", "manual_close"])
def test_no_unsafe_fallback(setup, case):
    s = setup
    s.poll(0)
    c = s.first
    if case == "disabled":
        c.close.IsEnabled = False
    if case == "hidden":
        c.close.IsOffscreen = True
    if case == "missing_clock":
        c.items[-1].Name = "Not a time"
    if case == "order":
        c.header.Name = "Order filled"
    if case == "dialog":
        c.items.append(node("Message", 2, rect(1, 2, 3, 4)))
    if case == "edit":
        c.edit.Name = "Delete alert"
    if case == "two_close":
        c.items.append(c.close)
    if case == "wrong_corner":
        c.close.BoundingRectangle = rect(100, 70, 120, 90)
    if case == "other_tab":
        s.valid = False
    if case == "other_window":
        s.foreground = 7
    if case == "expired":
        s.desktop._chart = lambda *_: setattr(s, "active", False)
    if case == "missing_pattern":
        c.close.GetInvokePattern = lambda: None
    if case == "trade_close":
        c.close.Name = "Close position"
    if case == "anonymous":
        c.close.Name = ""
    if case == "no_chart":
        def missing(*args):
            raise ChartNotForeground
        s.desktop._chart = missing
        with pytest.raises(ChartNotForeground):
            s.poll(2)
        assert not s.calls
        return
    if case == "manual_close":
        s.cards.clear()
    s.poll(2)
    assert not s.calls


async def test_isolated_worker_only_scans_configured_bound_page_and_recovers(monkeypatch):
    service = toasts.AlertToasts()
    active = [ChartBinding(12, "/chart/other/", "NQH2027", "1", "preset")]
    observed = []
    finished = asyncio.Event()

    def scan(desktop, binding, current):
        assert current()
        observed.append(binding)
        if len(observed) == 1:
            raise RuntimeError("stale element")
        active.clear()
        assert not current()

    async def step(seconds):
        if not observed:
            active[:] = [chart]
        if len(observed) == 2:
            finished.set()
            raise asyncio.CancelledError

    monkeypatch.setattr(service, "scan", scan)
    monkeypatch.setattr(toasts, "asyncio", NS(sleep=step, to_thread=asyncio.to_thread))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(service.run(object(), "AI", lambda: active[0] if active else None), 2)
    assert finished.is_set() and observed == [chart, chart]


async def test_lifespan_watches_even_while_model_is_busy_and_stops_on_disarm(setup, monkeypatch):
    from aht.contracts import paper_contract
    from aht.lean import LeanDesk, LeanSettings, create_app

    s = setup
    settings = LeanSettings("a" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, prior_high_layout="AI")
    desk = LeanDesk(settings, desktop=s.desktop)
    desk._change_mode("desktop_continuous")
    desk.binding = chart
    waiting = asyncio.Event()

    async def busy():
        waiting.set()
        await asyncio.Event().wait()

    desk.loop = busy
    monkeypatch.setattr(toasts, "POLL_SECONDS", 0.01)
    app = create_app(settings, desk)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(waiting.wait(), 1)
        async with asyncio.timeout(1):
            while not desk.alert_toasts.first_seen:
                await asyncio.sleep(.005)
            s.now = 1.6
            while not s.calls:
                await asyncio.sleep(.005)
            s.cards.clear()
            while not desk.alert_toasts.dismissed:
                await asyncio.sleep(.005)
            assert desk.state()["alert_toasts"] == {"dismissed": 1, "status": "watching"}
            assert desk.mode == "desktop_continuous"
            desk.set_mode("stopped")
            while desk.alert_toasts.status != "idle":
                await asyncio.sleep(.005)
    assert len(s.calls) == 1
