from datetime import timedelta

from conftest import MOMENT

from aht.research import evaluate


def test_walk_forward_preserves_order_and_bootstrap_is_seeded():
    rows = [{"data": {"trade": {"exit_at": (MOMENT + timedelta(days=day)).isoformat(),
                                "pnl": float(day % 3 - 1)}}} for day in range(50)]
    result = evaluate(rows, 20, 42)
    assert result == evaluate(rows[::-1], 20, 42)
    assert result["walk_forward_windows"][0]["training"][1] < result["walk_forward_windows"][0]["testing"][0]
    assert evaluate(rows[:20], 20, 42)["status"] == "insufficient_sample"
