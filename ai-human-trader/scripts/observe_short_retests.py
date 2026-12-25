"""Start the NQ observation desk with no TradingView execution adapter."""

from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import uvicorn

from aht.lean import LeanSettings, create_app
from aht.short_retest_observation import ShortRetestDesk


def observation_app():
    settings = replace(LeanSettings.from_env(), desktop_enabled=False, entry_strategy="chart")
    desk = ShortRetestDesk(settings, Path("var/live-short-retest-observation.jsonl"))
    app = create_app(settings, desk)
    app.add_api_route("/api/lean/short-retest-observation", desk.observation_state, methods=["GET"])
    # Ensure the API route is matched before the existing catch-all for the web assets.
    static_at = next((i for i, route in enumerate(app.router.routes) if route.name == "workspace"), None)
    if static_at is not None:
        app.router.routes.insert(static_at, app.router.routes.pop())
    base_context = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with base_context(application):
                yield
        finally:
            await desk.close_review()

    app.router.lifespan_context = lifespan
    return app


if __name__ == "__main__":
    uvicorn.run(observation_app(), host="127.0.0.1", port=8765, access_log=False, limit_concurrency=64)
