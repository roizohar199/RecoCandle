"""Read the Orders panel or inspect a manually opened draft in a paused workstation."""

import argparse
import json
from urllib.request import urlopen

from aht import desktop_risk
from aht.contracts import paper_contract
from aht.tradingview_desktop import BracketUnavailable, DesktopBlocked, TradingViewDesktop
from aht.tradingview_ticket import inspect_draft


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel-only", action="store_true",
                        help="Check the current panel twice without opening a ticket or restoring tabs.")
    parser.add_argument("--offline-expiry", metavar="YYYY-MM",
                        help="For --panel-only, check a dated NQ chart with the workstation offline.")
    args = parser.parse_args()
    if args.offline_expiry:
        if not args.panel_only:
            parser.error("--offline-expiry requires --panel-only")
        state = {"instrument": "NQ", "expiry": args.offline_expiry}
    else:
        with urlopen("http://127.0.0.1:8765/api/lean/state", timeout=3) as response:
            state = json.load(response)
    if not args.panel_only and (state.get("mode") != "stopped" or state.get("status") != "stopped"):
        print("Stop the workstation before inspecting the draft.")
        return 2
    try:
        desk = TradingViewDesktop(nq_fixed_30=state.get("nq_fixed_30") is True)
        contract = paper_contract(state["instrument"], state["expiry"])
        chart = desk.bind(contract)
        if args.panel_only:
            # No restore callback: read the selected view without interacting with it.
            first = desk.order_panel(chart)
            second = desk.order_panel(chart)
            stable = first == second and desk.bind(contract) == chart
            fixed = desktop_risk.plan(contract, chart.quantity, None, nq_fixed_30=desk.nq_fixed_30)
            ready = stable and second.can_prepare_ticket and fixed is not None
            print(json.dumps(dict(symbol=chart.symbol, quantity=chart.quantity, stable=stable,
                                  fixed_plan=fixed,
                                  positions=second.positions, orders=len(second.orders), flat=second.flat,
                                  empty_placeholder=second.empty_placeholder,
                                  protection_columns=second.protection_columns, id_columns=second.id_columns,
                                  panel_ready=ready)))
            return 0 if ready else 1
        result = inspect_draft(desk, chart)
    except BracketUnavailable as exc:
        print(json.dumps(dict(verified=False, issue=exc.issue)))
        return 1
    except DesktopBlocked as exc:
        print(json.dumps(dict(verified=False, issue=type(exc).__name__, detail=str(exc))))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
