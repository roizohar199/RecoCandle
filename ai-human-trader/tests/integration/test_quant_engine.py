"""No broker or remote requests. Synthetic decision through a local in-memory bridge."""
import json
import sqlite3
import zlib
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_prior_high_orders import BOUNDARY, Chart, Clock, Model, feed

from aht import learning, learning_router
from aht import quant_engine as qe
from aht.contracts import paper_contract
from aht.lean import ChartObserver, LeanDesk, LeanSettings, Signal
from aht.ninja_execution import Fill, NativeReport, NativeTrade


def classifier():
    k = len(qe.FEATURES)
    return dict(n=35, days=4, counts={"TP": 15, "SL": 20}, classes=["SL", "TP"],
                intercept=[-1.2], mean=[0.] * k, scale=[1.] * k, coef=[[1.] + [0.] * (k - 1)],
                payoff={"TP": 144.86, "SL": -160.14})


def artifact(tmp_path, **changes):
    groups = {k: {"n": 0, "days": 0, "counts": {}} for k in qe.KEYS}
    groups["other:LONG"] = classifier()
    raw = json.dumps(dict(version=qe.VERSION, source="nt", instrument="NQ", expiry="2027-03", scope="pair",
                          ticks=30, features=qe.FEATURES, threshold=qe.THRESHOLD, groups=groups,
                          last_day="2026-12-11") | changes).encode()
    digest = sha256(raw).hexdigest()
    (tmp_path / (digest + ".json")).write_bytes(raw)
    marker = tmp_path / "nq-pairs.enabled"
    marker.write_text(digest, encoding="ascii")
    return marker


def test_registry_integrity(tmp_path):
    marker = artifact(tmp_path)
    assert not qe.QuantEngine(None, "2027-03").enabled
    assert qe.QuantEngine(marker, "2027-06").status == "unavailable"
    assert qe.QuantEngine(marker, "2027-03").state()["trained"] == 1
    path = next(tmp_path.glob("*.json"))
    path.write_bytes(path.read_bytes() + b" ")
    assert qe.QuantEngine(marker, "2027-03").status == "unavailable"
    marker.write_text("../invalid")
    assert qe.QuantEngine(marker, "2027-03").status == "unavailable"


@pytest.mark.parametrize("changes", [{"source": "tv"}, {"ticks": 31}, {"version": "v0"}, {"scope": "pooled"},
                                     {"threshold": 0.3}, {"groups": {}}, {"features": list(reversed(qe.FEATURES))}])
def test_wrong_artifact_cannot_authorize_filters(tmp_path, changes):
    engine = qe.QuantEngine(artifact(tmp_path, **changes), "2027-03")
    assert not engine.state()["filters"] and engine.status == "unavailable"
    assert engine.evaluate("other", "BUY", BOUNDARY, None, None)["action"] == "DEFER"


def test_side_and_setup_are_isolated(tmp_path, monkeypatch):
    engine = qe.QuantEngine(artifact(tmp_path), "2027-03")
    monkeypatch.setattr(qe, "compute", lambda *a, **kw: dict.fromkeys(qe.FEATURES, 0.0))
    record = engine.evaluate("other", "BUY", BOUNDARY, None, None)
    assert record["ev"] < 0 and record["model_reason"] == "nonpositive_ev"
    assert record["action"] == "DEFER" and record["reason"] == "unvalidated"
    engine.last_id = "local"
    monkeypatch.setattr(qe, "compute", lambda *a, **kw: dict.fromkeys(qe.FEATURES, 3.0))
    assert engine.evaluate("other", "BUY", BOUNDARY, None, None, study_id="local") == record
    assert engine.evaluate("other", "BUY", BOUNDARY, None, None, study_id="new")["ev"] > 0
    for a, b in [("other", "SELL"), ("breakout", "BUY"), ("roi_nq", "BUY"), ("idea/7", "BUY")]:
        r = engine.evaluate(a, b, BOUNDARY, None, None)
        assert r["action"] == "DEFER" and r["estimate"] == "historical_prior"
        assert r["p_tp"] != record["p_tp"] and r["train_n"] == 0
    assert qe.strategy("absorption","roi_nq_v11") == "roi_nq"
    assert qe.strategy("reversal",None,formula=True) == "formula26"
    assert qe.strategy("absorption",None) == "absorption"


def test_never_backcasts_and_never_vetoes_invalid_inputs(tmp_path, monkeypatch):
    engine = qe.QuantEngine(artifact(tmp_path), "2027-03")
    past = engine.evaluate("other", "BUY", BOUNDARY - timedelta(days=3), None, None)
    assert past["p_tp"] is None and past["reason"] == "out_of_scope"
    for value in (None, {}, dict.fromkeys(qe.FEATURES, float("nan"))):
        monkeypatch.setattr(qe, "compute", lambda *a, **kw: value)
        r = engine.evaluate("other", "BUY", BOUNDARY, None, None)
        assert r["estimate"] == "historical_prior" and r["action"] == "DEFER"
    monkeypatch.setattr(qe, "compute", lambda *a, **kw: 1 / 0)
    assert engine.evaluate("other", "BUY", BOUNDARY, None, None)["action"] == "DEFER"


def test_timeout_probability_and_net():
    group = classifier() | dict(classes=["SL","TIMEOUT","TP"], intercept=[0.,0.,0.],
                                coef=[[0.] * len(qe.FEATURES)] * 3, payoff={"SL":-160,"TP":145,"TIMEOUT":-15})
    out = qe.forecast(group, dict.fromkeys(qe.FEATURES, 0.))
    assert out["p_timeout"] == pytest.approx(1 / 3) and out["ev"] == pytest.approx(-10)


@pytest.mark.parametrize("side", ["BUY","SELL"])
async def test_decision_to_closed_journal_with_quant_enabled(monkeypatch, tmp_path, side):
    monkeypatch.setattr("aht.lean.datetime", Clock)
    monkeypatch.setattr(Clock, "now_utc", BOUNDARY)
    monkeypatch.setattr(qe, "compute", lambda *a, **kw: dict.fromkeys(qe.FEATURES, 0.0))
    config = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                          desktop_enabled=True, nq_fixed_30=True, entry_review_path=tmp_path / "orders.db",
                          quant_marker=artifact(tmp_path))
    desk = LeanDesk(config, Model(), Chart())
    desk.set_mode("stopped", "ninjatrader")
    bridge = desk.ninja_execution
    report = NativeReport(session="e" * 32, account="Sim101", instrument="NQ", expiry="2027-03", flat=True)
    bridge.report(report, BOUNDARY, False)
    desk.set_mode("desktop_continuous", account="Sim101", quantity=1)
    desk.desktop_ready_at = 0
    await desk.observe()
    feed(desk)
    captured = {}
    desk.lab = SimpleNamespace(decision=lambda **kw: captured.update(kw) or "a" * 32)
    signal = Signal(action=side, setup="other", reason="local decision")
    uid = desk._study_decision(desk.market.tick, BOUNDARY, 0, signal, "mock", {}, {})
    assert uid == "a" * 32
    vote = captured["context"]["quant_engine"]
    assert vote["action"] == "DEFER"
    assert vote["signal_id"] == uid and vote["uncertainty"] is not None
    assert vote["reason"] == ("unvalidated" if side == "BUY" else "insufficient_history")
    desk.lab = None
    assert desk.state()["quant_engine"]["latest"] == vote
    await desk._click_desktop(bridge, desk.binding, signal, BOUNDARY, "mock", None, study_id=uid)
    pending = desk.pending_entry
    cmd = bridge.report(report, BOUNDARY, True)
    assert cmd and cmd["quantity"] == 1 and cmd["side"] == side and pending
    fill = Fill(order_id="local", price=26796.25, time=BOUNDARY.isoformat())
    delta = 7.5 if side == "BUY" else -7.5
    trade = NativeTrade(id=pending.entry_id, state="protected", fill=fill, stop=fill.price-delta,
                        target=fill.price+delta, stop_id="sl", target_id="tp", protection_confirmed=True)
    bridge.report(report.model_copy(update={"flat": False, "trade": trade}), BOUNDARY, True)
    assert not await desk._track_ninja(bridge)
    closed = trade.model_copy(update={"state":"closed", "exit_kind":"Take Profit",
                                      "exit":Fill(order_id="tp", price=trade.target, time=fill.time)})
    bridge.report(report.model_copy(update={"trade":closed}), BOUNDARY, True)
    assert await desk._track_ninja(bridge)
    row, = desk.entry_review.page(1)["entries"]
    assert row["execution_observation"]["quant_engine"] == vote
    assert row["closed"] and row["gross_pnl_usd"] == 150 and desk.mode == "desktop_continuous"


@pytest.mark.parametrize("model", [learning_router.MINI_MODEL, learning_router.ASTRA_MODEL])
@pytest.mark.parametrize("action", ["WAIT", "BUY"])
async def test_sim101_quant_advice_before_model_and_in_journal(tmp_path, monkeypatch, model, action):
    monkeypatch.setattr("aht.lean.datetime", Clock)
    monkeypatch.setattr(Clock, "now_utc", BOUNDARY)
    monkeypatch.setattr(qe, "compute", lambda *a, **kw: dict.fromkeys(qe.FEATURES, 0.0))
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, nq_fixed_30=True, entry_review_path=tmp_path / "orders.db",
                            quant_marker=artifact(tmp_path))
    observer = ChartObserver("test", model, astra_low=model == learning_router.ASTRA_MODEL)
    desk = LeanDesk(settings, observer, Chart())
    desk.set_mode("stopped", "ninjatrader")
    bridge = desk.ninja_execution
    report = NativeReport(session="e" * 32, account="Sim101", instrument="NQ", expiry="2027-03", flat=True)
    bridge.report(report, BOUNDARY, False)
    desk.set_mode("desktop_continuous", account="Sim101", quantity=1)
    desk.desktop_ready_at = 0
    await desk.observe()
    feed(desk)
    monkeypatch.setattr(desk.history, "ready", lambda _: True)
    lab = learning.LearningLab(tmp_path / "journal.db", tmp_path / "past.db")
    desk.lab = lab
    effect = "הסתברות נמוכה ותוחלת שלילית החלישו את האיתות"
    supplied = {}

    async def parse(**options):
        assert learning_router.QUANT_INSTRUCTION in options["instructions"]
        quote = json.loads(options["input"][0]["content"][0]["text"])["quote"]
        context = quote["quant_context"]
        assert context["at"] == quote["timestamp"]
        supplied.update(context["scores"]["other:LONG"])
        assert supplied["ev_usd"] < 0 and supplied["p_tp"] < .51
        return SimpleNamespace(status="completed", output_parsed=options["text_format"](
            action=action, setup="other" if action == "BUY" else None, reason="בדיקת רמה בדקה",
            quant_key="other:LONG", quant_effect=effect))

    monkeypatch.setattr(observer.client.responses, "parse", parse)
    lab.start()
    try:
        assert lab._ready.wait(3)
        await desk.observe()
        assert desk.state()["quant_engine"]["filters"] == 0
        assert desk.last_analysis["quant_decision"]["score"] == supplied
        cmd = bridge.report(report, BOUNDARY, True)
        if action == "WAIT":
            assert cmd is None
        else:
            assert cmd and cmd["quantity"] == 1 and cmd["side"] == "BUY"
            fill = Fill(order_id="local", price=26796.25, time=BOUNDARY.isoformat())
            trade = NativeTrade(id=desk.pending_entry.entry_id, state="protected", fill=fill,
                                stop=fill.price-7.5, target=fill.price+7.5, stop_id="sl",
                                target_id="tp", protection_confirmed=True)
            bridge.report(report.model_copy(update={"flat": False, "trade": trade}), BOUNDARY, True)
            await desk._track_ninja(bridge)
            row, = desk.entry_review.page(1)["entries"]
            assert row["execution_observation"]["quant_decision"] == desk.last_analysis["quant_decision"]
    finally:
        lab.stop()
        await observer.close()
    with sqlite3.connect(lab.path) as db:
        raw, blob = db.execute("SELECT summary,evidence FROM decisions").fetchone()
    logged = json.loads(raw)["quant_decision"]
    assert logged["effect"] == effect and logged["score"] == supplied and logged["action"] == action
    evidence = json.loads(zlib.decompress(blob))
    assert evidence["context"]["execution_account"] == "Sim101" and evidence["context"]["execution_quantity"] == 1
    trace = evidence["model_input"]
    replay = learning_router._input(trace)
    assert json.loads(replay[0]["content"][0]["text"])["quote"]["quant_context"] == evidence["quote"]["quant_context"]
    if action == "WAIT":
        assert learning.recent_waits(lab.path, "2027-03")[0]["quant_decision"] == logged
