"""No-submit benchmark tests. An actual send is always a failure."""

from types import SimpleNamespace

import pytest
from test_tradingview_ticket import FakeDesk

from aht import ticket_probe
from aht.contracts import Source, paper_contract
from aht.lean import LeanDesk, LeanSettings


def mock_desk(qty=4):
    desktop = FakeDesk(qty)
    desktop.nq_fixed_30 = True
    desktop.bind = lambda _: desktop.binding

    def no_submit(*args, **kwargs):
        pytest.fail("A diagnostic must be unable to submit an order")

    desktop.auto.Click = desktop._dispatch = desktop.click_when_flat = desktop.click_with_brackets = no_submit
    return SimpleNamespace(
        mode="stopped",
        epoch=4,
        ticket_probe_busy=True,
        ticket_probe_cancelled=False,
        desktop=desktop,
        settings=SimpleNamespace(
            contract=paper_contract("NQ", "2027-03"), nq_fixed_30=True, prior_high_layout="example"
        ),
        desktop_click_pending=False,
        pending_entry=None,
        source=Source.NINJATRADER,
        market=SimpleNamespace(book=SimpleNamespace(bid=26600, ask=26600.25)),
        fresh=lambda: True,
        _entry_gate=lambda *_: (None, None),
    )


@pytest.mark.parametrize("qty", [1, 2, 3, 4])
@pytest.mark.parametrize("case", ["valid", "wrong_stop", "wrong_target", "excess_risk", "late_stop", "draft"])
async def test_no_submit_probe(qty, case, monkeypatch):
    desk = mock_desk(qty)
    desktop = desk.desktop
    monkeypatch.setattr("aht.tradingview_ticket._input_stamp", lambda: 0)
    if case == "wrong_stop":
        desktop.on_recheck = lambda: setattr(desktop.stop[2], "Value", "31")
    elif case == "wrong_target":
        desktop.on_recheck = lambda: setattr(desktop.target[2], "Value", "29")
    elif case == "late_stop":
        mark = ticket_probe.ticket_timing.mark

        def change(stage):
            mark(stage)
            if stage == "marker":
                desktop.stop[2].Value = "29"

        monkeypatch.setattr(ticket_probe.ticket_timing, "mark", change)
    elif case == "excess_risk":
        desktop.sell.Name = "Sell 26,610.25"
    elif case == "draft":
        desktop.document.children.append(desktop.ticket)
    await ticket_probe.run_once(desk)
    probe = desk.ticket_probe
    assert probe["no_submit"] and not desk.ticket_probe_busy and desk.mode == "stopped"
    assert probe["result"] == ("verified" if case == "valid" else "blocked")
    metrics = probe["timing"]["elapsed_ms"]
    assert "native_start" not in metrics and "native_return" not in metrics
    if case == "valid":
        assert metrics["marker"] <= metrics["final_brackets"] <= metrics["verified_no_submit"]
        assert probe["quote_gap_ticks"] == 0 and probe["stop_ticks"] == probe["target_ticks"] == 30
    else:
        assert "verified_no_submit" not in metrics
    if case == "draft":
        assert not desktop.events
    assert desktop.events.count("open") <= 1
    assert "dispatch" not in desktop.events


def test_busy_probe_prevents_arming():
    cfg = LeanSettings(
        feed_secret="x" * 32, origin="http://testserver", contract=paper_contract("NQ", "2027-03")
    )
    desk = LeanDesk(cfg, desktop=FakeDesk())
    desk.ticket_probe_busy = True
    with pytest.raises(ValueError, match="no-submit"):
        desk.set_mode("desktop_continuous")
    old = desk.epoch
    desk.set_mode("stopped")
    assert desk.epoch != old and not ticket_probe._idle(desk, old)
    assert not ticket_probe._idle(desk)


@pytest.mark.parametrize("change", ["initial_disconnect", "user_stop", "disconnect_in_ticket"])
async def test_initial_feed_reset_is_distinct_from_stop_and_late_reset(monkeypatch, change):
    desk = mock_desk()
    desk.source = None
    monkeypatch.setattr("aht.tradingview_ticket._input_stamp", lambda: 0)

    async def first_tick(_delay):
        desk.epoch += 1
        desk.source = Source.NINJATRADER
        desk.ticket_probe_cancelled = change == "user_stop"

    monkeypatch.setattr(ticket_probe.asyncio, "sleep", first_tick)
    if change == "disconnect_in_ticket":
        desk.desktop.on_recheck = lambda: setattr(desk, "epoch", desk.epoch + 1)
    await ticket_probe.run_once(desk)
    expected = {"initial_disconnect": "verified", "user_stop": "cancelled_or_timeout",
                "disconnect_in_ticket": "blocked"}
    assert desk.ticket_probe["result"] == expected[change]
    assert desk.desktop.events.count("open") == int(change != "user_stop")
    assert "dispatch" not in desk.desktop.events


@pytest.mark.parametrize("probe", [True, False])
def test_existing_server_cannot_count_as_a_new_timing_check(probe, monkeypatch, capsys):
    import sys
    from unittest.mock import Mock

    from scripts import start_tradingview

    connection = Mock()
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"ready":true,"profile":"lean","desktop_enabled":true}'
    monkeypatch.setattr(start_tradingview, "HTTPConnection", lambda *args, **kwargs: connection)
    monkeypatch.setattr(start_tradingview.uvicorn, "run", lambda *a, **kw: pytest.fail("second server"))
    monkeypatch.setattr(sys, "argv", ["start_tradingview.py"] + (["--check-ticket-once"] if probe else []))
    assert start_tradingview.main() == (1 if probe else 0)
    out, err = capsys.readouterr()
    assert ("CHECK NOT STARTED" in err) == probe
    assert ("already running" in out) == (not probe)
    connection.request.assert_called_once_with("GET", "/api/health")
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("enabled", [False, True])
async def test_launcher_opt_in_uses_live_feed_with_fake_ticket(monkeypatch, tmp_path, enabled):
    import asyncio
    import sys
    from datetime import UTC, datetime

    from scripts import start_tradingview

    from aht import lean
    from aht.contracts import BridgeBatch, Tick

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aht.tradingview_ticket._input_stamp", lambda: 0)
    cfg = LeanSettings(
        "a" * 40,
        "http://127.0.0.1:8765",
        paper_contract("NQ", "2027-03"),
        nq_fixed_30=True,
        prior_high_layout="example",
    )
    desktop = mock_desk().desktop
    desk = LeanDesk(cfg, desktop=desktop)
    now = datetime.now(UTC)
    tick = Tick(timestamp=now, last=26600, bid=26600, ask=26600.25, volume=1)
    desk.accept(BridgeBatch(contract=cfg.contract, ticks=[tick]), Source.NINJATRADER, "a" * 32, now)
    real_create = lean.create_app
    monkeypatch.setattr(lean, "create_app", lambda: real_create(cfg, desk))
    monkeypatch.setattr(sys, "argv", ["start_tradingview.py"] + (["--check-ticket-once"] if enabled else []))
    app = start_tradingview.tradingview_app()
    async with app.router.lifespan_context(app):
        for _ in range(60):
            if not desk.ticket_probe_busy:
                break
            await asyncio.sleep(0.02)
        assert not desk.ticket_probe_busy
        assert desktop.events.count("open") == int(enabled)
        if enabled:
            assert desk.state()["ticket_probe"]["result"] == "verified"
            assert desk.mode == "stopped" and desk.pending_entry is None
        else:
            assert desk.state()["ticket_probe"] is None
        assert not desk.last_ticket_timing and "dispatch" not in desktop.events
