from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from aht.tradingview_desktop import (
    EMPTY_ORDERS_MESSAGE,
    ChartBinding,
    ChartNotForeground,
    DesktopBlocked,
    OrderPanel,
    OrderPanelUnavailable,
    OrderRow,
    TradingViewDesktop,
    chart_page,
)


@pytest.mark.parametrize("address", ["https://tradingview.com.example.com/chart/", "http://tradingview.com/chart/",
                                     "https://www.tradingview.com/ideas/"])
def test_only_the_tradingview_chart_can_be_bound(address):
    assert chart_page("www.tradingview.com/chart/demo/") == "/chart/demo/"
    with pytest.raises(DesktopBlocked):
        chart_page(address)


def test_chart_binds_with_account_panel_closed():
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    window = SimpleNamespace(ClassName="Chrome_WidgetWin_1")
    address = SimpleNamespace(ControlType=1, IsOffscreen=False,
                              BoundingRectangle=SimpleNamespace(left=0, right=100, top=0, bottom=10),
                              GetValuePattern=lambda: SimpleNamespace(Value="https://www.tradingview.com/chart/test/"))
    desktop.auto = SimpleNamespace(GetForegroundWindow=lambda: 2, ControlFromHandle=lambda handle: window,
                                   ControlType=SimpleNamespace(EditControl=1))

    def named(root, *names):
        assert root is window and names == ("Address and search bar", "Address bar")
        return [address]

    chart = object()
    orders = {"BUY": object(), "SELL": object()}
    desktop._named = named
    desktop._document = lambda root, page: root
    desktop._chart = lambda root, symbol: chart
    desktop._buttons = lambda root: (orders, "1", "Market bracket")
    assert desktop._read("MNQZ2026") == (ChartBinding(2, "/chart/test/", "MNQZ2026", "1", "Market bracket"), orders)


def test_native_click_requires_matching_chart_and_frontmost_button():
    binding = ChartBinding(2, "/chart/demo/", "MNQZ2026", "1", "Market bracket")
    target = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=0, right=100, top=0, bottom=40), IsEnabled=True)
    click_log = []
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    desktop.auto = SimpleNamespace(UIAutomationInitializerInThread=nullcontext,
                                   ControlFromPoint=lambda x, y: target, ControlsAreSame=lambda a, b: a is b,
                                   GetForegroundWindow=lambda: 2,
                                   Click=lambda x, y, waitTime: click_log.append((x, y)))
    desktop._read = lambda symbol: (replace(binding, page="/chart/other/"), {"BUY": target})
    with pytest.raises(ChartNotForeground, match="chart"):
        desktop._bound_buttons(binding)
    desktop._read = lambda symbol: (binding, {"BUY": target})
    desktop._chart_matches = lambda b: True
    desktop.auto.ControlFromPoint = lambda x, y: None
    with pytest.raises(DesktopBlocked, match="covered"):
        desktop._dispatch(binding, target, lambda: True)
    desktop.auto.ControlFromPoint = lambda x, y: target
    assert not desktop._dispatch(binding, target, lambda: False)
    assert not click_log
    assert desktop._dispatch(binding, target, lambda: True)
    assert click_log == [(50, 20)]


def empty_grid(rect):
    def node(kind, name, children):
        return SimpleNamespace(Name=name, ControlType=kind, AutomationId="", IsOffscreen=False,
                               BoundingRectangle=rect, GetChildren=lambda: children)
    cell = node(6, EMPTY_ORDERS_MESSAGE, [])
    row = node(6, EMPTY_ORDERS_MESSAGE, [cell])
    return node(3, "", [row])


@pytest.mark.parametrize("name,selected,empty,allowed", [
    ("Orders", True, True, True),
    ("Orders All 0", True, True, True),
    ("Orders All 1", True, True, False),
    ("Orders", False, True, False),
    ("Orders", True, False, False),
    ("Orders Working", True, True, False),
])
def test_unfiltered_empty_orders_panel(name, selected, empty, allowed):
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    rect = SimpleNamespace(left=0, right=100, top=0, bottom=20)
    tabs = [
        SimpleNamespace(Name="Positions", AutomationId="positions", IsOffscreen=False, BoundingRectangle=rect),
        SimpleNamespace(Name=name, AutomationId="orders", IsOffscreen=False, BoundingRectangle=rect,
                        GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=selected)),
    ]
    desktop.auto = SimpleNamespace(PropertyId=SimpleNamespace(AutomationIdProperty=1),
                                   ControlType=SimpleNamespace(TableControl=2, DataGridControl=3, MenuControl=4,
                                                               DataItemControl=6))
    desktop._find = lambda *args: tabs
    grid = empty_grid(rect)
    desktop._typed = lambda _, *kinds: [grid] if empty and 3 in kinds else []
    desktop._named = lambda *args: []
    if allowed:
        panel = desktop._order_panel(object())
        assert panel.flat and panel.empty_placeholder and panel.can_prepare_ticket
        assert not panel.protection_columns
    else:
        with pytest.raises(OrderPanelUnavailable):
            desktop._order_panel(object())


def test_chart_reads_only_the_document_matching_the_foreground_address():
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    desktop.auto = SimpleNamespace(ControlType=SimpleNamespace(DocumentControl=1))
    rect = SimpleNamespace(left=0, right=200, top=0, bottom=200)

    def document(page):
        return SimpleNamespace(AutomationId="RootWebArea", IsOffscreen=False, BoundingRectangle=rect,
                               GetValuePattern=lambda: SimpleNamespace(Value=f"https://www.tradingview.com{page}"))

    source, copy = document("/chart/original/"), document("/chart/copy/")
    desktop._typed = lambda *args: [source, copy]
    assert desktop._document(object(), "/chart/copy/") is copy


@pytest.fixture
def order_filter():
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    binding = ChartBinding(2, "/chart/demo/", "NQZ2026", "1", "Market")
    document = object()
    types = SimpleNamespace(TableControl=2, DataGridControl=3, MenuControl=4, RadioButtonControl=5,
                            DataItemControl=6)
    state = SimpleNamespace(selected=False, menu_open=False, foreground=True, covered=False, clicks=[])

    def control(name, automation_id, rect):
        return SimpleNamespace(Name=name, AutomationId=automation_id, IsEnabled=True, IsOffscreen=False,
                               BoundingRectangle=SimpleNamespace(**dict(zip(("left", "top", "right", "bottom"), rect))))

    positions = control("Positions", "positions", (0, 800, 95, 828))
    orders = control("Orders Filled 2", "orders", (100, 800, 240, 828))
    orders.GetSelectionItemPattern = lambda: SimpleNamespace(IsSelected=state.selected)
    state.orders = orders
    state.items = [control(name, "", (162, 590 + i * 30, 275, 620 + i * 30)) for i, name in enumerate(
        ("All 2", "Working", "Inactive", "Filled 2", "Cancelled", "Rejected")
    )]
    for item in state.items:
        item.ControlType = types.RadioButtonControl
    state.all_item = state.items[0]
    menu = control("", "", (162, 590, 275, 770))
    menu.GetChildren = lambda: state.items

    def hit(x, y):
        if state.covered:
            return None
        return orders if y >= 800 else state.all_item

    def click(x, y, waitTime):
        state.clicks.append((x, y))
        if y < 800:
            state.menu_open = False
            orders.Name = "Orders"
        elif x > 200:
            state.menu_open = True
        else:
            state.selected = True

    desktop.auto = SimpleNamespace(UIAutomationInitializerInThread=nullcontext, ControlType=types,
                                   PropertyId=SimpleNamespace(AutomationIdProperty=1),
                                   ControlsAreSame=lambda a, b: a is b, ControlFromPoint=hit, Click=click)
    desktop._foreground = lambda: (2, document, binding.page)
    desktop._page = lambda address: address
    desktop._document = lambda window, page: document
    desktop._chart = lambda window, symbol: document
    desktop._chart_matches = lambda bound: state.foreground
    desktop._find = lambda *args: [positions, orders]
    state.grids = [empty_grid(SimpleNamespace(left=0, right=800, top=830, bottom=960))]
    desktop._typed = lambda _, *kinds: (state.grids if types.DataGridControl in kinds else
                                         [menu] if state.menu_open and types.MenuControl in kinds else [])
    desktop._named = lambda *args: []
    state.positions = positions
    return desktop, binding, state


@pytest.mark.parametrize("problem", [
    "loading", "no_table", "decoy", "hidden_row", "hidden_cell", "extra_cell", "extra_row",
    "conflicting_row", "extra_table", "pager", "position", "missing_columns",
])
def test_only_the_exact_empty_orders_grid_can_prepare_a_first_order(order_filter, problem):
    desktop, binding, state = order_filter
    state.selected = True
    state.orders.Name = "Orders"
    grid = state.grids[0]
    row = grid.GetChildren()[0]
    cell = row.GetChildren()[0]
    if problem == "loading":
        row.Name = cell.Name = "Loading..."
    elif problem == "no_table":
        state.grids.clear()
    elif problem == "decoy":
        grid.GetChildren().clear()
        desktop._named = lambda _, name: [cell] if name == EMPTY_ORDERS_MESSAGE else []
    elif problem == "hidden_row":
        row.IsOffscreen = True
    elif problem == "hidden_cell":
        cell.IsOffscreen = True
    elif problem == "extra_cell":
        row.GetChildren().append(cell)
    elif problem == "extra_row":
        grid.GetChildren().append(row)
    elif problem == "conflicting_row":
        cell.Name = "Working"
    elif problem == "extra_table":
        state.grids.append(grid)
    elif problem == "pager":
        desktop._named = lambda _, name: [grid] if "Pagination" in name else []
    elif problem == "position":
        state.positions.Name = "Positions 1"
    elif problem == "missing_columns":
        row.Name = "Headers"
        row.GetChildren = lambda: [SimpleNamespace(AutomationId=key) for key in
                                   ("symbol", "side", "type", "qty", "status", "id")]
    if problem in {"position", "missing_columns"}:
        panel = desktop.order_panel(binding)
        assert not panel.can_prepare_ticket and not panel.empty_placeholder
    else:
        with pytest.raises(OrderPanelUnavailable):
            desktop.order_panel(binding)
    assert not state.clicks


def test_order_view_restores_tab_then_filter_and_waits_to_read_again(order_filter):
    desktop, binding, state = order_filter
    for expected_clicks in range(1, 4):
        with pytest.raises(OrderPanelUnavailable):
            desktop.order_panel(binding, lambda: True)
        assert len(state.clicks) == expected_clicks
    assert state.clicks == [(128, 814), (226, 814), (218, 605)]
    assert desktop.order_panel(binding, lambda: True).flat
    assert len(state.clicks) == 3


def test_open_order_menu_is_dismissed_even_when_all_is_already_selected(order_filter):
    desktop, binding, state = order_filter
    state.selected = state.menu_open = True
    state.orders.Name = "Orders All"
    desktop._read = lambda symbol: (binding, {"BUY": object()})
    with pytest.raises(OrderPanelUnavailable, match="Close the Orders filter"):
        desktop.click_when_flat(binding, "BUY", lambda: True)
    assert not state.clicks
    with pytest.raises(OrderPanelUnavailable):
        desktop.order_panel(binding, lambda: True)
    assert state.clicks == [(218, 605)]
    assert desktop.order_panel(binding, lambda: True).flat


def test_paginated_order_panel_checks_working_orders_on_later_pages():
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    binding = ChartBinding(2, "/chart/demo/", "NQZ2026", "1", "Market")
    filled = OrderRow(binding.symbol, "Buy", "Market", "1", "Filled", "first")
    working = OrderRow(binding.symbol, "Sell", "Stop Loss", "1", "Working", "second")
    pages = {1: OrderPanel(0, (filled,)), 2: OrderPanel(0, (working,))}
    selected = 1
    navigation = []

    def move(page, waitTime):
        nonlocal selected
        assert waitTime == 0
        selected = page
        navigation.append(page)
        return True

    def controls(document, name):
        assert name == 'Pagination of "Orders" table'
        return [SimpleNamespace(GetChildren=lambda: [
            SimpleNamespace(Name=f"Go to page #{number} of table", IsEnabled=selected != number,
                            GetInvokePattern=lambda number=number: SimpleNamespace(
                                Invoke=lambda waitTime: move(number, waitTime)))
            for number in pages
        ])]

    desktop._named = controls
    desktop._order_page = lambda document: (pages[selected], len(pages))
    desktop._chart_matches = lambda chart: chart == binding

    panel = desktop._complete_order_panel(object(), binding, lambda: True)

    assert panel.orders == (filled, working) and not panel.flat
    assert navigation == [2, 1] and selected == 1


@pytest.mark.parametrize("numbers", [(1, 2, 2), (0, 1, 2)])
def test_reject_ambiguous_order_page_links(numbers):
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    links = [SimpleNamespace(Name=f"Go to page #{n} of table", IsEnabled=n != 1) for n in numbers]
    desktop._named = lambda *args: [SimpleNamespace(GetChildren=lambda: links)]
    with pytest.raises(OrderPanelUnavailable):
        desktop._order_pager(object())


@pytest.fixture
def order_pages(monkeypatch):
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    binding = ChartBinding(2, "/chart/demo/", "NQZ2026", "1", "Market")
    pages = {i: OrderPanel(0, (OrderRow(binding.symbol, "Buy", "Market", "1", "Filled", str(i)),))
             for i in (1, 2, 3)}
    state = SimpleNamespace(now=0., moves=[], sleeps=[], selected=1, current=True, focus=True, accepted=True)

    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds

    def move(number, waitTime):
        assert waitTime == 0
        state.moves.append(number)
        if state.accepted:
            state.selected = number
        return state.accepted

    def pager(document):
        return state.selected, {
            i: SimpleNamespace(GetInvokePattern=lambda i=i: SimpleNamespace(Invoke=lambda waitTime: move(i, waitTime)))
            for i in pages
        }

    monkeypatch.setattr("aht.tradingview_desktop.time", SimpleNamespace(monotonic=lambda: state.now, sleep=sleep))
    desktop._order_pager = pager
    desktop._order_page = lambda document: (pages[state.selected], len(pages))
    desktop._chart_matches = lambda chart: chart == binding and state.focus
    state.read = lambda: desktop._complete_order_panel(object(), binding, lambda: state.current)
    return desktop, pages, state


@pytest.mark.parametrize("start", [1, 2, 3])
def test_ready_order_pages_never_sleep_and_restore_first_page(order_pages, start):
    _, pages, state = order_pages
    state.selected = start
    assert state.read().orders == tuple(p.orders[0] for p in pages.values())
    assert state.moves == ([] if start == 1 else [1]) + [2, 3, 1]
    assert state.selected == 1 and not state.sleeps


def test_wait_for_page_rows_and_read_all_orders_without_repeating_navigation(order_pages):
    desktop, pages, state = order_pages
    pages[2] = OrderPanel(0, (replace(pages[2].orders[0], status="Working"),))

    def read(document):
        if state.selected == 2:
            if not state.sleeps:
                raise OrderPanelUnavailable("loading")
            if len(state.sleeps) == 1:
                return pages[1], len(pages)  # The new page is selected, the grid still has old rows.
        return pages[state.selected], len(pages)

    desktop._order_page = read
    panel = state.read()
    assert not panel.flat and len(panel.orders) == 3
    assert state.moves == [2, 3, 1] and state.sleeps == [.005, .010]


@pytest.mark.parametrize("event", ["cancel", "defocus", "refused", "stale", "wrong_page", "timeout"])
def test_unconfirmed_page_is_never_accepted_or_retried(order_pages, event):
    desktop, pages, state = order_pages
    state.accepted = event != "refused"

    def read(document):
        if state.selected == 2:
            if event == "cancel":
                state.current = False
            elif event == "defocus":
                state.focus = False
            elif event == "wrong_page":
                state.selected = 1
                return pages[2], len(pages)
            elif event == "timeout":
                state.now += 3.1
                return pages[2], len(pages)
            return pages[1], len(pages)
        return pages[state.selected], len(pages)

    desktop._order_page = read
    with pytest.raises(OrderPanelUnavailable):
        state.read()
    assert state.moves == ([2, 1] if event in {"stale", "timeout"} else [2])
    if event == "stale":
        assert state.now == pytest.approx(3) and max(state.sleeps) <= .050


@pytest.mark.parametrize("change", ["position", "count", "columns", "first", "start"])
def test_changed_order_table_invalidates_entire_scan(order_pages, change):
    desktop, pages, state = order_pages
    if change == "start":
        state.selected = 2

    def read(document):
        page, count = pages[state.selected], len(pages)
        if state.moves and state.selected == 2:
            if change == "position":
                page = replace(page, positions=1)
            elif change == "columns":
                page = replace(page, id_columns=True, protection_columns=False)
            elif change == "count":
                count += 1
            elif change == "start":
                page = replace(page, orders=(replace(page.orders[0], status="Working"),))
        if state.moves and state.selected == 1 and change == "first":
            page = replace(page, orders=(replace(page.orders[0], status="Working"),))
        return page, count

    desktop._order_page = read
    with pytest.raises(OrderPanelUnavailable):
        state.read()
    assert state.selected == 1


@pytest.mark.parametrize("blocker", ["foreground", "covered", "ambiguous", "different_menu", "disabled", "disarmed"])
def test_order_view_recovery_never_selects_an_unverified_control(order_filter, blocker):
    desktop, binding, state = order_filter
    state.selected = state.menu_open = True
    if blocker == "ambiguous":
        state.items.append(state.all_item)
    elif blocker == "different_menu":
        state.items = [item for item in state.items if not item.Name.startswith("Filled")]
    elif blocker == "disabled":
        state.all_item.IsEnabled = False
    elif blocker in {"foreground", "covered"}:
        setattr(state, blocker, not getattr(state, blocker))
    with pytest.raises(OrderPanelUnavailable):
        desktop.order_panel(binding, lambda: blocker != "disarmed")
    assert not state.clicks


def test_changed_filter_blocks_trade_without_restoring_during_submission(order_filter):
    desktop, binding, state = order_filter
    state.selected = True
    desktop._read = lambda symbol: (binding, {"BUY": object()})
    with pytest.raises(OrderPanelUnavailable):
        desktop.click_when_flat(binding, "BUY", lambda: True)
    assert not state.clicks
