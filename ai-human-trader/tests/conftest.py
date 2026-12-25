from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from aht.contracts import Config, Proposal, Tick
from aht.settings import Settings
from aht.storage import Base, Store

MOMENT = datetime(2026, 12, 2, 15, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path):
    return Settings("test-ui-" + "a" * 64, "test-bridge-" + "b" * 64,
                    f"sqlite+aiosqlite:///{(tmp_path / 'db.sqlite').as_posix()}",
                    None, "http://testserver", tmp_path / "evidence",
                    provider_ai_allowed=True)


@pytest.fixture
async def provision(settings):
    store = Store(settings.database_url)
    async with store.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(text("select 1"))
    await store.close()


@pytest.fixture
def config():
    return Config(contract_expiry="2026-12", sim_slippage_ticks=1)


@pytest.fixture
def tick():
    return Tick(timestamp=MOMENT, last=20_000, bid=19_999.75, ask=20_000.25, volume=1)


@pytest.fixture
def proposal():
    return Proposal(
        decision_id="91" * 12, snapshot_id="92" * 12, timestamp_utc=MOMENT, instrument="NQ",
        contract_expiry="2026-12", action="LONG", market_regime="range", higher_timeframe_bias="neutral",
        market_structure="test structure", setup_type="test setup", confidence_score=.9,
        key_observations=["test"], supporting_evidence=["test"], conflicting_evidence=[],
        entry_zone_min=20_000, entry_zone_max=20_005, invalidation_price=19_998,
        nearest_support=19_997, nearest_resistance=20_030, estimated_available_room_ticks=44,
        setup_status="confirmed", entry_trigger="fixture", decision_reason="automated test fixture",
        rejection_reason=None, next_observation="test", valid_until_utc=MOMENT + timedelta(seconds=7),
    )
