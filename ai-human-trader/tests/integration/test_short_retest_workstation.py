from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from aht import short_retest_observation
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.http_security import signature
from aht.lean import ChartObserver, DesktopOrders, LeanSettings, Signal
from aht.openai_budget import BudgetGuard
from aht.short_retest_workstation import CombinedDesk, create_app


class RecordingModel:
    def __init__(self):
        self.quotes = []

    async def decide(self, charts, quote):
        self.quotes.append(quote)
        return Signal(action="SELL", setup="breakout", reason="Test short")

    async def close(self):
        pass


@pytest.fixture
def workstation(tmp_path, monkeypatch):
    async def forbid_network_model(*args, **kwargs):
        pytest.fail("Unexpected live model call in an offline test")

    monkeypatch.setattr(ChartObserver, "decide", forbid_network_model)
    budget_path = tmp_path / "budget.sqlite3"
    BudgetGuard.initialize(budget_path, renewal_anchor=datetime.now(UTC) - timedelta(days=1),
                           monthly_limit_micros=100_000_000, opening_spent_micros=0)
    settings = LeanSettings("t" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2026-12"),
                            allow_ai=True, api_key="test", budget_path=budget_path, budget_organization="test",
                            desktop_enabled=True, entry_strategy="both", ninjatrader_clock_correction_ms=3000)
    return CombinedDesk(settings, tmp_path / "study.jsonl", observer=RecordingModel(),
                        desktop=Mock(spec=DesktopOrders))


def quotes(desk):
    # NinjaTrader's timestamps arrive ahead of the local clock; both consumers need one correction.
    now = datetime.now(UTC)
    ticks = [Tick(timestamp=now + timedelta(seconds=3 - ago), last=20_000, bid=19_999.75,
                  ask=20_000.25, volume=1) for ago in range(120, -1, -1)]
    return TickBatch(contract=desk.settings.contract, ticks=ticks)


def test_signed_bridge_shares_each_tick_and_preserves_independent_controls(workstation):
    desk = workstation
    path = "/api/bridge/ticks"
    body = quotes(desk).model_dump_json()
    stamp = str(int(datetime.now(UTC).timestamp()))
    nonce = "a" * 32
    digest = signature(desk.settings.feed_secret, f"POST\n{path}\n{stamp}\n{nonce}\n{body}".encode())
    headers = {"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce, "X-AHT-Signature": digest}

    with TestClient(create_app(desk=desk), base_url=desk.settings.origin, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/health").json()["desktop_enabled"]
        assert client.post(path, headers=headers, content=body).json() == {"accepted": 121}
        assert client.post(path, headers=headers, content=body).status_code == 409
        state = client.get("/api/lean/state").json()
        assert state["fresh"] and state["source"] == Source.NINJATRADER
        assert state["entry_strategy"] == "both" and desk.absorption is not None
        assert state["formula26"]["enabled"] and not desk.study.formula.enabled
        stopped = client.post("/api/lean/control", headers={"Origin": desk.settings.origin}, json={"mode": "stopped"})
        assert stopped.json()["mode"] == "stopped"
        study = client.get("/api/lean/short-retest-observation").json()
        assert study["mode"] == "observe" and study["feed_fresh"] and study["source"] == Source.NINJATRADER
        assert study["ticks"] == desk.market.sequence == 121
        assert desk.study.market.tick == desk.study.ticks[-1] == desk.market.tick
        assert desk.study.desktop is None


@pytest.mark.parametrize("normal_mode", ["observe", "stopped"])
async def test_one_chart_decision_per_cycle_even_when_normal_desk_stops(workstation, normal_mode):
    desk = workstation
    batch = quotes(desk)
    desk.accept(batch, Source.NINJATRADER, "offline-test", datetime.now(UTC))
    desk.set_mode(normal_mode)
    try:
        await desk.observe()
        assert len(desk.observer.quotes) == 1
        assert desk.observer.quotes[0]["timestamp"] == desk.market.tick.model_dump(mode="json")["timestamp"]
        study = desk.study.observation_state()
        assert study["model_decisions"] == study["model_short_breakouts"] == 1
        assert study["completed_pairs"] == 0
        if normal_mode == "observe":
            assert desk.last_analysis["action"] == "SELL"
        else:
            assert desk.last_analysis is None and desk.mode == "stopped"
        assert desk.desktop.mock_calls == []
    finally:
        await desk.study.close_review()


async def test_weak_breakout_stopped_out_completes_study_without_stopping_normal_scans(workstation, monkeypatch):
    monkeypatch.setattr(short_retest_observation, "STUDY_TARGET", 1)
    desk = workstation
    now = datetime.now(UTC)
    closed_at = int(now.timestamp()) // 15 * 15
    ticks = []
    for ago in range(120, -1, -1):
        at = now - timedelta(seconds=ago)
        # Three 1-point ranges define support at 20000. The breakout closes one tick below support.
        price = 19_999.75 if int(at.timestamp()) >= closed_at - 15 else 20_000 + int(at.timestamp()) % 2
        ticks.append(Tick(timestamp=at + timedelta(seconds=3), last=price, bid=price - 0.25,
                          ask=price + 0.25, volume=1))
    desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks), Source.NINJATRADER, "entry", now)
    desk.set_mode("observe")
    try:
        await desk.observe()
        assert desk.study.observation_state()["active_pair"]
        # The next quote both reclaims support and crosses the baseline stop.
        exit_tick = ticks[-1].model_copy(update={"last": 20_008, "bid": 20_007.75, "ask": 20_008.25})
        desk.accept(TickBatch(contract=desk.settings.contract, ticks=[exit_tick]), Source.NINJATRADER,
                    "exit", datetime.now(UTC))
        study = desk.study.observation_state()
        assert study["study_complete"] and study["mode"] == "stopped"
        assert study["weak_pairs"] == study["avoided_losses"] == study["completed_pairs"] == 1
        assert study["missed_winners"] == 0
        assert study["baseline_net_usd"] == -188.10 and study["retest_net_usd"] == 0
        assert study["recent_completions"][0]["strength"] == 0.25
        assert desk.mode == "observe"
        await desk.observe()
        assert len(desk.observer.quotes) == 2
        assert desk.study.observation_state()["model_decisions"] == 1
    finally:
        await desk.study.close_review()
