"""Verify an existing local run. Do not unpickle any untrusted files."""

from pathlib import Path
import sys
import json
import re
from hashlib import sha256

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / ".deps"), str(HERE)]
import pandas as pd
import numpy as np


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify(out):
    config = json.loads((out / "freeze.json").read_text(encoding="utf-8"))
    assert config["enabled"] is False
    for key, filename in (
        ("design_sha256", "design.json"),
        ("sha256", "frozen.joblib"),
        ("specialists_sha256", "specialists.joblib"),
    ):
        assert digest(out / filename) == config[key], filename
    for name, value in config["sources"].items():
        assert digest(HERE / name) == value, name
    df = pd.read_csv(out / "signals.csv")
    raw = pd.read_csv(out / "features.csv")
    assert raw.feature_last_tick.lt(raw.stamp).all()
    assert not df.duplicated(["id", "model"]).any()
    assert df.groupby("id").model.nunique().eq(8).all()
    assert set(df.day) == set(config["steps"]["test"])
    assert (df.stamp < df.send).all() and (df.send < df.fill_stamp).all()
    assert (df.fill_stamp <= df.exit_stamp).all()
    side = np.where(df.side == "LONG", 1, -1)
    assert (side * (df.target - df.entry_price) == 7.5).all()
    assert (side * (df.entry_price - df.stop) == 7.5).all()
    assert np.allclose(side * (df.exit_price - df.entry_price) * 20 - df.commission, df.net)
    assert np.allclose(df.net, df.gross - df.slippage - df.commission)
    assert (df.loc[~df.executed, "realized_net"] == 0).all()
    assert np.allclose(df.loc[df.model != "Baseline", ["p_tp", "p_sl", "p_timeout"]].sum(axis=1), 1)
    for _, g in df[df.executed].groupby("model"):
        assert np.all(g.stamp.to_numpy()[1:] > g.exit_stamp.to_numpy()[:-1])
    comp = pd.read_csv(out / "comparison.csv").set_index("model")
    assert np.allclose(df.groupby("model").realized_net.sum(), comp.net.sort_index())
    assert np.allclose(comp.saved_loss - comp.missed_profit + comp.extra_net, comp.improvement)
    daily = pd.read_csv(out / "daily.csv")
    assert np.allclose(daily.groupby("model").net.sum(), comp.net.sort_index())
    events = [json.loads(row) for row in (out / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    checks = [r["event"] for r in events]
    assert checks.index("frozen_before_test") < checks.index("evaluated")
    assert checks[-1] == "finished"
    report = (out / "QUANT_RESEARCH_REPORT.md").read_text(encoding="utf-8")
    for dest in re.findall(r"\]\(([^)]+)\)", report):
        if not dest.startswith("https://"):
            assert (out / dest).is_file(), dest
    for image in ["drawdown", "equity", "reliability"]:
        assert (out / (image + ".png")).stat().st_size > 5000
    print(
        f"Verified {len(df)} scored rows and {df.id.nunique()} paired IDs, 8 models. "
        "Hashes, pre-decision times, fills, P&L, chronology, logs and local report links passed."
    )


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else HERE / "results")
