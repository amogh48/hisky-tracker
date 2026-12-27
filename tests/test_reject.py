"""Tests for rejecting a calendar price that the booking page doesn't honor."""

import contextlib
import io
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

from tests.test_alerts import CONFIG, NOW, calendar
from tracker import __main__ as commands
from tracker import store
from tracker.alerts import find_alerts
from tracker.pairs import find_trips
from tracker.source import Fare, FareCalendar

MAY_5 = date(2027, 5, 5)


def may(outbound, other_outbound=40000, back=30000):
    """Two flights out in May (the 5th and 7th) and one back, in cents."""
    out = {MAY_5: outbound, date(2027, 5, 7): other_outbound}
    return FareCalendar(
        {day: Fare(day, "13:50", cents) for day, cents in out.items() if cents},
        {date(2027, 5, 12): Fare(date(2027, 5, 12), "09:30", back)},
    )


class RejectingPrices(unittest.TestCase):
    def setUp(self):
        self.db = store.open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def check(self, fares, config=CONFIG):
        check_id = store.save_check(self.db, config, NOW, fares)
        fares = store.without_rejected(fares, store.open_rejections(self.db))
        trips = find_trips(fares, config, NOW.date())
        alerts = find_alerts(self.db, config, check_id, fares, trips)
        store.mark_handled(self.db, check_id, alerts)
        return [alert.text for alert in alerts]

    def reject(self, booking_price=30300):
        return store.reject_fare(self.db, store.OUTBOUND, MAY_5, booking_price)

    def saved_fares(self):
        return [tuple(row) for row in self.db.execute("SELECT * FROM fares")]

    def test_a_rejected_price_no_longer_hides_a_real_drop(self):
        self.check(may(30300))
        self.assertEqual(len(self.check(may(24700))), 1)  # the false alert
        before = self.saved_fares()
        self.assertEqual(self.reject(), 24700)
        self.assertEqual(self.saved_fares(), before)

        self.assertEqual(self.check(may(24700)), [])
        # 580 is above the false 547, but below the real low of 603.
        self.assertEqual(
            self.check(may(24700, other_outbound=28000)),
            ["May new overall low €580.00 (May 7 → 12), was €603.00"],
        )

    def test_it_ends_when_the_calendar_shows_something_else(self):
        for changed in (may(30300), may(None), may(24000)):
            with self.subTest(changed):
                self.setUp()
                self.check(may(30300))
                self.check(may(24700))
                self.reject()
                store.save_check(self.db, CONFIG, NOW, None, "offline")
                self.assertEqual(len(store.open_rejections(self.db)), 1)
                self.check(changed)
                self.assertEqual(store.open_rejections(self.db), [])
        # A lower price is news, and so is the old price if it comes back.
        self.setUp()
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        self.check(may(30300))
        self.assertEqual(len(self.check(may(24700))), 1)
        self.reject()  # and it can be rejected a second time

    def test_it_covers_every_check_since_the_price_appeared(self):
        self.check(may(24700))  # an earlier, separate time at this price
        self.check(may(30300))
        self.check(may(24700))
        store.save_check(self.db, CONFIG, NOW, None, "offline")
        self.check(may(24700))
        self.reject()
        lows = [check.lows for check in store.month_lows(self.db, CONFIG, 99)]
        self.assertEqual(
            [low["2027-05"] for low in lows], [54700, 60300, 70000, 70000]
        )

    def test_a_target_alert_for_a_rejected_price_does_not_count(self):
        config = replace(CONFIG, target_cents=60000)
        self.check(may(30300), config)
        self.assertEqual(len(self.check(may(24700), config)), 1)
        self.reject()
        # Straight to a real price below target, but above the rejected one.
        self.assertEqual(
            self.check(may(24700, other_outbound=29000), config),
            ["May new overall low €590.00 (May 7 → 12), was €603.00, below target"],
        )
        self.assertEqual(self.check(may(24700, other_outbound=29000), config), [])

        lower = replace(CONFIG, target_cents=59500)
        self.assertEqual(
            self.check(may(24700, other_outbound=29000), lower),
            ["May €590.00 is below your target (May 7 → 12)"],
        )

    def test_a_target_alert_from_the_same_history_is_repeated(self):
        config = replace(CONFIG, target_cents=60000)
        self.check(may(29500))  # 595, before a target was set
        self.check(may(24700), config)
        self.reject()
        self.assertEqual(
            self.check(may(24700, other_outbound=29800), config),
            ["May €598.00 is below your target (May 7 → 12)"],
        )

    def test_mistakes_reject_nothing(self):
        def assert_refused(message, day=MAY_5, booking_price=30300):
            with self.assertRaisesRegex(store.RejectError, message):
                store.reject_fare(self.db, store.OUTBOUND, day, booking_price)

        assert_refused("no saved")
        self.check(may(24700))
        assert_refused("no saved", day=date(2027, 5, 6))
        assert_refused("same as", booking_price=24700)
        self.reject()
        assert_refused("already rejected")
        self.assertEqual(len(store.open_rejections(self.db)), 1)

    def test_other_flights_are_not_affected(self):
        self.check(calendar(apr=600))
        store.reject_fare(self.db, store.INBOUND, date(2027, 4, 12), None)
        self.check(calendar(apr=600, jul=800))
        lows = store.month_lows(self.db, CONFIG, 99)[-1].lows
        self.assertEqual(lows, {"2027-07": 80000})


class RejectCommand(unittest.TestCase):
    def test_reject_check_and_history(self):
        with tempfile.TemporaryDirectory() as folder:

            def run(*arguments, fares=None):
                output = io.StringIO()
                with (
                    patch.object(store, "DB_PATH", Path(folder) / "fares.db"),
                    patch.object(sys, "argv", ["tracker", *arguments]),
                    patch.object(commands, "load_config", return_value=CONFIG),
                    patch.object(commands, "get_calendar", return_value=fares),
                    patch.object(commands, "show"),
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(output),
                ):
                    return commands.main(), output.getvalue()

            run("check", fares=may(24700))
            code, text = run("reject", "out", "2027-05-05", "302.99")
            self.assertEqual(code, 0)
            self.assertIn("Rejected JFK-OTP on Wed May 05, 2027 at EUR 247.00", text)
            self.assertEqual(run("reject", "out", "2027-05-05")[0], 1)

            text = run("check", fares=may(24700))[1]
            self.assertIn("1 trips fit. Cheapest: EUR 700.00", text)
            self.assertIn("EUR 247.00 (booking page: EUR 302.99)", text)
            text = run("history", "2027-05-05")[1]
            self.assertEqual(text.count("rejected (booking page: EUR 302.99)"), 2)
            with self.assertRaises(SystemExit):
                run("reject", "out", "2027-05-05", "302,99")


if __name__ == "__main__":
    unittest.main()
