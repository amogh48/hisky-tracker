"""Tests for rejecting a calendar price that the booking page doesn't honor."""

import contextlib
import io
import re
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tests.test_alerts import CONFIG, NOW, calendar
from tracker import __main__ as commands
from tracker import store
from tracker.alerts import find_alerts
from tracker.pairs import find_trips
from tracker.report import build_report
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

    def check(self, fares, config=CONFIG, hours=0, shown=True):
        """Run a made-up check some hours after the others."""
        when = NOW + timedelta(hours=hours)
        check_id = store.save_check(self.db, config, when, fares)
        fares = store.without_rejected(fares, store.open_rejections(self.db))
        trips = find_trips(fares, config, NOW.date())
        alerts = find_alerts(self.db, config, check_id, fares, trips)
        if shown:
            store.mark_handled(self.db, check_id, alerts)
        return [alert.text for alert in alerts]

    def reject(self, booking_price=30300, hours=0, was=None):
        when = NOW + timedelta(hours=hours)
        return store.reject_fare(
            self.db, store.OUTBOUND, MAY_5, booking_price, when, was
        )

    def lows(self):
        lows = store.month_lows(self.db, CONFIG, 99)
        return [check.lows.get("2027-05") for check in lows]

    def month_low(self):
        return store.month_lows(self.db, CONFIG, 99)[-1].lows["2027-05"]

    def saved_fares(self):
        return [tuple(row) for row in self.db.execute("SELECT * FROM fares")]

    def test_a_rejected_price_no_longer_hides_a_real_drop(self):
        self.check(may(30300))
        self.assertEqual(len(self.check(may(24700))), 1)  # the false alert
        before = self.saved_fares()
        self.assertEqual(self.reject().price_cents, 24700)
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

    def test_a_price_that_disappeared_before_you_rejected_it(self):
        self.check(may(30300))
        self.assertEqual(len(self.check(may(24700), hours=12)), 1)  # the false alert
        store.save_check(self.db, CONFIG, NOW, None, "offline")
        self.check(may(30300), hours=24)
        with self.assertRaisesRegex(store.RejectError, "same as") as caught:
            self.reject(hours=25)
        self.assertEqual(caught.exception.earlier_price, 24700)

        self.assertEqual(self.reject(hours=25, was=24700).next_check_id, 4)
        self.assertEqual(store.open_rejections(self.db), [])
        self.assertEqual(self.lows(), [60300, 70000, 60300])
        self.assertEqual(
            self.check(may(30300, other_outbound=28000), hours=36),
            ["May new overall low €580.00 (May 7 → 12), was €603.00"],
        )
        with self.assertRaisesRegex(store.RejectError, "already rejected"):
            self.reject(was=24700)
        with self.assertRaisesRegex(store.RejectError, "no check found"):
            self.reject(was=24600)
        with self.assertRaisesRegex(store.RejectError, "same as the one"):
            self.reject(24700, was=24700)

    def test_a_flight_that_disappeared_with_its_wrong_price(self):
        self.check(may(24700))
        self.check(may(None))
        with self.assertRaisesRegex(store.RejectError, "no saved") as caught:
            self.reject()
        self.assertEqual(caught.exception.earlier_price, 24700)
        self.reject(was=24700)
        self.assertEqual(self.lows(), [70000, 70000])

    def test_an_earlier_real_price_is_only_suggested(self):
        self.check(may(29000))
        self.check(may(30300))
        with self.assertRaises(store.RejectError):
            self.reject()
        self.assertEqual(self.lows(), [59000, 60300])

    def test_two_separate_times_at_the_same_wrong_price(self):
        for price in (24700, 30300, 24700, 30300):
            self.check(may(price))
        self.reject(was=24700)
        self.assertEqual(self.lows(), [54700, 60300, 70000, 60300])
        self.reject(was=24700)
        self.assertEqual(self.lows(), [70000, 60300, 70000, 60300])
        # Take them back one by one, the latest first.
        for lows in ([70000, 60300, 54700, 60300], [54700, 60300, 54700, 60300]):
            store.unreject_fare(self.db, store.OUTBOUND, MAY_5, 24700)
            self.assertEqual(self.lows(), lows)
        with self.assertRaisesRegex(store.RejectError, "at that price"):
            store.unreject_fare(self.db, store.OUTBOUND, MAY_5, 24700)

    def test_an_earlier_price_while_another_is_rejected_now(self):
        for price in (24700, 30300, 25000):
            self.check(may(price))
        self.reject()
        self.reject(was=24700)
        self.assertEqual(self.lows(), [70000, 60300, 70000])
        (row,) = store.open_rejections(self.db)
        self.assertEqual(row["price_cents"], 25000)
        self.assert_one_history_row_per_check_and_direction()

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

    def test_the_reported_case_546_98_rejected_then_a_real_580(self):
        def fares(may_24, april=None):
            out = {date(2027, 5, 21): 24699, date(2027, 5, 24): may_24}
            back = {date(2027, 5, 26): 29999, date(2027, 5, 31): 29999}
            if april:
                out[date(2027, 4, 5)], back[date(2027, 4, 12)] = april
            return FareCalendar(
                {day: Fare(day, "13:50", cents) for day, cents in out.items()},
                {day: Fare(day, "09:30", cents) for day, cents in back.items()},
            )

        for april, label in (
            (None, "new overall low"),
            ((31000, 31000), "new overall low"),  # April 620, dearer than 580
            ((28500, 28500), "new low"),  # April 570, cheaper than 580
        ):
            for rejected in (True, False):
                with self.subTest(april=april, rejected=rejected):
                    self.setUp()
                    self.check(fares(30299, april))
                    if rejected:
                        may_21 = date(2027, 5, 21)
                        store.reject_fare(self.db, store.OUTBOUND, may_21, 30299, NOW)
                    self.assertEqual(
                        self.check(fares(28001, april)),
                        [f"May {label} €580.00 (May 24 → 31), was €602.98"]
                        if rejected
                        else [],
                    )

    def test_after_24_hours_it_reminds_once_and_stays_rejected(self):
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        self.assertEqual(self.check(may(24700), hours=23.9), [])
        recheck = [
            "Recheck May 5 JFK-OTP: calendar still says €247.00,"
            " booking page said €303.00"
        ]
        # A notification that can't be shown is tried again.
        self.assertEqual(self.check(may(24700), hours=24, shown=False), recheck)
        self.assertEqual(self.check(may(24700), hours=25), recheck)
        self.assertEqual(self.check(may(24700), hours=36), [])
        # Missing the reminder doesn't make the wrong price count.
        self.assertEqual(self.month_low(), 70000)
        self.assertEqual(
            self.check(may(30300, other_outbound=28000), hours=48),
            ["May new overall low €580.00 (May 7 → 12), was €603.00"],
        )

    def test_a_recheck_never_hides_a_real_drop_in_the_same_check(self):
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        alerts = self.check(may(24700, other_outbound=28000), hours=30)
        self.assertEqual(len(alerts), 2)
        self.assertEqual(
            alerts[0], "May new overall low €580.00 (May 7 → 12), was €603.00"
        )
        self.assertIn("Recheck", alerts[1])

    def test_a_changed_price_is_not_rechecked(self):
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        self.assertEqual(self.check(may(30300), hours=30), [])
        # Reminder not shown, then the price was corrected: nothing left to recheck.
        self.check(may(24700), hours=31)
        self.reject(hours=31)
        self.check(may(24700), hours=60, shown=False)
        self.assertEqual(self.check(may(30300), hours=61), [])

    def test_failed_checks_do_not_use_up_the_recheck(self):
        self.check(may(24700))
        self.reject()
        for hours in (25, 26):
            when = NOW + timedelta(hours=hours)
            failed = store.save_check(self.db, CONFIG, when, None, "offline")
            store.mark_handled(self.db, failed, [])
        self.assertEqual(len(self.check(may(24700), hours=27)), 1)

    def test_rejecting_again_starts_another_24_hours(self):
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        self.check(may(24700), hours=25)
        self.reject(hours=26)
        (row,) = store.open_rejections(self.db)
        self.assertEqual(row["first_check_id"], 3)  # it took over from the first one
        self.assertEqual(
            self.check(may(24700, other_outbound=28000), hours=30),
            ["May new overall low €580.00 (May 7 → 12), was €603.00"],
        )
        self.assertEqual(len(self.check(may(24700), hours=49)), 0)
        self.assertEqual(len(self.check(may(24700), hours=50)), 1)
        rows = store.date_history(self.db, MAY_5, 99)
        self.assertEqual(len(rows), 12)  # each check once per direction

    def assert_one_history_row_per_check_and_direction(self):
        rows = store.date_history(self.db, MAY_5, 99)
        found = sorted((row["id"], row["direction"]) for row in rows)
        checks = [check["id"] for check in store.all_checks(self.db)]
        self.assertEqual(
            found, [(n, leg) for n in checks for leg in (store.OUTBOUND, store.INBOUND)]
        )

    def test_rejecting_again_after_each_reminder_gives_one_history_row_each(self):
        self.check(may(30300))
        self.check(may(24700))
        for day in range(3):
            self.reject(hours=25 * day)
            self.check(may(24700), hours=25 * day + 12)
            self.check(may(24700), hours=25 * day + 24.5)  # reminds here
            self.assertEqual(len(store.open_rejections(self.db)), 1)
            self.assert_one_history_row_per_check_and_direction()
        spans = self.db.execute(
            "SELECT first_check_id, ended_check_id FROM rejected_fares ORDER BY id"
        ).fetchall()
        for earlier, later in zip(spans, spans[1:]):
            self.assertEqual(later["first_check_id"], earlier["ended_check_id"])

    def test_no_way_of_ending_a_rejection_causes_an_overlap(self):
        self.check(may(24700))
        self.reject()
        self.check(may(30300), hours=1)  # changed
        self.check(may(24700), hours=2)
        self.reject(hours=2)
        store.unreject_fare(self.db, store.OUTBOUND, MAY_5)  # taken back
        self.reject(hours=3)
        self.check(may(24700), hours=28)  # reminder
        self.reject(hours=28)
        store.unreject_fare(self.db, store.OUTBOUND, MAY_5)
        self.reject(hours=29)
        self.assert_one_history_row_per_check_and_direction()

    def test_the_report_cannot_double_count_even_if_rejections_overlap(self):
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        self.check(may(24700), hours=25)
        self.reject(hours=26)
        when = NOW + timedelta(hours=27)
        before = build_report(self.db, CONFIG, when)
        self.db.execute(  # damage it on purpose
            "INSERT INTO rejected_fares (direction, flight_date, price_cents,"
            " rejected_at, first_check_id, ended_check_id, end_reason)"
            " SELECT direction, flight_date, price_cents, rejected_at, 1, 3, 'expired'"
            " FROM rejected_fares WHERE ended_check_id IS NULL"
        )
        self.db.execute("UPDATE rejected_fares SET first_check_id = 2")
        self.assertEqual(len(store.date_history(self.db, MAY_5, 99)), 8)  # 6 is right
        self.assertEqual(build_report(self.db, CONFIG, when), before)

    def test_a_recheck_also_covers_the_target_price(self):
        config = replace(CONFIG, target_cents=60000)
        self.check(may(30300), config)
        self.check(may(24700), config)
        self.reject()
        self.assertEqual(len(self.check(may(24700), config, hours=25)), 1)
        self.assertEqual(self.check(may(24700), config, hours=26), [])

    def test_unreject_makes_the_price_count_as_before(self):
        self.check(may(30300))
        self.check(may(24700))
        self.reject()
        self.assertEqual(self.month_low(), 70000)
        price = store.unreject_fare(self.db, store.OUTBOUND, MAY_5)
        self.assertEqual((price, self.month_low()), (24700, 54700))
        self.assertEqual(self.check(may(24700), hours=30), [])
        with self.assertRaisesRegex(store.RejectError, "rejected right now"):
            store.unreject_fare(self.db, store.OUTBOUND, MAY_5)
        self.reject()  # it can still be rejected later
        self.assertEqual(self.month_low(), 70000)

    def test_a_rejection_saved_by_the_previous_version_still_works(self):
        self.check(may(24700))
        self.reject()
        self.db.execute("CREATE TABLE old AS SELECT * FROM rejected_fares")
        self.db.executescript(
            "ALTER TABLE old DROP COLUMN end_reason; DROP TABLE rejected_fares;"
            "ALTER TABLE old RENAME TO rejected_fares;"
        )
        store._add_column(self.db, "rejected_fares", "end_reason", "TEXT")
        self.assertEqual(len(self.check(may(24700), hours=25)), 1)

    def test_mistakes_reject_nothing(self):
        def assert_refused(message, day=MAY_5, booking_price=30300):
            with self.assertRaisesRegex(store.RejectError, message):
                store.reject_fare(self.db, store.OUTBOUND, day, booking_price, NOW)

        assert_refused("no saved")
        self.check(may(24700))
        assert_refused("no saved", day=date(2027, 5, 6))
        assert_refused("same as", booking_price=24700)
        self.reject()
        assert_refused("already rejected")
        self.assertEqual(len(store.open_rejections(self.db)), 1)

    def test_other_flights_are_not_affected(self):
        self.check(calendar(apr=600))
        store.reject_fare(self.db, store.INBOUND, date(2027, 4, 12), None, NOW)
        self.check(calendar(apr=600, jul=800))
        lows = store.month_lows(self.db, CONFIG, 99)[-1].lows
        self.assertEqual(lows, {"2027-07": 80000})


MAY_21, MAY_26, MAY_28 = (date(2027, 5, day) for day in (21, 26, 28))


def real_schedule(may_21=24699):
    """The flights HiSky had on sale on December 26, 2026, with prices like May's."""
    no_flight = {date(2027, 4, day) for day in (7, 14, 21, 28)} | {date(2027, 5, 5)}
    days = [date(2027, 3, 29) + timedelta(days=n) for n in range(215)]
    days = [day for day in days if day.weekday() in (0, 2, 4) and day not in no_flight]
    out = {day: Fare(day, "13:50", 30299) for day in days}
    out[MAY_21] = Fare(MAY_21, "13:50", may_21)
    return FareCalendar(out, {day: Fare(day, "09:30", 29999) for day in days})


class RejectedTripsStayListed(unittest.TestCase):
    def setUp(self):
        self.db = store.open_database(Path(":memory:"))
        self.addCleanup(self.db.close)
        self.save(real_schedule())

    def save(self, fares, hours=0):
        when = NOW + timedelta(hours=hours)
        return store.save_check(self.db, CONFIG, when, fares)

    def reject(self, price, direction=store.OUTBOUND, day=MAY_21, hours=0):
        when = NOW + timedelta(hours=hours)
        store.reject_fare(self.db, direction, day, price, when)

    def listed(self):
        fares = store.with_booking_prices(
            real_schedule(), store.open_rejections(self.db)
        )
        return find_trips(fares, CONFIG, NOW.date())

    def test_may_21_at_302_99_still_lists_all_134_trips(self):
        self.assertEqual(len(self.listed()), 134)
        self.reject(30299)
        trips = self.listed()
        self.assertEqual(len(trips), 134)
        by_hand = {
            trip.inbound.flight_date: (trip.total_cents, trip.price_source)
            for trip in trips
            if trip.outbound.flight_date == MAY_21
        }
        expected = (60298, "checked by hand Dec 27, 2026 (out)")
        self.assertEqual(by_hand, {MAY_26: expected, MAY_28: expected})
        others = {trip.price_source for trip in trips} - {expected[1]}
        self.assertEqual(others, {"calendar"})

        page = build_report(self.db, CONFIG, NOW)
        rows = re.findall(r'<tr data-month.*?</tr>', page)
        self.assertEqual(len(rows), 134)
        by_hand = [row for row in rows if "checked by hand Dec 27, 2026 (out)" in row]
        self.assertEqual(len(by_hand), 2)
        for row, back in zip(by_hand, ("May 26", "May 28")):
            self.assertIn("May 21", row)
            self.assertIn(back, row)
            self.assertIn("€302.99", row)
            self.assertIn("€602.98", row)

    def test_without_a_price_they_come_last_as_unknown(self):
        self.reject(None)
        trips = self.listed()
        self.assertEqual(len(trips), 134)
        for trip in trips[-2:]:
            self.assertEqual(trip.outbound.flight_date, MAY_21)
            self.assertIsNone(trip.total_cents)
        self.assertNotIn(None, [trip.total_cents for trip in trips[:-2]])
        rows = re.findall(r'<tr data-month.*?</tr>', build_report(self.db, CONFIG, NOW))
        self.assertEqual(["price unknown" in row for row in rows], [False] * 132 + [True] * 2)

    def test_a_hand_entered_price_never_reaches_lows_targets_or_charts(self):
        # Far cheaper than anything on the calendar, so any leak would show.
        self.reject(10000)
        self.assertEqual(self.listed()[0].total_cents, 39999)
        config = replace(CONFIG, target_cents=50000)
        check_id = self.save(real_schedule(), hours=12)
        counted = store.without_rejected(
            real_schedule(), store.open_rejections(self.db)
        )
        trips = find_trips(counted, config, NOW.date())
        self.assertEqual(
            find_alerts(self.db, config, check_id, counted, trips), []
        )
        for check in store.month_lows(self.db, config, 99):
            self.assertEqual(set(check.lows.values()), {60298})
        page = build_report(self.db, config, NOW)
        data = re.search(r'id="data">(.*?)</script>', page, re.S)[1]
        self.assertNotIn("39999", data)
        self.assertEqual(page.count("€399.99"), 2)  # only the two listed trips

    def test_the_check_command_sends_no_alert_for_a_hand_entered_price(self):
        self.reject(10000)
        config = replace(CONFIG, target_cents=50000)
        output = io.StringIO()
        with (
            patch.object(commands, "open_database", return_value=self.db),
            patch.object(commands, "closing", contextlib.nullcontext),
            patch.object(commands, "get_calendar", return_value=real_schedule()),
            patch.object(commands, "update_report"),
            patch.object(commands, "datetime") as clock,
            patch.object(commands, "show") as show,
            contextlib.redirect_stdout(output),
        ):
            clock.now.return_value = NOW + timedelta(hours=12)
            clock.fromisoformat = datetime.fromisoformat
            commands.run_check(config)
        show.assert_not_called()
        self.assertIn("134 trips fit. Cheapest calendar price: EUR 602.98", output.getvalue())
        self.assertIn("EUR 399.99  checked by hand", output.getvalue())

    def test_your_price_is_dropped_when_the_rejection_ends(self):
        self.reject(30299)
        self.save(real_schedule(), hours=48)
        self.assertIn(
            "checked by hand Dec 27, 2026 (out)",
            {trip.price_source for trip in self.listed()},
        )
        self.save(real_schedule(may_21=25000), hours=49)
        self.assertEqual(store.open_rejections(self.db), [])
        self.assertEqual(self.listed()[0].total_cents, 54698)
        self.assertEqual({trip.price_source for trip in self.listed()}, {"calendar"})

    def test_both_flights_checked_by_hand(self):
        self.reject(31000, hours=0)
        self.reject(32000, store.INBOUND, MAY_26, hours=20)
        trip = next(
            trip
            for trip in self.listed()
            if (trip.outbound.flight_date, trip.inbound.flight_date) == (MAY_21, MAY_26)
        )
        self.assertEqual(trip.total_cents, 63000)
        # The older date, because the total is only as fresh as that.
        self.assertEqual(
            trip.price_source, "checked by hand Dec 27, 2026 (out and back)"
        )

    def test_a_page_where_every_price_was_rejected(self):
        self.db.execute("DELETE FROM fares")
        self.db.execute("DELETE FROM checks")
        self.save(may(24700, other_outbound=None))
        self.reject(30300, day=MAY_5)
        page = build_report(self.db, CONFIG, NOW)
        self.assertIn("Every trip on sale uses a calendar price you rejected", page)
        self.assertIn("price rejected", page)
        self.assertIn("€603.00", page)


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
            self.assertIn("2 trips fit. Cheapest calendar price: EUR 700.00", text)
            self.assertRegex(text, r"EUR 602\.99  checked by hand \w+ \d+, \d+ \(out\)")
            self.assertIn("EUR 247.00 (booking page: EUR 302.99)", text)
            text = run("history", "2027-05-05")[1]
            self.assertEqual(text.count("rejected (booking page: EUR 302.99)"), 2)
            self.assertRegex(
                run("check", fares=may(24700))[1], r"Rejected: JFK-OTP .* rejected on 20"
            )
            self.assertIn("counts again", run("unreject", "out", "2027-05-05")[1])
            run("check", fares=may(30299))
            code, text = run("reject", "out", "2027-05-05", "302.99")
            command = "reject out 2027-05-05 302.99 --was 247.00"
            self.assertEqual((code, command in text), (1, True))
            run("check", fares=may(24700))
            text = run("reject", "out", "2027-05-05", "302.99")[1]
            self.assertIn(command, text)  # the earlier time at that price
            text = run(*command.split())[1]
            self.assertIn("only corrects the lows", text)
            self.assertNotIn("--was", text)
            run("unreject", "out", "2027-05-05", "--was", "247")
            self.assertEqual(run("unreject", "out", "2027-05-05")[0], 1)
            self.assertIn("2 trips fit", run("check", fares=may(24700))[1])
            with self.assertRaises(SystemExit):
                run("reject", "out", "2027-05-05", "302,99")
            with self.assertRaises(SystemExit):
                run("reject", "out", "2027-05-05", "0")


if __name__ == "__main__":
    unittest.main()
