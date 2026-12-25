import json
import time
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from conftest import MOMENT
from replay.test_replay import FixtureReasoner

from aht.contracts import Source, TickBatch, paper_contract
from aht.crosstrade import CrossTradeDemo, CrossTradeError, CrossTradeSettings
from aht.runtime import Runtime

ACCOUNT = "DEMO-AHT"


class BrokerFixture:
    def __init__(self):
        self.requests = []
        self.submitted = False
        self.environment = "demo"
        self.correct_stop = True

    def __call__(self, request):
        assert request.url.host == "app.crosstrade.io"
        assert request.headers["Authorization"] == "Bearer local-test-token"
        suffix = request.url.path.removeprefix("/v1/api/tv/")
        self.requests.append((request.method, suffix))
        if suffix == "accounts/snapshot":
            positions = [{"contract": "NQZ6", "netPos": 1}] if self.submitted else []
            working = [
                {"contract": "NQZ6", "orderId": 702, "action": "Sell", "qty": 1,
                 "status": "Working", "orderType": "Limit", "price": 20005.25},
                {"contract": "NQZ6", "orderId": 703, "action": "Sell", "qty": 1,
                 "status": "Working", "orderType": "Stop", "stopPrice": 19997.25 if self.correct_stop else 19998},
            ] if self.submitted else []
            return httpx.Response(200, json={"success": True, "asOfEpoch": time.time(), "accounts": [{
                "name": ACCOUNT, "accountId": "42", "environment": self.environment, "broker": "tradovate",
                "error": None, "positions": positions, "workingOrders": working,
            }]})
        assert suffix.startswith(f"accounts/{ACCOUNT}/")
        if suffix.endswith("/orders/place"):
            body = json.loads(request.content)
            assert request.method == "POST" and not self.submitted
            assert body["instrument"] == "NQ 12-26" and body["qty"] == 1
            assert body["atmTargets"] == "20" and body["atmStops"] == "12"
            assert body["orderType"] == "limit" and body["limitPrice"] == 20000.50 and body["tif"] == "ioc"
            assert body["requireMarketPosition"] == "flat"
            self.reference = body["text"]
            self.submitted = True
            return httpx.Response(200, json={
                "success": True, "account": ACCOUNT, "response": {"orderStrategyId": 601},
            })
        if suffix.endswith("/fills"):
            rows = [{
                "orderId": 701, "accountId": 42, "environment": "demo", "instrument": "NQZ6", "qty": 1,
                "action": "Buy", "active": True, "price": 20000.25,
                "timestamp": (MOMENT + timedelta(seconds=1)).isoformat(),
            }] if self.submitted else []
            return httpx.Response(200, json={"success": True, "data": rows})
        if suffix.endswith("/orders/701"):
            return httpx.Response(200, json={"success": True, "data": {
                "accountId": 42, "id": 701, "text": self.reference, "ordStatus": "Filled",
            }})
        if suffix.endswith("/orders"):
            return httpx.Response(200, json={"success": True, "data": [
                {"accountId": 42, "id": order_id, "ocoId": 81, "ordStatus": "Working"}
                for order_id in (702, 703)
            ]})
        raise AssertionError(suffix)


def adapter(broker):
    credentials = CrossTradeSettings(ACCOUNT, "local-test-token")
    return CrossTradeDemo(credentials, httpx.AsyncClient(transport=httpx.MockTransport(broker)))


@pytest.mark.parametrize("correct_stop", [True, False])
async def test_ai_routes_a_single_demo_limit_with_broker_evidence(
    settings, provision, config, tick, proposal, monkeypatch, correct_stop,
):
    import aht.runtime

    monkeypatch.setattr(aht.runtime, "CROSS_POLL_SECONDS", 0)
    broker = BrokerFixture()
    broker.correct_stop = correct_stop
    runtime = Runtime(replace(settings, external_market_feed=True), FixtureReasoner(proposal), crosstrade=adapter(broker))
    runtime.clock = lambda: MOMENT
    await runtime.start()
    try:
        await runtime.configure(config)
        await runtime.bridge(TickBatch(contract=paper_contract("NQ", "2026-12"), ticks=[tick]))
        assert runtime.source == Source.EXTERNAL
        await runtime.command("cross_demo_check")
        assert not broker.submitted
        await runtime.command("cross_demo_arm")
        await runtime.observe()
        await runtime.cross_task
        assert broker.submitted and not runtime.running
        assert runtime.cross_run.stage == ("filled_protected" if correct_stop else "filled_protection_unconfirmed")
        assert runtime.cross_run.entry_order_id == 701
        assert runtime.cross_run.fill_price == 20000.25
        assert runtime.cross_run.stop_price == 19997.25
        assert runtime.cross_run.target_price == 20005.25
        assert not runtime.paper.lots
        assert await runtime.store.get_event("cross-" + runtime.cross_run.decision_id)
        with pytest.raises(ValueError, match="already attempted"):
            await runtime.command("cross_demo_arm")
        assert sum(method == "POST" for method, _ in broker.requests) == 1
    finally:
        await runtime.shutdown()


async def test_refuses_live_identity_before_any_order():
    broker = BrokerFixture()
    broker.environment = "live"
    gateway = adapter(broker)
    try:
        with pytest.raises(CrossTradeError, match="Link only"):
            await gateway.preflight()
        assert all(method == "GET" for method, _ in broker.requests)
    finally:
        await gateway.close()


async def test_ambiguous_submission_is_never_automatically_retried(
    settings, provision, config, tick, proposal, monkeypatch,
):
    import aht.runtime

    monkeypatch.setattr(aht.runtime, "CROSS_POLL_SECONDS", 0)
    broker = BrokerFixture()
    count = 0

    def ambiguous(request):
        nonlocal count
        if request.method == "POST":
            count += 1
            raise httpx.ReadTimeout("lost response", request=request)
        return broker(request)

    first = Runtime(settings, FixtureReasoner(proposal), crosstrade=adapter(ambiguous))
    first.clock = lambda: MOMENT
    await first.start()
    try:
        await first.configure(config)
        await first.bridge(TickBatch(contract=paper_contract("NQ", "2026-12"), ticks=[tick]))
        await first.command("cross_demo_arm")
        await first.observe()
        await first.cross_task
        assert first.cross_run.stage == "not_confirmed"
    finally:
        await first.shutdown()
    second = Runtime(settings, FixtureReasoner(proposal))
    await second.start()
    try:
        assert second.cross_run.stage == "not_confirmed"
        assert not second.running
        assert count == 1
    finally:
        await second.shutdown()
