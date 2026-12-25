import unittest
import numpy as np
from compare import Broker, SECOND, TICK_DTYPE, compare, outcomes, ARMS


def tape(prices):
    data = [(t*SECOND, p, 1, p, p+1) for t,p in prices]
    return Broker(np.array(data, dtype=TICK_DTYPE))


class ExecutionTest(unittest.TestCase):
    def test_order_and_gap(self):
        for sign in (1,-1):
            first = 400
            entry = first + (2 if sign == 1 else -1)
            t = tape([(0,400),(2,400),(3,400+sign*35),(4,400-sign*40)])
            result = t.trade(0,sign,1)
            self.assertEqual(result["entry"],entry/4)
            self.assertEqual((result["kind"],result["net_cents"]),("TP",14690))
            t = tape([(0,400),(2,400),(3,400-sign*40),(4,400+sign*35)])
            result = t.trade(0,sign,1)
            self.assertEqual(result["kind"],"SL")
            self.assertLess(result["net_cents"],-15810)
            t = tape([(0,400),(2,400),(7,400+sign*40)])
            self.assertEqual(t.trade(0,sign,1)["kind"],"exit_gap")

    def test_early_and_dynamic_same_fill(self):
        t = tape([(0,400),(2,400),(3,386),(4,385),(5,384),(6,370)])
        base = t.trade(0,1,1)
        dynamic, early = t.exits({"plan":{"stop_ticks":10,"target_ticks":20}},base,1)
        self.assertEqual((base["kind"],dynamic["kind"],early["kind"]),("SL","SL","EARLY"))
        self.assertEqual(base["fill_stamp"],dynamic["fill_stamp"])
        self.assertEqual(base["entry"],early["entry"])
        self.assertEqual(dynamic["stop_ticks"],10)
        self.assertEqual(early["net_cents"],-9810)

    def test_confirmation_and_no_future(self):
        history = [(t,400) for t in range(0,61,2)]
        t = tape(history + [(61,402),(62,405),(63,406),(64,440)])
        row = dict(at=60*SECOND, snapshot=60*SECOND,side="BUY",plan={"stop_ticks":10,"target_ticks":20})
        result = compare(t,row)
        self.assertEqual(result["fixed"]["fill_stamp"],62*SECOND)
        self.assertEqual(result["confirmation"]["fill_stamp"],63*SECOND)
        self.assertEqual(result["confirmation"]["entry"],408/4)
        self.assertEqual(result["dynamic"]["entry"],result["fixed"]["entry"])
        t = tape(history + [(62,400),(64,400),(66,400),(68,410),(70,445)])
        result = compare(t,row)
        self.assertEqual(result["confirmation"]["kind"],"no_confirmation")
        self.assertEqual(result["confirmation"]["net_cents"],0)
        self.assertEqual(outcomes([result],"confirmation")["mean_signal"],0)

    def test_unknown_is_not_zero(self):
        row = {k:{"kind":"missing_fill"} for k in ARMS}
        report = outcomes([row],"fixed")
        self.assertEqual((report["unknown_entry"],report["no_entry"]),(1,0))
        self.assertIsNone(report["mean_signal"])


if __name__ == "__main__":
    unittest.main()
