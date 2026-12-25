from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from aht import learning_archive as archive
from aht import learning_ideas
from aht.contracts import Tick, paper_contract
from aht.learning_replay import Replay
from aht.market import Market

SECOND = archive.SECOND
AT = datetime(2026, 11, 16, 15, 30, tzinfo=UTC)
TAPE = [(offset, 100000, 100001) for offset in range(1, 181, 4)]


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("quotes", [
    [(0, 99900, 99901), (1, 100000, 100001), (1, 100037, 100038), (1, 99950, 99951)],
    [(1, 100000, 100001), (4, 99950, 99951)],
    [(1, 100000, 100040)],
    [(5, 100000, 100001)],
    [(1, 100000, 100001), (6, 99950, 99951)],
    [(4, 100000, 100001), (8, 99900, 99901)],
    [*TAPE, (181, 100003, 100004)],
    [*TAPE, (181, 100040, 100041)],
])
def test_vectorized_matches_replay(side: str, quotes: list[tuple[int, int, int]]) -> None:
    ticks = [Tick(timestamp=AT + timedelta(seconds=t), bid=b / 4, ask=a / 4, last=b / 4, volume=1)
             for t, b, a in quotes]
    replay = Replay(side, AT, None)
    expected = None
    for tick in ticks:
        expected = replay.update(tick)
        if expected is not None:
            break
    assert expected
    arr = np.asarray(quotes, dtype=np.int64)
    decisions = np.asarray([int(AT.timestamp()) * SECOND], dtype=np.int64)
    stamp = decisions[0] + arr[:, 0] * SECOND
    gaps = np.flatnonzero(np.diff(stamp) > 4 * SECOND).astype(np.int64) + 1
    actual, = archive._exits(stamp, arr[:, 1], arr[:, 2], decisions, gaps, 1 if side == "BUY" else -1)
    assert actual == {key: expected[key] for key in actual}


def _write(path: Path, at: datetime, *, change: bool) -> list[Tick]:
    t = np.arange(-1, archive.SESSION, dtype=np.int64)
    stamp = (int(at.timestamp()) + t) * SECOND
    stamp[1] += SECOND // 2  # partial first bar
    last = 100000 + (t // 15) % 9
    last[0] = 90000  # premarket, excluded from all RTH bars
    if change:
        last[t >= 1800] += 1000
    size = 1 + t % 7
    np.savez(path, stamp=stamp, size=size, last=last, bid=last, ask=last + 1)
    return [Tick(timestamp=datetime.fromtimestamp(int(stamp[i]) / SECOND, UTC), last=int(last[i]) / 4,
                 volume=int(size[i])) for i in range(1, 1801)]


def test_sessions_use_only_closed_bars_with_live_rth_vwap_and_no_stocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive, "SOURCES", tmp_path)
    path = tmp_path / "fresh_ticks_2026-10-16.npz"
    at = datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
    ticks = _write(path, at, change=False)
    _write(tmp_path / "native_rth_2026-11-16.npz", AT - timedelta(hours=1), change=False)
    assert not archive.load("2026-10-15")
    rows = archive.load("2026-10-16")
    assert len(rows) == 773
    assert rows[0]["decided_at"] == "2026-10-16T13:30:01+00:00"
    assert rows[-1]["decided_at"] == "2026-10-16T19:56:01+00:00"
    assert rows[2]["features"] == {} and rows[3]["features"]["frames"]["15s"]
    assert rows[60]["features"]["breadth"] is None
    assert rows[60]["expiry"] == "2026-12"
    market = Market(paper_contract("NQ", "2026-12"))
    for tick in ticks:
        market.apply(tick)
    chart: dict[str, Any] = {"frames": market.chart_data(("15s", "1m", "5m", "15m"), 4),
                            "coverage_started_at": ticks[0].timestamp.timestamp()}
    evidence = {"quote": {"timestamp": (at + timedelta(minutes=30)).isoformat()},
                "model_input": {"chart": chart}}
    assert rows[60]["features"] == learning_ideas.features(rows[60], evidence)
    _write(path, at, change=True)
    all_rows = archive.load("2026-11-16")
    assert len(all_rows) == 2 * len(rows)
    assert all_rows[len(rows)]["decided_at"] == "2026-11-16T14:30:01+00:00"
    assert rows[60]["features"] == all_rows[60]["features"]
    assert rows[60]["BUY"]["entry_price"] != all_rows[60]["BUY"]["entry_price"]


def test_skip_missing_archive_fail_on_unordered_ticks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "SOURCES", tmp_path)
    assert archive.load("2026-12-11") == []
    bad = np.asarray([10, 8], dtype=np.int64)
    np.savez(tmp_path / "native_rth_2026-11-16.npz", stamp=bad, last=bad, size=bad, bid=bad, ask=bad)
    with pytest.raises(ValueError, match="Unordered"):
        archive.load("2026-12-11")

