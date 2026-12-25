import unittest
from pathlib import Path
import numpy as np

from signals import SECOND, TICKS, candidates
from execution import label, metrics, simulate, usable
from models import features, fit, predict, wilson, wilson_source


def signal(side="BUY"):
    return dict(id="s", day="2026-01-01", part="TEST", symbol="NQ", side=side, stamp=60*SECOND,
                confirmed_at=60, retest_at=0, level=100, rejection=100 if side == "BUY" else 102, close=101, delta=5,
                actionable=True, atr14=4, depth_ticks=2, elapsed_s=60, session_hour=3,
                spread_ticks=1, distance_ticks=3)


def tape(side, prices):
    sign = 1 if side == "BUY" else -1
    rows = []
    for i, price in enumerate(prices):
        mid = 404 + sign * price
        rows.append(((60+i)*SECOND, mid, 2, mid-1, mid+1))
    return np.array(rows, dtype=TICKS)


class Experiment(unittest.TestCase):
    def test_ticks_and_brackets(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            for path, expected in [([0,0,0,33,-40], "TP"), ([0,0,0,-36,40], "SL")]:
                r = label(signal(side), tape(side, path), 300*SECOND)
                self.assertEqual(r["outcome"], expected)
                self.assertEqual(r["entry_price"], 101 + sign*.5)
                self.assertEqual(r["target_price"], r["entry_price"] + sign*7.5)
                self.assertEqual(r["stop_price"], r["entry_price"] - sign*7.5)
                self.assertEqual(r["net_usd"], 146.9 if expected == "TP" else -203.1)

    def test_time_exit_and_gap(self):
        r = label(signal(), tape("BUY", [0]*183), 300*SECOND)
        self.assertEqual((r["outcome"], r["net_usd"]), ("TIMEOUT", -23.1))
        r = label(signal(), tape("BUY", [0,0,0]), 300*SECOND)
        self.assertEqual(r["block"], "missing_exit_ticks")
        self.assertNotIn("outcome", r)
        r = label(signal(), tape("BUY", [0,-5,0,33]), 300*SECOND)
        self.assertEqual(r["block"], "reversed_before_send")

    def test_portfolio(self):
        a = dict(signal(), outcome="SL", entry_stamp=62*SECOND, exit_stamp=65*SECOND, net_usd=-158.1)
        b = dict(a, id="b", stamp=64*SECOND, entry_stamp=66*SECOND, exit_stamp=70*SECOND)
        c = dict(b, id="c", stamp=66*SECOND, entry_stamp=68*SECOND, exit_stamp=71*SECOND)
        rows = simulate([a,b,c], "A", lambda _: True)
        self.assertEqual([r["decision"] for r in rows], ["OPEN", "SKIP", "OPEN"])
        self.assertEqual(metrics(rows)["max_drawdown_usd"], 316.2)
        self.assertEqual(simulate([a,b,c], "B", lambda r:r["id"] != "s")[1]["decision"], "OPEN")

    def test_boundary_and_features(self):
        a = dict(signal(), outcome="TP", exit_stamp=70*SECOND, net_usd=146.9)
        self.assertEqual(usable([a], 70*SECOND), [])
        self.assertEqual(usable([a], 71*SECOND), [a])
        rows = [dict(a, outcome=k, net_usd=net) for k,net in zip(("TP","SL","TIMEOUT"), (146.9,-158.1,5))]
        model, means = fit(rows)
        self.assertEqual(means["TIMEOUT"], 5)
        self.assertTrue(features([a]).equals(features([dict(a, outcome="SL", net_usd=-300, exit_price=555)])))
        self.assertAlmostEqual(sum(v for k,v in predict(model,means,[a])["s"].items() if k.startswith("p_")),1)

    def test_wilson_freeze(self):
        source = wilson_source(Path.home()/"OneDrive/שולחן העבודה/nq_tp_sl_filter.py")
        hist = [dict(signal(), outcome="TP" if i<30 else "SL", exit_stamp=70*SECOND,
                     net_usd=146.9 if i<30 else -158.1) for i in range(50)]
        new = [dict(hist[0],id="x",stamp=80*SECOND,exit_stamp=90*SECOND),
               dict(hist[0],id="y",stamp=90*SECOND,exit_stamp=100*SECOND),
               dict(hist[0],id="z",stamp=101*SECOND,exit_stamp=110*SECOND)]
        self.assertEqual(wilson(source,hist,new)[0],set())
        self.assertEqual(wilson(source,hist,new,update=True)[0],{"z"})

    def test_future_ticks_do_not_change_signal(self):
        prices = [400,401,402,403,404,405,406,405,404,407,407,410,411,412]
        ticks = [(i*60*SECOND, p, 5, p, p+1) for i,p in enumerate(prices)]
        ticks.insert(10, (600*SECOND, 406, 5, 406, 407))
        data = np.array(ticks,dtype=TICKS)
        first = list(candidates(data,"day","NQ",0))
        self.assertTrue(first)
        data["last"][-1] = 1000
        self.assertEqual(first, list(candidates(data,"day","NQ",0)))


if __name__ == "__main__":
    unittest.main()
