from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from aht.contracts import paper_contract
from aht.entry_review import EntryReview
from aht.lean import LeanDesk, LeanSettings, create_app


def test_drift_report_keeps_its_start_and_does_not_arm_or_count_an_unconfirmed_click(tmp_path):
    cfg = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2026-12"),
                       entry_review_path=tmp_path / "entries.sqlite3")
    review = EntryReview(cfg.entry_review_path)
    start = datetime.now(UTC) - timedelta(seconds=10)
    assert review.start_drift_observation(start) == start
    quote_time = (start + timedelta(seconds=1)).isoformat()
    quote = {"bid": 20000, "ask": 20000.25, "quote_at": quote_time, "observed_at": quote_time,
             "instrument": "NQ", "expiry": "2026-12", "source": "NinjaTrader 8"}
    dispatch = {"dispatch_id": "one", "decided_at": quote_time, "symbol": "NQZ2026", "side": "BUY",
                "strategy": "chart", "dispatch_returned": True,
                "execution_observation": {"version": 1, "snapshot": quote, "decision": quote, "click": quote}}
    review.save_dispatches({"one": dispatch})
    review.save_dispatches({"one": dispatch})

    for _ in range(2):
        desk = LeanDesk(cfg, desktop=object())  # A stopped workstation must never invoke its desktop adapter.
        with TestClient(create_app(cfg, desk), base_url=cfg.origin, client=("127.0.0.1", 50000)) as client:
            response = client.get("/api/lean/entry-drift-observation")
            assert response.status_code == 200
            report = response.json()
            assert report["enabled"] and report["regular_mode"] == "stopped"
            assert datetime.fromisoformat(report["capture_started_at"]) == start
            assert report["unmatched_dispatches"] == 1
            assert report["chart"]["observed_entries"] == report["chart"]["closed_compared"] == 0
            assert client.post("/api/lean/entry-drift-observation").status_code == 405
