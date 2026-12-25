"""Read TradingView orders and click verified chart buttons using Windows UI Automation."""

import importlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from . import ticket_timing
from .contracts import Contract

Side = Literal["BUY", "SELL"]


@dataclass
class TicketHandle:
    """One attempt. No UIA controls cross threads or survive an order attempt."""

    runtime_id: tuple[int, ...] | None = None
    close_requested: bool = False
    input_stamp: int | None = None
    native_attempted: bool = False
    draft_aborted: bool = False
    covered_submit: bool = False
    projection_escape_sent: bool = False
    projection_status: str | None = None
    quantity_conflict: bool = False
    alignment_started: bool = False
    # Only an acknowledged close of this exact idle bot panel may be checked
    # for a lost UI update. An exception never permits a second invocation.
    idle_close_after: float | None = None
    idle_close_stamp: int | None = None
    cleanup_issue: str | None = None
    # TradingView can replace the form node when returning from a paired edit.
    price_panel_id: tuple[int, ...] | None = None
    # Identity captured before the editor redraw. Cleanup after proven flat only.
    opened_panel_id: tuple[int, ...] | None = None
    # A verified manual exit can change the input stamp, never the identity
    # of the idle ticket eligible for post-close cleanup.
    separate_manual_flat: bool = False
    # Journal correlation only. This never authorizes a control invocation.
    manual_receipt_key: tuple[str, str, str] | None = None
    verified_absence: dict[str, Any] | None = None


@dataclass(frozen=True)
class ObservedClick:
    """Keep the existing entry guard and observe only the actual trade click."""

    current: Callable[[], bool]
    before_dispatch: Callable[[], None]
    on_veto: Callable[[], None] | None = None
    risk_plan: dict[str, Any] | None = None
    ticket: TicketHandle = field(default_factory=TicketHandle, compare=False, repr=False)
    cleanup_current: Callable[[], bool] | None = None
    rejection_reason: Callable[[], str | None] | None = None

    def __call__(self) -> bool:
        return self.current()


class DesktopBlocked(ValueError):
    pass


class BracketUnavailable(DesktopBlocked):
    """The unsubmitted ticket could not be prepared and verified."""

    def __init__(self, message: str, issue: str = "unavailable") -> None:
        super().__init__(message)
        self.issue = issue


class ChartNotForeground(DesktopBlocked):
    pass


class OrderPanelUnavailable(DesktopBlocked):
    pass


class OrdersInProgress(DesktopBlocked):
    pass


TERMINAL_ORDERS = {"filled", "cancelled", "canceled", "rejected", "expired"}
ORDER_COLUMNS = ("symbol", "side", "type", "qty", "status", "id")
PRICE_COLUMNS = ("avgPrice", "stopPrice", "limitPrice", "stopLoss", "takeProfit")
QUANTITY_COLUMNS = ("filledQty", "remainingQty")
EMPTY_ORDERS_MESSAGE = "Nothing to show yet. Your account activity will appear here."
ORDER_PANEL_PROBLEM = "Keep TradingView's account panel open on Orders → All with the standard order columns visible."
ALL_ORDERS = re.compile(r"Orders(?:\s*All(?:\s*(\d+))?)?")
FILTERED_ORDERS = re.compile(r"Orders\s*(Working|Inactive|Filled|Cancelled|Canceled|Rejected)(?:\s*\d+)?")
ORDER_PAGE_LINK = re.compile(r"Go to page #(\d+) of table")


@dataclass(frozen=True)
class OrderRow:
    symbol: str
    side: str
    kind: str
    quantity: str
    status: str
    order_id: str
    placed_at: str = ""
    fill_price: float | None = None
    take_profit: float | None = None
    stop_loss: float | None = None
    stop_trigger: float | None = None
    fill_time: str = ""
    limit_price: float | None = None
    filled_quantity: str = ""
    remaining_quantity: str = ""


def _price(value: str) -> float | None:
    return float(value.replace(",", "")) if re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?", value) else None


@dataclass(frozen=True)
class OrderPanel:
    positions: int
    orders: tuple[OrderRow, ...]
    protection_columns: bool = True
    empty_placeholder: bool = False
    id_columns: bool = False

    @property
    def flat(self) -> bool:
        return self.positions == 0 and all(order.status.casefold() in TERMINAL_ORDERS for order in self.orders)

    @property
    def can_prepare_ticket(self) -> bool:
        """The empty grid may qualify before submission only. It never verifies a fill."""
        if self.empty_placeholder:
            return self.positions == 0 and not self.orders and not self.protection_columns and not self.id_columns
        return self.flat and self.protection_columns != self.id_columns


@dataclass(frozen=True)
class ChartBinding:
    window: int
    page: str
    symbol: str
    quantity: str
    preset: str


def dated_symbol(contract: Contract) -> str:
    year, month = contract.contract_expiry.split("-")
    return contract.instrument + dict(zip(("03", "06", "09", "12"), "HMUZ", strict=True))[month] + year


def ticket_symbols(dated: str) -> tuple[str, ...]:
    """Broker aliases are valid only for an independently bound, fully dated chart."""
    if not re.fullmatch(r"M?NQ[HMUZ][0-9]{4}", dated):
        return ()
    return dated, dated[:-4] + dated[-1]


def chart_page(address: str) -> str:
    parsed = urlsplit(address if "://" in address else "https://" + address)
    if (parsed.scheme != "https" or parsed.netloc.casefold() not in {"tradingview.com", "www.tradingview.com"}
        or not parsed.path.startswith("/chart/")):
        raise ChartNotForeground("Open a TradingView chart in the foreground Chrome or Edge window.")
    return parsed.path + ("?" + parsed.query if parsed.query else "")


def visible(control: Any) -> bool:
    rect = control.BoundingRectangle
    return bool(not control.IsOffscreen and rect.left < rect.right and rect.top < rect.bottom)


def one(controls: list[Any], problem: str) -> Any:
    if len(controls) != 1:
        raise DesktopBlocked(problem)
    return controls[0]


class TradingViewDesktop:
    nq_fixed_30: bool = False

    def __init__(self, *, nq_fixed_30: bool = False) -> None:
        self.nq_fixed_30 = nq_fixed_30
        self.auto = importlib.import_module("uiautomation")
        self.client = importlib.import_module("uiautomation.uiautomation")._AutomationClient

    def _find(self, root: Any, property_id: int, *values: str | int) -> list[Any]:
        automation = self.client.instance().IUIAutomation
        condition = automation.CreatePropertyCondition(property_id, values[0])
        for value in values[1:]:
            condition = automation.CreateOrCondition(condition, automation.CreatePropertyCondition(property_id, value))
        elements = root.Element.FindAll(4, condition)  # UIA TreeScope_Descendants
        return [self.auto.Control.CreateControlFromElement(elements.GetElement(i)) for i in range(elements.Length)]

    def _named(self, root: Any, *names: str) -> list[Any]:
        return self._find(root, self.auto.PropertyId.NameProperty, *names)

    def _typed(self, root: Any, *types: int) -> list[Any]:
        return self._find(root, self.auto.PropertyId.ControlTypeProperty, *types)

    def _order_tabs(self, window: Any) -> tuple[Any, Any]:
        tabs = self._find(window, self.auto.PropertyId.AutomationIdProperty, "positions", "orders")
        positions = [tab for tab in tabs if tab.AutomationId == "positions" and visible(tab)]
        orders = [tab for tab in tabs if tab.AutomationId == "orders" and visible(tab)]
        if len(positions) != 1 or len(orders) != 1:
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
        return positions[0], orders[0]

    def _order_panel(self, window: Any) -> OrderPanel:
        panel, count = self._order_page(window)
        if len(panel.orders) != count:
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
        return panel

    def _order_cell_names(self, rows: list[Any]) -> list[list[str]]:
        """Read fresh raw children once per row. No UIA element survives the page read."""
        try:
            automation = self.client.instance().IUIAutomation
            create_request = automation.CreateCacheRequest
            raw_view = automation.RawViewCondition
            name_property = self.auto.PropertyId.NameProperty
            readers = [row.Element.BuildUpdatedCache for row in rows]
        except AttributeError:
            # Older providers may only expose the ordinary raw child walker.
            return [[cell.Name.strip() for cell in row.GetChildren()] for row in rows]

        try:
            request = create_request()
            request.TreeScope = 3  # UIA TreeScope_Element | TreeScope_Children
            request.TreeFilter = raw_view  # Match uiautomation's RawViewWalker and column order.
            request.AddProperty(name_property)
            cells = []
            for read in readers:
                children = read(request).GetCachedChildren()
                cells.append([children.GetElement(i).CachedName.strip() for i in range(children.Length)])
            return cells
        except Exception as exc:
            # Never combine part of a failed read with another snapshot.
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM) from exc

    def _order_page(self, window: Any) -> tuple[OrderPanel, int]:
        from .tradingview_snapshot import order_grid

        problem = ORDER_PANEL_PROBLEM
        positions_tab, orders_tab = self._order_tabs(window)
        if not orders_tab.GetSelectionItemPattern().IsSelected:
            raise OrderPanelUnavailable("Select the Orders tab.")
        positions = re.fullmatch(r"Positions(?:\s*(\d+))?", positions_tab.Name.strip())
        orders = ALL_ORDERS.fullmatch(orders_tab.Name.strip())
        if positions is None or orders is None:
            raise OrderPanelUnavailable(problem)
        menus = self._open_menus(window)
        if any(self._all_orders_item(menu, "All") is not None for menu in menus):
            raise OrderPanelUnavailable("Close the Orders filter menu.")
        count = int(orders[1] or 0)
        position_count = int(positions[1] or 0)
        types = self.auto.ControlType
        tables = [t for t in self._typed(window, types.TableControl, types.DataGridControl) if visible(t)]
        if count == 0 and (len(tables) != 1 or menus):
            raise OrderPanelUnavailable("Keep a single empty Orders table visible and close any open menu.")
        for table in tables:
            grid = order_grid(self, table, empty=count == 0)
            if grid is None:
                rows = [row for row in table.GetChildren() if row.ControlType == types.DataItemControl]
                if not rows:
                    continue
                header, *data = rows
                cells = header.GetChildren()
            else:
                if grid.header is None:
                    continue
                header, data, cells = grid.header, grid.data, grid.columns
            # TradingView renders a single row and cell in place of all headers
            # before the first order. A message elsewhere on the page proves nothing.
            if count == 0 and header.Name.strip() == EMPTY_ORDERS_MESSAGE:
                if (data or not visible(header) or len(cells) != 1 or not visible(cells[0])
                        or cells[0].Name.strip() != EMPTY_ORDERS_MESSAGE
                        or self._named(window, 'Pagination of "Orders" table')):
                        raise OrderPanelUnavailable("Keep the exact empty Orders message visible with no additional rows.")
                return OrderPanel(position_count, (), protection_columns=False,
                                  empty_placeholder=position_count == 0), 0
            columns = [cell.AutomationId for cell in cells]
            if not set(ORDER_COLUMNS).issubset(columns):
                continue
            common = all(columns.count(k) == 1 for k in (*ORDER_COLUMNS, *PRICE_COLUMNS))
            readable = common and columns.count("placingTime") == 1
            # Some broker grids have no immutable placement time. Only opt in when
            # both fill quantities and every common price field can be inspected.
            by_id = common and "placingTime" not in columns and all(
                columns.count(k) == 1 for k in QUANTITY_COLUMNS)
            indices = [columns.index(column) for column in ORDER_COLUMNS]
            if count == 0:
                if not data:
                    return OrderPanel(position_count, (), readable, id_columns=by_id), 0
                continue
            if not data or len(data) > count:
                raise OrderPanelUnavailable(problem)
            cells = self._order_cell_names(data) if grid is None else grid.data
            if any(len(row) <= max(indices) for row in cells):
                raise OrderPanelUnavailable(problem)
            placement_index = columns.index("placingTime") if "placingTime" in columns else None
            # Raw fill column only when explicitly exposed. Placement and update times are not fills.
            fill_index = next((columns.index(k) for k in ("fillTime", "filledTime", "executionTime")
                               if k in columns), None)
            price_index = columns.index("avgPrice") if "avgPrice" in columns else None
            target_index = columns.index("takeProfit") if "takeProfit" in columns else None
            stop_index = columns.index("stopLoss") if "stopLoss" in columns else None
            trigger_index = columns.index("stopPrice") if "stopPrice" in columns else None
            limit_index = columns.index("limitPrice") if "limitPrice" in columns else None
            quantity_indices = [columns.index(k) for k in QUANTITY_COLUMNS] if by_id else []
            prices = [columns.index(k) for k in PRICE_COLUMNS] if by_id else []

            def optional_cell(row: list[str], index: int | None) -> str:
                return row[index] if index is not None and index < len(row) else ""

            entries = []
            for row in cells:
                symbol, side, kind, quantity, status, order_id = (row[index] for index in indices)
                filled = remaining = ""
                if by_id:
                    # A truncated or unreadable cell must never look like a blank
                    # parent SL/TP after a very fast exit.
                    if (len(row) <= max(*prices, *quantity_indices)
                            or any(row[i] and _price(row[i]) is None for i in prices)
                            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", order_id)):
                        raise OrderPanelUnavailable("Could not verify the broker's price cells and order IDs.")
                    filled, remaining = (row[i] for i in quantity_indices)
                entries.append(OrderRow(symbol, side, kind, quantity, status, order_id,
                                        optional_cell(row, placement_index), _price(optional_cell(row, price_index)),
                                        _price(optional_cell(row, target_index)), _price(optional_cell(row, stop_index)),
                                        _price(optional_cell(row, trigger_index)), optional_cell(row, fill_index),
                                        _price(optional_cell(row, limit_index)), filled, remaining))
            if (any(not entry.order_id or not entry.status for entry in entries)
                    or len({entry.order_id for entry in entries}) != len(entries)):
                raise OrderPanelUnavailable(problem)
            return OrderPanel(position_count, tuple(entries), readable, id_columns=by_id), count
        raise OrderPanelUnavailable(problem)

    def _order_pager(self, document: Any) -> tuple[int, dict[int, Any]]:
        controls = self._named(document, 'Pagination of "Orders" table')
        if len(controls) != 1:
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
        links = {}
        for node in controls[0].GetChildren():
            if (page := ORDER_PAGE_LINK.fullmatch(node.Name.strip())) is not None:
                number = int(page[1])
                if number < 1 or number in links:
                    raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
                links[number] = node
        selected = [number for number, link in links.items() if not link.IsEnabled]
        if len(selected) != 1:
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
        return selected[0], links

    def _complete_order_panel(self, document: Any, binding: ChartBinding, current: Callable[[], bool]) -> OrderPanel:
        panel, count = self._order_page(document)
        if len(panel.orders) == count:
            return panel

        deadline = time.monotonic() + 3

        def goto(number: int, previous_ids: set[str]) -> OrderPanel:
            selected, links = self._order_pager(document)
            if selected != number:
                if number not in links or not current() or not self._chart_matches(binding):
                    raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
                # Invoke once. The selected page and new row IDs prove completion,
                # not UI Automation's default 500 ms pause after every action.
                ticket_timing.bump("page_moves")
                if not links[number].GetInvokePattern().Invoke(waitTime=0):
                    raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
            delay = .005
            while time.monotonic() < deadline and current() and self._chart_matches(binding):
                try:
                    active, _ = self._order_pager(document)
                    page, total = self._order_page(document)
                except OrderPanelUnavailable:
                    pass  # The grid may disappear briefly while the next page renders.
                else:
                    if (total != count or page.positions != panel.positions
                            or page.protection_columns != panel.protection_columns or page.id_columns != panel.id_columns):
                        raise OrderPanelUnavailable("The orders changed while reading the table.")
                    ids = {order.order_id for order in page.orders}
                    if active == number and ids and len(ids) == len(page.orders) and not ids & previous_ids:
                        if self._order_pager(document)[0] != number or time.monotonic() >= deadline:
                            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
                        return page
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(.05, delay * 2)
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)

        start, _ = self._order_pager(document)
        first = panel if start == 1 else goto(1, {order.order_id for order in panel.orders})
        collected = {order.order_id: order for order in first.orders}
        first_ids = set(collected)
        number = 1
        try:
            while len(collected) < count:
                number += 1
                last = goto(number, set(collected))
                if number == start and last != panel:
                    raise OrderPanelUnavailable("The orders changed while reading the table.")
                collected.update((order.order_id, order) for order in last.orders)
        finally:
            if number != 1 and current() and self._chart_matches(binding):
                restored = goto(1, set(collected) - first_ids)
                if restored != first:
                    raise OrderPanelUnavailable("The orders changed while reading the table.")
        if number < start or len(collected) != count or not current() or not self._chart_matches(binding):
            raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM)
        return OrderPanel(first.positions, tuple(collected.values()), first.protection_columns,
                          id_columns=first.id_columns)

    def _open_menus(self, document: Any) -> list[Any]:
        return [menu for menu in self._typed(document, self.auto.ControlType.MenuControl) if visible(menu)]

    def _all_orders_item(self, menu: Any, active_filter: str) -> Any | None:
        filters: dict[str, Any] = {}
        for item in menu.GetChildren():
            if item.ControlType != self.auto.ControlType.RadioButtonControl or not visible(item):
                continue
            name = re.sub(r"\s*\d+$", "", item.Name.strip())
            if name == "Canceled":
                name = "Cancelled"
            if name in filters:
                return None
            filters[name] = item
        if active_filter == "Canceled":
            active_filter = "Cancelled"
        if active_filter not in filters or (active_filter == "All" and not {"Working", "Filled"}.issubset(filters)):
            return None
        return filters.get("All")

    def _restore_order_panel(self, document: Any, binding: ChartBinding, current: Callable[[], bool]) -> None:
        try:
            _, orders = self._order_tabs(document)
        except OrderPanelUnavailable:
            return
        self._chart(document, binding.symbol)
        rect = orders.BoundingRectangle
        height = rect.bottom - rect.top
        y = (rect.top + rect.bottom) // 2
        if not orders.GetSelectionItemPattern().IsSelected:
            # The leading part selects the tab. The trailing chevron opens its filter.
            x = (rect.left + min(rect.right, rect.left + 2 * height)) // 2
            self._click_panel_control(binding, orders, x, y, current)
            return
        name = orders.Name.strip()
        filtered = FILTERED_ORDERS.fullmatch(name)
        if filtered is None and ALL_ORDERS.fullmatch(name) is None:
            return
        menus = self._open_menus(document)
        if menus:
            active_filter = filtered[1] if filtered is not None else "All"
            if len(menus) == 1 and (item := self._all_orders_item(menus[0], active_filter)) is not None:
                item_rect = item.BoundingRectangle
                self._click_panel_control(binding, item, (item_rect.left + item_rect.right) // 2,
                                          (item_rect.top + item_rect.bottom) // 2, current)
            return
        if filtered is not None and rect.right - rect.left > 2 * height:
            self._click_panel_control(binding, orders, rect.right - height // 2, y, current)

    def _click_panel_control(self, binding: ChartBinding, control: Any, x: int, y: int,
                             current: Callable[[], bool]) -> None:
        if control.IsEnabled and self._hit_control(control, x, y) and self._chart_matches(binding) and current():
            self.auto.Click(x, y, waitTime=0)

    def _chart(self, window: Any, symbol: str) -> Any:
        from .tradingview_snapshot import chart_nodes, original

        types = self.auto.ControlType
        prefix = f"Chart for CME_MINI:{symbol}, "
        images = [original(node) for node in chart_nodes(self, window, types.ImageControl)
                  if node.Name.startswith(prefix) and visible(node)]
        if not images:
            raise ChartNotForeground(f"Open the chart for {symbol} in TradingView.")
        image = one(images, f"Keep one chart for the dated contract {symbol} visible.")
        if not image.Name.startswith(prefix) or not visible(image):
            raise ChartNotForeground(f"The visible chart for {symbol} changed.")
        ancestor = image.GetParentControl()
        for _ in range(10):
            if ancestor is None:
                break
            if ancestor.ControlType == types.GroupControl and re.fullmatch(r"Chart #\d+", ancestor.Name):
                return ancestor
            ancestor = ancestor.GetParentControl()
        raise DesktopBlocked("The chart toolbar could not be verified.")

    def _buttons(self, chart: Any) -> tuple[dict[Side, Any], str, str]:
        from .tradingview_snapshot import chart_nodes, original

        types = self.auto.ControlType
        buttons = [node for node in chart_nodes(self, chart, types.ButtonControl) if visible(node) and node.IsEnabled]
        quantity_button = one([original(node) for node in buttons if node.Name == "Quantity"],
                              "Show the quantity and both trade buttons on the chart.")
        if quantity_button.Name != "Quantity":
            raise DesktopBlocked("The chart's quantity selector changed.")
        quantity = str(quantity_button.GetPropertyValue(self.auto.PropertyId.FullDescriptionProperty)).strip()
        if not re.fullmatch(r"[1-9]\d*", quantity):
            raise DesktopBlocked("The chart's order quantity could not be verified.")
        sides: tuple[Side, Side] = ("BUY", "SELL")
        orders = {side: one([original(node) for node in buttons if node.Name.startswith(side.capitalize() + ", ")
                             and self.auto.ControlsAreSame(original(node).GetParentControl(),
                                                           quantity_button.GetParentControl())],
                            "Choose the same one-click Market preset for both chart buttons.")
                  for side in sides}
        buy, sell = (orders[side].Name for side in sides)
        if not buy.startswith("Buy, ") or not sell.startswith("Sell, "):
            raise DesktopBlocked("The chart trade buttons changed.")
        buy_preset, sell_preset = (name.partition(", ")[2].strip() for name in (buy, sell))
        if not buy_preset or buy_preset != sell_preset:
            raise DesktopBlocked("Both chart buttons must show the same preset.")
        return orders, quantity, buy_preset

    def _foreground(self) -> tuple[int, Any, Any]:
        hwnd = self.auto.GetForegroundWindow()
        window = self.auto.ControlFromHandle(hwnd) if hwnd else None
        if window is None or window.ClassName != "Chrome_WidgetWin_1":
            raise ChartNotForeground("Bring the TradingView chart to the foreground in Chrome or Edge.")
        types = self.auto.ControlType
        addresses = [node for node in self._named(window, "Address and search bar", "Address bar")
                     if node.ControlType == types.EditControl and visible(node)]
        if len(addresses) != 1:
            raise ChartNotForeground("Keep the browser address bar visible.")
        return hwnd, window, addresses[0]

    @staticmethod
    def _page(address: Any) -> str:
        return chart_page(address.GetValuePattern().Value.strip())

    def _document(self, window: Any, page: str) -> Any:
        matches = []
        for document in self._typed(window, self.auto.ControlType.DocumentControl):
            if document.AutomationId != "RootWebArea" or not visible(document):
                continue
            try:
                document_page = self._page(document)
            except Exception:
                continue
            if document_page == page:
                matches.append(document)
        if len(matches) != 1:
            raise ChartNotForeground("Keep one browser tab for the selected TradingView layout.")
        return matches[0]

    def _read(self, symbol: str) -> tuple[ChartBinding, dict[Side, Any]]:
        hwnd, window, address = self._foreground()
        page = self._page(address)
        orders, quantity, preset = self._buttons(self._chart(self._document(window, page), symbol))
        if self.auto.GetForegroundWindow() != hwnd or self._page(address) != page:
            raise ChartNotForeground("The TradingView window or chart page changed.")
        return ChartBinding(hwnd, page, symbol, quantity, preset), orders

    def bind(self, contract: Contract) -> ChartBinding:
        with self.auto.UIAutomationInitializerInThread():
            binding, _ = self._read(dated_symbol(contract))
            return binding

    def _chart_matches(self, binding: ChartBinding) -> bool:
        try:
            hwnd, _, address = self._foreground()
            return hwnd == binding.window and self._page(address) == binding.page
        except ChartNotForeground:
            return False

    def chart_in_foreground(self, binding: ChartBinding) -> bool:
        with self.auto.UIAutomationInitializerInThread():
            return self._chart_matches(binding)

    def order_panel(self, binding: ChartBinding, restore: Callable[[], bool] | None = None) -> OrderPanel:
        with self.auto.UIAutomationInitializerInThread():
            hwnd, window, address = self._foreground()
            if hwnd != binding.window or self._page(address) != binding.page:
                raise ChartNotForeground("Return to the selected TradingView chart.")
            document = self._document(window, binding.page)
            try:
                return (self._complete_order_panel(document, binding, restore)
                        if restore is not None else self._order_panel(document))
            except OrderPanelUnavailable:
                if restore is not None and restore():
                    self._restore_order_panel(document, binding, restore)
                # The next poll must confirm the selected tab, filter, and complete table.
                raise

    def click_when_flat(self, binding: ChartBinding, side: Side, current: Callable[[], bool]) -> OrderPanel | None:
        """Fixed exits use the same verified Market ticket as adaptive exits."""
        from .desktop_risk import FIXED_TICKS, chart_quantity, fixed_stop_ticks

        qty = chart_quantity(binding.quantity)
        if qty is None:
            raise BracketUnavailable("Chart quantity must be 1–5.", "quantity")
        stop_ticks = fixed_stop_ticks("MNQ" if binding.symbol.startswith("MNQ") else "NQ", qty,
                                      nq_fixed_30=self.nq_fixed_30)
        return self.click_with_brackets(binding, side, current, stop_ticks, FIXED_TICKS)

    def click_with_brackets(self, binding: ChartBinding, side: Side, current: Callable[[], bool],
                            stop_ticks: int, target_ticks: int) -> OrderPanel | None:
        """Use only the independently verified ticket. Never retry or fall back to a preset click."""
        from .tradingview_ticket import discard_draft, prepare

        with self.auto.UIAutomationInitializerInThread():
            try:
                prepared = prepare(self, binding, side, current, stop_ticks, target_ticks)
            except (ChartNotForeground, OrderPanelUnavailable, OrdersInProgress, BracketUnavailable):
                raise
            except Exception as exc:
                raise BracketUnavailable("Could not verify the TradingView ticket. Check its fields.") from exc
            if prepared is None:
                return None
            before, button, expected, refresh_quote, final_check = prepared
            # Any unexpected exception here could mean a click was sent. Never report it as a draft failure.
            allowed = ticket_symbols(binding.symbol)
            if not (before.empty_placeholder or before.id_columns):
                allowed = allowed[:1]
            if expected not in {f"{side.capitalize()} {binding.quantity} {symbol} MARKET" for symbol in allowed}:
                raise BracketUnavailable("The verified Market ticket does not match the chart.", "submit_button")
            try:
                submitted = self._dispatch(binding, button, current, expected, refresh_quote, final_check)
            except DesktopBlocked:
                # A failed hit test is a veto, too. Never clean up after a
                # possible native click or retry the blocked submission.
                if (isinstance(current, ObservedClick) and current.ticket.covered_submit
                        and not current.ticket.native_attempted):
                    discard_draft(self, binding, current, before, expected)
                raise
            if not submitted:
                if isinstance(current, ObservedClick):
                    discard_draft(self, binding, current, before, expected)
                raise BracketUnavailable("Guard expired with an unsubmitted draft. Check and close the ticket.",
                                         "dispatch_guard")
            return before

    def _bound_buttons(self, binding: ChartBinding) -> dict[Side, Any]:
        selected, buttons = self._read(binding.symbol)
        if selected.window != binding.window or selected.page != binding.page:
            raise ChartNotForeground("Return to the selected TradingView chart.")
        if selected != binding:
            raise DesktopBlocked("Restore the original TradingView chart, preset and quantity.")
        return buttons

    def check_buttons(self, binding: ChartBinding) -> None:
        with self.auto.UIAutomationInitializerInThread():
            for button in self._bound_buttons(binding).values():
                self._button_point(binding, button)

    def _hit_control(self, control: Any, x: int, y: int) -> bool:
        hit = self.auto.ControlFromPoint(x, y)
        for _ in range(7):
            if hit is None:
                return False
            if self.auto.ControlsAreSame(hit, control):
                return True
            hit = hit.GetParentControl()
        return False

    def _button_point(self, binding: ChartBinding, button: Any) -> tuple[int, int]:
        rect = button.BoundingRectangle
        x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        hit = self._hit_control(button, x, y)
        if not self._chart_matches(binding):
            raise ChartNotForeground("Return to the selected TradingView chart.")
        if not hit or not button.IsEnabled:
            raise DesktopBlocked("The trade button is covered or unavailable.")
        return x, y

    def _verified_point(self, binding: ChartBinding, button: Any, current: Callable[[], bool],
                        expected: str | None, refresh_quote: Callable[[], None] | None,
                        final_check: Callable[[], None] | None) -> tuple[int, int] | None:
        """Complete all preflight checks. This function must never perform the submit action."""
        if expected is not None and (final_check is None or refresh_quote is None):
            raise BracketUnavailable("Missing final ticket validation.", "ticket_changed")
        try:
            x, y = self._button_point(binding, button)
        except ChartNotForeground:
            raise
        except DesktopBlocked:
            if (isinstance(current, ObservedClick) and expected is not None and button.IsEnabled
                    and " ".join(button.Name.split()) == expected and self._chart_matches(binding)):
                current.ticket.covered_submit = True
            raise
        if refresh_quote is not None:
            refresh_quote()
        if not current():
            return None
        if isinstance(current, ObservedClick):
            try:
                current.before_dispatch()
            except Exception:
                # Optional telemetry must not prevent or retry an approved click.
                pass
        if expected is not None:
            def submit_matches() -> bool:
                if (not self._chart_matches(binding) or not button.IsEnabled
                        or " ".join(button.Name.split()) != expected):
                    return False
                if self._hit_control(button, x, y):
                    return True
                if isinstance(current, ObservedClick):
                    current.ticket.covered_submit = True
                return False

            ready = False
            try:
                if not submit_matches():
                    return None
                if final_check is not None:
                    final_check()
                if refresh_quote is not None:
                    # The ticket can move during observation or hit testing. Reprice
                    # before approval, then ensure the UI read did not lose the target.
                    refresh_quote()
                    if not current() or not submit_matches():
                        return None
                ready = current()
            finally:
                if not ready and isinstance(current, ObservedClick) and current.on_veto:
                    current.on_veto()
            if not ready:
                return None
        return x, y

    def _dispatch(self, binding: ChartBinding, button: Any, current: Callable[[], bool],
                  expected: str | None = None, refresh_quote: Callable[[], None] | None = None,
                  final_check: Callable[[], None] | None = None) -> bool:
        point = self._verified_point(binding, button, current, expected, refresh_quote, final_check)
        if point is None:
            return False
        x, y = point
        if isinstance(current, ObservedClick):
            # A native call that raises may still have delivered the click.
            current.ticket.native_attempted = True
        ticket_timing.mark("native_start")
        self.auto.Click(x, y, waitTime=0)
        ticket_timing.mark("native_return")
        if isinstance(current, ObservedClick):
            from .tradingview_ticket import _input_stamp

            current.ticket.input_stamp = _input_stamp()
        return True
