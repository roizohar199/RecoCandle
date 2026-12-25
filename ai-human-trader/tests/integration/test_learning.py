"""End-to-end through the real workstation and a stub model. Temporary journals, no UI or network."""

import hashlib
import json
import sqlite3
import time
import zlib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from aht import learning
from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.entry_review import EntryReview
from aht.equities import SYMBOLS
from aht.lean import FRAMES, ChartObserver, LeanDesk, LeanSettings, Signal, create_app
from aht.tradingview_desktop import ChartBinding, OrderPanel, OrderRow


def settings(tmp_path):
    return LeanSettings("never-save-this-secret".ljust(40, "x"), "http://127.0.0.1:8765",
                        paper_contract("NQ", "2027-03"), entry_review_path=tmp_path / "entries.db",
                        learning_path=tmp_path / "local-learning.db")


def quote(now, price=26700):
    return Tick(timestamp=now, bid=price, ask=price + .25, last=price, volume=1)


def send(desk, now, nonce, ticks, **options):
    desk.accept(TickBatch(contract=desk.settings.contract, ticks=ticks, **options), Source.NINJATRADER, nonce, now)


def wait_for(lab, predicate):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        report = lab.report()
        if predicate(report):
            return report
        time.sleep(.02)
    raise AssertionError(report["totals"])


def test_lifecycle_and_local_only_endpoint(tmp_path):
    config = settings(tmp_path)
    EntryReview(config.entry_review_path).save({"old": {"decided_at": "2026-12-10T15:00:01Z",
        "setup": "pullback", "side": "SELL", "closed": True, "gross_pnl_usd": 50,
        "decision_model": "old", "quantity": 1, "entry_fill_price": 26700}})
    with TestClient(create_app(config), base_url=config.origin, client=("127.0.0.1", 3214)) as client:
        endpoint = "/api/lean/learning"
        r = client.get(endpoint)
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] and body["healthy"]
        assert body["totals"]["decisions"] == 0
        assert body["evaluation"]["active"] == "baseline"
        assert body["history"]["net_usd"] == 46.9 and body["history"]["with_model"] == 1
        assert body["history"]["groups"][0]["wins"] == 1
        assert client.get(endpoint, headers={"sec-fetch-site": "cross-site"}).status_code == 403
        assert client.get("/api/lean/state").json()["mode"] == "stopped"
        assert config.feed_secret not in r.text


async def test_model_to_shadow_replay_and_raw_input_is_local(tmp_path, monkeypatch):
    config = settings(tmp_path)
    observer = ChartObserver("no-transmission", "gpt-6.2-astra", astra_low=True)
    desk = LeanDesk(config, observer)
    desk.set_mode("observe")
    outputs = iter([Signal(action="BUY", setup="pullback", reason="Support on 5m"),
                    Signal(action="SELL", setup="breakout", reason="Break below"),
                    Signal(action="WAIT")])
    calls = []

    async def answer(**options):
        calls.append(options)
        return SimpleNamespace(status="completed", output_parsed=next(outputs))

    monkeypatch.setattr(observer.client.responses, "parse", answer)
    monkeypatch.setattr(observer.renderer, "render", lambda _: (b"fixture-png", {}))
    now = datetime.now(UTC)
    app = create_app(config, desk)
    async with app.router.lifespan_context(app):
        class Stocks:
            def model_context(self, at):
                return {"stocks": {s: {"15s": "up"} for s in SYMBOLS},
                        "basket": {"15s": {"available": 11, "advancing": 11, "declining": 0}}}

        desk.equities = Stocks()
        send(desk, now, "seed", [quote(now - timedelta(seconds=s)) for s in range(240, -1, -3)])
        await desk.observe()
        await desk.observe()
        await desk.observe()
        assert len(calls) == 3 and desk.pending_entry is None
        after = datetime.now(UTC) + timedelta(milliseconds=20)
        stream = [quote(after), quote(after + timedelta(seconds=1), 26709)]
        stream += [quote(after + timedelta(seconds=s), 26710) for s in range(2, 33)]
        send(desk, stream[-1].timestamp, "close", stream)
        report = wait_for(desk.lab, lambda r: r["totals"]["closed"] == 2 and
                          any(i["follow"] for i in r["recent"]))
        assert report["totals"]["blocked"] == report["totals"]["wait"] == 1
        assert report["totals"]["stocks"] == 3 and report["totals"]["linked_fills"] == 0
        assert report["groups"][0]["trades"] == 1 and report["groups"][0]["wins"] == 1
        assert report["rejected"]["trades"] == 1 and report["rejected"]["wins"] == 0
        assert report["forward"]["adaptive_usd"] == report["forward"]["baseline_usd"] == 146.9
        decisions = {r["side"]: r for r in report["recent"]}
        assert decisions["SELL"]["block"] == "breakout_confirmation"
        assert decisions["BUY"]["follow"]["markout_ticks"] == 8
        assert decisions["BUY"]["stock_breadth"] == 1
        assert decisions["BUY"]["stock_directions"]["NVDA"] == "up"
        assert desk.mode == "observe" and not config.entry_review_path.exists()
        assert "model_input" not in json.dumps(report)
        assert report["evaluation"]["days"] == 0
    with closing(sqlite3.connect(config.learning_path)) as db:
        payload = zlib.decompress(db.execute("SELECT evidence FROM decisions ORDER BY rowid").fetchone()[0])
        assert b"no-transmission" not in payload and config.feed_secret.encode() not in payload
        proof = json.loads(payload)
        assert len(proof["stocks"]) == 11
        trace = proof["model_input"]
        assert trace["data"] == json.loads(calls[0]["input"][0]["content"][0]["text"])
        assert trace["instructions"] == calls[0]["instructions"]
        assert trace["image_sha256"] == hashlib.sha256(b"fixture-png").hexdigest()
        assert tuple(trace["chart"]["frames"]) == FRAMES and trace["reasoning_effort"] == "low"


def trial(study, key, now):
    study.start({"decision_id": key, "day": now.astimezone(learning.NY).date().isoformat(),
                 "decided_at": now.isoformat(), "setup": "pullback", "side": "SELL",
                 "eligible": True, "model": "test", "stock_count": 0}, {})


def test_daily_boundary_gaps_restart_and_frozen_repeat(tmp_path):
    path = settings(tmp_path).learning_path
    at = datetime(2026, 12, 14, 17, 0, 30, tzinfo=UTC)
    with closing(sqlite3.connect(path)) as db:
        lab = learning._Study(db)
        lab.review(at)
        trial(lab, "one", at)
        lab.interrupt("feed_gap")
        trial(lab, "two", at + timedelta(seconds=2))
        lab.feed([quote(at + timedelta(seconds=3)), quote(at + timedelta(seconds=4), 26690)])
        rows = learning._closed(db, "2026-12-14")
        assert len(rows) == 1 and rows[0]["repeat_pullback"] is True
        assert rows[0]["policy"] == "baseline" and rows[0]["version"] == 1
        assert learning.learning_rules.simulate(rows, "pullback_repeat")["two"] == 0
        lab.review(datetime(2026, 12, 15, 5, 4, tzinfo=UTC))
        assert lab.previous_review == "2026-12-13"
        lab.review(datetime(2026, 12, 15, 5, 5, tzinfo=UTC))
        assert lab.previous_review == "2026-12-14"
        trial(lab, "three", at + timedelta(days=1))
    with closing(sqlite3.connect(path)) as db:
        restored = learning._Study(db)
        restored.review(at + timedelta(days=1))
        assert db.execute("SELECT count(*) FROM reviews").fetchone()[0] == 2
        assert db.execute("SELECT status FROM decisions WHERE id='three'").fetchone()[0] == "invalid"
        report = json.loads(db.execute("SELECT evaluation FROM reviews ORDER BY through_day DESC").fetchone()[0])
        assert report["baseline"]["trades"] == 1


async def test_learning_failure_never_controls_the_desk(tmp_path, monkeypatch):
    config = settings(tmp_path)

    class Provider:
        async def decide(self, chart, book):
            return Signal(action="BUY", setup="range", reason="in range")

    desk = LeanDesk(config, Provider())
    desk.set_mode("observe")
    desk.lab = learning.LearningLab(config.learning_path, config.entry_review_path)
    now = datetime.now(UTC)
    send(desk, now, "fill", [quote(now - timedelta(seconds=62)), quote(now)])

    def fail(**kwargs):
        raise OSError("fixture")

    monkeypatch.setattr(desk.lab, "decision", fail)
    await desk.observe()
    assert desk.signal.action == "BUY" and desk.lab.error == "capture_error"
    assert desk.mode == "observe" and desk.pending_entry is None


async def test_simulated_policy_cannot_suppress_or_issue_desktop_orders(tmp_path):
    config = settings(tmp_path)

    class Provider:
        async def decide(self, chart, quote_data):
            quote_data["nasdaq_equities"] = {"stocks": {s: {"15s": "down"} for s in SYMBOLS},
                                             "basket": {"15s": {"available": 11, "advancing": 0}}}
            return Signal(action="BUY", setup="pullback", reason="test")

        async def close(self):
            pass

    class PaperPanel:
        panel = OrderPanel(0, ())
        clicks = 0

        def chart_in_foreground(self, binding):
            return True

        def order_panel(self, binding, restore):
            return self.panel

        def click_when_flat(self, binding, side, guard):
            assert guard() and side == "BUY"
            guard.before_dispatch()
            self.clicks += 1
            return self.panel

    panel = PaperPanel()
    desk = LeanDesk(config, Provider(), panel)
    with closing(sqlite3.connect(config.learning_path)) as db:
        learning._init(db)
        day = learning._through(datetime.now(UTC))
        policy = learning.learning_rules.evaluate([], through_day=day)
        policy.update(active="breadth", version=2)
        db.execute("INSERT INTO reviews VALUES(?,?,?)", (day, datetime.now(UTC).isoformat(), json.dumps(policy)))
        db.commit()
    app = create_app(config, desk)
    async with app.router.lifespan_context(app):
        desk.set_mode("desktop_continuous")
        desk.binding = ChartBinding(1, "/chart/test", "NQH2027", "1", "fixture")
        now = datetime.now(UTC)
        send(desk, now, "input", [quote(now - timedelta(seconds=62)), quote(now)])
        await desk.observe()
        assert panel.clicks == 1 and desk.pending_entry is not None
        entry_id = desk.pending_entry.entry_id
        entry = OrderRow("NQH2027", "Buy", "Market", "1", "Filled", "entry", "16:00", 26700, 26707.5, 26692.5)
        panel.panel = OrderPanel(1, (entry,
            OrderRow("NQH2027", "Sell", "Take Profit", "1", "Working", "tp", "16:00", limit_price=26707.5),
            OrderRow("NQH2027", "Sell", "Stop Loss", "1", "Working", "sl", "16:00", stop_trigger=26692.5)))
        await desk.observe()
        original_seen = desk.pending_entry.fill_seen_at
        assert original_seen is not None
        tp = OrderRow("NQH2027", "Sell", "Take Profit", "1", "Filled", "tp", "16:00", 26710)
        sl = OrderRow("NQH2027", "Sell", "Stop Loss", "1", "Cancelled", "sl", "16:00")
        panel.panel = OrderPanel(0, (entry, tp, sl))
        await desk.observe()
        stored = desk.entry_review.page(1)["entries"][0]
        assert stored["entry_fill_time_displayed"] is None
        assert stored["entry_fill_seen_at"] == original_seen.isoformat()
        assert stored["id"] == entry_id and stored["gross_pnl_usd"] == 200
        moment = datetime.now(UTC) + timedelta(milliseconds=100)
        send(desk, moment, "finish", [quote(moment), quote(moment + timedelta(milliseconds=500), 26710)])
        report = wait_for(desk.lab, lambda r: r["totals"]["closed"] == 1)
        assert report["totals"]["linked_fills"] == 1
        assert report["recent"][0]["decision_id"] == entry_id
        assert report["history"]["net_usd"] == 196.90 and report["forward"]["baseline_usd"] == 146.90
        assert report["forward"]["adaptive_usd"] == 0 and panel.clicks == 1
        assert desk.mode == "desktop_continuous"


def test_daily_selection_survives_restart_and_degradation_on_synthetic_quotes(tmp_path):
    """Fifteen synthetic days. A deliberately useful filter becomes harmful after validation."""
    at = datetime(2026, 11, 2, 15, tzinfo=UTC)
    path = settings(tmp_path).learning_path
    for day in range(15):
        while at.weekday() >= 5:
            at += timedelta(days=1)
        with closing(sqlite3.connect(path)) as db:
            study = learning._Study(db)
            study.review(at)
            assert study.active == ("baseline" if day < 10 else "drift")
            for i in range(6):
                moment = at + timedelta(minutes=i)
                study.start({
                    "decision_id": f"{day}-{i}", "day": moment.date().isoformat(),
                    "decided_at": moment.isoformat(), "setup": "breakout", "side": "BUY",
                    "model": "test", "eligible": True, "stock_count": 0,
                    "adverse_points": 1.5 if i < 2 else 0.5,
                }, {})
                loss = i < 2 and day < 10
                study.feed([quote(moment + timedelta(seconds=1)),
                            quote(moment + timedelta(seconds=2), 26691 if loss else 26709)])
            study.interrupt("shutdown")
            at += timedelta(days=1)
            study.review(at)
            assert study.version == (1 if day < 9 else 2 if day < 14 else 3)
    with closing(sqlite3.connect(path)) as db:
        restored = learning._Study(db)
        restored.review(at)
        assert restored.active == "baseline" and restored.version == 3
        review = json.loads(db.execute("SELECT evaluation FROM reviews ORDER BY through_day DESC").fetchone()[0])
        assert [e["action"] for e in review["events"]] == ["promote", "rollback"]
        summary = learning._summarize(db, set())
        assert summary["totals"]["closed"] == 90
        assert summary["forward"]["adaptive_usd"] == review["adaptive"]["net_usd"]
        assert summary["forward"]["difference_usd"] == -1469

