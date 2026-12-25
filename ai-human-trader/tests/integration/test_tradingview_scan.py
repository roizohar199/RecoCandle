"""In-memory UI Automation provider. No Windows handles, broker, or native clicks."""

from types import SimpleNamespace as Node

import pytest
from test_tradingview_fresh_cells import BROKER, COLUMNS, broker_table, make_table

from aht.tradingview_desktop import (
    EMPTY_ORDERS_MESSAGE,
    ChartNotForeground,
    DesktopBlocked,
    ObservedClick,
    OrderPanelUnavailable,
    TradingViewDesktop,
)

IDS = Node(ControlTypeProperty=3, NameProperty=30005, AutomationIdProperty=11, IsEnabledProperty=10,
           IsOffscreenProperty=22, BoundingRectangleProperty=1, FullDescriptionProperty=59)
RECT = Node(left=0, top=0, right=90, bottom=24)


def elements(nodes):
    return Node(Length=len(nodes), GetElement=nodes.__getitem__)


def grid(*, broker=False, empty=False):
    desktop, state = broker_table() if broker else make_table()
    api = desktop.client.instance().IUIAutomation
    api.CreatePropertyCondition = lambda prop, value: (prop, value)
    desktop.auto.PropertyId = IDS
    state.fault = ""
    state.batches = []
    state.columns = list(BROKER if broker else COLUMNS)
    if empty:
        state.orders.Name = "Orders"
        state.columns = [""]
        state.cells = []
    desktop._named = lambda window, name: [object()] if state.fault == "pagination" else []
    table = desktop._typed(None)[0]

    def cached_row(children, name=""):
        return Node(CachedControlType=3, CachedName=name, CachedAutomationId="",
                    CachedBoundingRectangle=RECT, CachedIsOffscreen=state.fault == "row_hidden",
                    GetCachedChildren=lambda: elements(children))

    def find(scope, condition, request):
        state.batches.append(request)
        assert scope == 2 and condition == (3, 3) and request.TreeScope == 3
        assert request.TreeFilter is api.RawViewCondition and request.AutomationElementMode == 0
        assert request.properties == ([3, 30005, 11, 1, 22] if empty else [3, 30005, 11])
        if state.fault == "unsupported":
            raise NotImplementedError
        if state.fault == "stale":
            raise OSError("Orders table removed")
        message = EMPTY_ORDERS_MESSAGE if empty else ""
        columns = [Node(CachedAutomationId=k, CachedName=message, CachedBoundingRectangle=RECT,
                        CachedIsOffscreen=state.fault == "hidden") for k in state.columns]
        rows = [cached_row(columns, message)]
        rows.extend(cached_row([Node(CachedName=value) for value in row]) for row in state.cells)
        if state.fault == "partial":
            del columns[0].CachedAutomationId
        if state.fault == "wrong_row":
            rows[0].CachedControlType = 999
        if state.fault == "missing_visibility":
            columns[0].CachedIsOffscreen = None
        if state.fault == "wrong_message":
            columns[0].CachedName = "No data"
        if state.fault == "invalid_rect":
            columns[0].CachedBoundingRectangle = Node(left=90, top=0, right=90, bottom=24)
        if state.fault == "missing_rect":
            columns[0].CachedBoundingRectangle = None
        if state.fault == "no_rows":
            rows.clear()
        return elements(rows)

    table.Element = Node(FindAllBuildCache=find)
    return desktop, state


@pytest.mark.parametrize("broker", [False, True])
def test_grid_matches_native_cells_in_one_batch_per_scan(broker):
    desktop, state = grid(broker=broker)
    old, old_state = broker_table() if broker else make_table()
    for i in range(28):
        for source in (state, old_state):
            values = source.cells[0].copy()
            values[(BROKER if broker else COLUMNS).index("id")] = str(100 + i)
            source.cells.append(values)
            source.rows.append(source.data_row(i + 2))
            source.orders.Name = "Orders All 30"
    before = desktop._order_panel(None)
    assert before == old._order_panel(None) and before.can_prepare_ticket
    assert len(state.batches) == 1 and old_state.reads == 30
    assert state.reads == state.walks == 0
    state.cells[-1][state.columns.index("status")] = "Working"
    assert not desktop._order_panel(None).flat
    assert len(state.batches) == 2 and state.batches[1] is not state.batches[0]
    assert before.flat


def test_unsupported_provider_falls_back_to_the_whole_native_grid():
    desktop, state = grid()
    state.fault = "unsupported"
    assert desktop._order_panel(None).flat
    assert state.reads == 2


@pytest.mark.parametrize("fault", ["partial", "stale", "wrong_row", "no_rows", "id", "status", "cell"])
def test_damaged_grid_never_uses_a_second_read(fault):
    desktop, state = grid()
    state.fault = fault
    if fault in ("id", "status"):
        state.cells[-1][state.columns.index(fault)] = ""
    if fault == "cell":
        state.cells[0][0] = None
    with pytest.raises(OrderPanelUnavailable):
        desktop._order_panel(None)
    assert state.reads == state.walks == 0 and len(state.batches) == 1


@pytest.mark.parametrize("fault", ["hidden", "row_hidden", "missing_visibility", "wrong_message",
                                   "invalid_rect", "missing_rect", "no_rows", "pagination", "extra_row"])
def test_placeholder_needs_both_visible_nodes_and_no_other_rows_or_pagination(fault):
    desktop, state = grid(empty=True)
    assert desktop._order_panel(None).can_prepare_ticket
    state.fault = fault
    if fault == "extra_row":
        state.cells.append(["Filled"])
    with pytest.raises(OrderPanelUnavailable):
        desktop._order_panel(None)


def chart():
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    state = Node(batches=[], fault="", quantity="1", live_reads=[])
    toolbar = object()
    chart_group = Node(ControlType=2, Name="Chart #1")
    desktop.auto = Node(PropertyId=IDS, ControlType=Node(ButtonControl=1, GroupControl=2, ImageControl=3),
                        ControlsAreSame=lambda a, b: a is b,
                        ControlConstructors={k: lambda element: element.native for k in (1, 3)},
                        Rect=lambda x, y, r, b: Node(left=x, top=y, right=r, bottom=b))

    def request():
        props = []
        return Node(AddProperty=props.append, properties=props)

    api = Node(CreatePropertyCondition=lambda p, v: (p, v), CreateCacheRequest=request)
    desktop.client = Node(instance=lambda: Node(IUIAutomation=api))

    def native(name, parent=toolbar):
        return Node(Name=name, IsOffscreen=False, IsEnabled=True, BoundingRectangle=RECT,
                    GetParentControl=lambda: parent)

    def quantity(prop):
        state.live_reads.append(prop)
        return state.quantity

    state.image = native("Chart for CME_MINI:NQH2027, 1 minute", chart_group)
    state.buttons = [native("Quantity"), native("Buy, Market"), native("Sell, Market")]
    state.buttons[0].GetPropertyValue = quantity

    def find(scope, condition, req):
        state.batches.append(req)
        assert scope == 4 and req.TreeScope == 1 and req.AutomationElementMode == 1
        assert sorted(req.properties) == [1, 3, 10, 22, 30005]
        kind = condition[1]
        nodes = [state.image] if kind == 3 else state.buttons
        cached = [Node(native=n, CachedName=n.Name, CachedControlType=kind, CachedIsOffscreen=n.IsOffscreen,
                       CachedIsEnabled=n.IsEnabled, CachedBoundingRectangle=n.BoundingRectangle) for n in nodes]
        if state.fault == "partial":
            del cached[0].CachedName
        if state.fault == "switched":
            nodes[1].Name = "Sell, Market"
        if state.fault == "contract":
            nodes[0].Name = "Chart for CME_MINI:NQZ2026, 1 minute"
        return elements(cached)

    chart_group.Element = Node(FindAllBuildCache=find)
    return desktop, state, chart_group


def test_chart_snapshots_return_native_buttons_and_read_current_size_every_time():
    desktop, state, root = chart()
    group = desktop._chart(root, "NQH2027")
    assert group is root
    for qty in ("1", "2", "3", "4"):
        state.quantity = qty
        buttons, quantity, preset = desktop._buttons(group)
        assert quantity == qty and preset == "Market"
        assert buttons["BUY"] is state.buttons[1] and buttons["SELL"] is state.buttons[2]
    assert state.live_reads == [59] * 4 and len(state.batches) == 5
    state.fault = "contract"
    with pytest.raises(ChartNotForeground):
        desktop._chart(root, "NQH2027")
    state.fault = ""
    with pytest.raises(ChartNotForeground):
        desktop._chart(root, "NQH2027")


@pytest.mark.parametrize("fault", ["partial", "switched", "disabled", "hidden", "duplicate", "parent",
                                   "preset", "quantity"])
def test_chart_rejects_ambiguous_or_incomplete_buttons(fault):
    desktop, state, root = chart()
    state.fault = fault
    if fault == "disabled":
        state.buttons[0].IsEnabled = False
    if fault == "hidden":
        state.buttons[1].IsOffscreen = True
    if fault == "duplicate":
        state.buttons.append(state.buttons[1])
    if fault == "parent":
        state.buttons[1].GetParentControl = object
    if fault == "preset":
        state.buttons[2].Name = "Sell, Other"
    if fault == "quantity":
        state.quantity = "unknown"
    with pytest.raises(DesktopBlocked):
        desktop._buttons(root)


def test_dispatch_records_interaction_baseline_only_after_success(monkeypatch):
    calls = []
    desktop = TradingViewDesktop.__new__(TradingViewDesktop)
    desktop.auto = Node(Click=lambda *args, **kwargs: calls.append("click"))
    desktop._verified_point = lambda *args: None
    guard = ObservedClick(lambda: True, lambda: None)
    guard.ticket.input_stamp = 123
    monkeypatch.setattr("aht.tradingview_ticket._input_stamp", lambda: calls.append("stamp") or 456)
    monkeypatch.setattr("aht.tradingview_desktop.ticket_timing.mark", calls.append)
    assert not desktop._dispatch(None, None, guard)
    assert guard.ticket.input_stamp == 123 and calls == []
    desktop._verified_point = lambda *args: (15, 30)
    assert desktop._dispatch(None, None, guard)
    assert guard.ticket.input_stamp == 456 and calls == ["native_start", "click", "native_return", "stamp"]
