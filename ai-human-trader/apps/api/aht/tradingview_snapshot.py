"""Single-pass UIA metadata. Every scan is local to one verification."""

from dataclasses import dataclass
from typing import Any

from .tradingview_desktop import (
    ORDER_PANEL_PROBLEM,
    BracketUnavailable,
    DesktopBlocked,
    OrderPanelUnavailable,
    TradingViewDesktop,
)


def _unsupported(exc: Exception) -> bool:
    return isinstance(exc, NotImplementedError) or getattr(exc, "hresult", None) in (
        -2147467263,
        -2147467262,
        -2147220988,  # E_NOTIMPL, E_NOINTERFACE, UIA_E_NOTSUPPORTED
    )


@dataclass(frozen=True, slots=True)
class _GridItem:
    """Read-only header or cell. Visibility is requested only for the zero-order placeholder."""

    Name: str
    AutomationId: str
    BoundingRectangle: Any
    IsOffscreen: bool


@dataclass(frozen=True, slots=True)
class OrderGrid:
    header: _GridItem | None
    columns: list[_GridItem]
    data: list[list[str]]


def _grid_item(element: Any, empty: bool) -> _GridItem:
    offscreen = element.CachedIsOffscreen if empty else True
    if offscreen not in (0, 1, -1):
        raise ValueError("Missing Orders visibility")
    rect = element.CachedBoundingRectangle if empty else None
    if empty and (rect is None or not all(
        isinstance(value, int) for value in (rect.left, rect.top, rect.right, rect.bottom)
    )):
        raise ValueError("Missing Orders bounds")
    return _GridItem(
        element.CachedName or "",
        element.CachedAutomationId or "",
        rect,
        bool(offscreen),
    )


def order_grid(desktop: TradingViewDesktop, table: Any, *, empty: bool) -> OrderGrid | None:
    """One provider read for the direct DataItems and their raw direct children.

    Return None only for unsupported providers. An empty result is distinct from
    an unsupported read and cannot count as evidence of a flat account.
    """
    try:
        api = desktop.client.instance().IUIAutomation
        create = api.CreateCacheRequest
        raw_view = api.RawViewCondition
        find = table.Element.FindAllBuildCache
        ids = desktop.auto.PropertyId
        kind = desktop.auto.ControlType.DataItemControl
        properties = [ids.ControlTypeProperty, ids.NameProperty, ids.AutomationIdProperty]
        if empty:
            properties.extend((ids.BoundingRectangleProperty, ids.IsOffscreenProperty))
    except AttributeError:
        return None
    try:
        request = create()
        request.TreeScope = 3  # Element | Children. Never flatten nested controls into columns.
        request.TreeFilter = raw_view
        request.AutomationElementMode = 0  # None. No native methods or actions on these rows.
        for prop in properties:
            request.AddProperty(prop)
        condition = api.CreatePropertyCondition(ids.ControlTypeProperty, kind)
        rows = find(2, condition, request)  # TreeScope_Children, same order as RawViewWalker.
    except Exception as exc:
        if _unsupported(exc):
            return None
        raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM) from exc
    try:
        header = None
        columns: list[_GridItem] = []
        data: list[list[str]] = []
        for index in range(rows.Length):
            row = rows.GetElement(index)
            if row.CachedControlType != kind:
                raise ValueError("Unexpected Orders row type")
            children = row.GetCachedChildren()
            if index == 0:
                header = _grid_item(row, empty)
                columns = [_grid_item(children.GetElement(i), empty) for i in range(children.Length)]
            else:
                data.append([children.GetElement(i).CachedName.strip() for i in range(children.Length)])
        return OrderGrid(header, columns, data)
    except Exception as exc:
        # Never patch missing cells with data from a different read.
        raise OrderPanelUnavailable(ORDER_PANEL_PROBLEM) from exc


@dataclass(frozen=True, slots=True)
class _Node:
    control: Any
    ControlType: int
    Name: str
    AutomationId: str
    AriaRole: str
    LocalizedControlType: str
    BoundingRectangle: Any
    IsOffscreen: bool
    IsEnabled: bool


def original(node: Any) -> Any:
    """Use native controls for all actions, live pattern reads and amount verification."""
    return node.control if isinstance(node, _Node) else node


def _node(auto: Any, element: Any, types: tuple[int, ...], ticket: bool) -> _Node:
    kind = element.CachedControlType
    if kind not in types:
        raise ValueError("Unexpected control type")
    rect = element.CachedBoundingRectangle
    offscreen, enabled = element.CachedIsOffscreen, element.CachedIsEnabled
    if offscreen not in (0, 1, -1) or enabled not in (0, 1, -1):
        raise ValueError("Incomplete control state")
    # CreateControlFromElement reads CurrentControlType across the process boundary.
    # Use the same constructor and the type returned with this exact element instead.
    control = auto.ControlConstructors[kind](element=element)
    return _Node(
        control,
        kind,
        element.CachedName or "",
        (element.CachedAutomationId or "") if ticket else "",
        (element.CachedAriaRole or "") if ticket else "",
        (element.CachedLocalizedControlType or "") if ticket else "",
        auto.Rect(rect.left, rect.top, rect.right, rect.bottom),
        bool(offscreen),
        bool(enabled),
    )


def leg_nodes(desktop: TradingViewDesktop, root: Any, *types: int) -> list[Any]:
    """Fetch only this scan's structural fields. No property cache survives a ticket mutation."""
    return _nodes(desktop, root, types, ticket=True)


def chart_nodes(desktop: TradingViewDesktop, root: Any, kind: int) -> list[Any]:
    """Chart discovery only. Use original() for native parent, quantity and hit tests."""
    return _nodes(desktop, root, (kind,), ticket=False)


def _nodes(desktop: TradingViewDesktop, root: Any, types: tuple[int, ...], *, ticket: bool) -> list[Any]:
    auto = desktop.auto
    try:
        api = desktop.client.instance().IUIAutomation
        create = api.CreateCacheRequest
        find = root.Element.FindAllBuildCache
        ids = auto.PropertyId
        properties: tuple[int, ...] = (
            ids.ControlTypeProperty,
            ids.NameProperty,
            ids.BoundingRectangleProperty,
            ids.IsOffscreenProperty,
            ids.IsEnabledProperty,
        )
        if ticket:
            properties += (ids.AutomationIdProperty, ids.AriaRoleProperty, ids.LocalizedControlTypeProperty)
        if not hasattr(auto, "Rect") or any(kind not in auto.ControlConstructors for kind in types):
            raise AttributeError("Native UIA wrappers unavailable")
    except AttributeError:
        return desktop._typed(root, *types)

    try:
        condition = api.CreatePropertyCondition(ids.ControlTypeProperty, types[0])
        for kind in types[1:]:
            condition = api.CreateOrCondition(
                condition, api.CreatePropertyCondition(ids.ControlTypeProperty, kind)
            )
        request = create()
        request.TreeScope = 1  # TreeScope_Element, only matching controls
        request.AutomationElementMode = 1  # Full, keep native patterns available
        for prop in properties:
            request.AddProperty(prop)
        elements = find(4, condition, request)  # TreeScope_Descendants, same order as _typed
    except Exception as exc:
        # A provider without cache support can use an entirely fresh ordinary scan.
        if _unsupported(exc):
            return desktop._typed(root, *types)
        if not ticket:
            raise DesktopBlocked("Cannot read chart controls.") from exc
        raise BracketUnavailable("Cannot read exit controls.", "exit_fields") from exc
    try:
        return [_node(auto, elements.GetElement(i), types, ticket) for i in range(elements.Length)]
    except Exception as exc:
        # A partial scan must never be completed with controls from a different read.
        if not ticket:
            raise DesktopBlocked("Incomplete chart controls.") from exc
        raise BracketUnavailable("Incomplete exit controls.", "exit_fields") from exc
