import asyncio
import hmac
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, ValidationError

from .analytics import performance
from .contracts import Config, Model, Source, TickBatch, paper_contract
from .http_security import bounded_body, signature
from .replay import MAX_CSV_BYTES, Speed, demo_ticks, read_ticks
from .runtime import Runtime
from .settings import Settings, configure_logging

COOKIE = "aht_session"
AUTH_LIFETIME = 12 * 3600
NONCE = re.compile(r"[a-f0-9]{32}")
EVIDENCE = re.compile(r"[a-f0-9]{24}-(1h|15m|5m|1m|15s|prior[12])\.png")


class Login(Model):
    token: str = Field(min_length=1, max_length=256)


class Control(Model):
    command: Literal["start", "pause", "resume", "stop", "flatten", "emergency", "reset", "close_replay",
                     "cross_demo_arm", "cross_demo_check"]


def create_app(settings: Settings | None = None, runtime: Runtime | None = None) -> FastAPI:
    configure_logging()
    settings = settings or Settings.from_env()
    secret = settings.ui_token
    allowed_origin = settings.origin
    trader = runtime or Runtime(settings)
    failed_login: list[float] = []
    streams = asyncio.Semaphore(8)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await trader.start()
        try:
            yield
        finally:
            await trader.shutdown()

    app = FastAPI(title="AI Human Trader", version="0.1.0", lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)

    def valid_session(value: str) -> bool:
        instant, _, digest = value.partition(".")
        return (len(instant) == 10 and instant.isascii() and instant.isdecimal()
                and 0 <= int(time.time()) - int(instant) < AUTH_LIFETIME
                and digest.isascii() and hmac.compare_digest(digest, signature(secret, instant.encode())))

    def origin(request: Request) -> None:
        if request.headers.get("origin") != allowed_origin:
            raise HTTPException(403, "Unexpected request origin")

    def require_auth(request: Request) -> None:
        if not valid_session(request.cookies.get(COOKIE, "")):
            raise HTTPException(401, "Local session required")
        if request.method not in ("GET", "HEAD"):
            origin(request)

    authorized = Depends(require_auth)

    @app.middleware("http")
    async def headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/health")
    async def health(response: Response) -> dict[str, Any]:
        if trader.failed:
            response.status_code = 503
        return {"ready": not trader.failed, "live_locked": True}

    @app.post("/api/session", dependencies=[Depends(origin)])
    async def login(request: Request, response: Response) -> dict[str, bool]:
        now = time.time()
        failed_login[:] = [attempt for attempt in failed_login if now - attempt < 60]
        if len(failed_login) >= 10:
            raise HTTPException(429, "Wait one minute to try signing in again")
        try:
            payload = Login.model_validate_json(await bounded_body(request, 2048))
        except ValidationError as error:
            raise HTTPException(400, "Invalid session request") from error
        if not hmac.compare_digest(payload.token.encode(), secret.encode()):
            failed_login.append(now)
            raise HTTPException(401, "Invalid local access token")
        instant = str(int(now))
        response.set_cookie(COOKIE, f"{instant}.{signature(secret, instant.encode())}",
                            max_age=AUTH_LIFETIME, httponly=True, samesite="strict",
                            secure=allowed_origin.startswith("https:"))
        return {"authenticated": True}

    @app.delete("/api/session", dependencies=[authorized])
    async def logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(COOKIE, httponly=True, samesite="strict",
                               secure=allowed_origin.startswith("https:"))
        return {"authenticated": False}

    @app.get("/api/state", dependencies=[authorized])
    async def state() -> dict[str, Any]:
        async with trader.lock:
            return trader.view()

    @app.put("/api/config", dependencies=[authorized])
    async def configure(payload: Config) -> dict[str, Any]:
        try:
            await trader.configure(payload)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return trader.view()

    @app.post("/api/control", dependencies=[authorized])
    async def command(payload: Control) -> dict[str, Any]:
        try:
            await trader.command(payload.command)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return trader.view()

    @app.post("/api/replay/demo", dependencies=[authorized])
    async def demo(speed: Speed = "max") -> dict[str, Any]:
        try:
            await trader.start_replay(demo_ticks(trader.config), 7200, speed, Source.DEMO, False)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return trader.view()

    @app.post("/api/replay/csv", dependencies=[authorized])
    async def replay(request: Request, speed: Speed = "max", analyze: bool = False) -> dict[str, Any]:
        if analyze and (not trader.reasoner.available or not trader.settings.provider_ai_allowed):
            raise HTTPException(409, "OpenAI and authorized provider analysis must be enabled")
        raw = await bounded_body(request, MAX_CSV_BYTES)
        contract = paper_contract(trader.config.instrument, trader.config.contract_expiry)
        try:
            ticks = await asyncio.to_thread(read_ticks, raw, contract)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        if contract != paper_contract(trader.config.instrument, trader.config.contract_expiry):
            raise HTTPException(409, "The selected contract changed during CSV validation")
        try:
            await trader.start_replay(ticks, len(ticks), speed, Source.HISTORICAL, analyze)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return trader.view()

    @app.get("/api/journal", dependencies=[authorized])
    async def journal(kind: Literal["decision", "trade", "execution", "operator", "health", "risk", "replay"] | None = None,
                      limit: Annotated[int, Query(ge=1, le=200)] = 50,
                      before: Annotated[int | None, Query(ge=1)] = None) -> list[dict[str, Any]]:
        return await trader.store.history(kind, limit, before)

    @app.get("/api/analytics", dependencies=[authorized])
    async def analytics() -> dict[str, Any]:
        rows = await trader.store.history("trade", 10_001)
        same_account = [row for row in rows[:10_000] if
                        (row["data"].get("run_id") == trader.run_id if trader.replaying else
                         row["data"].get("run_id") is None)]
        stats = await asyncio.to_thread(performance, same_account)
        stats["history_limit_reached"] = len(rows) > 10_000
        stats["api_cost"] = round(trader.replay_cost if trader.replaying else trader.paper_cost, 6)
        return stats

    @app.get("/api/trade/{trade_id}", dependencies=[authorized])
    async def trade(trade_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[a-f0-9]{24}", trade_id):
            raise HTTPException(404)
        record = await trader.store.get_event("trade-" + trade_id)
        if record is None:
            raise HTTPException(404)
        decision = await trader.store.get_event("ai-" + trade_id)
        return {**record, "decision": decision}

    @app.get("/api/evidence/{name}", dependencies=[authorized])
    async def evidence(name: str) -> FileResponse:
        path = trader.settings.artifact_dir / name
        if not EVIDENCE.fullmatch(name) or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/png")

    @app.post("/api/bridge/ticks")
    @app.post("/api/feed/ticks")
    async def ingest(
        request: Request,
        x_aht_timestamp: Annotated[str, Header()],
        x_aht_nonce: Annotated[str, Header()],
        x_aht_signature: Annotated[str, Header()],
    ) -> dict[str, int]:
        path = request.url.path
        expected_path = "/api/feed/ticks" if trader.data_provider.source == Source.EXTERNAL else "/api/bridge/ticks"
        if path != expected_path:
            raise HTTPException(409, "The selected market feed uses a different ingestion path")
        now = int(time.time())
        if (not re.fullmatch(r"[0-9]{10}", x_aht_timestamp) or abs(now - int(x_aht_timestamp)) > 30
            or not NONCE.fullmatch(x_aht_nonce) or not re.fullmatch(r"[a-f0-9]{64}", x_aht_signature)):
            raise HTTPException(401, "Invalid bridge credentials")
        raw = await bounded_body(request, 131_072)
        message = f"POST\n{path}\n{x_aht_timestamp}\n{x_aht_nonce}\n".encode() + raw
        if not hmac.compare_digest(signature(trader.settings.bridge_secret, message), x_aht_signature):
            raise HTTPException(401, "Invalid bridge credentials")
        try:
            batch = TickBatch.model_validate_json(raw)
        except ValidationError as error:
            raise HTTPException(422, "Invalid market tick batch") from error
        if not await trader.store.claim_nonce(x_aht_nonce, now):
            raise HTTPException(409, "Bridge request already processed")
        try:
            await trader.bridge(batch)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"accepted": len(batch.ticks)}

    @app.websocket("/api/stream")
    async def stream(socket: WebSocket) -> None:
        session = socket.cookies.get(COOKIE, "")
        if socket.headers.get("origin") != allowed_origin or not valid_session(session) or streams.locked():
            await socket.close(code=1008)
            return
        async with streams:
            await socket.accept()
            try:
                while valid_session(session):
                    async with trader.lock:
                        snapshot = trader.view()
                    await asyncio.wait_for(socket.send_json(snapshot), timeout=2)
                    await asyncio.sleep(0.45)
            except (OSError, RuntimeError, TimeoutError, WebSocketDisconnect):
                return
            await socket.close(code=1008)

    static = Path("apps/web/dist")
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="dashboard")
    return app
