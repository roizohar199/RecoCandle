from datetime import timedelta

import pytest
from conftest import MOMENT

from aht.contracts import Action, Mode, Proposal, paper_contract
from aht.execution import Account, validate_risk


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"action": Action.WAIT}, "decision_has_no_entry"),
        ({"action": Action.NO_TRADE}, "decision_has_no_entry"),
        ({"entry_zone_min": 20_001}, "spread_or_entry_zone"),
        ({"contract_expiry": "2027-03"}, "contract_mismatch"),
        ({"confidence_score": .4}, "below_minimum_confidence"),
        ({"estimated_available_room_ticks": 2}, "insufficient_room_to_target"),
        ({"invalidation_price": 19_990}, "spread_or_entry_zone"),
    ],
)
def test_proposal_gates(config, tick, proposal, change, expected):
    proposal = proposal.model_copy(update=change)
    result = validate_risk(config, Account(), paper_contract("NQ", "2026-12"), tick, proposal, MOMENT)
    assert result == expected


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"mode": Mode.OBSERVE_ONLY}, "mode_disallows_orders"),
        ({"mode": Mode.LIVE}, "mode_disallows_orders"),
        ({"news_filter": True}, "news_calendar_unavailable"),
        ({"direction": "SHORT"}, "direction_disabled"),
        ({"max_daily_loss": 20.0}, "daily_loss_limit"),
        ({"max_spread_ticks": 1}, "spread_or_entry_zone"),
    ],
)
def test_configuration_gates(config, tick, proposal, change, expected):
    assert validate_risk(config.model_copy(update=change), Account(),
                         paper_contract("NQ", "2026-12"), tick, proposal, MOMENT) == expected


def test_staleness_idempotence_and_remaining_loss(config, tick, proposal):
    contract = paper_contract("NQ", "2026-12")
    assert validate_risk(config, Account(), contract, tick, proposal, MOMENT) is None
    assert validate_risk(config, Account(), contract, tick, proposal,
                         MOMENT + timedelta(seconds=4)) == "stale_data_or_decision"
    assert validate_risk(config, Account(recent_ids=[proposal.decision_id]),
                         contract, tick, proposal, MOMENT) == "duplicate_decision"
    assert validate_risk(config, Account(realized=-150), contract, tick, proposal, MOMENT) == "daily_loss_limit"
    assert validate_risk(config, Account(losses=3), contract, tick, proposal, MOMENT) == "daily_trade_or_loss_streak_limit"


def test_strict_schema_rejects_model_changes_to_protection(proposal):
    payload = proposal.model_dump()
    with pytest.raises(ValueError, match="tp_ticks"):
        Proposal.model_validate({**payload, "tp_ticks": 100})
    with pytest.raises(ValueError, match="sl_ticks"):
        Proposal.model_validate({**payload, "sl_ticks": 100})
    assert set(Proposal.model_json_schema()["required"]) == set(Proposal.model_fields)
