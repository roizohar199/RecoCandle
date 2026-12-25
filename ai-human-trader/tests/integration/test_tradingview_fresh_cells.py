"""Windows UI Automation doubles only. No desktop or browser is accessed."""
from dataclasses import replace
from types import SimpleNamespace as Node

import pytest

from aht import desktop_risk, order_ids
from aht.contracts import paper_contract
from aht.tradingview_desktop import ChartBinding, OrderPanelUnavailable, OrderRow, TradingViewDesktop

COLUMNS = ("status", "qty", "symbol", "side", "type", "avgPrice", "placingTime",
           "stopLoss", "takeProfit", "stopPrice", "executionTime", "limitPrice", "id")
VALUES = [" Filled ", "1", "NQH2027", "Buy", "Market", "26,666.25", "12:01:00",
          "26,659.25", "26,673.25", "26,659", "12:01:01", "", " order-1 "]


def make_table(*, batch=True, columns=COLUMNS):
    desk = TradingViewDesktop.__new__(TradingViewDesktop)
    desk.auto = Node(PropertyId=Node(NameProperty=30005),
                     ControlType=Node(TableControl=1, DataGridControl=2, DataItemControl=3))
    state = Node(requests=[], reads=0, walks=0, cells=[VALUES.copy(), [*VALUES[:-1], "order-2"]])
    raw = object()

    def request():
        req = Node(properties=[])
        req.AddProperty = req.properties.append
        state.requests.append(req)
        return req

    def data_row(index):
        def read(req):
            state.reads += 1
            if req.TreeScope != 3 or req.TreeFilter is not raw or req.properties != [30005]:
                pytest.fail("The read must cover raw immediate child names")
            values = list(state.cells[index])
            children = Node(Length=len(values), GetElement=lambda i: Node(CachedName=values[i]))
            return Node(GetCachedChildren=lambda: children)

        def walk():
            state.walks += 1
            return [Node(Name=n) for n in state.cells[index]]

        return Node(ControlType=3, Element=Node(BuildUpdatedCache=read), GetChildren=walk)

    api = Node(RawViewCondition=raw)
    if batch:
        api.CreateCacheRequest = request
    desk.client = Node(instance=lambda: Node(IUIAutomation=api))
    positions = Node(Name="Positions")
    orders = Node(Name="Orders All 2", GetSelectionItemPattern=lambda: Node(IsSelected=True))
    header = Node(ControlType=3, GetChildren=lambda: [Node(AutomationId=k) for k in columns])
    state.orders, state.positions, state.data_row = orders, positions, data_row
    state.rows = [data_row(0), data_row(1)]
    table = Node(IsOffscreen=False, BoundingRectangle=Node(left=0, top=0, right=9, bottom=9),
                 GetChildren=lambda: [header, *state.rows])
    desk._order_tabs = lambda _: (positions, orders)
    desk._open_menus = lambda _: []
    desk._typed = lambda *_: [table]
    return desk, state


@pytest.mark.parametrize("batch", [True, False])
def test_every_panel_read_sees_new_status_and_preserves_columns(batch):
    desk, state = make_table(batch=batch)
    panel = desk._order_panel(object())
    assert panel.flat and len(panel.orders) == 2
    assert panel.orders[0] == OrderRow("NQH2027", "Buy", "Market", "1", "Filled", "order-1",
                                       "12:01:00", 26666.25, 26673.25, 26659.25, 26659, "12:01:01", None)
    state.cells[1][0] = "Working"
    assert not desk._order_panel(object()).flat
    if batch:
        assert len(state.requests) == 2 and state.requests[0] is not state.requests[1]
        assert state.reads == 4 and state.walks == 0
    else:
        assert state.reads == 0 and state.walks == 4


@pytest.mark.parametrize("fault", ["missing_id", "blank_status", "null_name", "row_changed", "missing_row"])
def test_incomplete_snapshot_cannot_become_an_entry_check(fault):
    desk, state = make_table()
    assert desk._order_panel(object()).flat
    if fault == "missing_id":
        state.cells[1].pop()
    elif fault == "blank_status":
        state.cells[1][0] = " "
    elif fault == "null_name":
        state.cells[1][0] = None
    elif fault == "missing_row":
        state.rows.pop()
    else:
        def stale(_):
            raise OSError("Row removed from the live table")

        state.rows[1].Element.BuildUpdatedCache = stale
    with pytest.raises(OrderPanelUnavailable):
        desk._order_panel(object())
    assert state.walks == 0


BROKER = ("symbol", "side", "type", "qty", "remainingQty", "filledQty", "limitPrice", "stopPrice",
          "takeProfit", "stopLoss", "avgPrice", "status", "updateTime", "id", "expiry", "expiryTime", "settings")


def broker_table(columns=BROKER):
    desk, state = make_table(columns=columns)
    state.cells = [["NQH7", "Buy", "Market", "4", "0", "4", "", "", "", "", "26,010.00", "Filled",
                    "2026-12-16 09:00:00", key, "Day", "", ""] for key in ("10", "20")]
    return desk, state


def test_short_broker_rows_with_different_update_times_and_no_placement():
    desk, state = broker_table()
    before = desk._order_panel(object())
    assert before.can_prepare_ticket and before.id_columns and not before.protection_columns
    state.cells[0][12] = "2026-12-16 09:12:30"
    assert desk._order_panel(object()) == before
    state.cells.extend([
        ["NQH7", "Buy", "Stop Loss", "4", "", "", "", "26,002.50", "", "", "", "Working",
         "2026-12-16 10:00:02", "34", "Day", "", ""],
        ["NQH7", "Buy", "Take Profit", "4", "", "", "25,992.50", "", "", "", "", "Working",
         "2026-12-16 10:00:05", "37", "Day", "", ""],
        ["NQH7", "Sell", "Market", "4", "0", "4", "", "", "25,992.50", "26,002.50", "26,000.00", "Filled",
         "2026-12-16 10:00:01", "31", "Day", "", ""]])
    state.rows.extend(state.data_row(i) for i in range(2, 5))
    state.orders.Name = "Orders All 5"
    state.positions.Name = "Positions 1"
    chart = ChartBinding(1, "/chart/test", "NQH2027", "4", "market")
    opened = desk._order_panel(object())
    assert not opened.can_prepare_ticket
    link = order_ids.reconcile(before, opened, chart, "SELL", None)
    assert link.ids == ("31", "34", "37") and not link.exit_order
    assert link.entry.placed_at == link.entry.fill_time == ""
    contract = paper_contract("NQ", "2027-03")
    risk = desktop_risk.measure(contract, "SELL", link.entry, desktop_risk.plan(contract, "4", None))
    assert risk["issue"] is None and risk["planned_risk_usd"] == 232.4
    state.positions.Name = "Positions"
    state.cells[2][11] = "Cancelled"
    state.cells[3][4:6] = ["0", "4"]
    state.cells[3][10:13] = ["25,992.50", "Filled", "2026-12-16 10:01:01"]
    state.cells[4][8:10] = ["", ""]
    closed = desk._order_panel(object())
    verified = order_ids.reconcile(before, closed, chart, "SELL", link)
    assert verified.exit_order.order_id == "37" and verified.entry == link.entry
    with pytest.raises(order_ids.Unlinked):
        order_ids.reconcile(before, closed, replace(chart, symbol="MNQH2027"), "SELL", link)


@pytest.mark.parametrize("column", ["filledQty", "remainingQty", "avgPrice", "stopLoss", "takeProfit",
                                    "limitPrice", "stopPrice"])
def test_incomplete_or_duplicate_broker_headers_do_not_enable_submission(column):
    for columns in (tuple("unknown" if k == column else k for k in BROKER), (*BROKER, column)):
        desk, _ = broker_table(columns)
        panel = desk._order_panel(object())
        assert not panel.id_columns and not panel.can_prepare_ticket


@pytest.mark.parametrize("index,value", [(13, "—"), (9, "malformed"), (7, "1e3"), (10, "not loaded")])
def test_broker_data_is_not_silently_treated_as_blank(index, value):
    desk, state = broker_table()
    state.cells[0][index] = value
    with pytest.raises(OrderPanelUnavailable):
        desk._order_panel(object())
