"""Exercise the local scanner, Sim101 protocol and journal with synthetic fills."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_prior_high_orders import BOUNDARY, Chart, Clock, Model, feed

from aht.budgeted_openai import ASTRA_MODEL, MINI_MODEL
from aht.contracts import paper_contract
from aht.http_security import signature
from aht.lean import LeanDesk, LeanSettings, Signal, create_app
from aht.ninja_execution import Fill, NativeLeg, NativeReport, NativeSubmission, NativeTrade, NinjaExecution
from aht.tradingview_desktop import ChartNotForeground, ObservedClick


@pytest.mark.parametrize(("at", "account", "setup", "model", "blocked"), [
    (BOUNDARY - timedelta(minutes=7), "Sim101", "other", MINI_MODEL, True),
    (BOUNDARY - timedelta(minutes=7), "Sim101", "breakout", ASTRA_MODEL, True),
    (BOUNDARY - timedelta(minutes=6), "Sim101", "other", MINI_MODEL, False),
    (BOUNDARY + timedelta(hours=9), "Sim101", "other", MINI_MODEL, True),
    (BOUNDARY - timedelta(minutes=7), "Evaluation-Example", "other", MINI_MODEL, False),
    (BOUNDARY - timedelta(minutes=7), "Sim101", "retest", MINI_MODEL, False),
    (BOUNDARY - timedelta(minutes=7), "Sim101", "other", "validated_setup", False),
])
async def test_sim101_overnight_model_filter_at_native_dispatch(monkeypatch, tmp_path, at, account, setup, model,
                                                             blocked):
    monkeypatch.setattr("aht.lean.datetime", Clock)
    monkeypatch.setattr("test_prior_high_orders.BOUNDARY", at)
    Clock.now_utc = at
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, nq_fixed_30=True, entry_review_path=tmp_path / "orders.db")
    desk = LeanDesk(settings, Model(), Chart())
    desk.set_mode("stopped", "ninjatrader")
    bridge = desk.ninja_execution
    assert bridge is not None
    report = NativeReport(session="e" * 32, account=account, quantity=2, instrument="NQ",
                          expiry="2027-03", flat=True, bracket_mode="shared_average")
    bridge.report(report, at, False)
    desk.set_mode("desktop_continuous", account=account, quantity=2)
    desk.desktop_ready_at = 0
    await desk.observe()
    feed(desk)
    assert desk.binding is not None
    await desk._click_desktop(bridge, desk.binding, Signal(action="BUY", setup=setup, reason="test setup"),
                              at, model, None)
    command = bridge.report(report, at, True)
    assert desk.mode == "desktop_continuous"
    if blocked:
        assert command is None and desk.pending_entry is None
        assert desk.status == "sim101_overnight_model_entry"
        assert desk.last_execution_skip["reason"] == "sim101_overnight_model_entry"
    else:
        assert command is not None and command["quantity"] == 2


@pytest.mark.parametrize(("path", "account", "channel"), [
    ("/api/bridge/sim101", "Sim101", "SIM101"),
    ("/api/bridge/ninjatrader/orders", "Evaluation-Example", "NINJATRADER"),
])
def test_account_reports_and_replies_require_valid_signatures(tmp_path, path, account, channel):
    secret = "x" * 40
    settings = LeanSettings(secret, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, entry_review_path=tmp_path / "orders.db", nq_fixed_30=True)
    desk = LeanDesk(settings, desktop=Chart())
    report = NativeReport(session="e" * 32, account=account, instrument="NQ", expiry="2027-03", flat=True)
    stamp = str(int(datetime.now(UTC).timestamp()))

    def headers(body: bytes, nonce: str) -> dict[str, str]:
        signed = f"POST\n{path}\n{stamp}\n{nonce}\n".encode() + body
        return {"X-AHT-Timestamp": stamp, "X-AHT-Nonce": nonce, "X-AHT-Signature": signature(secret, signed)}

    content = report.model_dump_json().encode()
    nonce = uuid4().hex
    with TestClient(create_app(settings, desk), base_url=settings.origin, client=("127.0.0.1", 50000)) as client:
        response = client.post(path, content=content, headers=headers(content, nonce))
        assert response.status_code == 200 and response.json() == {"command": None}
        assert response.headers["x-aht-signature"] == signature(secret, f"{channel}\n{nonce}\n".encode() + response.content)
        assert client.post(path, content=content, headers=headers(content, nonce)).status_code == 409
        wrong = (content.replace(b"Sim101", b"Broker") if channel == "SIM101"
                 else content.replace(b'"ready":true,', b''))
        assert client.post(path, content=wrong, headers=headers(wrong, uuid4().hex)).status_code == 422
        wrong_signature = headers(content, uuid4().hex)
        assert client.post(path, content=wrong, headers=wrong_signature).status_code == 401


def test_connected_account_is_pinned_at_arm_and_cannot_change_before_dispatch(monkeypatch):
    bridge = NinjaExecution(paper_contract("NQ", "2027-03"))
    report = NativeReport(session="e" * 32, account="Live-Example", instrument="NQ", expiry="2027-03", flat=True)
    bridge.report(report.model_copy(update={"ready": False}), BOUNDARY, False)
    with pytest.raises(ValueError, match="ready"):
        bridge.arm(report.account)
    bridge.report(report, BOUNDARY, False)
    with pytest.raises(ValueError, match="account"):
        bridge.arm("Evaluation-Example")
    bridge.arm(report.account)
    binding = bridge.bind(bridge.contract)
    risk = {"stop_ticks": 30, "target_ticks": 30}
    guard = ObservedClick(lambda: True, lambda: None, risk_plan=risk)
    assert bridge.reserve(binding, "BUY", guard, "b" * 32) is not None
    with pytest.raises(ValueError, match="changed accounts"):
        bridge.report(report.model_copy(update={"account": "Evaluation-Example"}), BOUNDARY, True)
    monkeypatch.setattr(bridge, "bridge_max_age", -1)
    new_report = report.model_copy(update={"account": "Evaluation-Example", "session": "f" * 32})
    assert bridge.report(new_report, BOUNDARY, True) is None
    monkeypatch.setattr(bridge, "bridge_max_age", 2)
    with pytest.raises(ChartNotForeground, match="changed"):
        bridge.bind(bridge.contract)
    bridge.disarm()
    bridge.arm(new_report.account)
    assert bridge.bind(bridge.contract).preset == new_report.account


@pytest.mark.parametrize(("outcome", "expected"), [
    ("veto", ("before_handoff", "breakout_extension")),
    ("expired", ("before_handoff", "handoff_expired")),
    ("no_poll", ("before_handoff", "no_bridge_poll")),
    ("receipt", ("ninjatrader", "command_expired")),
])
def test_native_dispatch_outcome_explains_unfilled_attempt(monkeypatch, tmp_path, outcome, expected):
    from aht.entry_review import EntryReview
    from aht.ninja_execution import NativeCommandReceipt

    clock = [10.0]
    monkeypatch.setattr("aht.ninja_execution.monotonic", lambda: clock[0])
    bridge = NinjaExecution(paper_contract("NQ", "2027-03"))
    report = NativeReport(session="e" * 32, account="Sim101", instrument="NQ", expiry="2027-03", flat=True)
    bridge.report(report, BOUNDARY, True)
    bridge.arm("Sim101")
    entry_id = "b" * 32
    checks = iter((True, outcome != "veto"))
    guard = ObservedClick(lambda: next(checks), lambda: None, risk_plan={"stop_ticks": 30, "target_ticks": 30},
                          rejection_reason=lambda: "breakout_extension")
    assert bridge.reserve(bridge.bind(bridge.contract), "SELL", guard, entry_id)
    if outcome == "expired":
        clock[0] += 1.1
    if outcome == "no_poll":
        bridge.release(entry_id)
    else:
        command = bridge.report(report, BOUNDARY, True)
        if outcome == "receipt":
            assert command and command["id"] == entry_id
            receipt = NativeCommandReceipt(id=entry_id, reason="command_expired")
            assert bridge.report(report.model_copy(update={"command_receipt": receipt}), BOUNDARY, True) is None
        else:
            assert command is None
    records = bridge.dispatch_updates()
    review = EntryReview(tmp_path / "entries.sqlite")
    review.save_dispatches({entry_id: {"dispatch_id": entry_id, "execution_venue": "ninjatrader"}})
    review.save_dispatch_outcomes(records)
    bridge.acknowledge_dispatch_updates(records)
    assert not bridge.dispatch_updates()
    receipt = review.page(1)["unconfirmed_dispatches"][0]["bridge_outcome"]
    assert (receipt["stage"], receipt["reason"]) == expected


@pytest.mark.asyncio
async def test_continuous_scan_rebinds_idle_sim101_session(monkeypatch, tmp_path):
    monkeypatch.setattr("aht.lean.datetime", Clock)
    Clock.now_utc = BOUNDARY
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, entry_review_path=tmp_path / "orders.db", nq_fixed_30=True)
    desk = LeanDesk(settings, Model(), Chart())
    desk.set_mode("stopped", "ninjatrader")
    bridge = desk.ninja_execution
    assert bridge is not None
    report = NativeReport(session="e" * 32, account="Sim101", quantity=2, instrument="NQ",
                          expiry="2027-03", flat=True, bracket_mode="shared_average")
    bridge.report(report, BOUNDARY, False)
    desk.set_mode("desktop_continuous", account="Sim101", quantity=2)
    desk.desktop_ready_at = 0
    await desk.observe()
    original = desk.binding
    assert original is not None

    assert bridge.report(report.model_copy(update={"ready": False}), BOUNDARY, True) is None
    await desk.observe()
    assert desk.status == "ninja_waiting_for_bridge" and desk.binding == original

    new_session = report.model_copy(update={"session": "f" * 32})
    with pytest.raises(ValueError, match="Only one"):
        bridge.report(new_session, BOUNDARY, True)
    with monkeypatch.context() as disconnected:
        disconnected.setattr(bridge, "bridge_max_age", -1)
        assert bridge.report(new_session.model_copy(update={"flat": False}), BOUNDARY, True) is None
    await desk.observe()
    assert desk.binding == original and desk.status == "ninja_account_changed"
    assert bridge.report(new_session, BOUNDARY, True) is None

    await desk.observe()
    assert desk.mode == "desktop_continuous" and desk.status == "desktop_armed"
    assert desk.binding is not None and desk.binding.page != original.page
    assert desk.binding.preset == "Sim101" and desk.binding.quantity == "2"
    assert not bridge.chart_in_foreground(original)
    feed(desk)
    await desk._click_desktop(bridge, desk.binding, Signal(action="BUY", setup="other", reason="reconnected"),
                              BOUNDARY, None, None)
    command = bridge.report(new_session, BOUNDARY, True)
    assert command is not None and command["session"] == new_session.session and command["quantity"] == 2


@pytest.mark.parametrize("change", [{"account": "Sim102"}, {"quantity": 3}, {"bracket_mode": None}])
def test_reconnect_does_not_authorize_changed_execution(monkeypatch, change):
    bridge = NinjaExecution(paper_contract("NQ", "2027-03"))
    report = NativeReport(session="e" * 32, account="Sim101", quantity=2, instrument="NQ",
                          expiry="2027-03", flat=True, bracket_mode="shared_average")
    bridge.report(report, BOUNDARY, False)
    bridge.arm("Sim101", 2)
    with monkeypatch.context() as disconnected:
        disconnected.setattr(bridge, "bridge_max_age", -1)
        bridge.report(report.model_copy(update={"session": "f" * 32, **change}), BOUNDARY, True)
    assert bridge.resume_after_reconnect() is None


def test_reconnect_cannot_replace_unreconciled_dispatch(monkeypatch):
    bridge = NinjaExecution(paper_contract("NQ", "2027-03"))
    report = NativeReport(session="e" * 32, account="Sim101", quantity=2, instrument="NQ",
                          expiry="2027-03", flat=True, bracket_mode="shared_average")
    bridge.report(report, BOUNDARY, False)
    bridge.arm("Sim101", 2)
    guard = ObservedClick(lambda: True, lambda: None, risk_plan={"stop_ticks": 30, "target_ticks": 30})
    order_id = "b" * 32
    assert bridge.reserve(bridge.bind(bridge.contract), "BUY", guard, order_id) is not None
    assert bridge.report(report, BOUNDARY, True) is not None
    with monkeypatch.context() as disconnected:
        disconnected.setattr(bridge, "bridge_max_age", -1)
        assert bridge.report(report.model_copy(update={"session": "f" * 32}), BOUNDARY, True) is None
    assert bridge.dispatched(order_id)
    assert bridge.resume_after_reconnect() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("account", ["Sim101", "Live-Example", "Evaluation-Example"])
@pytest.mark.parametrize("bracket_failed", [False, True])
@pytest.mark.parametrize(("side", "kind", "exit_price", "gross"), [
    ("SELL", "Manual", 26794.0, 45.0), ("SELL", "Take Profit", 26788.75, 150.0),
    ("BUY", "Stop Loss", 26788.75, -150.0), ("BUY", "Take Profit", 26803.75, 150.0),
])
async def test_native_dispatch_protection_journal_and_reentry(monkeypatch, tmp_path, account, side, kind, exit_price,
                                                             gross, bracket_failed):
    monkeypatch.setattr("aht.lean.datetime", Clock)
    Clock.now_utc = BOUNDARY
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, entry_review_path=tmp_path / "orders.db", nq_fixed_30=True)
    chart = Chart()
    desk = LeanDesk(settings, Model(), chart)
    assert desk.desktop is chart
    desk.set_mode("stopped", "ninjatrader")
    bridge = desk.ninja_execution
    assert bridge is not None and desk.entry_review is not None
    report = NativeReport(session="e" * 32, account=account, instrument="NQ", expiry="2027-03", flat=True)
    with pytest.raises(ValueError, match="connection"):
        desk.set_mode("desktop_continuous", account=account)
    assert bridge.report(report, BOUNDARY, False) is None
    desk.set_mode("desktop_continuous", account=account)
    with pytest.raises(ValueError):
        desk.set_mode("stopped", "tradingview")
    desk.desktop_ready_at = 0
    await desk.observe()
    feed(desk)
    binding = desk.binding
    assert binding is not None
    es = {"action": side, "model": "simulated_model", "effect": "Mixed ES context, NQ drove the decision",
          "expiry": "2027-03", "at": BOUNDARY.isoformat(), "last": 6900,
          "change_15s_ticks": -4, "change_60s_ticks": 2}
    await desk._click_desktop(bridge, binding, Signal(action=side, setup="other", reason="test setup"),
                              BOUNDARY, "simulated_model", None, execution_observation={"es_decision": es})
    pending = desk.pending_entry
    assert pending is not None and not chart.clicks
    command = bridge.report(report, BOUNDARY, True)
    assert command is not None and command["id"] == pending.entry_id and command["side"] == side
    assert command["account"] == account
    assert bridge.report(report, BOUNDARY, True) is None
    fill = Fill(order_id="native-entry", price=26796.25, time=datetime.now(UTC).isoformat())
    stop, target = (26788.75, 26803.75) if side == "BUY" else (26803.75, 26788.75)
    trade = NativeTrade(id=pending.entry_id, state="error" if bracket_failed else "protected", fill=fill,
                        stop=stop, target=target, stop_id="native-sl", target_id="native-tp",
                        protection_confirmed=not bracket_failed, failed=bracket_failed)
    bridge.report(report.model_copy(update={"flat": False, "trade": trade}), BOUNDARY, True)
    assert not await desk._track_ninja(bridge)
    open_trade, = desk.entry_review.page(1)["entries"]
    assert open_trade["stop_price"] == stop and open_trade["target_price"] == target
    assert open_trade["execution_observation"]["native_protection"]["verified"] is not bracket_failed
    assert open_trade["execution_observation"]["execution_account"] == account
    assert open_trade["execution_venue"] == "ninjatrader" and open_trade["execution_account"] == account
    exit_fill = Fill(order_id="native-exit", price=exit_price, time=fill.time)
    closed = trade.model_copy(update={"state": "closed", "exit": exit_fill, "exit_kind": kind})
    if bracket_failed:
        assert desk.status == "ninja_protection_error" and not desk._ninja_orders_resolved()
        bridge.report(report.model_copy(update={"flat": False, "trade": closed}), BOUNDARY, True)
        assert not await desk._track_ninja(bridge)
        assert not desk._ninja_orders_resolved()
    bridge.report(report.model_copy(update={"trade": closed}), BOUNDARY, True)
    assert await desk._track_ninja(bridge)
    row, = desk.entry_review.page(1)["entries"]
    assert row["closed"] and row["exit_kind"] == kind and row["gross_pnl_usd"] == gross
    assert row["exit_fill_time_displayed"] == exit_fill.time
    assert row["entry_fill_seen_at"] == open_trade["entry_fill_seen_at"]
    assert row["setup"] == "other" and row["reason"] == "test setup"
    assert row["execution_observation"]["es_decision"] == es
    assert desk.pending_entry is None and desk.mode == "desktop_continuous"
    assert desk._ninja_orders_resolved()
    assert ("warning_at" in row["execution_observation"]["native_protection"]) is bracket_failed


@pytest.mark.parametrize("quantity", range(1, 6))
@pytest.mark.parametrize("shared", [False, True])
async def test_native_quantity_and_split_fills(monkeypatch, tmp_path, quantity, shared):
    monkeypatch.setattr("aht.lean.datetime", Clock)
    Clock.now_utc = BOUNDARY
    settings = LeanSettings("x" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2027-03"),
                            desktop_enabled=True, entry_review_path=tmp_path / "orders.db", nq_fixed_30=True,
                            learning_path=tmp_path / "learning.sqlite3")
    chart = Chart()
    desk = LeanDesk(settings, Model(), chart)
    desk.set_mode("stopped", "ninjatrader")
    bridge = desk.ninja_execution
    assert bridge is not None and desk.entry_review is not None
    report = NativeReport(session="e" * 32, account="Sim101", instrument="NQ", expiry="2027-03",
                          flat=True, quantity=quantity, bracket_mode="shared_average" if shared else None)
    bridge.report(report, BOUNDARY, False)
    with pytest.raises(ValueError, match="quantity"):
        desk.set_mode("desktop_continuous", account=report.account, quantity=1 if quantity != 1 else 2)
    desk.set_mode("desktop_continuous", account=report.account, quantity=quantity)
    desk.desktop_ready_at = 0
    await desk.observe()
    feed(desk)
    assert desk.binding is not None and desk.binding.quantity == str(quantity)
    decision = {"bid": 26795.50, "ask": 26795.75, "quote_at": BOUNDARY.isoformat(),
                "observed_at": BOUNDARY.isoformat()}
    await desk._click_desktop(bridge, desk.binding, Signal(action="BUY", setup="other", reason="split fill"),
                              BOUNDARY, None, None, execution_observation={"decision": decision})
    pending = desk.pending_entry
    assert pending is not None and not chart.clicks
    assert desk.unwritten_dispatches[pending.entry_id]["quantity"] == quantity
    command = bridge.report(report, BOUNDARY, True)
    assert command is not None and command["quantity"] == quantity
    assert command.get("bracket_mode") == report.bracket_mode
    with pytest.raises(ValueError, match="quantity"):
        bridge.report(report.model_copy(update={"quantity": 1 if quantity != 1 else 2}), BOUNDARY, True)

    sent = BOUNDARY + timedelta(milliseconds=70)
    submission = NativeSubmission(at=sent, bid=26795.75, ask=26796, quote_at=sent)

    def update(legs, closed=False):
        trade = NativeTrade(id=pending.entry_id, state="closed" if closed else "protected", legs=legs,
                            submission=submission, bracket_mode="shared_average" if shared else None)
        bridge.report(report.model_copy(update={"trade": trade, "flat": closed}), BOUNDARY, True)

    legs = []
    for i in range(quantity):
        price = 26796.25 + i * .25
        callback = sent + timedelta(milliseconds=110 + i)
        fill = Fill(order_id="entry", price=price, time=callback.isoformat(), callback_at=callback,
                    commission_per_contract=1.25 if quantity > 1 else None)
        legs.append(NativeLeg(fill=fill, stop=price - 7.5, target=price + 7.5,
                              stop_id=f"sl-{i}", target_id=f"tp-{i}", protection_confirmed=True))
        if shared:
            anchor = 26796.25 + ((i + 1) // 2) * .25
            legs = [leg.model_copy(update={"stop": anchor - 7.5, "target": anchor + 7.5,
                                          "stop_id": "shared-sl", "target_id": "shared-tp"}) for leg in legs]
        update(legs)
        assert not await desk._track_ninja(bridge)
        current, = desk.entry_review.page(1)["entries"]
        assert current["quantity"] == i + 1
        protection = current["execution_observation"]["native_protection"]
        assert protection["verified"]
        if shared:
            assert protection["anchor_price"] == anchor
            assert protection["stop_order_id"] == "shared-sl"
            assert protection["target_order_id"] == "shared-tp"
            assert current["stop_price"] == anchor - 7.5
            assert current["target_price"] == anchor + 7.5

    closed_legs = [leg.model_copy(update={"exit_kind": "Manual",
        "exit": Fill(order_id="manual-exit", price=26800, time=BOUNDARY.isoformat(),
                     commission_per_contract=1.25 if quantity > 1 else None)}) for leg in legs]
    if shared and quantity > 1:
        update([closed_legs[0], *legs[1:]])
        assert not await desk._track_ninja(bridge)
        partial, = desk.entry_review.page(1)["entries"]
        assert not partial["closed"]
        assert partial["execution_observation"]["native_protection"]["stop_order_id"] == "shared-sl"
        assert len(partial["execution_observation"]["native_exit_fills"]) == 1
    update(closed_legs, closed=True)
    assert await desk._track_ninja(bridge)
    closed, = desk.entry_review.page(1)["entries"]
    assert closed["closed"] and closed["quantity"] == quantity and closed["exit_kind"] == "Manual"
    assert closed["gross_pnl_usd"] == sum((26800 - leg.fill.price) * 20 for leg in legs)
    expected_stop = legs[0].stop if shared or quantity == 1 else None
    assert closed["stop_price"] == expected_stop
    assert desk.pending_entry is None and desk.mode == "desktop_continuous"

    with closing(sqlite3.connect(settings.learning_path)) as db, db:
        db.execute("CREATE TABLE decisions (id TEXT PRIMARY KEY, summary TEXT, outcome TEXT)")
        db.execute("INSERT INTO decisions VALUES (?, ?, ?)", (
            pending.entry_id, json.dumps({"side": "BUY", "expiry": "2027-03"}),
            json.dumps({"status": "closed", "entry_price": 26796.25, "net_usd": 146.90}),
        ))
    # No lifespan is needed to compare the already persisted results.
    with closing(TestClient(create_app(settings, desk), base_url=settings.origin,
                            client=("127.0.0.1", 50000))) as client:
        row, = client.get("/api/lean/entries").json()["entries"]
        report_group, = client.get("/api/lean/fill-quality").json()["groups"]
    quality = row["fill_quality"]
    assert quality["decision_to_submit_ticks"] == 1
    assert quality["submit_to_fill_ticks"] == 1 + (quantity - 1) / 2
    assert quality["decision_to_fill_ticks"] == 2 + (quantity - 1) / 2
    assert quality["vs_replay_fill_ticks"] == (quantity - 1) / 2
    assert quality["decision_to_submit_ms"] == 70 and quality["submit_to_fill_callback_ms"] == 110
    assert len(quality["fills"]) == quantity
    fees = (2.5 if quantity > 1 else 3.1) * quantity
    assert quality["fees_reported"] == (quantity > 1)
    assert quality["net_usd"] == round(closed["gross_pnl_usd"] - fees, 2)
    assert quality["replay_net_usd"] == round(150 * quantity - fees, 2)
    assert report_group["paired_closed"] == 1 and report_group["actual_net_usd"] == quality["net_usd"]
