"""Exercise the normal chart, risk and dispatch paths with an offline NQ feed."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from aht import formula26, lean, learning_router
from aht.contracts import BookQuote, BridgeBatch, Source, Tick, TickBatch, paper_contract
from aht.history import ClosedMinute, HistoryBatch
from aht.lean import HybridObserver, LeanDesk, LeanSettings
from aht.openai_budget import BudgetGuard
from aht.tradingview_desktop import ChartBinding, OrderPanel, OrderRow, dated_symbol

START = datetime(2026, 12, 14, 15, tzinfo=UTC)
EPOCH = int(START.timestamp())
FACTS = dict(kind="candle", high=20000, low=19987, level=20005, impulse_at=EPOCH-900,
             ready_at=EPOCH, confirmed_at=EPOCH+30)


def history(desk):
    # Eight full 15m ranges of 4 points, followed by a bearish 13-point candle.
    minutes = [
        ClosedMinute(time=t, open=19999, high=20001, low=19997, close=19999, volume=10)
        for t in range(EPOCH-9*900, EPOCH-900, 60)
    ]
    for i in range(15):
        price = 20000 - i * .75
        minutes.append(ClosedMinute(time=EPOCH-900+i*60, open=price, high=price,
                                    low=19987 if i == 14 else price-.75, close=price-.75, volume=20))
    return HistoryBatch(contract=desk.settings.contract, request_id=desk.history.request_id(desk.market),
                        minutes=minutes)


@pytest.fixture
def workstation(monkeypatch, tmp_path):
    class Clock(datetime):
        at = START

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)

    def create(action="WAIT", setup=None, *, approve=False, drift=False, symbol="NQ", **options):
        requests, orders = [], []

        async def parse(**kwargs):
            quote = json.loads(kwargs["input"][0]["content"][0]["text"])["quote"]
            schema = kwargs["text_format"]
            requests.append((quote, schema))
            fields = {"formula26": approve} if "formula26" in quote else {}
            answer = schema(action=action, setup=setup, reason="Fixture decision", **fields)
            return SimpleNamespace(status="completed", output_parsed=answer)

        class Desktop:
            def chart_in_foreground(self, binding):
                return True

            def order_panel(self, binding, restore):
                return OrderPanel(0, ())

            def click_when_flat(self, binding, side, current):
                if drift:
                    # The last trade still qualifies, but the executable bid has moved too far.
                    Clock.at += timedelta(milliseconds=100)
                    book = BookQuote(quote_only=True, timestamp=Clock.at, bid=20000.75, ask=20001)
                    desk.accept(BridgeBatch(contract=contract, ticks=[book]), Source.NINJATRADER,
                                uuid4().hex, Clock.at)
                if current():
                    current.before_dispatch()
                    orders.append(side)
                    return OrderPanel(0, ())
                return None

        def publish(*points):
            ticks = [Tick(timestamp=START+timedelta(seconds=t), last=p, bid=p-.25, ask=p+.25, volume=1)
                     for t, p in points]
            Clock.at = ticks[-1].timestamp
            desk.accept(TickBatch(contract=contract, ticks=ticks), Source.NINJATRADER, uuid4().hex, Clock.at)

        client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
        monkeypatch.setattr(lean, "AsyncOpenAI", lambda **kwargs: client)
        contract = paper_contract(symbol, "2027-03")
        cfg = LeanSettings("a"*40, "http://127.0.0.1", contract, allow_ai=True, api_key="unused",
                           entry_review_path=tmp_path/"entries.db", **options)
        desk = LeanDesk(cfg, desktop=Desktop())
        desk.set_mode("desktop_continuous")
        desk.binding = ChartBinding(1, "/chart/demo/", dated_symbol(contract), "1", "fixture")
        publish((0, 20004.5))
        desk.history.accept(history(desk), desk.market, Clock.at)
        publish((7, 20005), (15, 20004.75), (29, 20004), (30, 20004))
        return desk, requests, orders, publish

    return create


async def test_wait_consumes_the_anchor_once_and_keeps_normal_chart_scans(workstation):
    desk, requests, orders, publish = workstation()
    await desk.observe()
    [(quote, schema)] = requests
    assert quote["formula26"] == FACTS and schema is learning_router.FormulaSignal
    assert desk.state()["formula26"]["last_review"]["approved"] is False
    publish((31, 20004))
    await desk.observe()
    # A fresh touch and rejection of the same projection must not reopen the review.
    publish((37, 20005), (45, 20004.75), (59, 20003.5), (60, 20003.5))
    await desk.observe()
    assert len(requests) == 3
    assert all("formula26" not in q and schema is lean.Signal for q, schema in requests[1:])
    assert desk.signal.action == "WAIT" and desk.pending_entry is None and not orders


@pytest.mark.parametrize("options", [{}, {"formula26_enabled": False}, {"symbol": "MNQ"}],
                         ids=["independent-buy", "disabled", "mnq"])
async def test_independent_chart_entry_keeps_its_side_and_setup(workstation, options):
    desk, requests, orders, _ = workstation("BUY", "retest", **options)
    await desk.observe()
    assert orders == ["BUY"] and desk.pending_entry.signal.setup == "retest"
    await desk.dispatch_writer
    [(quote, schema)] = requests
    if options:
        assert "formula26" not in quote and schema is lean.Signal
    else:
        assert quote["formula26"] == FACTS and schema is learning_router.FormulaSignal
        assert desk.state()["formula26"]["last_review"]["approved"] is False
    assert "formula26_confirmation" not in desk.pending_entry.execution_observation


async def test_projection_error_leaves_regular_chart_review_available(workstation, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("simulated failure aggregating minutes")

    desk, requests, orders, _ = workstation("SELL", "retest")
    monkeypatch.setattr(formula26, "aggregate", unavailable)
    await desk.observe()
    assert orders == ["SELL"]
    await desk.dispatch_writer
    [(quote, schema)] = requests
    assert "formula26" not in quote and schema is lean.Signal
    assert desk.state()["formula26"]["status"] == "error"
    assert "formula26_confirmation" not in desk.pending_entry.execution_observation


async def test_opposing_local_breakout_and_projection_share_one_budgeted_request(workstation, monkeypatch, tmp_path):
    desk, _, orders, publish = workstation()
    budget = BudgetGuard.initialize(tmp_path/"budget.db", monthly_limit_micros=100_000_000,
                                    renewal_anchor=START, opening_spent_micros=0)
    desk.observer = HybridObserver("unused", budget, "unused")
    desk.observer.next_astra = float("inf")
    answer = learning_router.FormulaSignal(action="WAIT", formula26=False, reason="Conflicting setups")
    request = AsyncMock(return_value=SimpleNamespace(status="completed", output_text=answer.model_dump_json()))
    monkeypatch.setattr(lean, "limited_response", request)
    publish((31, 20004))
    await desk.observe()
    assert request.await_count == 1 and not orders
    args = request.await_args.args
    quote = json.loads(args[3][0]["content"][0]["text"])["quote"]
    assert quote["formula26"] == FACTS
    assert quote["scanner_context"]["side"] == "BUY" and quote["scanner_context"]["setup"] == "breakout"
    assert "formula26" in args[5]["format"]["schema"]["required"]
    assert desk.last_analysis["local_trigger"]["side"] == "BUY" and desk.last_analysis["action"] == "WAIT"


async def test_explicit_approval_uses_the_standard_risk_plan_and_journal(workstation):
    desk, requests, orders, _ = workstation("SELL", "reversal", approve=True)
    await desk.observe()
    assert orders == ["SELL"] and desk.pending_entry.signal.setup == "reversal"
    await desk.dispatch_writer
    assert desk.state()["formula26"]["last_review"]["approved"] is True
    assert requests[0][0]["formula26"] == FACTS
    with closing(sqlite3.connect(desk.settings.entry_review_path)) as db:
        [(raw,)] = db.execute("SELECT payload FROM execution_dispatches").fetchall()
    dispatch = json.loads(raw)
    assert dispatch["strategy"] == "chart" and dispatch["setup"] == "reversal"
    evidence = dispatch["execution_observation"]
    assert evidence["formula26_confirmation"] == FACTS
    assert evidence["risk_plan"]["source"] == "fixed"
    assert evidence["risk_plan"]["reference_price"] == evidence["click"]["bid"] == 20003.75
    pending = desk.pending_entry
    filled = OrderRow(desk.binding.symbol, "Sell", "Market", "1", "Filled", "1001", fill_price=20003.75)
    closed = OrderRow(desk.binding.symbol, "Buy", "Take profit", "1", "Filled", "1002", fill_price=19996.25)
    await desk._save_entry_review(pending, filled, False, None, None, START+timedelta(seconds=32))
    await desk._save_entry_review(pending, filled, True, closed, 150, START+timedelta(minutes=1))
    [row] = desk.entry_review.page(1)["entries"]
    assert row["formula26_confirmation"] == FACTS and row["setup"] == "reversal"
    assert row["closed"] and row["exit_kind"] == "Take profit"


async def test_late_model_cannot_enter_after_the_original_rejection_expired(workstation):
    desk, requests, orders, publish = workstation("SELL", "reversal", approve=True)
    # A recent snapshot does not give the same rejection another eight seconds.
    publish((36, 20004))
    decide = desk.observer.decide

    async def delayed(chart, quote):
        answer = await decide(chart, quote)
        publish((39, 20004))
        return answer

    desk.observer.decide = delayed
    await desk.observe()
    assert requests[0][0]["formula26"] == FACTS
    assert desk.last_analysis["execution_block"] == "formula26_expired"
    assert not desk.last_analysis["accepted"] and not orders and desk.pending_entry is None


@pytest.mark.parametrize("case", ["stop_streak", "bid_at_dispatch"])
async def test_approved_reversal_still_checks_entry_and_live_book(workstation, case):
    desk, requests, orders, _ = workstation("SELL", "reversal", approve=True, drift=case == "bid_at_dispatch")
    if case == "stop_streak":
        desk.chart_stop_streaks["SELL"] = lean.StopStreak(2, desk.market.tick.timestamp)
    await desk.observe()
    assert requests[0][0]["formula26"] == FACTS
    assert not orders and desk.pending_entry is None and desk.dispatch_writer is None
    if case == "stop_streak":
        assert desk.last_analysis["execution_block"] == "same_side_stop"
    else:
        assert desk.market.book.bid == 20000.75 and desk.last_analysis["execution_block"] == "formula26_expired"


@pytest.mark.parametrize("last,eligible", [(20004, False), (19998, True), (19995.25, True), (19995, False)])
async def test_dynamic_turn_requires_decline_and_both_prices_in_range(workstation, last, eligible):
    desk, requests, orders, publish = workstation("SELL" if eligible else "WAIT", "reversal" if eligible else None,
                                                  approve=eligible,
                                                  formula26_mode="dynamic_ticks", nq_fixed_30=True)
    publish((30.25, last))
    await desk.observe()
    [request] = requests
    data = desk.state()["formula26"]
    assert data["mode"] == "dynamic_ticks" and data["tick_ready"]
    assert data["touch_points"] == .5 and data["max_distance_points"] == 10
    assert ("formula26" in request[0]) is eligible
    if eligible:
        assert orders == ["SELL"]
        await desk.dispatch_writer
        proof = request[0]["formula26"]["turn"]
        assert proof["peak"] == 20005 and proof["trigger_last"] == last
        assert data["last_review"]["turn"] == proof
        assert desk.pending_entry.execution_observation["formula26_confirmation"]["turn"] == proof
    else:
        assert request[1] is lean.Signal and data["last_review"] is None
        assert not orders and not desk.dispatch_writer


@pytest.mark.parametrize("changed", ["stall", "break", "book", "lost", "time"])
async def test_dynamic_model_rechecks_tape_before_sending(workstation, changed):
    desk, requests, orders, publish = workstation("SELL", "reversal", approve=True,
                                                  formula26_mode="dynamic_ticks")
    publish((30.1, 19998))
    decide = desk.observer.decide

    async def delayed(chart, quote):
        answer = await decide(chart, quote)
        if changed == "stall":
            publish((31.25, 19998))
        elif changed == "break":
            publish((30.2, 20006), (30.8, 19997))
        elif changed == "book":
            at = lean.datetime.now(UTC)
            quote = BookQuote(quote_only=True, timestamp=at, bid=19994.75, ask=19995)
            desk.accept(BridgeBatch(contract=desk.settings.contract, ticks=[quote]),
                        Source.NINJATRADER, uuid4().hex, at)
        elif changed == "lost":
            desk.formula.reset()
        else:
            publish((39, 19997))
        return answer

    desk.observer.decide = delayed
    await desk.observe()
    assert "turn" in requests[0][0]["formula26"]
    assert desk.last_analysis["execution_block"] == "formula26_expired"
    assert not orders and desk.pending_entry is None


async def test_dynamic_independent_setup_and_one_review_per_level(workstation):
    desk, requests, orders, publish = workstation("BUY", "retest", formula26_mode="dynamic_ticks")
    publish((30.1, 19998))
    await desk.observe()
    assert orders == ["BUY"] and "turn" in requests[0][0]["formula26"]
    assert not desk.state()["formula26"]["last_review"]["approved"]
    assert "formula26_confirmation" not in desk.pending_entry.execution_observation
    await desk.dispatch_writer


async def test_dynamic_wakeup_does_not_consume_first_unconfirmed_trade(workstation, monkeypatch, tmp_path):
    desk, _, orders, publish = workstation(formula26_mode="dynamic_ticks")
    budget = BudgetGuard.initialize(tmp_path/"dynamic.db", monthly_limit_micros=100_000_000,
                                    renewal_anchor=START, opening_spent_micros=0)
    desk.observer = HybridObserver("unused", budget, "unused")
    desk.observer.next_astra = float("inf")
    answer = learning_router.FormulaSignal(action="WAIT", formula26=False, reason="Wait")
    response = SimpleNamespace(status="completed", output_text=answer.model_dump_json())
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(lean, "limited_response", request)
    desk.formula.items = [formula26.Level("candle", 20000, 19987, 20005, EPOCH-900, EPOCH)]
    publish((30.1, 20004))
    assert desk.formula.woken is None
    desk.prior_high_wakeup.clear()
    publish((30.25, 19998))
    assert desk.formula.woken == EPOCH+30 and desk.prior_high_wakeup.is_set()
    await desk.observe()
    assert request.await_count == 1 and not orders
    args = request.await_args.args
    assert "turn" in json.loads(args[3][0]["content"][0]["text"])["quote"]["formula26"]
    assert formula26.DYNAMIC_INSTRUCTION in args[4]
    assert desk.state()["formula26"]["last_review"]["approved"] is False
    assert not desk.formula.items and desk.pending_entry is None
    await desk.observe()
    assert request.await_count == 1 and desk.pending_entry is None


def test_dynamic_workstation_mode_is_explicit_and_validated(monkeypatch):
    monkeypatch.setattr(lean, "load_dotenv", lambda: None)
    monkeypatch.setenv("AHT_BRIDGE_SECRET", "a"*40)
    monkeypatch.setenv("AHT_NQ_FORMULA26_MODE", "dynamic_ticks")
    assert LeanSettings.from_env().formula26_mode == "dynamic_ticks"
    monkeypatch.setenv("AHT_NQ_FORMULA26_MODE", "invalid")
    with pytest.raises(ValueError, match="AHT_NQ_FORMULA26_MODE"):
        LeanSettings.from_env()
