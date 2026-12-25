import json
import os
import sys
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn

if TYPE_CHECKING:
    from fastapi import FastAPI

HOST = "127.0.0.1"
PORT = 8765


def tradingview_app() -> "FastAPI":
    if Path("var/observe-short-retests.enabled").is_file():
        from aht.short_retest_workstation import create_app
    else:
        from aht.lean import create_app
    app = create_app()
    if os.name == "nt" and not sys.argv[1:] == ["--check-ticket-once"]:
        from aht.desktop_alerts import DesktopAlerts

        app.state.desktop_alerts = DesktopAlerts(Path("var/desktop-alerts.disabled"))
    # Only the explicit diagnostic launcher requests a single non-submitting preflight.
    if sys.argv[1:] == ["--check-ticket-once"]:
        app.state.check_ticket_once = True
    return app


def main() -> int:
    url = f"http://{HOST}:{PORT}"
    # Windows can take just over two seconds to report a refused loopback connection.
    connection = HTTPConnection(HOST, PORT, timeout=5)
    try:
        connection.connect()
    except ConnectionRefusedError:
        pass
    except OSError as error:
        print(f"Could not check {url}: {error}", file=sys.stderr)
        return 1
    else:
        health = None
        try:
            connection.request("GET", "/api/health")
            response = connection.getresponse()
            if response.status == 200:
                health = json.loads(response.read(4096))
        except (OSError, HTTPException, ValueError):
            pass
        if (
            isinstance(health, dict)
            and health.get("ready") is True
            and health.get("profile") == "lean"
            and health.get("desktop_enabled") is True
        ):
            if sys.argv[1:] == ["--check-ticket-once"]:
                print(
                    f"CHECK NOT STARTED. The existing server at {url} is still running.\n"
                    "No ticket was opened by this check. No timing was collected.\n"
                    "When flat with no active orders, stop the bot in the dashboard, press Ctrl+C "
                    "in the original server window, then open check-tradingview-speed.cmd again.",
                    file=sys.stderr,
                )
                return 1
            print(f"AI HUMAN TRADER is already running at {url}")
            return 0
        print(
            f"Port {PORT} is in use. Stop the current listener before starting AI HUMAN TRADER.",
            file=sys.stderr,
        )
        return 1
    finally:
        connection.close()

    if not Path(".env").is_file() or not Path("apps/web/dist/index.html").is_file():
        print("Setup is incomplete. Run the project installer first.", file=sys.stderr)
        return 1

    os.environ["AHT_TRADINGVIEW_DESKTOP"] = "true"
    if not os.environ.get("AHT_ORIGIN"):
        os.environ["AHT_ORIGIN"] = url
    print(f"Opening the local server at {url}. Press Ctrl+C to stop.", flush=True)
    uvicorn.run(
        tradingview_app,
        factory=True,
        host=HOST,
        port=PORT,
        access_log=False,
        limit_concurrency=64,
        ws_max_size=65536,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
