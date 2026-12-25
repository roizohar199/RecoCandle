from datetime import date, datetime, timedelta, time, UTC

import pytest

from aht.contracts import Source, Tick, TickBatch, paper_contract
from aht.dalton_value import DaltonValue, ValueArea
from aht.lean import LeanDesk, LeanSettings
from aht.market import Market
from aht.ninjatrader_ticks import EPOCH, HEADER, LOCAL, SECOND
from aht.prior_high import NY, _session
from test_filled_ticket import desktop
from test_tradingview_ticket import Node


def feed(profile, market, at, price, volume=10):
    trade = Tick(timestamp=at, last=price, bid=price-.25, ask=price+.25, volume=volume)
    market.apply(trade)
    profile.apply(trade)


def test_cache_uses_complete_previous_rth_in_same_contract(tmp_path):
    path = tmp_path / "profile.json"
    market = Market(paper_contract("NQ", "2027-03"))
    profile = DaltonValue(market, path)
    day = date(2026, 12, 18)
    start, end = _session(day)
    for at in range(start, end, 15):
        feed(profile, market, datetime.fromtimestamp(at, UTC), 100)
    feed(profile, market, datetime.fromtimestamp(end, UTC), 500)
    profile = DaltonValue(market, path)
    monday = datetime(2026, 12, 21, 9, 30, tzinfo=NY)
    feed(profile, market, monday, 100.25)
    assert profile.prior() == ValueArea(day, 400, 400, 400)
    assert profile.context(market, 100.25)["nearest_references"]["prior_vah"]["distance_ticks"] == 1
    profile.reset()
    feed(profile, market, monday + timedelta(days=1), 100)
    assert profile.prior() is None


async def test_restore_previous_from_last_files_after_restart(tmp_path):
    contract = paper_contract("NQ", "2027-03")
    market = Market(contract)
    path = tmp_path / "profile.json"
    folder = tmp_path / "NQ 03-27"
    folder.mkdir()
    day = date(2026, 12, 24)
    start, end = _session(day)
    # One print per 15-second bucket, including the shortened session's last bucket.
    for hour in range(start // 3600 * 3600, end, 3600):
        first = max(start, hour)
        count = (min(end, hour + 3600) - first) // 15
        wall = datetime.fromtimestamp(first, LOCAL)
        stamp = EPOCH + (first + int(wall.utcoffset().total_seconds())) * SECOND
        file = folder / datetime.fromtimestamp(hour + 3600, LOCAL).strftime("%Y%m%d%H00.Last.ncd")
        raw = HEADER.pack(1, .25, 100.0, stamp) + bytes([0, 32, 1]) + bytes([5, 32, 15, 1]) * (count - 1)
        file.write_bytes(raw)
    monday = date(2026, 12, 28)
    profile = DaltonValue(market, path)
    file.write_bytes(raw[:-4])
    await profile.restore_previous(monday, tmp_path)
    assert profile.area is None and not path.exists()
    file.write_bytes(raw)
    await profile.restore_previous(monday, tmp_path)
    restored = DaltonValue(market, path)
    feed(restored, market, datetime.combine(monday, time(9, 30), NY), 100.25)
    assert restored.prior() == ValueArea(day, 400, 400, 400)
    assert restored.context(market, 100.25)["nearest_references"]["prior_val"]["distance_ticks"] == 1


@pytest.mark.parametrize(("prices", "setup", "side"), [
    ([100, 101.25, 101.50, 101.75], "dalton_acceptance", "BUY"),
    ([101.25, 100.75, 100.75, 100.50], "dalton_rejection", "SELL"),
])
def test_dalton_only_creates_candidate_after_both_closes(prices, setup, side):
    market = Market(paper_contract("NQ", "2027-03"))
    profile = DaltonValue(market, None)
    profile.area = ValueArea(date(2026, 12, 17), 396, 400, 404)
    at = datetime(2026, 12, 18, 9, 30, tzinfo=NY)
    for index, price in enumerate(prices):
        feed(profile, market, at + timedelta(seconds=15 * index), price)
        if index < 3:
            assert profile.candidates(market) == []
    [candidate] = profile.candidates(market)
    assert (candidate.setup, candidate.side, candidate.invalidation) == (setup, side, 101)
    profile.reset()
    assert profile.candidates(market) == []


@pytest.mark.parametrize("account_label", ["Paper Trading", "Tradovate"])
@pytest.mark.parametrize("setup", ["dalton_rejection", "dalton_acceptance"])
async def test_dalton_uses_the_selected_trading_panel(tmp_path, monkeypatch, account_label, setup):
    import aht.lean as lean

    at = datetime.combine(date(2026, 12, 18), time(9, 30), NY).astimezone(UTC)
    prices = ((26999.50, 26999.75, 27000, 27000.25, 27000.50, 27000.50)
              if setup == "dalton_acceptance" else (27000.25, 26999.75, 26999.50, 26999.50))
    seconds = 15 * (len(prices) - 1) + 1

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (at + timedelta(seconds=seconds)).astimezone(tz)

    monkeypatch.setattr(lean, "datetime", Clock)
    d = desktop(True)
    selector = Node(1, "Collapse account manager")
    selector.children.append(Node(0, account_label))
    footer = Node(0, "Footer", identifier="footer-chart-panel")
    footer.children.append(selector)
    d.document.children.append(footer)
    contract = paper_contract("NQ", "2027-03")
    bot = LeanDesk(LeanSettings("x"*40, "http://127.0.0.1", contract,
                                entry_review_path=tmp_path / "entries.db", dalton_enabled=True), object(), d)
    bot.set_mode("desktop_continuous")
    bot.binding = d.binding
    bot.dalton.area = ValueArea(date(2026, 12, 17), 107960, 107980, 108000)
    quotes = [Tick(timestamp=at + timedelta(seconds=15 * index), last=price,
                   bid=price-.25, ask=price+.25, volume=10) for index, price in enumerate(prices)]
    bot.accept(TickBatch(contract=contract, ticks=quotes), Source.NINJATRADER, "dalton", Clock.now(UTC))
    assert await bot._try_structure(d, d.binding)
    if bot.dispatch_writer is not None:
        await bot.dispatch_writer
    assert bot.pending_entry is not None, (bot.last_execution_skip, bot.status, d.events)
    evidence = bot.pending_entry.execution_observation
    assert evidence["structure_setup"]["setup"] == setup
    assert evidence["risk_plan"]["stop_ticks"] == 30
    assert evidence["risk_plan"]["target_ticks"] == 30
    assert d.events.count("dispatch") == 1
