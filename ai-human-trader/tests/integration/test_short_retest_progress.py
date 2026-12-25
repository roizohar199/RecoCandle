import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from aht import short_retest_observation
from aht.contracts import paper_contract
from aht.lean import LeanSettings
from aht.openai_budget import BudgetGuard
from aht.setup_breakouts import ShortBreakout
from aht.short_retest_observation import Pair, Short, ShortRetestDesk


@pytest.fixture
def open_desk(tmp_path, monkeypatch):
    budget = tmp_path / "budget.sqlite3"
    BudgetGuard.initialize(budget, renewal_anchor=datetime.now(UTC), monthly_limit_micros=100_000_000,
                           opening_spent_micros=0)
    cfg = LeanSettings("a" * 40, "http://127.0.0.1:8765", paper_contract("NQ", "2026-12"),
                       allow_ai=True, api_key="test", budget_path=budget,
                       budget_organization="test")
    monkeypatch.setattr(short_retest_observation, "HybridObserver", lambda *args: AsyncMock())
    return lambda: ShortRetestDesk(cfg, tmp_path / "study.jsonl", shared_observer=AsyncMock())


def paired_sample(at, gross=None):
    trade = Short(at.timestamp(), 20000, 20007.5, 19992.5, gross=gross, exit_type="TP" if gross else None)
    return Pair(at, ShortBreakout(20000.5, int(at.timestamp())), 0.5, "fixture", trade, conditional=trade)


async def test_shutdown_restores_counts_and_discards_only_open_pair(tmp_path, open_desk):
    desk = open_desk()
    desk.tick_count, desk.completed_decisions, desk.accepted_short_breakouts, desk.discarded = 190, 8, 3, 1
    desk.pair = paired_sample(desk.started, gross=150)
    desk._record_if_complete()
    checkpoint = tmp_path / "study.progress.json"
    assert json.loads(checkpoint.read_text())["ticks"] == 190
    assert desk.observation_state()["completed_pairs"] == 1
    desk.tick_count += 20
    desk.pair = paired_sample(desk.started)
    await desk.close_review()
    await desk.close_review()
    restored = open_desk().observation_state()
    assert restored["started_at"] == desk.started.isoformat()
    assert (restored["ticks"], restored["model_decisions"], restored["model_short_breakouts"]) == (210, 8, 3)
    assert (restored["discarded_feed_gaps"], restored["discarded_on_shutdown"]) == (2, 1)
    assert not restored["active_pair"] and restored["completed_pairs"] == 1
    assert restored["baseline_net_usd"] == 146.90
    # A checkpoint cannot resurrect a completed row or its P&L if the journal is absent.
    desk.journal.unlink()
    read = open_desk().observation_state()
    assert read["completed_pairs"] == 0 and read["baseline_net_usd"] == 0 and read["ticks"] == 210


@pytest.mark.parametrize("contents", [
    "[", "null",
    json.dumps({"version": 1, "started_at": datetime.now(UTC).isoformat(), "ticks": True,
                "model_decisions": 3, "model_short_breakouts": 2, "discarded_feed_gaps": 0}),
])
def test_invalid_checkpoint_does_not_disable_study(tmp_path, open_desk, contents):
    (tmp_path / "study.progress.json").write_text(contents)
    read = open_desk().observation_state()
    assert read["mode"] == "observe" and read["ticks"] == 0 and read["model_decisions"] == 0
    assert read["progress_error"] == "could_not_restore_observation_counters"


async def test_failed_replace_preserves_previous_checkpoint_and_journal(open_desk, monkeypatch):
    desk = open_desk()
    desk.tick_count = 20
    desk.pair = paired_sample(desk.started, gross=150)
    desk._record_if_complete()
    original = desk.progress_path.read_bytes()

    def fail_replace(self, dest):
        raise OSError("locked")

    monkeypatch.setattr(Path, "replace", fail_replace)
    desk.tick_count += 30
    await desk.close_review()
    assert desk.progress_path.read_bytes() == original
    assert desk.progress_error == "could_not_save_observation_counters"
    assert not list(desk.journal.parent.glob("*.tmp"))
    assert open_desk().observation_state()["completed_pairs"] == 1
