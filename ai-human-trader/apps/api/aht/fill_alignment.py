"""One fill, one linked pair, at most one amendment per exit. Never place an order here."""

import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar

from . import desktop_risk, order_ids
from .contracts import Contract
from .tradingview_desktop import (
    ChartBinding,
    ChartNotForeground,
    DesktopBlocked,
    OrderPanel,
    OrderPanelUnavailable,
    Side,
    TicketHandle,
    TradingViewDesktop,
    ticket_symbols,
    visible,
)
from .tradingview_snapshot import leg_nodes, original
from .tradingview_ticket import _idle, _input_stamp, _is_switch, _Leg, _name, _runtime_id, _Ticket

MAX_ALIGNMENT_AGE = 4.0
MAX_SEPARATE_AGE = 12.0
MAX_EDITOR_READ_RETRIES = 2
MAX_EDIT_LOOKUP_RETRIES = 2
_ReadResult = TypeVar("_ReadResult")


def anchored(pair: order_ids.Bracket, check: dict[str, Any]) -> order_ids.Bracket:
    """Expected identity for readback only. This is never evidence of execution."""
    sl, tp = check["expected_stop_price"], check["expected_target_price"]
    return replace(pair, entry=replace(pair.entry, stop_loss=sl, take_profit=tp),
                   stop=replace(pair.stop, stop_trigger=sl), target=replace(pair.target, limit_price=tp))


def targets(check: dict[str, Any]) -> dict[str, Any]:
    return dict(status="unconfirmed", fill_price=check["fill_price"],
                stop_price=check["expected_stop_price"], target_price=check["expected_target_price"],
                actual_stop_price=check["stop_price"], actual_target_price=check["target_price"])


def paired_view(panel: OrderPanel, original_pair: order_ids.Bracket, audit: dict[str, Any]) -> OrderPanel:
    """Link-only view. Keep raw grids unchanged for independent readback and cleanup.

    After Confirm, the filled Market row can retain its initial submitted prices.
    Accept only that exact historical row and both originally pinned exit IDs at
    the fill-relative prices. The caller still reconciles the entire raw order set.
    """
    if panel.id_columns and audit.get("editor_format") == "separate_prices":
        return _separate_view(panel, original_pair, audit)
    if (not panel.protection_columns or panel.id_columns or audit.get("amendment_attempted") is not True
            or audit.get("editor_format") != "paired_prices"):
        return panel
    entry, stop, target = original_pair.entry, original_pair.stop, original_pair.target
    rows = {r.order_id: r for r in panel.orders}
    if len(rows) != len(panel.orders) or rows.get(entry.order_id) != entry or entry.fill_price is None:
        return panel
    sl, tp = rows.get(stop.order_id), rows.get(target.order_id)
    if sl is None or tp is None:
        return panel
    step = 7.5 if entry.side.casefold() == "buy" else -7.5
    prices = entry.fill_price - step, entry.fill_price + step
    if ((audit.get("fill_price"), audit.get("stop_price"), audit.get("target_price")) != (entry.fill_price, *prices)
            or (sl.stop_trigger, tp.limit_price) != prices
            or (sl.kind, tp.kind, sl.placed_at, tp.placed_at) != (stop.kind, target.kind, entry.placed_at, entry.placed_at)
            or (sl.quantity, tp.quantity) != (entry.quantity, entry.quantity)
            or (sl.symbol, tp.symbol, sl.side, tp.side) != (stop.symbol, target.symbol, stop.side, target.side)):
        return panel
    effective = replace(entry, stop_loss=sl.stop_trigger, take_profit=tp.limit_price)
    return replace(panel, orders=tuple(effective if r.order_id == entry.order_id else r for r in panel.orders))


def stop_only(pair: order_ids.Bracket, audit: dict[str, Any]) -> order_ids.Bracket:
    return replace(pair, entry=replace(pair.entry, stop_loss=audit["stop_price"]),
                   stop=replace(pair.stop, stop_trigger=audit["stop_price"]))


def _separate_view(panel: OrderPanel, pair: order_ids.Bracket, audit: dict[str, Any]) -> OrderPanel:
    """Normalize only a stale parent. Never change either child, including during a manual close."""
    if not audit.get("stop_attempted") or panel.protection_columns:
        return panel
    rows = {r.order_id: r for r in panel.orders}
    parent, sl, tp = (rows.get(key) for key in pair.ids)
    if not parent or not sl or not tp or len(rows) != len(panel.orders):
        return panel
    old = pair.stop.stop_trigger, pair.target.limit_price
    intermediate = audit["stop_price"], old[1]
    final = audit["stop_price"], audit["target_price"]
    if ((parent.stop_loss, parent.take_profit) not in (old, intermediate)
            or (sl.stop_trigger, tp.limit_price) not in (intermediate, final)
            or parent.fill_price != pair.entry.fill_price or parent.symbol != pair.stop.symbol
            or parent.quantity != pair.entry.quantity or sl.symbol != parent.symbol or tp.symbol != parent.symbol):
        return panel
    normalized = replace(parent, stop_loss=sl.stop_trigger, take_profit=tp.limit_price)
    return replace(panel, orders=tuple(normalized if r == parent else r for r in panel.orders))


class _Blocked(ValueError):
    """An allow-listed reason only. Never put provider text or account details in the log."""


def _require(condition: bool, reason: str = "editor_unverified") -> None:
    if not condition:
        raise _Blocked(reason)


def _unique(items: list[Any], reason: str = "editor_unverified") -> Any:
    _require(len(items) == 1, reason)
    return items[0]


def _same_ledger(first: OrderPanel, second: OrderPanel) -> bool:
    """A sort is harmless only if every full row survives under its own unique ID."""
    if (replace(first, orders=()) != replace(second, orders=())
            or not first.orders or len(first.orders) != len(second.orders)):
        return False
    left = {r.order_id: r for r in first.orders}
    right = {r.order_id: r for r in second.orders}
    return (len(left) == len(first.orders) and len(right) == len(second.orders)
            and all(key.strip() for key in left) and left == right)


def _stop_row(desktop: TradingViewDesktop, table: Any, order_id: str) -> tuple[Any, int]:
    """Find one direct ID cell in one direct row, ignoring nested text with the same name."""
    row_type = desktop.auto.ControlType.DataItemControl
    first = getattr(table, "GetFirstChildControl", None)
    if callable(first):
        # GetChildren walks all siblings over COM, even if only the header is needed.
        header = first()
        while header is not None and header.ControlType != row_type:
            header = header.GetNextSiblingControl()
    else:
        header = next((r for r in table.GetChildren() if r.ControlType == row_type), None)
    _require(header is not None, "ledger_changed")
    columns = [c.AutomationId for c in header.GetChildren()]
    _require(columns.count("id") == 1, "ledger_changed")
    index = columns.index("id")
    same = desktop.auto.ControlsAreSame
    candidates: list[Any] = []
    for cell in desktop._named(table, order_id):
        parent = cell.GetParentControl()
        if parent is None or parent.ControlType != row_type or same(parent, header):
            continue
        ancestor = parent.GetParentControl()
        if ancestor is None or not same(ancestor, table):
            continue
        fields = parent.GetChildren()
        if index < len(fields) and same(fields[index], cell) and fields[index].Name.strip() == order_id:
            candidates.append(parent)
    return _unique(candidates, "ledger_changed"), index


def _scroll_pattern(auto: Any, control: Any, kind: str) -> Any:
    """Chrome can expose ScrollItem on a button without a typed Python accessor."""
    typed = getattr(control, f"Get{kind}", None)
    if typed is not None:
        return typed()
    pattern = getattr(getattr(auto, "PatternId", None), kind, None)
    getter = getattr(control, "GetPattern", None)
    return getter(pattern) if getter is not None and pattern is not None else None


def _reveal_exit(desktop: TradingViewDesktop, table: Any, row: Any, index: int, edit: Any,
                 order_id: str, leg: str, valid: Callable[[], bool], audit: dict[str, Any]) -> None:
    """Scroll only inside the proven Orders grid. Never use the mouse wheel or change focus."""
    cells = row.GetChildren()
    _require(index < len(cells) and _name(cells[index]) == order_id, "ledger_changed")
    auto = desktop.auto
    key = "edit_scroll_requested" if leg == "stop" else "target_scroll_requested"
    history = audit.setdefault(f"{leg}_scroll", [])
    # Prefer the actual action over the whole row in a partially clipped viewport.
    # A provider can acknowledge an ineffective scroll. Try another anchor on the
    # next lookup only after the caller has independently re-read the ledger.
    for label, item in (("button", edit), ("row", row), ("id", cells[index])):
        if item is None or label in history:
            continue
        scroll = _scroll_pattern(auto, item, "ScrollItemPattern")
        if scroll is not None:
            valid()
            history.append(label)
            audit[key] = True
            scroll.ScrollIntoView(waitTime=0)
            return

    # Some providers implement only vertical Scroll on the grid itself.
    # When the direction is ambiguous (including a real overlay), do nothing.
    scroll = _scroll_pattern(auto, table, "ScrollPattern")
    if scroll is None or not scroll.VerticallyScrollable:
        return
    viewport = table.BoundingRectangle
    rect = (edit if edit is not None else row).BoundingRectangle
    if rect.bottom <= rect.top:
        return
    middle = (rect.top + rect.bottom) // 2
    if middle >= viewport.bottom:
        amount = auto.ScrollAmount.SmallIncrement
    elif middle < viewport.top:
        amount = auto.ScrollAmount.SmallDecrement
    else:
        return
    valid()
    history.append("grid_down" if middle >= viewport.bottom else "grid_up")
    audit[key] = True
    scroll.Scroll(auto.ScrollAmount.NoAmount, amount, waitTime=0)


def _price_fields(fields: list[Any], types: Any, binding: ChartBinding, side: Side, fill: float,
                  sl: int, tp: int, *, initial: bool) -> tuple[Any, Any, Any]:
    """Trading panel shows a combined fill header and prices with independent tick readouts."""
    nodes = [n for n in fields if visible(n)]
    texts = [_name(n) for n in nodes if n.ControlType == types.TextControl]
    direction = "Long" if side == "BUY" else "Short"
    headers = [s for s in texts if "@" in s]
    _require(texts.count(binding.symbol) == 1 and _unique(headers) in
             {f"{direction} {binding.quantity} @ {fill:,.2f}", f"{direction} {binding.quantity} @ {fill:.2f}"})
    tick = _unique([i for i, s in enumerate(texts) if s == "Tick value"])
    position_cents = desktop_risk.TICK_CENTS["NQ"] * int(binding.quantity)
    _require(texts[tick + 1:tick + 3] == [f"{position_cents / 100:.2f}", "USD"])
    buttons = [n for n in nodes if n.ControlType == types.ButtonControl]
    confirm = _unique([n for n in buttons if _name(n) == "Confirm"])
    _require(not initial or not confirm.IsEnabled)
    _unique([n for n in buttons if _name(n) == "Discard"])
    _require([_name(n) for n in buttons if _name(n).startswith(("Take profit", "Stop loss"))]
             == ["Take profit price", "Stop loss price"])
    _require([_name(n) for n in buttons if re.search(r"\bticks?$", _name(n))]
             == [f"{tp} ticks", f"{sl} ticks"])
    start = _unique([i for i, n in enumerate(nodes) if n.ControlType == types.TextControl and _name(n) == "Exits"])
    switches = [i for i, n in enumerate(nodes) if _is_switch(n, types)]
    _require(len(switches) == 2 and start < switches[0])
    _require(sum(n.ControlType == types.EditControl for n in nodes) == 2)

    def leg(chunk: list[Any], label: str, ticks: int, price: float) -> Any:
        label_at = _unique([i for i, n in enumerate(chunk) if _name(n) == label])
        edit_at = _unique([i for i, n in enumerate(chunk) if n.ControlType == types.EditControl])
        ticks_at = _unique([i for i, n in enumerate(chunk) if _name(n) == f"{ticks} ticks"])
        _require(0 < label_at < edit_at < ticks_at)
        field = original(chunk[edit_at])
        _require(_Leg(original(chunk[0]), field, None, position_cents, "USD").enabled())
        pattern = field.GetValuePattern()
        _require(field.IsEnabled and not pattern.IsReadOnly and pattern.Value in {f"{price:.2f}", f"{price:,.2f}"})
        return field

    sign = 1 if side == "BUY" else -1
    target = leg(nodes[switches[0]:switches[1]], "Take profit price", tp, fill + sign * tp * .25)
    stop = leg(nodes[switches[1]:], "Stop loss price", sl, fill - sign * sl * .25)
    return stop, target, original(confirm)


def _single_fields(desktop: TradingViewDesktop, doc: Any, binding: ChartBinding, pane_id: tuple[int, ...],
                   pair: order_ids.Bracket, leg: str, price: float, initial: bool) -> tuple[Any, Any, Any]:
    """A broker Modify Order form has one price, separate Units and no Buy/Sell submit."""
    types = desktop.auto.ControlType
    pane = _unique(desktop._named(doc, "Trading panel"))
    root = _unique(desktop._named(doc, "Order ticket"))
    _require(bool(pane_id) and _runtime_id(pane) == pane_id and visible(pane) and visible(root)
             and not desktop._named(doc, "Position ticket")
             and desktop.auto.ControlsAreSame(root, _unique(desktop._named(pane, "Order ticket"))))
    labels = [_name(n) for n in leg_nodes(desktop, pane, types.TextControl) if visible(n)]
    row = pair.stop if leg == "stop" else pair.target
    source = row.stop_trigger if leg == "stop" else row.limit_price
    _require(source is not None and row.quantity == binding.quantity)
    kinds = ("Stop", "Stop Loss") if leg == "stop" else ("Limit", "Take Profit")
    header = _unique([s for s in labels if "@" in s])
    _require(header in {f"{row.side.title()} {kind} {row.quantity} @ {value}"
                        for kind in kinds for value in (f"{source:,.2f}", f"{source:.2f}")})
    symbols = [s.removeprefix("CME_MINI:") for s in labels if re.fullmatch(
        r"(?:CME_MINI:)?[A-Z]+[FGHJKMNQUVXZ]\d{1,4}", s)]
    _require(all(s in ticket_symbols(binding.symbol) for s in symbols))
    fields = [n for n in leg_nodes(desktop, root, types.TextControl, types.ButtonControl,
                                  types.EditControl, types.CheckBoxControl) if visible(n)]
    texts = [_name(n) for n in fields if n.ControlType == types.TextControl]
    tick = _unique([i for i, s in enumerate(texts) if s == "Tick value"])
    cents = desktop_risk.TICK_CENTS["NQ"] * int(binding.quantity)
    _require(texts[tick + 1:tick + 3] == [f"{cents / 100:.2f}", "USD"])
    _require(texts.count("Price") == 1 and "Units" in texts and "Exits" not in texts)
    edits = [i for i, n in enumerate(fields) if n.ControlType == types.EditControl]
    _require(len(edits) == 2 and not any(n.ControlType == types.CheckBoxControl for n in fields))
    price_index = next(i for i, n in enumerate(fields) if _name(n) == "Price")
    units_index = next(i for i, n in enumerate(fields) if _name(n) == "Units")
    _require(price_index < edits[0] < units_index < edits[1])
    field, quantity = (original(fields[i]) for i in edits)
    value = field.GetValuePattern()
    _require(quantity.AutomationId == "quantity-field" and quantity.GetValuePattern().Value == binding.quantity
             and field.AutomationId != "quantity-field" and field.IsEnabled and not value.IsReadOnly
             and value.Value in {f"{price:.2f}", f"{price:,.2f}"})
    buttons = [n for n in fields if n.ControlType == types.ButtonControl]
    _require(not any(re.match(r"^(Buy|Sell|Cancel|Reverse|Close|Place|Submit|Market)\b", _name(n), re.I)
                     for n in buttons))
    confirm = original(_unique([n for n in buttons if _name(n) == "Confirm"]))
    _unique([n for n in buttons if _name(n) == "Discard"])
    _require(bool(confirm.IsEnabled) != initial and bool(_runtime_id(root)))
    return root, field, confirm


def _edit_pair(desktop: TradingViewDesktop, binding: ChartBinding, side: Side, handle: TicketHandle,
               panel: OrderPanel, pair: order_ids.Bracket, check: dict[str, Any], current: Callable[[], bool],
               audit: dict[str, Any]) -> None:
    """Start from the exact Working stop. Never cancel, replace, drag or submit a new order."""
    audit["stage"] = "input_stamp"
    stamp = handle.input_stamp
    _require(current(), "guard_cancelled")
    _require(stamp is not None and stamp == _input_stamp(), "manual_input")
    with desktop.auto.UIAutomationInitializerInThread():
        audit["stage"] = "chart"
        hwnd, window, address = desktop._foreground()
        _require(hwnd == binding.window and desktop._page(address) == binding.page, "chart_changed")
        doc = desktop._document(window, binding.page)
        types = desktop.auto.ControlType

        def valid() -> bool:
            _require(current(), "guard_cancelled")
            _require(desktop._chart_matches(binding), "chart_changed")
            # The foreground check crosses the provider boundary. A slow
            # response must not extend the guard or mask intervening input.
            _require(stamp == _input_stamp(), "manual_input")
            _require(current(), "guard_cancelled")
            return True

        def unchanged() -> None:
            valid()
            desktop._bound_buttons(binding)
            _require(_same_ledger(panel, desktop._order_panel(doc)), "ledger_changed")
            valid()

        audit["stage"] = "check_ledger"
        unchanged()

        def check_ticket() -> None:
            audit["stage"] = "check_ticket"
            root = _unique(desktop._named(doc, "Order ticket"), "ticket_unverified")
            _require(_runtime_id(root) == handle.runtime_id and visible(root) and _idle(desktop, root),
                     "ticket_unverified")
            _require(not desktop._named(doc, "Modify position", "Modify Position", "Position ticket"),
                     "ticket_unverified")

        check_ticket()
        # Only the very panel containing our idle order ticket may turn into
        # a price editor. A generic Confirm elsewhere is never a candidate.
        panes = desktop._named(doc, "Trading panel")
        pane_id: tuple[int, ...] = ()
        if len(panes) == 1 and visible(panes[0]):
            owned = desktop._named(panes[0], "Order ticket")
            if (len(owned) == 1 and _runtime_id(owned[0]) == handle.runtime_id
                    and not desktop._named(panes[0], "Confirm", "Discard")):
                pane_id = _runtime_id(panes[0])

        # An ID cell can appear before the actions in a redrawn grid. Resolve
        # the exact stop again each time. No Invoke or price edit in this loop.
        def locate_opener(can_scroll: bool, leg: str = "stop") -> Any:
            order_id = pair.stop.order_id if leg == "stop" else pair.target.order_id
            audit["stage"] = f"locate_{leg}"
            audit["lookup_leg"] = leg
            table = _unique([t for t in desktop._typed(doc, types.TableControl, types.DataGridControl)
                             if visible(t)], "ledger_changed")
            row, index = _stop_row(desktop, table, order_id)
            audit["stage"] = "locate_edit"
            buttons = [b for b in desktop._typed(row, types.ButtonControl)
                       if _name(b).casefold() in {"modify order…", "modify order...", "modify position…",
                                                  "modify position..."}]
            _require(len(buttons) <= 1, "editor_unavailable")
            def reveal(item: Any) -> None:
                if can_scroll:
                    _reveal_exit(desktop, table, row, index, item, order_id, leg, valid, audit)

            if not buttons:
                audit["edit_lookup_issue"] = "missing"
                reveal(None)
                return None
            edit = buttons[0]
            if not visible(edit):
                audit["edit_lookup_issue"] = "offscreen"
                reveal(edit)
                return None
            try:
                desktop._button_point(binding, edit)
            except ChartNotForeground:
                raise
            except DesktopBlocked:
                audit["edit_lookup_issue"] = "covered_or_disabled"
                # A clipped row often has a nonempty rectangle and IsOffscreen=False.
                # Only a successful hit test on a fresh lookup permits an Invoke.
                if edit.IsEnabled:
                    reveal(edit)
                return None
            fields = desktop._order_cell_names([row])[0]
            _require(index < len(fields) and fields[index] == order_id, "ledger_changed")
            pattern = edit.GetInvokePattern()
            if pattern is None:
                audit["edit_lookup_issue"] = "no_invoke"
            return pattern

        opener = None
        for attempt in range(MAX_EDIT_LOOKUP_RETRIES + 1):
            if attempt:
                audit["edit_lookup_retries"] = attempt
                time.sleep(.05)
                audit["stage"] = "check_ledger"
                unchanged()
                check_ticket()
            try:
                opener = locate_opener(attempt < MAX_EDIT_LOOKUP_RETRIES)
            except Exception as exc:
                if isinstance(exc, (_Blocked, DesktopBlocked)) or not (
                        isinstance(exc, (OSError, RuntimeError)) or isinstance(getattr(exc, "hresult", None), int)):
                    raise
                audit["edit_lookup_issue"] = "provider_error"
            if opener is not None:
                break
        if opener is None:
            raise _Blocked("editor_unavailable")
        valid()
        audit["stage"] = "open_editor"
        audit["status"] = "editor_unverified"
        _require(bool(opener.Invoke(waitTime=0)), "editor_unavailable")
        # Remember only the panel which owned the original idle ticket. A
        # failed editor lookup cannot grant permission to change its contents.
        handle.opened_panel_id = pane_id or None
        # An editor which cannot prove its identity is left untouched for inspection.
        # Chromium can redraw the panel after the invoke returns. Wait for
        # the paired form only, within the existing overall quote/age guard.
        retries = 0

        def read_editor(read: Callable[[], _ReadResult], until: float | None = None) -> _ReadResult:
            """Retry read-only UIA failures across a redraw. Never replay an action."""
            nonlocal retries
            while True:
                try:
                    valid()
                    return read()
                except (_Blocked, DesktopBlocked):
                    raise
                except Exception as exc:
                    if not (isinstance(exc, (OSError, RuntimeError)) or isinstance(getattr(exc, "hresult", None), int)):
                        raise
                    if retries >= MAX_EDITOR_READ_RETRIES or (until is not None and time.monotonic() + .05 >= until):
                        raise
                    retries += 1
                    audit["editor_read_retries"] = retries
                    time.sleep(.05)
                    if until is not None:
                        _require(time.monotonic() < until, "editor_unavailable")

        def locate() -> tuple[list[Any], bool]:
            forms = desktop._named(doc, "Position ticket")
            if not forms and pane_id:
                roots = desktop._named(doc, "Order ticket")
                if roots:
                    if (panel.id_columns and len(roots) == 1 and desktop._named(roots[0], "Confirm")
                            and desktop._named(roots[0], "Discard")):
                        return roots, False
                    return [], False
                forms = [p for p in desktop._named(doc, "Trading panel")
                         if _runtime_id(p) == pane_id and desktop._named(p, "Confirm") and desktop._named(p, "Discard")]
                return forms, bool(forms)
            return forms, False

        deadline = time.monotonic() + 1.2
        audit["stage"] = "identify_editor"
        while True:
            forms, price_form = read_editor(locate, deadline)
            if forms or time.monotonic() >= deadline:
                break
            time.sleep(.05)
        editor = _unique(forms, "editor_unavailable")
        identity = _runtime_id(editor)
        if _name(editor) == "Order ticket":
            _require(panel.id_columns and bool(identity) and bool(pane_id))
            audit["editor_format"] = "separate_prices"
            handle.price_panel_id = pane_id

            def amend_one(leg: str, previous: float, wanted: float, ledger: OrderPanel) -> None:
                audit["stage"] = f"verify_{leg}_form"
                root, field, confirm = read_editor(lambda: _single_fields(
                    desktop, doc, binding, pane_id, pair, leg, previous, True))
                if leg == "stop":
                    _require(_runtime_id(root) == identity)
                same = desktop.auto.ControlsAreSame

                def recheck(price: float, initial: bool) -> None:
                    valid()
                    desktop._bound_buttons(binding)
                    _require(_same_ledger(ledger, desktop._order_panel(doc)), "ledger_changed")
                    form, edit, button = read_editor(lambda: _single_fields(
                        desktop, doc, binding, pane_id, pair, leg, price, initial))
                    _require(same(root, form) and same(field, edit) and same(confirm, button))
                    valid()

                recheck(previous, True)
                audit["stage"] = f"edit_{leg}"
                pattern = field.GetValuePattern()
                valid()
                _require(bool(pattern.SetValue(f"{wanted:.2f}", waitTime=0)))
                audit["stage"] = f"verify_{leg}"
                recheck(wanted, False)
                desktop._button_point(binding, confirm)
                _require(_name(confirm) == "Confirm" and confirm.IsEnabled)
                invoke = confirm.GetInvokePattern()
                _require(invoke is not None and not audit.get(f"{leg}_attempted"))
                valid()
                audit.update(stage=f"submit_{leg}", status="amendment_unconfirmed", amendment_attempted=True)
                audit[f"{leg}_attempted"] = True
                # An exception can follow a delivered Invoke. Never repeat it.
                invoke.Invoke(waitTime=0)

            amend_one("stop", check["stop_price"], check["expected_stop_price"], panel)
            audit["stage"] = "verify_stop_readback"
            intermediate = stop_only(pair, audit)
            expected = anchored(pair, check)

            def updated(bracket: order_ids.Bracket) -> OrderPanel:
                return replace(panel, orders=tuple(
                    replace(r, stop_loss=bracket.stop.stop_trigger, take_profit=bracket.target.limit_price)
                    if r.order_id == pair.entry.order_id else bracket.stop if r == pair.stop else
                    bracket.target if r == pair.target else r for r in panel.orders))

            for _ in range(4):
                valid()
                changed = desktop._order_panel(doc)
                if not _same_ledger(panel, changed):
                    break
                time.sleep(.075)
            projected = paired_view(changed, pair, audit)
            if _same_ledger(updated(expected), projected):
                return  # Provider already moved both. Outer readback is still mandatory.
            _require(_same_ledger(updated(intermediate), projected), "ledger_changed")
            _require(_same_ledger(changed, desktop._order_panel(doc)), "ledger_changed")
            audit["stop_verified"] = True
            audit["stage"] = "locate_target"

            def ready() -> bool:
                valid()
                if desktop._named(doc, "Position ticket", "Confirm", "Discard"):
                    return False
                roots = desktop._named(doc, "Order ticket")
                if not roots:
                    return not desktop._find(doc, desktop.auto.PropertyId.AutomationIdProperty,
                                             "quantity-field", "order-type-tabs")
                return (len(roots) == 1 and _idle(desktop, roots[0]) and any(
                    _runtime_id(p) == pane_id for p in desktop._named(doc, "Trading panel")))

            wait_until = time.monotonic() + 1.2
            while not ready():
                _require(time.monotonic() < wait_until, "editor_unavailable")
                time.sleep(.05)
            for attempt in range(MAX_EDIT_LOOKUP_RETRIES + 1):
                if attempt:
                    audit["target_lookup_retries"] = attempt
                _require(ready(), "editor_unavailable")
                _require(_same_ledger(changed, desktop._order_panel(doc)), "ledger_changed")
                target_opener = locate_opener(attempt < MAX_EDIT_LOOKUP_RETRIES, "target")
                if target_opener is not None:
                    break
                time.sleep(.05)
            _require(target_opener is not None and ready(), "editor_unavailable")
            desktop._bound_buttons(binding)
            valid()
            _require(bool(target_opener.Invoke(waitTime=0)), "editor_unavailable")
            wait_until = time.monotonic() + 1.2
            while not read_editor(locate, wait_until)[0]:
                _require(time.monotonic() < wait_until, "editor_unavailable")
                time.sleep(.05)
            amend_one("target", check["target_price"], check["expected_target_price"], changed)
            return
        _require(bool(identity) and identity != handle.runtime_id)
        # A broker may render NQH7 on both the bound exit rows and the
        # editor. Only allow the alias already verified on this exact pair.
        symbols = {binding.symbol}
        if panel.id_columns and pair.stop.symbol == pair.target.symbol:
            alias = pair.stop.symbol.removeprefix("CME_MINI:")
            if alias in ticket_symbols(binding.symbol):
                symbols.add(alias)
        editor_symbol: str | None = None
        ticket = _Ticket(desktop, binding, valid, doc, side, verified_symbol=binding.symbol)
        fill = check["fill_price"]

        def inspect_once(sl: int, tp: int, initial: bool) -> tuple[Any, Any, Any]:
            nonlocal editor_symbol
            form = _unique(desktop._named(doc, "Trading panel" if price_form else "Position ticket"))
            _require(visible(form) and _runtime_id(form) == identity)
            # Only this single inspection shares a structural read. Both native
            # field values and amount controls are read afresh after each edit.
            fields = ticket._ticket_nodes(form)
            texts = [_name(n) for n in fields if n.ControlType == types.TextControl and visible(n)]
            symbol = _unique([s for s in texts if re.fullmatch(r"M?NQ[HMUZ]\d{1,4}", s)])
            _require(symbol in symbols and editor_symbol in (None, symbol))
            editor_symbol = symbol
            ticket.verified_symbol = symbol
            if price_form:
                _require(not desktop._named(doc, "Position ticket", "Order ticket"))
                result = _price_fields(fields, types, replace(binding, symbol=symbol), side, fill, sl, tp,
                                       initial=initial)
                valid()
                return result
            _require([s for s in texts if s in {"Long", "Short"}]
                     == ["Long" if side == "BUY" else "Short"])
            units = _unique([i for i, name in enumerate(texts) if name == "Units"])
            _require(units + 1 < len(texts) and texts[units + 1] == binding.quantity)
            avg = _unique([i for i, name in enumerate(texts) if name in {"Avg fill price", "Avg price",
                                                                        "Average price", "Entry price"}])
            _require(avg + 1 < len(texts) and texts[avg + 1] in {f"{fill:,.2f}", f"{fill:.2f}"})
            _require(len([n for n in fields if n.ControlType == types.EditControl and visible(n)]) == 2)
            submit = _unique([n for n in fields if n.ControlType == types.ButtonControl and visible(n)
                              and _name(n).casefold() == "modify position"])
            target, stop = ticket._legs(fields)
            _require(stop.verified(sl) and target.verified(tp))
            valid()
            return stop.field, target.field, original(submit)

        def inspect(sl: int, tp: int, *, initial: bool = False) -> tuple[Any, Any, Any]:
            return read_editor(lambda: inspect_once(sl, tp, initial))

        # Both original prices, tick counts and USD amounts must agree. Both
        # edits stay local to a single form until the final guarded action.
        ticks = desktop_risk.FIXED_TICKS
        audit["stage"] = "verify_original_exits"
        audit["editor_format"] = "paired_prices" if price_form else "paired_ticks"
        stop, _, _ = inspect(check["stop_ticks"], check["target_ticks"], initial=True)
        if price_form:
            handle.price_panel_id = identity
        if retries or audit.get("edit_lookup_retries"):
            # A fresh form after a provider error may belong to a position
            # which has already closed. Recheck all orders before either edit.
            audit["stage"] = "recheck_after_editor_retry"
            unchanged()
            stop, _, _ = inspect(check["stop_ticks"], check["target_ticks"], initial=True)
        audit["stage"] = "edit_stop"
        stop_field = stop.GetValuePattern()
        valid()
        _require(bool(stop_field.SetValue(f"{check['expected_stop_price']:.2f}" if price_form else str(ticks), waitTime=0)))
        audit["stage"] = "verify_stop"
        _, target, _ = inspect(ticks, check["target_ticks"])
        audit["stage"] = "edit_target"
        target_field = target.GetValuePattern()
        valid()
        _require(bool(target_field.SetValue(f"{check['expected_target_price']:.2f}" if price_form else str(ticks), waitTime=0)))
        audit["stage"] = "verify_edited_ledger"
        unchanged()
        audit["stage"] = "verify_edited_exits"
        _, _, modify = inspect(ticks, ticks)
        audit["stage"] = "final_ledger"
        unchanged()
        audit["stage"] = "final_editor"
        _, _, final = inspect(ticks, ticks)
        _require(desktop.auto.ControlsAreSame(final, modify))
        desktop._button_point(binding, modify)
        _require(_name(modify).casefold() == ("confirm" if price_form else "modify position") and modify.IsEnabled)
        invoke = modify.GetInvokePattern()
        _require(invoke is not None)
        valid()
        audit["stage"] = "submit"
        audit["status"] = "amendment_unconfirmed"
        audit["amendment_attempted"] = True
        # Invoke the scoped Modify Position control. A timeout might mean
        # success. Never repeat this call or assume either price was accepted.
        invoke.Invoke(waitTime=0)


def align(desktop: TradingViewDesktop, binding: ChartBinding, contract: Contract, side: Side,
          handle: TicketHandle, before: OrderPanel, initial: OrderPanel, pair: order_ids.Bracket,
          risk: dict[str, Any], check: dict[str, Any], audit: dict[str, Any],
          current: Callable[[], bool]) -> tuple[OrderPanel, order_ids.Bracket] | None:
    """The only success condition is two fresh, complete, identical Working ledgers."""
    if initial.flat or pair.exit_order is not None:
        audit["status"] = "closed"
        return None
    audit["stage"] = "check_dispatch"
    started = time.monotonic()
    try:
        _require(current(), "guard_cancelled")
        _require(handle.native_attempted and bool(handle.runtime_id) and not handle.draft_aborted
                 and not handle.close_requested and not audit.get("amendment_attempted"), "ticket_unverified")
        audit["stage"] = "check_pair"
        expected = anchored(pair, check)
        plan = desktop_risk.plan(contract, binding.quantity, None, nq_fixed_30=True)
        _require(plan is not None and contract.instrument == "NQ"
                 and desktop_risk.translated_fixed_pair(risk, check)
                 and order_ids.reconcile(before, initial, binding, side, pair, timed=initial.protection_columns) == pair
                 and not desktop_risk.measure(contract, side, expected.entry, plan, nq_fixed_30=True)["issue"],
                 "ledger_changed")
        # Some providers publish the average fill before updating the children.
        audit["stage"] = "refresh_orders"
        panel = desktop.order_panel(binding, None)
        _require(current(), "guard_cancelled")
        if _same_ledger(initial, panel):
            try:
                _edit_pair(desktop, binding, side, handle, panel, pair, check, current, audit)
            except Exception:
                if not audit.get("amendment_attempted"):
                    raise
                # A timeout after Invoke is ambiguous. Only read the ledger.
                audit["submit_response_uncertain"] = True
            audit["stage"] = "await_readback"
            for _ in range(3):
                _require(current(), "guard_cancelled")
                time.sleep(.075)
                panel = desktop.order_panel(binding, None)
                if not _same_ledger(initial, panel):
                    break
            else:
                raise _Blocked("submit_unconfirmed")
        audit["stage"] = "verify_readback"
        _require(current(), "guard_cancelled")
        _require(panel.positions == 1 and panel.id_columns == initial.id_columns
                 and panel.protection_columns == initial.protection_columns, "ledger_changed")
        view = paired_view(panel, pair, audit)
        actual = order_ids.reconcile(before, view, binding, side, expected, timed=panel.protection_columns)
        if actual is None or actual != expected:
            raise _Blocked("ledger_changed")
        audit["stage"] = "confirm_readback"
        _require(current(), "guard_cancelled")
        _require(_same_ledger(panel, desktop.order_panel(binding, None)), "ledger_changed")
        _require(current(), "guard_cancelled")
        if view is not panel:
            audit["parent_kept_original_prices"] = True
        audit.update(status="verified", stage="verified", verified_working_reads=2,
                     method="separate_editors" if audit.get("editor_format") == "separate_prices"
                     else "paired_editor" if audit.get("amendment_attempted") else "provider_refresh")
        return panel, actual
    except _Blocked as exc:
        audit.setdefault("reason", str(exc))
    except (order_ids.Unlinked, OrderPanelUnavailable):
        audit.setdefault("reason", "ledger_changed")
    except ChartNotForeground:
        audit.setdefault("reason", "chart_changed")
    except DesktopBlocked:
        if audit["stage"] in {"check_ledger", "verify_edited_ledger", "final_ledger"}:
            audit.setdefault("reason", "chart_changed")
        else:
            audit.setdefault("reason", "editor_unavailable" if audit["stage"] == "locate_edit" else "editor_unverified")
    except Exception:
        audit.setdefault("reason", "provider_error")
    finally:
        audit["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    return None
