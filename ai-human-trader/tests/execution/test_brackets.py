from datetime import timedelta

from conftest import MOMENT

from aht.contracts import Action, paper_contract
from aht.execution import Account, Entry, PaperExecution, close_lots


def test_partials_use_individual_fill_prices_and_freeze_settings(config, tick, proposal):
    paper = PaperExecution()
    config.maximum_position_size = 2
    config.contracts = 2
    entry = Entry(proposal=proposal, config=config.model_copy(deep=True), contract=paper_contract("NQ", "2026-12"),
                  submitted=MOMENT, remaining=2, reference=tick.ask, evidence=[], input_context={},
                  model="test", prompt="test")
    assert paper.fill(entry, tick, 0) is None
    first = paper.fill(entry, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=1)}), 1)
    assert first and first.quantity == 1 and first.price == 20_000.50
    assert (first.tp, first.sl) == (20_005.50, 19_997.50)
    entry.remaining -= first.quantity
    config.tp_ticks = 40
    config.sl_ticks = 20
    second = paper.fill(entry, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=2),
                                                     "ask": 20_000.50}), 2)
    assert second and second.quantity == 1 and second.price == 20_000.75
    assert (second.tp, second.sl) == (20_005.75, 19_997.75)
    entry.remaining -= second.quantity
    account = Account(entry=entry, lots=[first, second])
    assert paper.reconcile(account)
    exits = close_lots(account, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=3),
                                                       "bid": 20_005.50, "ask": 20_005.75}))
    assert exits[0].lot.id == first.id and exits[0].price == first.tp
    assert account.lots == [second]


def test_short_stop_can_gap_beyond_trigger(config, tick, proposal):
    proposal = proposal.model_copy(update={"action": Action.SHORT, "entry_zone_min": 19_995,
                                          "entry_zone_max": 20_000, "invalidation_price": 20_002,
                                          "nearest_support": 19_980})
    entry = Entry(proposal=proposal, config=config, contract=paper_contract("NQ", "2026-12"),
                  submitted=MOMENT, remaining=1, reference=tick.bid, evidence=[], input_context={},
                  model="test", prompt="test")
    lot = PaperExecution().fill(entry, tick.model_copy(update={"timestamp": MOMENT + timedelta(seconds=1)}), 1)
    assert lot and (lot.tp, lot.sl) == (19_994.5, 20_002.5)
    entry.remaining = 0
    account = Account(entry=entry, lots=[lot])
    exits = close_lots(account, tick.model_copy(update={"bid": 20_004, "ask": 20_004.25}))
    assert exits[0].price == 20_004.50 and exits[0].reason == "STOP_LOSS"
    assert not account.lots
