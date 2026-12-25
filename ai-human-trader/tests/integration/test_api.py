import json
import time
from dataclasses import replace
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from aht.api import create_app, signature


async def test_auth_websocket_live_lock_and_hmac(settings, provision):
    app = create_app(settings)
    origin = {"Origin": settings.origin}
    with TestClient(app) as client:
        assert client.get("/api/health").json()["ready"]
        assert client.get("/api/state").status_code == 401
        assert client.post("/api/session", headers={"Origin": "https://example.invalid"},
                           json={"token": settings.ui_token}).status_code == 403
        login = client.post("/api/session", headers=origin, json={"token": settings.ui_token})
        assert login.status_code == 200 and "HttpOnly" in login.headers["set-cookie"]
        state = client.get("/api/state").json()
        assert state["mode"] == "SIMULATION" and state["live_locked"]
        config = {**state["configuration"], "mode": "LIVE"}
        assert client.put("/api/config", json=config, headers=origin).status_code == 409
        assert client.post("/api/control", json={"command": "start"}).status_code == 403
        payload = json.dumps({
            "contract": state["contract"],
            "ticks": [{"timestamp": datetime.now(UTC).isoformat(), "last": 20_000,
                       "bid": 19_999.75, "ask": 20_000.25, "volume": 2}],
        })
        stamp = str(int(time.time()))
        nonce = "f" * 32
        digest = signature(settings.bridge_secret, f"POST\n/api/bridge/ticks\n{stamp}\n{nonce}\n{payload}".encode())
        headers = {"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce, "X-AHT-Signature": digest}
        assert client.post("/api/bridge/ticks", headers=headers, content=payload).status_code == 200
        assert client.post("/api/bridge/ticks", headers=headers, content=payload).status_code == 409
        with client.websocket_connect("/api/stream", headers=origin) as socket:
            snapshot = socket.receive_json()
            assert snapshot["tick"]["last"] == 20_000
            assert snapshot["charts"]["15s"][0]["volume"] == 2
            assert snapshot["levels"]["order_flow"]["cumulative_delta"] is None
        assert not client.get("/api/journal?kind=trade").json()


async def test_external_feed_uses_its_own_path_and_source(settings, provision):
    external = replace(settings, external_market_feed=True)
    app = create_app(external)
    origin = {"Origin": external.origin}
    with TestClient(app) as client:
        assert client.post("/api/session", headers=origin,
                           json={"token": external.ui_token}).status_code == 200
        state = client.get("/api/state").json()
        assert not state["cross_demo"]["configured"]
        assert client.post("/api/control", headers=origin,
                           json={"command": "cross_demo_arm"}).status_code == 409
        stamp, nonce, path = str(int(time.time())), "b" * 32, "/api/feed/ticks"
        payload = json.dumps({
            "contract": state["contract"], "ticks": [{"timestamp": datetime.now(UTC).isoformat(),
                "last": 20000, "volume": 1, "bid": 19999.75, "ask": 20000.25}],
        })
        digest = signature(external.bridge_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{payload}".encode())
        headers = {"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce, "X-AHT-Signature": digest}
        assert client.post("/api/bridge/ticks", headers=headers, content=payload).status_code == 409
        assert client.post(path, headers=headers, content=payload).status_code == 200
        state = client.get("/api/state").json()
        assert state["source"] == "Authorized external feed" and state["tick"]["last"] == 20000
