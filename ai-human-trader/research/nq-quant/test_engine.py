"""Causality, costs and end-to-end smoke tests. No broker code is invoked."""

import sys
from pathlib import Path
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / ".deps"), str(HERE)]
import numpy as np
import pandas as pd
from market import S, DAYS, TICK_DTYPE, FEE, Stream, session, iso, FEATURES
from engine import block, partition, clean, Engine, score_all, fit
from metrics import summary

A, B = session(DAYS[0])


def tape(prices):
    return Stream(
        np.array(
            [(A + i * S, int(b), 1, int(b), int(b) + 1) for i, b in enumerate(prices)], dtype=TICK_DTYPE
        ),
        A,
        B,
    )


def opportunity(side="LONG"):
    return dict(side=side, stamp=A, send=A + S, snapshot=A)


def position(at, exit_, event=-1, outcome="SL"):
    return dict(
        stamp=A + at * S,
        fill_stamp=A + (at + 1) * S,
        exit_stamp=A + exit_ * S,
        snapshot=A + at * S,
        event=event,
        setup="breakout",
        day=DAYS[0],
        side="LONG",
        outcome=outcome,
        accepted=True,
        reject="",
    )


class Backtest(unittest.TestCase):
    def test_limit_exact_and_tape_order(self):
        t = tape([1000, 1000, 1000, 1036, 940])
        r = t.replay(opportunity())
        self.assertEqual((r["entry_price"], r["target"], r["stop"]), (250.5, 258.0, 243.0))
        self.assertEqual(r["outcome"], "TP")
        self.assertEqual(r["net"], round(150 - FEE, 2))
        self.assertEqual(r["fill_stamp"], A + 2 * S)
        stop = tape([1000, 1000, 1000, 940, 1036]).replay(opportunity())
        self.assertEqual(stop["outcome"], "SL")
        self.assertEqual(stop["exit_price"], 939 / 4)

    def test_short_tp_sl_and_slip(self):
        r = tape([1000, 1000, 1000, 968, 1040]).replay(opportunity("SHORT"))
        self.assertEqual(r["outcome"], "TP")
        self.assertEqual((r["target"], r["stop"]), (969 / 4, 1029 / 4))
        z = tape([1000, 1000, 1000, 1028, 968]).replay(opportunity("SHORT"))
        self.assertEqual(z["outcome"], "SL")
        self.assertEqual(z["net"], round(-155 - FEE, 2))
        self.assertAlmostEqual(z["gross"] - z["slippage"] - z["commission"], z["net"])

    def test_same_timestamp_retains_file_order(self):
        s = tape([1000, 1000, 1000, 970, 1032])
        s.t[4] = s.t[3]
        self.assertEqual(s.replay(opportunity())["outcome"], "SL")

    def test_no_gap_imputation(self):
        arr = np.array(
            [(A + i * S, v, 1, v, v + 1) for i, v in [(0, 1000), (1, 1000), (2, 1000), (7, 1040)]],
            dtype=TICK_DTYPE,
        )
        self.assertEqual(Stream(arr, A, B).replay(opportunity())["failure"], "exit_gap")

    def test_structure_checked_again_at_send(self):
        row = opportunity()
        row.update(
            setup="breaker_block",
            structure=dict(
                side="BUY",
                setup="breaker_block",
                confirmed_at=A // S,
                formation=A // S - 100,
                low=249.0,
                high=250.0,
                invalidation=248.0,
            ),
        )
        self.assertEqual(tape([1000, 1000, 1000]).valid(row), "")
        self.assertEqual(tape([1000, 1010, 1000]).valid(row), "structure_expired")
        self.assertEqual(tape([991, 1000, 1000]).valid(row), "structure_expired")
        row["structure"]["confirmed_at"] -= 8
        self.assertEqual(tape([1000, 1000, 1000]).valid(row), "structure_expired")

    def test_session_liquidation(self):
        t = tape([1000] * 9)
        t.end = A + 10 * S
        r = t.replay(opportunity())
        self.assertEqual(r["outcome"], "TIMEOUT")
        self.assertAlmostEqual(r["net"], -15 - FEE)

    def test_future_mutation(self):
        x = [100000 + (i % 13) for i in range(2100)]
        a = tape(x)
        b = tape(x[:2000] + [99000] * 100)
        r = dict(stamp=A + 2000 * S, snapshot=A + 1999 * S, side="LONG")
        f = lambda s: pd.Series(s.features(r, None))
        pd.testing.assert_series_equal(f(a), f(b))
        self.assertLess(f(a).feature_last_tick, r["stamp"])

    def test_purge_and_embargo(self):
        df = pd.DataFrame(
            [
                position(1, 11),
                position(350, 362),
                position(500, (B - A) // S),
                position(600, (B - A) // S + 1),
            ]
        )
        self.assertEqual(partition(df, [DAYS[0]], DAYS[1]).stamp.tolist(), [A + 350 * S])

    def test_position_substitution_and_retry(self):
        df = pd.DataFrame(
            [
                position(5, 75),
                position(64, 67),
                position(90, 100),
                position(125, 129),
                position(139, 150, A + 130 * S),
                position(155, 163),
            ]
        )
        self.assertEqual(
            block(df).skip.tolist(), ["", "position_open_or_pending", "", "same_side_stop", "", "same_minute"]
        )
        df.loc[0, ["accepted", "reject"]] = [False, "filter"]
        self.assertTrue(block(df).executed.iloc[1])
        self.assertEqual(block(df).skip.iloc[2], "same_minute")

    def test_offline_only(self):
        with self.assertRaises(RuntimeError):
            Engine({}, {}, {}, "test").score(None, "Baseline")

    def test_integration_deterministic_and_labels_blind(self):
        rng = np.random.default_rng(421)

        def sample(day):
            records = []
            for i in range(36):
                t = session(day)[0] + (600 + i * 65) * S
                y = i % 2
                records.append(
                    dict(
                        **{k: rng.normal() for k in FEATURES},
                        id=day + str(i),
                        at=iso(t),
                        day=day,
                        stamp=t,
                        send=t + S,
                        snapshot=t - 2 * S,
                        feature_last_tick=t - 1,
                        fill_stamp=t + 2 * S,
                        exit_stamp=t + 4 * S,
                        side="LONG",
                        setup="breakout",
                        hour=10,
                        event=-1,
                        regime="trend",
                        volatility="high",
                        entry_price=10,
                        exit_price=17.5 if y else 2.25,
                        stop=2.5,
                        target=17.5,
                        outcome="TP" if y else "SL",
                        net=(150 if y else -155) - FEE,
                        commission=FEE,
                        slippage=5 if y else 10,
                        gross=155 if y else -145,
                        failure="",
                    )
                )
            return pd.DataFrame(records)

        train, cal, val, test = map(sample, DAYS[:4])
        engine, _ = fit(train, cal, val, "offline")
        x = score_all(engine, test, test)
        y = score_all(engine, test.assign(net=1000, outcome="TP", exit_price=500), test)
        pd.testing.assert_frame_equal(x, y)
        self.assertEqual(len(x), 8 * len(test))
        self.assertEqual(len(summary(x, [DAYS[3]])), 8)
        self.assertNotIn("net", clean(test).columns)
        self.assertFalse(engine.enabled)
        with self.assertRaises(ValueError):
            clean(test.assign(feature_last_tick=test.stamp + S))


if __name__ == "__main__":
    unittest.main()
