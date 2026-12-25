"""Synthetic controls for chronological, single-position TV diagnostics."""

import unittest
from unittest.mock import patch

import tv_check as tv
from tv_check import INPUTS, NY, S, pd


def sample(day="2026-07-07"):
    time = pd.Timestamp(day + " 09:30", tz=NY).tz_convert("UTC")
    t = int(time.timestamp())
    start = t * S
    frame = pd.DataFrame(
        [
            dict(
                id=f"tv-NQU2026-{t}-breakout-BUY",
                day=day,
                at=time.isoformat(),
                side="LONG",
                setup="breakout",
                source="tv_1s_technical_proxy",
                contract="NQU2026",
                stamp=start,
                snapshot=start,
                send=start + S,
                fill_stamp=start + S,
                exit_stamp=start + 15 * S,
                failure="",
                entry_price=22000.0,
                target=22007.5,
                stop=21992.5,
                exit_price=22007.5,
                outcome="TP",
                net=144.86,
                gross=155.0,
                commission=5.14,
                slippage=5.0,
                **dict.fromkeys(tv.FEATURES, 1.0),
            )
        ]
    )
    calendar = pd.DataFrame(
        [dict(day=day, status="complete", contract="NQU2026", missing=0, conflicts=0, candidates=1, valid=1)]
    )
    return frame, calendar


class CalendarTests(unittest.TestCase):
    def test_ny_session_with_dst(self):
        for day in ["2026-01-07", "2026-07-07"]:
            data, cal = sample(day)
            frame, days = tv.audit(data, cal)
            self.assertEqual(days, [day])
            self.assertEqual(
                frame.session_end.iloc[0], int(pd.Timestamp(day + " 17:00", tz=NY).timestamp()) * S
            )

    def test_fail_on_wrong_dates_ids_gaps_costs_or_brackets(self):
        data, cal = sample()
        late = int(pd.Timestamp("2026-07-07 17:00:01", tz=NY).timestamp()) * S
        for corrupted, coverage in [
            (data.assign(exit_stamp=late), cal),
            (data.assign(id="unrelated"), cal),
            (data.assign(day="2026-07-08"), cal.assign(day="2026-07-08")),
            (data.assign(target=22008.0), cal),
            (data.assign(net=154.86), cal),
            (pd.concat([data, data]), cal.assign(candidates=2, valid=2)),
            (data, cal.assign(missing=1)),
            (data, cal.assign(conflicts=1)),
            (data, cal.assign(candidates=2)),
        ]:
            with self.assertRaises(ValueError):
                tv.audit(corrupted, coverage)

    def test_fixed_and_expanding_splits(self):
        days = pd.bdate_range("2024-01-02", periods=433).strftime("%Y-%m-%d").tolist()
        plans = tv.splits(days)
        self.assertEqual(plans["test"][0], plans["validation"][0])
        self.assertEqual(plans["test"][0] + plans["validation"][1] + plans["test"][1], days)
        self.assertEqual(
            [len(plans["test"][0]), len(plans["validation"][1]), len(plans["test"][1])], [259, 87, 87]
        )
        walk = []
        for pct in (60, 70, 80, 90):
            train, evaluate = plans[f"wf{pct}"]
            self.assertLess(train[-1], evaluate[0])
            self.assertEqual(train, days[: len(days) * pct // 100])
            walk.extend(evaluate)
        self.assertEqual(walk, days[259:])

    def test_purge_label_after_train_end_and_unknowns(self):
        frame, _ = sample()
        window, evaluate = ["2026-07-07"], ["2026-07-08"]
        late = int(pd.Timestamp("2026-07-07 17:00:01", tz=NY).timestamp()) * S
        rows = pd.concat(
            [
                frame,
                frame.assign(exit_stamp=late, id="bad"),
                frame.assign(failure="exit_gap", id="gap"),
                frame.assign(day=evaluate[0]),
            ]
        )
        self.assertEqual(tv.training(rows, window, evaluate).id.tolist(), frame.id.tolist())
        with self.assertRaises(ValueError):
            tv.training(rows, window, window)


class ExecutionTests(unittest.TestCase):
    def test_pending_and_open_exclusive_end(self):
        frame = pd.DataFrame(
            dict(
                stamp=[1, 1, 2, 3, 4],
                exit_stamp=[6, 4, 5, 6, 7],
                session_end=10,
                failure="",
                accepted=[False, True, True, True, True],
            )
        )
        self.assertEqual(tv.dispatch(frame).executed.tolist(), [False, True, False, False, True])
        with self.assertRaises(ValueError):
            tv.dispatch(frame.iloc[::-1])

    def test_unknown_reservation(self):
        frame = pd.DataFrame(
            dict(
                stamp=[1, 2, 3, 6, 11],
                exit_stamp=[3, 3, None, 8, 12],
                session_end=[10, 10, 10, 10, 20],
                failure=["same_second_both", "", "exit_gap", "", ""],
                accepted=True,
            )
        )
        x = tv.dispatch(frame, reserve=True)
        self.assertEqual(x.executed.tolist(), [False, False, False, False, True])
        self.assertEqual(x.skip.iloc[1], "position_open_or_pending")
        self.assertEqual(x.skip.iloc[3], "position_open_or_pending")

    def test_predict_never_receives_labels_and_reports_include_flat_days(self):
        frame, days = tv.audit(*sample())
        models = {m: m for m in tv.SCOPES[1:]}

        def predict(model, inputs):
            self.assertEqual(list(inputs.columns), INPUTS)
            self.assertNotIn("net", inputs)
            self.assertNotIn("outcome", inputs)
            return pd.DataFrame(dict(accepted=model != "pair", p_tp=0.6), index=inputs.index)

        with patch.object(tv, "predict", predict):
            trade_stream = pd.concat(
                [tv.dispatch(s) for _, s in tv.compare(frame, ["2026-07-06"], days, models)]
            )
        total, daily, groups = tv.reports(trade_stream, days + ["2026-07-08"], "test")
        self.assertEqual(len(daily), 8)
        pair = total.set_index("model").loc["pair"]
        self.assertEqual((pair.trades, pair.tied, pair.worse), (0, 1, 1))
        self.assertEqual(pair.delta_vs_setup, -144.86)
        self.assertEqual(groups.set_index("model").loc["pair", "delta_TP"], -1)
        self.assertEqual((pair.daily_vs_cash_ci_low, pair.daily_vs_cash_ci_high), (0, 0))


if __name__ == "__main__":
    unittest.main()
