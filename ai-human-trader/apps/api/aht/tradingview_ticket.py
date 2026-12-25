"""Prepare an NQ or MNQ Market ticket at the chart quantity with pre-attached exits. Never submit here."""

import ctypes
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from . import manual_exit, ticket_timing
from .desktop_risk import FIXED_TICKS, TICK_CENTS, chart_quantity, fixed_stop_ticks, max_stop_ticks
from .tradingview_desktop import (
    BracketUnavailable,
    ChartBinding,
    ChartNotForeground,
    ObservedClick,
    OrderPanel,
    OrderPanelUnavailable,
    OrdersInProgress,
    Side,
    TicketHandle,
    TradingViewDesktop,
    ticket_symbols,
    visible,
)
from .tradingview_snapshot import leg_nodes, original

PROJECTION_TIMEOUT = 3.0


class _Expired(Exception):
    pass


def _require(ok: bool, detail: str, issue: str = "unavailable") -> None:
    if not ok:
        raise BracketUnavailable(detail, issue)


def _unique(controls: list[Any], label: str, issue: str) -> Any:
    _require(len(controls) == 1, f"Expected exactly one visible {label}.", issue)
    return controls[0]


def _name(node: Any) -> str:
    return " ".join(node.Name.split())


def _draft_present(desktop: TradingViewDesktop, document: Any) -> bool:
    """Check order and position draft markers in one fresh search, even when hidden."""
    ids = desktop.auto.PropertyId
    try:
        find = document.Element.FindAll
        api = desktop.client.instance().IUIAutomation
        name = ids.NameProperty
    except AttributeError:
        return bool(desktop._named(document, "Order ticket", "Position ticket") or desktop._find(
            document, ids.AutomationIdProperty, "quantity-field", "order-type-tabs"
        ))
    try:
        condition = api.CreatePropertyCondition(name, "Order ticket")
        condition = api.CreateOrCondition(condition, api.CreatePropertyCondition(name, "Position ticket"))
        for marker in ("quantity-field", "order-type-tabs"):
            condition = api.CreateOrCondition(
                condition, api.CreatePropertyCondition(ids.AutomationIdProperty, marker)
            )
        count = find(4, condition).Length  # TreeScope_Descendants, same scope as _find.
        return type(count) is not int or count != 0
    except Exception as exc:
        raise BracketUnavailable("Could not rule out an existing draft.", "draft_open") from exc


def _runtime_id(node: Any) -> tuple[int, ...]:
    try:
        return tuple(node.GetRuntimeId())
    except Exception:
        # A provider without a stable ID cannot authorize automatic dismissal.
        return ()


def _input_stamp() -> int | None:
    """Detect intervening interaction without collecting any keyboard or mouse contents."""
    try:
        data = (ctypes.c_uint32 * 2)()
        data[0] = ctypes.sizeof(data)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(data)):
            return int(data[1])
    except (AttributeError, OSError):
        pass
    return None


def _ticket_close(desktop: TradingViewDesktop, root: Any, binding: ChartBinding) -> Any | None:
    """Find the panel header above this exact ticket. Never use a generic Close button."""
    types = desktop.auto.ControlType
    box = root.BoundingRectangle
    parent = root
    for _ in range(12):
        parent = parent.GetParentControl()
        if parent is None or parent.ControlType in (types.DocumentControl, types.WindowControl):
            return None
        buttons = [b for b in desktop._named(parent, "Close button")
                   if b.ControlType == types.ButtonControl and visible(b)]
        if not buttons:
            continue
        if len(buttons) != 1 or not buttons[0].IsEnabled:
            return None
        # The chart, order grid and their position controls are never a ticket header.
        controls = desktop._typed(parent, types.ButtonControl, types.RadioButtonControl,
                                 types.TextControl, types.TableControl, types.DataGridControl)
        if any(n.ControlType in (types.TableControl, types.DataGridControl) for n in controls):
            return None
        radios = {_name(n) for n in controls if n.ControlType == types.RadioButtonControl and visible(n)}
        heading = [n for n in controls if n.ControlType == types.TextControl
                   and _name(n) in ticket_symbols(binding.symbol) and visible(n)]
        if not {"Order", "DOM"}.issubset(radios) or len(heading) != 1:
            return None
        close = buttons[0]
        rect = close.BoundingRectangle
        title = heading[0].BoundingRectangle
        if (rect.top >= title.bottom or rect.bottom <= title.top or rect.left < title.right
                or rect.bottom > box.top + 2 or rect.left < box.left or rect.right > box.right + 24):
            return None
        return close
    return None


def _idle(desktop: TradingViewDesktop, root: Any) -> bool:
    names = [_name(node) for node in desktop._typed(root, desktop.auto.ControlType.ButtonControl)
             if visible(node)]
    return (names.count("Start creating order") == 1
            and not any(re.match(r"^(?:Buy|Sell)\s+\S+\s+\S+", name) for name in names))


def finish_ticket(desktop: TradingViewDesktop, binding: ChartBinding, handle: TicketHandle,
                  current: Callable[[], bool], *, closed_panel: OrderPanel | None = None) -> bool:
    """After a fresh Orders read. An abandoned draft can only be observed here."""
    handle.cleanup_issue = "chart_unavailable"
    with desktop.auto.UIAutomationInitializerInThread():
        hwnd, window, address = desktop._foreground()
        if not current() or hwnd != binding.window or desktop._page(address) != binding.page:
            return False
        document = desktop._document(window, binding.page)
        handle.cleanup_issue = "ticket_mismatch"
        if desktop._named(document, "Position ticket"):
            return False
        panes = desktop._named(document, "Trading panel")
        if any(desktop._named(p, "Confirm", "Discard", "Take profit price", "Stop loss price") for p in panes):
            # A position edit is not an empty ticket even without the legacy title.
            return False
        roots = desktop._named(document, "Order ticket")
        if not roots:
            gone = not desktop._find(document, desktop.auto.PropertyId.AutomationIdProperty,
                                     "quantity-field", "order-type-tabs")
            if gone:
                handle.cleanup_issue = None
            return gone
        if handle.draft_aborted or len(roots) != 1 or not handle.runtime_id or not visible(roots[0]):
            return False
        root = roots[0]
        panel_id = handle.price_panel_id
        if (handle.separate_manual_flat and closed_panel is not None and closed_panel.flat
                and not handle.close_requested and handle.native_attempted and handle.alignment_started
                and panel_id and panel_id == handle.opened_panel_id and handle.runtime_id == _runtime_id(root)
                and _idle(desktop, root)):
            # Manual close is not permission to touch a replacement or an edit.
            # Refresh the stamp only on the identical, empty panel after two
            # confirmed flat reads. unchanged() reads the full ledger once more.
            stamp = _input_stamp()
            if (stamp is not None and current() and _idle(desktop, root)
                    and _runtime_id(root) == handle.runtime_id and stamp == _input_stamp()):
                handle.input_stamp = stamp
        if (not panel_id and closed_panel is not None and closed_panel.flat
                and handle.native_attempted and handle.alignment_started):
            # The editor may never have finished loading. The prior owner
            # can identify an idle replacement only after proven closure.
            panel_id = handle.opened_panel_id

        def owned_panel() -> bool:
            panels = desktop._named(document, "Trading panel")
            if (len(panels) != 1 or not visible(panels[0]) or _runtime_id(panels[0]) != panel_id
                    or desktop._named(panels[0], "Confirm", "Discard", "Take profit price", "Stop loss price")):
                return False
            tickets = desktop._named(panels[0], "Order ticket")
            return (len(tickets) == 1 and desktop.auto.ControlsAreSame(tickets[0], root)
                    and handle.input_stamp is not None and _input_stamp() == handle.input_stamp)

        if _runtime_id(root) != handle.runtime_id:
            # The enclosing panel and the user's input stamp must be unchanged.
            if (not panel_id or not handle.native_attempted or handle.close_requested
                    or not _runtime_id(root) or not _idle(desktop, root) or not owned_panel() or not current()):
                return False
            handle.runtime_id = _runtime_id(root)
        if _idle(desktop, root):
            handle.cleanup_issue = "ticket_open"
            # A verified-flat poll may retry one acknowledged but ineffective
            # header Close. Never target a manual draft, a submit or a position.
            retry = handle.close_requested
            if retry and (closed_panel is None or not handle.native_attempted
                          or handle.idle_close_after is None or time.monotonic() < handle.idle_close_after
                          or handle.idle_close_stamp is None or _input_stamp() != handle.idle_close_stamp):
                return False

            def unchanged() -> bool:
                if panel_id and not owned_panel():
                    return False
                if closed_panel is not None:
                    if not current() or not closed_panel.flat:
                        return False
                    try:
                        panel = desktop._order_panel(document)
                    except OrderPanelUnavailable:
                        panel = desktop._complete_order_panel(document, binding, current)
                    # The grid sorts newly completed orders as it redraws.
                    # Require the same complete rows, independently of their order.
                    if not manual_exit.same_flat(closed_panel, panel) or not current():
                        handle.cleanup_issue = "orders_changed"
                        return False
                    desktop._bound_buttons(binding)
                    visible_roots = desktop._named(document, "Order ticket")
                    if (len(visible_roots) != 1 or not visible(visible_roots[0])
                            or _runtime_id(visible_roots[0]) != handle.runtime_id
                            or not _idle(desktop, visible_roots[0])):
                        return False
                return (_idle(desktop, root) and desktop._chart_matches(binding) and current()
                        and (not panel_id or owned_panel())
                        and (not retry or _input_stamp() == handle.idle_close_stamp))

            _dismiss(desktop, binding, root, handle, unchanged, retry_idle=retry,
                     confirmed_flat=closed_panel is not None, active=current)
        return False  # Re-read Orders → All and confirm disappearance on the next poll.


def _dismiss(desktop: TradingViewDesktop, binding: ChartBinding, root: Any, handle: TicketHandle,
             allowed: Callable[[], bool], *, retry_idle: bool = False, confirmed_flat: bool = False,
             active: Callable[[], bool] | None = None) -> None:
    close = _ticket_close(desktop, root, binding)
    if close is None:
        return
    desktop._bound_buttons(binding)
    pattern = close.GetInvokePattern()
    if pattern is None:
        return
    # Hit-test only. Invoke the verified header control itself, never screen coordinates.
    desktop._button_point(binding, close)
    if (handle.close_requested != retry_idle or not handle.runtime_id or not desktop._chart_matches(binding)
            or not allowed() or _runtime_id(root) != handle.runtime_id or _name(close) != "Close button"):
        return
    if confirmed_flat:
        desktop._button_point(binding, close)
        if (not _idle(desktop, root) or (retry_idle and _input_stamp() != handle.idle_close_stamp)
                or not desktop._chart_matches(binding) or active is None or not active()):
            return
    stamp = _input_stamp() if confirmed_flat and not retry_idle else None
    if handle.opened_panel_id and (handle.input_stamp is None or _input_stamp() != handle.input_stamp):
        return
    # A provider exception may follow a delivered invoke. Disarm retry first.
    handle.close_requested = True
    handle.idle_close_after = None
    if pattern.Invoke(waitTime=0) and confirmed_flat and not retry_idle:
        if stamp is not None and stamp == _input_stamp():
            handle.idle_close_stamp = stamp
            handle.idle_close_after = time.monotonic() + 2.0


def _is_switch(node: Any, types: Any) -> bool:
    if node.ControlType == types.CheckBoxControl:
        return True
    if node.ControlType != types.ButtonControl:
        return False
    # Chromium can expose role=switch as a UIA Button, including when off.
    # A generic button, a quote and the submit button must never be toggled.
    return any(str(getattr(node, attr, "")).strip().casefold() == "switch"
               for attr in ("AriaRole", "LocalizedControlType"))


@dataclass(frozen=True)
class _Leg:
    switch: Any
    field: Any
    amount: Any
    position_tick_cents: int
    unit: str

    def _switch(self) -> tuple[Any, bool]:
        _require(self.switch.IsEnabled, "Exit switch unavailable.", "exit_switches")
        pattern = self.switch.GetTogglePattern()
        props = str(getattr(self.switch, "AriaProperties", ""))
        checked = re.findall(r"(?:^|;)\s*checked=([^;]*)", props.casefold())
        if checked and checked not in (["true"], ["false"]):
            raise BracketUnavailable("Unclear checked state.", "exit_switches")
        _require(pattern is not None, "Unknown exit switch state.", "exit_switches")
        state = pattern.ToggleState
        _require(state in (0, 1) and (not checked or bool(state) == (checked == ["true"])),
                 "Exit switch state disagrees.", "exit_switches")
        return pattern, bool(state)

    def enabled(self) -> bool:
        return self._switch()[1]

    def enable(self, issue: str) -> None:
        # No second attempt if the result is delayed or ambiguous.
        toggle, enabled = self._switch()
        if not enabled:
            _require(toggle.Toggle(waitTime=0), "Could not enable the exit.", issue)

    def editable_field(self) -> Any:
        if not self.field.IsEnabled:
            return None
        field = self.field.GetValuePattern()
        return field if field is not None and not field.IsReadOnly else None

    def amount_matches(self, ticks: int) -> bool:
        return _name(self.amount) == f"{ticks * self.position_tick_cents / 100:.2f} {self.unit}"

    def verified(self, ticks: int) -> bool:
        field = self.editable_field() if self.enabled() else None
        return field is not None and field.Value == str(ticks) and self.amount_matches(ticks)


@dataclass
class _Ticket:
    desktop: TradingViewDesktop
    binding: ChartBinding
    current: Callable[[], bool]
    document: Any
    side: Side
    opened: Any = None
    requested_open: bool = False
    allow_alias: bool = False
    verified_symbol: str | None = None
    displayed_tick_cents: int | None = None
    aligned: bool = False

    def check(self) -> Any:
        if not self.desktop._chart_matches(self.binding):
            raise ChartNotForeground("Return to the original TradingView chart.")
        root = self.root() if self.opened is not None else None
        if not self.current():
            raise _Expired
        return root

    def wait(self, ready: Callable[[Any], bool], issue: str) -> None:
        # Only poll state. An action is never repeated, even if the browser is slow.
        until = time.monotonic() + 1.0
        delay = 0.005
        while True:
            # Limit a root lookup to this single poll. Reacquire after every mutation.
            if ready(self.check()):
                return
            _require(time.monotonic() < until, "TradingView did not confirm the ticket change.", issue)
            ticket_timing.bump("ticket_polls")
            time.sleep(delay)
            delay = min(0.025, delay * 2)

    def order_panel(self, *, draft_default: str | None = None) -> OrderPanel:
        self.check()
        self.verify_chart(draft_default=draft_default)
        panel = self.desktop._complete_order_panel(self.document, self.binding, self.current)
        if not panel.flat:
            raise OrdersInProgress("TradingView still shows a position or working order.")
        _require(panel.can_prepare_ticket, "Show exit prices, fill, order IDs and placement time or both fill quantities.",
                 "columns" if panel.orders else "empty_orders")
        return panel

    def verify_chart(self, *, draft_default: str | None = None) -> bool:
        selected, _ = self.desktop._read(self.binding.symbol)
        if selected.window != self.binding.window or selected.page != self.binding.page:
            raise ChartNotForeground("Return to the selected TradingView chart.")
        # A new ticket can mirror its cached Units onto the toolbar. This
        # exception is scoped to repairing that untouched draft, never submit.
        if (draft_default is not None and selected == replace(self.binding, quantity=draft_default)
                and self.opened is not None and isinstance(self.current, ObservedClick)
                and self.current.ticket.input_stamp is not None
                and _input_stamp() == self.current.ticket.input_stamp):
            return False
        if (self.requested_open and selected.quantity != self.binding.quantity
                and isinstance(self.current, ObservedClick)):
            self.current.ticket.quantity_conflict = True
        _require(selected.quantity == self.binding.quantity, "Chart quantity changed.", "quantity")
        _require(selected == self.binding, "Chart or preset changed.", "ticket_changed")
        return True

    def open(self) -> Any:
        d = self.desktop
        auto = d.auto
        receipt = (self.current.ticket if isinstance(self.current, ObservedClick)
                   and self.current.cleanup_current is not None else None)
        if receipt is not None:
            receipt.input_stamp = _input_stamp()
        _require(
            not _draft_present(d, self.document),
            "An order ticket is already open. Check the draft before continuing.",
            "draft_open",
        )
        trade = _unique(
            [
                n
                for n in d._named(self.document, "Trade")
                if n.ControlType == auto.ControlType.ButtonControl and visible(n)
            ],
            "Trade button", "open_timeout",
        )
        # Reading Orders can take several hundred milliseconds. Check the size again
        # before opening a ticket and keep the original binding for the entire decision.
        self.verify_chart()
        # Do not toggle a panel the user just opened during the preflight.
        _require(not _draft_present(d, self.document),
                 "An order ticket is already open.", "draft_open")
        self.check()
        if receipt is not None and receipt.input_stamp is not None:
            _require(_input_stamp() == receipt.input_stamp, "Input changed before opening the ticket.", "quantity")
        self.requested_open = True
        if isinstance(self.current, ObservedClick):
            # Even a timeout may leave a delayed draft with its own quantity.
            self.current.ticket.quantity_conflict = True
        _require(trade.IsEnabled and trade.GetInvokePattern().Invoke(waitTime=0), "Could not open Trade.", "open_timeout")
        # The signal may expire while TradingView is drawing the new panel. Observe
        # the root before testing the price again, without editing anything.
        until = time.monotonic() + 1.0
        delay = 0.005
        while not (roots := self._visible_roots()):
            if not d._chart_matches(self.binding):
                raise ChartNotForeground("Return to the original TradingView chart.")
            _require(time.monotonic() < until, "TradingView did not open the ticket.", "open_timeout")
            ticket_timing.bump("open_polls")
            time.sleep(delay)
            delay = min(0.025, delay * 2)
        # Bind the first visible ticket. check() must still discover the same root.
        self.opened = _unique(roots, "Order ticket", "ticket_changed")
        if isinstance(self.current, ObservedClick):
            self.current.ticket.runtime_id = _runtime_id(self.opened)
        return self.check()

    def _visible_roots(self) -> list[Any]:
        return [n for n in self.desktop._named(self.document, "Order ticket") if visible(n)]

    def root(self) -> Any:
        root = _unique(self._visible_roots(), "Order ticket", "ticket_changed")
        if self.opened is not None:
            _require(self.desktop.auto.ControlsAreSame(root, self.opened), "Order ticket was replaced.", "ticket_changed")
        if self.aligned and isinstance(self.current, ObservedClick):
            handle = self.current.ticket
            _require(_runtime_id(root) == handle.runtime_id and _input_stamp() == handle.input_stamp,
                     "The adjusted draft was changed.", "quantity")
        return root

    def market(self, root: Any) -> Any:
        d = self.desktop
        types = d.auto.ControlType
        group = _unique(
            [
                n
                for n in d._typed(root, types.TabControl)
                if visible(n) and "order-type-tabs" in (n.AutomationId, _name(n))
            ],
            "order type tabs", "market_tab",
        )
        tab = _unique(
            [n for n in d._typed(group, types.TabItemControl) if visible(n) and _name(n) == "Market"],
            "Market tab", "market_tab",
        )
        _require(tab.IsEnabled, "Market orders unavailable.", "market_tab")
        return tab.GetSelectionItemPattern()

    def buttons(self, root: Any) -> list[Any]:
        return [
            n for n in self.desktop._typed(root, self.desktop.auto.ControlType.ButtonControl) if visible(n)
        ]

    def quoted_price(self, root: Any) -> float | None:
        pattern = re.compile(rf"{self.side.capitalize()} ([1-9][0-9,]*\.\d{{2}})")
        quotes = [match[1] for node in self.buttons(root) if (match := pattern.fullmatch(_name(node)))]
        if len(quotes) != 1 or not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)\.\d{2}", quotes[0]):
            return None
        price = float(quotes[0].replace(",", ""))
        return price if 0 < price <= 10_000_000 and price * 4 == int(price * 4) else None

    def refresh_quote(self) -> None:
        """Re-read the same ticket and side before the final risk guard, never after dispatch."""
        if not isinstance(self.current, ObservedClick) or self.current.risk_plan is None:
            return
        plan = self.current.risk_plan
        old = plan.get("ticket_reference_price")
        if old is None:
            return
        try:
            price = self.quoted_price(self.root())
        except BracketUnavailable:
            raise
        except Exception as exc:
            raise BracketUnavailable("Could not recheck the ticket price.", "ticket_quote") from exc
        if price is None:
            raise BracketUnavailable("Could not recheck the ticket price.", "ticket_quote")
        if price != old:
            plan.setdefault("initial_ticket_price", old)
            plan["ticket_reference_price"] = price

    def units(self, root: Any) -> Any:
        d = self.desktop
        return self._units(d._typed(root, d.auto.ControlType.EditControl))

    @staticmethod
    def _units(edits: list[Any]) -> Any:
        node = _unique(
            [n for n in edits if n.AutomationId == "quantity-field" and visible(n)],
            "quantity field", "quantity",
        )
        field = original(node)
        if field is not node:
            _require(field.AutomationId == "quantity-field" and visible(field),
                     "The quantity field changed.", "quantity")
        return field

    def submit(self, root: Any, *, exits: tuple[int, int] | None = None) -> Any:
        """One structural read per verification. Use native controls for live values."""
        _require(self.market(root).IsSelected, "Market is not selected.", "market_tab")
        t = self.desktop.auto.ControlType
        fields = self._ticket_nodes(root)
        quantity = self._units([n for n in fields if n.ControlType == t.EditControl])
        qty = self.binding.quantity
        _require(chart_quantity(qty) is not None and quantity.GetValuePattern().Value == qty,
                 "The draft quantity must match the chart.", "quantity")
        labels = [(original(n), m) for n in fields if n.ControlType == t.ButtonControl and visible(n)
                  if (m := re.fullmatch(r"(Buy|Sell) ([0-9]+) (\S+) MARKET", _name(n)))]
        button, label = _unique(labels, "dated market order button", "submit_button")
        symbols = ticket_symbols(self.binding.symbol)
        symbol = label[3]
        _require(
            label[2] == qty and symbol in (symbols if self.allow_alias else symbols[:1])
            and self.verified_symbol in (None, symbol),
            "The Market ticket must keep the exact chart contract and quantity.", "submit_button",
        )
        self.verified_symbol = symbol
        if exits is not None:
            ticket_timing.bump("exit_scans")
            self._verify_exits(self._legs(fields), *exits)
        return button

    def align_units(self, before: OrderPanel, stop_ticks: int, target_ticks: int, initial: str) -> None:
        """One write at most, only on our newly opened draft with a stale Units default."""
        guard = self.current
        if not isinstance(guard, ObservedClick) or guard.cleanup_current is None:
            raise BracketUnavailable("Unowned draft.", "quantity")
        handle, plan = guard.ticket, guard.risk_plan
        handle.quantity_conflict = True
        if plan is None:
            raise BracketUnavailable("Missing size plan.", "quantity")
        wanted = self.binding.quantity
        _require(self.requested_open and self.opened is not None and self.binding.symbol.startswith("NQ")
                 and bool(handle.runtime_id) and handle.input_stamp is not None
                 and not handle.native_attempted and not handle.draft_aborted and not handle.close_requested
                 and type(plan.get("quantity")) is int
                 and plan["quantity"] == chart_quantity(wanted)
                 and (plan.get("stop_ticks"), plan.get("target_ticks")) == (stop_ticks, target_ticks),
                 "Unverified draft or size plan.", "quantity")

        def untouched() -> Any:
            live = self.check()
            _require(_runtime_id(live) == handle.runtime_id and _input_stamp() == handle.input_stamp,
                     "Draft changed during preparation.", "quantity")
            return live

        def read_units() -> tuple[Any, str, str]:
            root = untouched()
            field = self.units(root)
            pattern = field.GetValuePattern()
            old = pattern.Value
            _require(self.market(root).IsSelected and field.IsEnabled and not pattern.IsReadOnly
                     and _name(field) == "Units" and chart_quantity(old) is not None and old == initial != wanted,
                     "Unverified draft units.", "quantity")
            labels = [_name(n) for n in self.buttons(root)
                      if re.match(r"^(Buy|Sell)\s+\S+\s+\S+", _name(n))]
            label = _unique(labels, "market button", "quantity")
            symbols = ticket_symbols(self.binding.symbol)
            allowed = symbols if self.allow_alias else symbols[:1]
            _require(label in {f"{direction} {old} {symbol} MARKET" for direction in ("Buy", "Sell")
                               for symbol in allowed}, "Unconfirmed initial draft size.", "quantity")
            return field, old, label

        field, old, label = read_units()
        _require(self.order_panel(draft_default=old) == before,
                 "Orders changed before size verification.", "panel_changed")
        self.verify_chart(draft_default=old)
        fresh_field, fresh_old, fresh_label = read_units()
        _require(self.desktop.auto.ControlsAreSame(field, fresh_field) and (fresh_old, fresh_label) == (old, label),
                 "Draft size changed.", "quantity")
        value = fresh_field.GetValuePattern()
        _require(value.Value == old and guard() and _input_stamp() == handle.input_stamp
                 and value.SetValue(wanted, waitTime=0), "Could not align draft units.", "quantity")
        ticket_timing.bump("units_writes")
        expected = label.replace(f" {old} ", f" {wanted} ", 1)

        def applied(_: Any) -> bool:
            root = untouched()
            count = self.units(root).GetValuePattern().Value
            _require(count in (old, wanted), "Unexpected quantity during update.", "quantity")
            return (count == wanted and any(_name(n) == expected for n in self.buttons(root))
                    and self.verify_chart(draft_default=old))

        self.wait(applied, "quantity")
        self.verify_chart()
        _require(_name(self.submit(untouched())) == expected, "Unexpected draft change.", "quantity")
        plan["draft_default_quantity"] = int(old)
        self.aligned = True
        ticket_timing.mark("units_aligned")

    def choose_side(self, root: Any, before: OrderPanel, stop_ticks: int, target_ticks: int) -> None:
        initial = self.units(root).GetValuePattern().Value
        if initial != self.binding.quantity:
            self.align_units(before, stop_ticks, target_ticks, initial)
            root = self.check()
        submit = self.submit(root)
        side = self.side.capitalize()
        if _name(submit).startswith(side + " "):
            return
        quote = re.compile(rf"{side} (?:[1-9]\d*|[1-9]\d{{0,2}}(?:,\d{{3}})+)\.\d{{2}}")
        toggle = _unique([n for n in self.buttons(root) if quote.fullmatch(_name(n))], "ticket quote button", "side")
        self.check()
        _require(toggle.IsEnabled and toggle.GetInvokePattern().Invoke(waitTime=0), "Side selection failed.", "side")
        self.wait(lambda r: _name(self.submit(r)).startswith(side + " "), "side")

    def _ticket_nodes(self, root: Any) -> list[Any]:
        d = self.desktop
        t = d.auto.ControlType
        return leg_nodes(d, root, t.CheckBoxControl, t.ButtonControl, t.EditControl, t.TextControl)

    def legs(self, root: Any) -> tuple[_Leg, _Leg]:
        ticket_timing.bump("exit_scans")
        return self._legs(self._ticket_nodes(root))

    def _legs(self, fields: list[Any]) -> tuple[_Leg, _Leg]:
        t = self.desktop.auto.ControlType
        nodes = [n for n in fields if visible(n)]
        labels = [_name(n) for n in nodes if n.ControlType == t.TextControl]
        text = " ".join(labels)
        tick_cents = TICK_CENTS["MNQ" if self.binding.symbol.startswith("MNQ") else "NQ"]
        _require(self.verified_symbol is not None, "Verify the ticket contract first.", "submit_button")
        abbreviated = self.verified_symbol != self.binding.symbol
        position_cents = tick_cents * int(self.binding.quantity)
        displayed_cents = position_cents if abbreviated else tick_cents
        # The full-symbol NQ ticket also displays the position total in separate
        # value and currency controls. Independently price both exits below.
        if (not abbreviated and self.binding.symbol.startswith("NQ") and position_cents > tick_cents
                and "Tick value" in labels):
            index = labels.index("Tick value")
            if labels[index + 1:index + 3] == [f"{position_cents / 100:.2f}", "USD"]:
                displayed_cents = position_cents
        tick_label = re.escape(f"{displayed_cents / 100:.2f} USD")
        _require(self.displayed_tick_cents in (None, displayed_cents)
                 and text.count("Tick value") == 1 and bool(re.search(rf"(?:^| )Tick value {tick_label}(?: |$)", text)),
                 "Unexpected tick value.", "tick_value")
        self.displayed_tick_cents = displayed_cents
        header = _unique(
            [i for i, n in enumerate(nodes) if n.ControlType == t.ButtonControl and _name(n) == "Exits"],
            "Exits button", "exit_switches",
        )
        switches = [i for i, n in enumerate(nodes) if i > header and _is_switch(n, t)]
        _require(len(switches) == 2, "Expected two separate exit switches.", "exit_switches")

        def leg(start: int, end: int, label: str) -> _Leg:
            section = [n for n in nodes[start + 1 : end] if n.ControlType != t.TextControl]
            _require(
                len(section) >= 3
                and section[0].ControlType == t.ButtonControl
                and _name(section[0]) == label,
                f"Expected exit units of {label}.",
                "exit_units",
            )
            field = _unique([n for n in section if n.ControlType == t.EditControl], label + " field", "exit_fields")
            amount = _unique(
                [n for n in section if n.ControlType == t.ButtonControl and n.AutomationId == "dropdownId"],
                label + " amount", "exit_fields",
            )
            _require(section[1] is field and field.AutomationId != "quantity-field", "Ambiguous exit field.", "exit_fields")
            return _Leg(original(nodes[start]), original(field), original(amount), position_cents,
                        "$" if abbreviated else "USD")

        return (
            leg(switches[0], switches[1], "Take profit ticks"),
            leg(switches[1], len(nodes), "Stop loss ticks"),
        )

    def set_leg(self, index: int, ticks: int) -> None:
        leg = self.legs(self.root())[index]
        pattern: Any = None

        def editable(root: Any) -> bool:
            nonlocal leg, pattern
            leg = self.legs(root)[index]
            pattern = leg.editable_field() if leg.enabled() else None
            return pattern is not None

        issue = "stop_edit" if index == 1 else "target_edit"
        if leg.enabled():
            pattern = leg.editable_field()
        else:
            self.check()
            leg.enable(issue)
            self.wait(editable, issue)
        # Read the value on the same native pattern whose editability was just
        # verified. No switch, field or amount observation survives a mutation.
        _require(pattern is not None, "Exit not editable.", issue)
        if pattern.Value != str(ticks):
            self.check()
            _require(pattern.SetValue(str(ticks), waitTime=0), "Could not set the exit distance.", issue)
        elif leg.amount_matches(ticks):
            # No mutation. Both fields are independently read again after the second
            # Orders scan and once more at the final dispatch guard.
            self.check()
            return
        self.wait(lambda r: self.legs(r)[index].verified(ticks),
                  "stop_verify" if index == 1 else "target_verify")

    @staticmethod
    def _verify_exits(legs: tuple[_Leg, _Leg], stop_ticks: int, target_ticks: int) -> None:
        target, stop = legs
        _require(stop.verified(stop_ticks), "The stop must match the plan.", "stop_verify")
        _require(target.verified(target_ticks), "The target must match the plan.", "target_verify")


def _draft_fields(ticket: _Ticket, expected: str | None) -> tuple[Any, ...]:
    """Read stable, user-editable fields, excluding continuously changing quotes."""
    root = ticket.root()
    button = ticket.submit(root)
    label = _name(button)
    _require(button.IsEnabled and (expected is None or label == expected), "Changed draft.")
    _require(sum(bool(re.match(r"^(?:Buy|Sell)\s+\S+\s+\S+", _name(b)))
                 for b in ticket.buttons(root)) == 1, "Ambiguous draft.")
    types = ticket.desktop.auto.ControlType
    fields = ticket.desktop._typed(root, types.EditControl, types.ButtonControl, types.CheckBoxControl)
    return (label, tuple((n.AutomationId, n.GetValuePattern().Value) for n in fields
                         if n.ControlType == types.EditControl and visible(n)),
            tuple(n.GetTogglePattern().ToggleState for n in fields if _is_switch(n, types) and visible(n)))


def _preview_focus(desktop: TradingViewDesktop, document: Any, binding: ChartBinding) -> bool:
    auto = desktop.auto
    focus = auto.GetFocusedControl()
    if focus is None:
        return False
    if auto.ControlsAreSame(focus, document):
        return True
    # Chromium may return focus directly to the chart image or its chart group.
    # Never treat an arbitrary descendant (in particular an edit) as chart focus.
    types = auto.ControlType
    if focus.ControlType not in (getattr(types, "ImageControl", None), getattr(types, "GroupControl", None)):
        return False
    chart = desktop._chart(document, binding.symbol)
    if auto.ControlsAreSame(chart, focus):
        return True
    return any(auto.ControlsAreSame(focus, image) and visible(image)
               and _name(image).startswith(f"Chart for CME_MINI:{binding.symbol},")
               for image in desktop._typed(chart, types.ImageControl))


def _clear_projection(desktop: TradingViewDesktop, binding: ChartBinding, document: Any,
                      handle: TicketHandle, before: OrderPanel, allowed: Callable[[], bool]) -> None:
    """Closing a Market ticket can leave its unsent preview on the chart canvas."""
    if (not handle.draft_aborted or not handle.close_requested or handle.native_attempted
            or handle.projection_escape_sent or not handle.runtime_id or not before.flat):
        return
    auto = desktop.auto
    # With a long Orders table the read alone can take more than 650ms.
    # Keep a single synchronous window, including verification of all rows.
    deadline = time.monotonic() + PROJECTION_TIMEOUT
    handle.projection_status = "ticket_transition"
    # Only in this synchronous call, while the same unedited draft disappears.
    # Never schedule a delayed key or restore focus to another window.
    while time.monotonic() < deadline and allowed():
        roots = desktop._named(document, "Order ticket")
        if roots:
            if len(roots) != 1 or _runtime_id(roots[0]) != handle.runtime_id:
                return
            time.sleep(.025)
            continue
        if desktop._find(document, auto.PropertyId.AutomationIdProperty, "quantity-field", "order-type-tabs"):
            time.sleep(.04)
            continue
        handle.projection_status = "orders_changed"
        after = desktop._order_panel(document)
        if after != before and not manual_exit.same_flat(before, after):
            return
        handle.projection_status = "chart_changed"
        desktop._bound_buttons(binding)
        hwnd, window, address = desktop._foreground()
        if (hwnd != binding.window or desktop._page(address) != binding.page
                or not auto.ControlsAreSame(document, desktop._document(window, binding.page))):
            return
        # A keyboard shortcut must not reach the address bar, an editor or a dialog.
        handle.projection_status = "new_form"
        if (desktop._named(document, "Order ticket", "Position ticket", "Confirm", "Discard")
                or desktop._find(document, auto.PropertyId.AutomationIdProperty, "quantity-field", "order-type-tabs")):
            return
        handle.projection_status = "focus"
        if not _preview_focus(desktop, document, binding):
            return
        handle.projection_status = "keyboard"
        keys = auto.Keys
        if any(auto.IsKeyPressed(k) for k in (keys.VK_CONTROL, keys.VK_SHIFT, keys.VK_MENU,
                                              keys.VK_LWIN, keys.VK_RWIN, keys.VK_ESCAPE)):
            return
        handle.projection_status = "guard_changed"
        if (not allowed() or not _preview_focus(desktop, document, binding)
                or auto.GetForegroundWindow() != binding.window or handle.input_stamp != _input_stamp()):
            return
        if time.monotonic() >= deadline:
            handle.projection_status = "timeout"
            return
        auto.SendKey(keys.VK_ESCAPE, waitTime=0)
        handle.projection_escape_sent = True
        handle.projection_status = "escape_sent"
        return


def discard_draft(desktop: TradingViewDesktop, binding: ChartBinding, guard: ObservedClick,
                  before: OrderPanel, expected: str | None = None) -> None:
    """One synchronous opportunity after an explicit veto, before any native submit."""
    handle = guard.ticket
    if (guard.cleanup_current is None or handle.native_attempted or handle.draft_aborted
            or handle.close_requested or handle.runtime_id is None):
        return
    handle.draft_aborted = True  # Later polls may verify absence only, never dismiss.

    def allowed() -> bool:
        return (not handle.native_attempted and handle.input_stamp is not None
                and guard.cleanup_current is not None and guard.cleanup_current()
                and handle.input_stamp == _input_stamp() and desktop._chart_matches(binding))

    try:
        if not handle.runtime_id or not before.can_prepare_ticket or not allowed():
            return
        hwnd, window, address = desktop._foreground()
        if hwnd != binding.window or desktop._page(address) != binding.page:
            return
        document = desktop._document(window, binding.page)
        roots = desktop._named(document, "Order ticket")
        if len(roots) != 1 or not visible(roots[0]) or _runtime_id(roots[0]) != handle.runtime_id:
            return
        # The default side may still be Buy when an intended Sell expires on open.
        ticket = _Ticket(desktop, binding, allowed, document, "BUY", opened=roots[0],
                         allow_alias=before.empty_placeholder or before.id_columns)
        stamp = _draft_fields(ticket, expected)

        def unchanged() -> bool:
            return (allowed() and desktop._order_panel(document) == before
                    and _draft_fields(ticket, expected) == stamp and allowed())

        _dismiss(desktop, binding, roots[0], handle, unchanged)
        _clear_projection(desktop, binding, document, handle, before, allowed)
    except Exception:
        # Preserve the original skip reason. Any uncertainty requires a manual check.
        return


def inspect_draft(desktop: TradingViewDesktop, binding: ChartBinding) -> dict[str, Any]:
    """Read a manually opened fixed draft. Never open, edit, invoke, restore or submit anything."""
    with desktop.auto.UIAutomationInitializerInThread():
        hwnd, window, address = desktop._foreground()
        if hwnd != binding.window or desktop._page(address) != binding.page:
            raise ChartNotForeground("Return to the original TradingView chart.")
        desktop._bound_buttons(binding)
        document = desktop._document(window, binding.page)
        panel = desktop._order_panel(document)
        _require(panel.flat, "Position or order already active.", "panel_changed")
        _require(panel.can_prepare_ticket, "Missing protection columns.", "columns" if panel.orders else "empty_orders")
        qty = chart_quantity(binding.quantity)
        if qty is None:
            raise BracketUnavailable("Chart quantity must be 1–5.", "quantity")
        stop_ticks = fixed_stop_ticks("MNQ" if binding.symbol.startswith("MNQ") else "NQ", qty,
                                      nq_fixed_30=desktop.nq_fixed_30)
        ticket = _Ticket(desktop, binding, lambda: True, document, "BUY")
        ticket.allow_alias = panel.empty_placeholder or panel.id_columns
        root = ticket.root()
        ticket.opened = root
        button = ticket.submit(root)
        _require(button.IsEnabled, "Submit button disabled.", "submit_button")
        target, stop = ticket.legs(root)
        controls = [dict(type="checkbox" if leg.switch.ControlType == desktop.auto.ControlType.CheckBoxControl
                         else "switch", toggle=leg.switch.GetTogglePattern() is not None,
                         enabled=leg.enabled()) for leg in (stop, target)]
        ticket._verify_exits(ticket.legs(root), stop_ticks, FIXED_TICKS)
        ticket.check()
        return dict(symbol=binding.symbol, quantity=qty, side=_name(button).split()[0],
                    stop_ticks=stop_ticks, target_ticks=FIXED_TICKS, controls=controls, verified=True)


def prepare(
    desktop: TradingViewDesktop,
    binding: ChartBinding,
    side: Side,
    current: Callable[[], bool],
    stop_ticks: int,
    target_ticks: int,
) -> tuple[OrderPanel, Any, str, Callable[[], None], Callable[[], None]] | None:
    """Inspect and prepare a fresh ticket, returning its one verified submit control."""
    _require(
        bool(re.fullmatch(r"M?NQ[HMUZ]\d{4}", binding.symbol))
        and side in ("BUY", "SELL")
        and all(type(x) is int and 1 <= x <= 48 for x in (stop_ticks, target_ticks)),
        "Expected a dated NQ or MNQ contract and two distances of 1 to 48 ticks.",
    )
    qty = chart_quantity(binding.quantity)
    if qty is None:
        raise BracketUnavailable("Chart quantity must be 1–5.", "quantity")
    instrument = "MNQ" if binding.symbol.startswith("MNQ") else "NQ"
    _require(stop_ticks <= max_stop_ticks(instrument, qty, nq_fixed_30=desktop.nq_fixed_30),
             "Planned position risk exceeds the limit.", "risk_limit")
    if qty > 1:
        risk = current.risk_plan if isinstance(current, ObservedClick) else None
        _require(risk is not None and risk.get("quantity") == qty and risk.get("stop_ticks") == stop_ticks
                 and risk.get("target_ticks") == target_ticks, "Missing or inconsistent position plan.", "risk_limit")
    hwnd, window, address = desktop._foreground()
    if hwnd != binding.window or desktop._page(address) != binding.page:
        raise ChartNotForeground("Return to the original TradingView chart.")
    ticket = _Ticket(desktop, binding, current, desktop._document(window, binding.page), side)
    try:
        before = ticket.order_panel()
        ticket_timing.mark("orders_before")
        ticket.allow_alias = before.empty_placeholder or before.id_columns
        if ticket.allow_alias:
            guarded = current.risk_plan if isinstance(current, ObservedClick) else None
            _require(guarded is not None and guarded.get("quantity") == qty
                     and guarded.get("stop_ticks") == stop_ticks and guarded.get("target_ticks") == target_ticks,
                     "A matching guarded risk plan is required.", "risk_limit")
        opened = ticket.open()
        ticket_timing.mark("open")
        market = ticket.market(opened)
        if not market.IsSelected:
            ticket.check()
            _require(market.Select(waitTime=0), "Could not select Market.", "market_tab")
            ticket.wait(lambda r: bool(ticket.market(r).IsSelected), "market_tab")
        ticket.choose_side(ticket.root(), before, stop_ticks, target_ticks)
        if isinstance(current, ObservedClick):
            current.ticket.quantity_conflict = False
        ticket_timing.mark("select_side")
        ticket.set_leg(1, stop_ticks)
        ticket_timing.mark("stop")
        ticket.set_leg(0, target_ticks)
        ticket_timing.mark("target")
        _require(before == ticket.order_panel(), "Orders changed during ticket preparation.", "panel_changed")
        ticket_timing.mark("orders_after")
        root = ticket.root()
        button = ticket.submit(root, exits=(stop_ticks, target_ticks))
        if isinstance(current, ObservedClick) and current.risk_plan is not None:
            if ticket.displayed_tick_cents is not None:
                current.risk_plan["ticket_tick_value_usd"] = ticket.displayed_tick_cents / 100
            current.risk_plan.pop("ticket_reference_price", None)
            reference = ticket.quoted_price(root)
            if reference is not None:
                current.risk_plan["ticket_reference_price"] = reference
            if before.empty_placeholder or before.id_columns or qty > 1:
                _require("ticket_reference_price" in current.risk_plan,
                         "A verified ticket price is required for the selected side.", "ticket_quote")
        expected = f"{side.capitalize()} {qty} {ticket.verified_symbol} MARKET"
        _require(
            button.IsEnabled and _name(button) == expected,
            "Check the side, quantity, symbol and Market type.",
            "submit_button",
        )
        ticket.check()
        ticket_timing.mark("verify")

        def final_check() -> None:
            """Refresh the bound ticket after capture. Do not edit, retry or trust a preset."""
            try:
                ticket.verify_chart()
                live = ticket.root()
                final = ticket.submit(live, exits=(stop_ticks, target_ticks))
                _require(desktop.auto.ControlsAreSame(final, button) and final.IsEnabled
                         and _name(final) == expected, "The verified submit control changed.", "submit_button")
                if ticket.aligned:
                    ticket.check()
            except BracketUnavailable:
                raise
            except Exception as exc:
                raise BracketUnavailable("Unable to recheck the live ticket.", "ticket_changed") from exc
            ticket_timing.mark("final_brackets")

        return before, button, expected, ticket.refresh_quote, final_check
    except _Expired:
        if ticket.requested_open:
            if isinstance(current, ObservedClick):
                discard_draft(desktop, binding, current, before)
            raise BracketUnavailable("Signal expired. Check and close the unsubmitted draft.", "expired") from None
        return None
