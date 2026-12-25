import json
from contextlib import closing

from fastapi.testclient import TestClient

from aht import time_machine_report
from aht.contracts import paper_contract
from aht.lean import LeanDesk, LeanSettings, create_app
from aht.learning_daily import _questions


def test_time_machine_session_days_and_empty_state(tmp_path, monkeypatch):
    monkeypatch.setattr(time_machine_report, "SESSION_REPORTS", tmp_path)
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"))
    desk = LeanDesk(settings)
    with closing(TestClient(create_app(settings, desk), base_url=settings.origin,
                            client=("127.0.0.1", 50000))) as client:
        assert client.get("/api/lean/time-machine").json()["report"] is None
        old = {"session_day": "2026-12-21", "rows": [{"setup": "breakout", "side": "BUY", "matched": 3}]}
        new = {"session_day": "2026-12-22", "rows": [{"setup": "retest", "side": "SELL", "matched": 5}]}
        (tmp_path / "2026-12-21.json").write_text(json.dumps(old), encoding="utf-8")
        (tmp_path / "2026-12-22.json").write_text(json.dumps(new), encoding="utf-8")
        (tmp_path / "pending.tmp").write_text("unpublished", encoding="utf-8")
        latest = client.get("/api/lean/time-machine").json()
        assert latest["days"] == ["2026-12-22", "2026-12-21"] and latest["report"] == new
        assert client.get("/api/lean/time-machine?day=2026-12-21").json()["report"] == old
        assert client.get("/api/lean/time-machine?day=../other").status_code == 422


def test_previous_day_native_priority_gets_a_daily_comparison_slot():
    model = "gpt-4.1-mini-2025-04-14"
    priority = dict(setup="pullback", model=model, side="SELL", trades=4, losses=3,
                    net_usd=-300.0, replay_net_usd=-100.0)
    fallback = dict(setup="breakout", model=model, side="BUY", trades=10, losses=8, net_usd=-900.0)
    requested = _questions({"native_priorities": [priority], "groups": [fallback], "historical": []})
    assert [(row["setup"], row["side"]) for row in requested] == [("pullback", "SELL"), ("breakout", "BUY")]
