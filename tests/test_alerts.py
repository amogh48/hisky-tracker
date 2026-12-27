"""Tests for the alert rules and for sending one notification per check."""

import contextlib
import io
import random
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tracker import __main__ as commands
from tracker import store
from tracker.alerts import (
    Alert,
    find_alerts,
    find_failure_alert,
    find_missing_flights,
)
from tracker.config import Config
from tracker.demo import SCENARIOS, run_scenario
from tracker.notify import NotificationError, build_message
from tracker.pairs import cheapest_by_month, find_trips
from tracker.source import CheckFailed, Fare, FareCalendar

CONFIG = Config(date(2027, 3, 29), date(2027, 12, 31), 4, 7, "arrival")
NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)


def calendar(**totals):
    """apr=600 means: leave April 5, return April 12, 600 euros in total."""
    months = {"apr": 4, "jul": 7, "sep": 9, "nov": 11}
    out, back = {}, {}
    for name, total in totals.items():
        leave = date(2027, months[name], 5)
        come_back = leave + timedelta(days=7)
        price = None if total is None else total * 50
        out[leave] = Fare(leave, "13:50", price)
        back[come_back] = Fare(come_back, "09:30", price)
    return FareCalendar(out, back)


# Runs a check in a separate process that is killed on reaching one function.
DYING_CHECK = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from tests.test_alerts import CONFIG, calendar
from tracker import __main__ as commands, store
place, database, marker = sys.argv[1:]
with (
    patch.object(store, "DB_PATH", Path(database)),
    patch.object(commands, "get_calendar", return_value=calendar(apr=690)),
    patch.object(commands, "show", side_effect=lambda *_: Path(marker).touch()),
    patch(place, side_effect=lambda *_: os._exit(9)),
):
    commands.run_check(CONFIG)
"""


class AlertRules(unittest.TestCase):
    def setUp(self):
        self.db = store.open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def check(self, config=CONFIG, shown=True, **totals):
        """Save a made-up check and return its alert texts."""
        fares = calendar(**totals)
        check_id = store.save_check(self.db, config, NOW, fares)
        trips = find_trips(fares, config, NOW.date())
        alerts = find_alerts(self.db, config, check_id, fares, trips)
        if shown:
            store.mark_handled(self.db, check_id, alerts)
        return [alert.text for alert in alerts]

    def fail(self, config=CONFIG, shown=True):
        check_id = store.save_check(self.db, config, NOW, None, "offline")
        alerts = find_failure_alert(self.db, config, "offline")
        if shown:
            store.mark_handled(self.db, check_id, alerts)
        return [alert.text for alert in alerts]

    def test_first_check_only_sets_the_starting_point(self):
        self.assertEqual(self.check(apr=600, jul=800), [])

    def test_july_drop_alerts_while_april_stays_cheaper(self):
        self.check(apr=600, jul=800)
        self.assertEqual(
            self.check(apr=600, jul=760),
            ["Jul new low €760.00 (Jul 5 → 12), was €800.00"],
        )

    def test_a_low_must_beat_every_earlier_check(self):
        self.check(jul=800)
        self.assertEqual(self.check(jul=800), [])
        self.assertEqual(self.check(jul=900), [])
        self.assertEqual(self.check(jul=850), [])
        self.assertEqual(self.check(jul=800), [])
        self.assertEqual(len(self.check(jul=799)), 1)
        self.assertEqual(self.check(jul=799), [])

    def test_only_the_cheapest_trip_is_an_overall_low_and_it_comes_first(self):
        self.check(apr=600, jul=800, sep=700)
        self.assertEqual(
            self.check(apr=590, jul=500, sep=550),
            [
                "Jul new overall low €500.00 (Jul 5 → 12), was €800.00",
                "Sep new low €550.00 (Sep 5 → 12), was €700.00",
                "Apr new low €590.00 (Apr 5 → 12), was €600.00",
            ],
        )

    def test_new_dates_mention_an_overall_low_but_not_a_new_low(self):
        self.check(apr=600)
        self.assertEqual(
            self.check(apr=600, sep=700),
            ["2 new dates on sale (Sep 5 to Sep 12), from €700.00"],
        )
        self.assertEqual(
            self.check(apr=600, sep=700, nov=550),
            ["2 new dates on sale (Nov 5 to Nov 12), from €550.00, new overall low"],
        )

    def test_dates_are_new_only_the_first_time_they_can_be_bought(self):
        self.check(apr=600)
        self.assertEqual(self.check(apr=600, jul=None), [])  # listed as sold out
        self.assertEqual(len(self.check(apr=600, jul=800)), 1)
        self.assertEqual(self.check(apr=600), [])
        self.assertEqual(self.check(apr=600, jul=800), [])

    def test_changing_the_travel_window_is_not_news(self):
        narrow = replace(CONFIG, latest_return=date(2027, 8, 31))
        self.check(narrow, apr=600, sep=500)
        self.assertEqual(self.check(apr=600, sep=500), [])

    def test_changing_the_trip_length_is_not_news(self):
        long_stays = replace(CONFIG, min_nights=8, max_nights=9)
        self.check(long_stays, apr=600)
        self.assertEqual(self.check(apr=600), [])

    def test_target_is_judged_month_by_month(self):
        config = replace(CONFIG, target_cents=65000)
        self.assertEqual(
            self.check(config, apr=600, jul=800),
            ["Apr €600.00 is below your target (Apr 5 → 12)"],
        )
        self.assertEqual(
            self.check(config, apr=600, jul=640),
            ["Jul new low €640.00 (Jul 5 → 12), was €800.00, below target"],
        )
        self.assertEqual(self.check(config, apr=650, jul=650), [])

    def test_target_repeats_only_when_it_is_news_again(self):
        config = replace(CONFIG, target_cents=65000)
        self.check(apr=600)
        self.assertEqual(self.check(apr=640), [])  # no target set yet
        self.assertEqual(len(self.check(config, apr=640)), 1)
        self.assertEqual(self.check(config, apr=640), [])
        self.assertEqual(self.check(config, apr=645), [])
        self.assertEqual(len(self.check(config, apr=630)), 1)  # dropped further
        self.assertEqual(self.check(config, apr=700), [])
        self.assertEqual(len(self.check(config, apr=640)), 1)  # back below
        self.assertEqual(self.check(config), [])  # not on sale
        self.assertEqual(len(self.check(config, apr=640)), 1)
        lower = replace(CONFIG, target_cents=64500)
        self.assertEqual(len(self.check(lower, apr=640)), 1)  # target changed

    def test_failures_alert_once_until_a_check_works(self):
        self.assertEqual([self.fail() for _ in range(2)], [[], []])
        self.assertEqual(
            self.fail(), ["The last 3 checks failed, so prices may be out of date"]
        )
        self.assertEqual([self.fail(), self.fail()], [[], []])
        self.check(apr=600)
        self.assertEqual([self.fail(), self.fail()], [[], []])
        self.assertEqual(len(self.fail()), 1)

    def test_failed_checks_do_not_disturb_the_lows(self):
        self.check(apr=600)
        self.fail()
        self.assertEqual(self.check(apr=600), [])

    def test_news_that_was_not_shown_comes_up_again(self):
        self.check(apr=600)
        self.assertEqual(len(self.check(shown=False, apr=500, jul=800)), 2)
        self.assertEqual(len(self.check(shown=False, apr=500, jul=800)), 2)
        self.assertEqual(len(self.check(apr=500, jul=800)), 2)
        self.assertEqual(self.check(apr=500, jul=800), [])

        for _ in range(2):
            self.fail()
        self.assertEqual(len(self.fail(shown=False)), 1)
        self.assertEqual(len(self.fail()), 1)

    def test_saved_lows_match_the_trip_finder(self):
        rng = random.Random(1)
        days = [date(2027, 3, 20) + timedelta(days=n) for n in range(290)]
        for count_from in ("arrival", "departure"):
            config = replace(CONFIG, count_nights_from=count_from, max_nights=6)
            out, back = (
                {
                    day: Fare(day, "", rng.choice([None, rng.randrange(10000, 90000)]))
                    for day in rng.sample(days, 200)
                }
                for _ in range(2)
            )
            fares = FareCalendar(out, back)
            check_id = store.save_check(self.db, config, NOW, fares)
            trips = find_trips(fares, config, NOW.date())
            self.assertEqual(
                store.month_lows(self.db, config, check_id + 1)[-1].lows,
                {m: t.total_cents for m, t in cheapest_by_month(trips).items()},
            )


class WhichFlightDropped(unittest.TestCase):
    """The details of a price alert. Days are in April, prices in euros."""

    def setUp(self):
        self.db = store.open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def check(self, out, back, config=CONFIG, handled=True, when=NOW):
        """Run a check and return its alerts."""
        legs = [
            {
                date(2027, 4, day): Fare(date(2027, 4, day), "13:50", price * 100)
                for day, price in leg.items()
            }
            for leg in (out, back)
        ]
        check_id = store.save_check(self.db, config, when, FareCalendar(*legs))
        fares = store.without_rejected(
            FareCalendar(*legs), store.open_rejections(self.db)
        )
        trips = find_trips(fares, config, NOW.date())
        alerts = find_alerts(self.db, config, check_id, fares, trips)
        if handled:
            store.mark_handled(self.db, check_id, alerts)
        return alerts

    def test_a_lone_drop_and_the_other_dates_it_affects(self):
        # The false alert of December 27: only the shared return flight dropped.
        self.check({5: 303, 7: 303, 19: 303}, {12: 300, 26: 300})
        (alert,) = self.check({5: 303, 7: 303, 19: 303}, {12: 252, 26: 300})
        self.assertEqual(
            alert.detail,
            "Only the Apr 12 return dropped: €252.00, was €300.00. Also Apr 7 → 12",
        )
        title, text, small_print = build_message([alert])
        self.assertEqual(text, f"{alert.text}\n{alert.detail}")

    def test_only_is_about_the_whole_calendar(self):
        self.check({5: 303, 19: 303}, {12: 300, 26: 300})
        (alert,) = self.check({5: 303, 19: 303}, {12: 252, 26: 299})
        self.assertEqual(
            alert.detail,
            "Apr 12 return dropped: €252.00, was €300.00. 1 other flight dropped too",
        )

    def test_both_flights_dropped_while_another_got_dearer(self):
        self.check({5: 303, 19: 303}, {12: 300, 26: 300})
        (alert,) = self.check({5: 280, 19: 350}, {12: 252, 26: 300})
        self.assertEqual(
            alert.detail,
            "Apr 5 outbound dropped: €280.00, was €303.00."
            " Apr 12 return dropped: €252.00, was €300.00",
        )

    def test_a_drop_in_a_check_whose_notification_failed_is_still_named(self):
        self.check({5: 303}, {12: 300})
        self.check({5: 303}, {12: 252}, handled=False)
        (alert,) = self.check({5: 303}, {12: 252})
        self.assertIn("Only the Apr 12 return dropped: €252.00, was €300.00", alert.detail)

    def test_it_compares_with_the_last_price_that_was_not_rejected(self):
        self.check({5: 303}, {12: 300})
        self.check({5: 303}, {12: 252})
        store.reject_fare(self.db, store.INBOUND, date(2027, 4, 12), None, NOW)
        (alert,) = self.check({5: 303}, {12: 260})
        self.assertIn("Only the Apr 12 return dropped: €260.00, was €300.00", alert.detail)

    def test_a_reminder_is_not_counted_as_another_drop(self):
        self.check({5: 303, 19: 303}, {12: 300, 26: 300})
        self.check({5: 303, 19: 303}, {12: 252, 26: 300})
        store.reject_fare(self.db, store.INBOUND, date(2027, 4, 12), None, NOW)
        later = NOW + timedelta(hours=25)
        drop, recheck = self.check({5: 303, 19: 303}, {12: 252, 26: 290}, when=later)
        self.assertIn("Only the Apr 26 return dropped", drop.detail)
        self.assertIn("Recheck", recheck.text)

    def test_a_flight_that_was_off_sale_is_compared_with_its_last_price(self):
        self.check({5: 303}, {12: 300})
        self.check({5: 303}, {})
        (alert,) = self.check({5: 303}, {12: 252})
        self.assertIn("€252.00, was €300.00", alert.detail)

    def test_a_target_alert_without_a_drop_only_lists_other_dates(self):
        self.check({5: 303, 7: 303}, {12: 300})
        config = replace(CONFIG, target_cents=65000)
        (alert,) = self.check({5: 303, 7: 303}, {12: 300}, config)
        self.assertEqual(alert.detail, "Also Apr 7 → 12")

    def test_many_other_dates_are_counted(self):
        out = dict.fromkeys(range(1, 30, 7), 303)
        back = dict.fromkeys(range(8, 31, 7), 300)
        self.check(out, back)
        (alert,) = self.check(dict.fromkeys(out, 290), back)
        self.assertIn("4 other flights dropped too", alert.detail)
        self.assertNotIn("→", alert.detail.split("Also")[0])

    def test_a_second_month_leaves_room_for_the_first_explanation_only(self):
        first, second = Alert("price", "a", "why a"), Alert("price", "b", "why b")
        self.assertEqual(build_message([first, second])[1], "a\nwhy a\nb")
        self.assertEqual(build_message([first, second, second])[1], "a\nb\nb")
        dates = Alert("new_dates", "n", "a long list")
        self.assertEqual(build_message([dates])[1], "n")


class MissingFlights(unittest.TestCase):
    """20 flights each way, on the first 10 days of April and May."""

    DAYS = [date(2027, month, day) for month in (4, 5) for day in range(1, 11)]

    def setUp(self):
        self.db = store.open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def check(self, out, back=DAYS, when=NOW, handled=True, sold_out=()):
        legs = [
            {day: Fare(day, "13:50", None if day in sold_out else 30000) for day in leg}
            for leg in (out, back)
        ]
        check_id = store.save_check(self.db, CONFIG, when, FareCalendar(*legs))
        alerts = find_missing_flights(self.db, check_id)
        if handled:
            store.mark_handled(self.db, check_id, [])
        return [alert.text for alert in alerts]

    def test_the_limit_is_five_flights_and_ten_percent(self):
        self.assertEqual(self.check(self.DAYS), [])  # nothing to compare with
        self.assertEqual(self.check(self.DAYS[4:]), [])
        self.check(self.DAYS)
        self.assertEqual(
            self.check(self.DAYS[5:]),
            ["5 of 40 flights are gone from the calendar (Apr 2027)"],
        )
        many = [date(2027, 6, 1) + timedelta(days=n) for n in range(60)]
        self.check(many, many)
        self.assertEqual(self.check(many[11:], many), [])  # 11 of 120
        self.check(many, many)
        self.assertEqual(len(self.check(many[12:], many)), 1)  # 12 of 120

    def test_a_canceled_month_warns_once(self):
        self.check(self.DAYS)
        april = self.DAYS[:10]
        self.assertEqual(
            self.check(april, april),
            ["20 of 40 flights are gone from the calendar (May 2027)"],
        )
        self.assertEqual(self.check(april, april), [])
        self.assertEqual(self.check(self.DAYS), [])  # and they may come back

    def test_it_warns_again_if_the_notification_failed(self):
        self.check(self.DAYS)
        for handled in (False, True):
            self.assertEqual(len(self.check([], handled=handled)), 1)
        self.assertEqual(self.check([]), [])

    def test_failed_checks_say_nothing_about_flights(self):
        self.check(self.DAYS)
        failed = store.save_check(self.db, CONFIG, NOW, None, "offline")
        store.mark_handled(self.db, failed, [])
        self.assertEqual(self.check(self.DAYS), [])
        self.assertEqual(len(self.check([])), 1)

    def test_dates_that_passed_and_sold_out_flights_are_not_missing(self):
        self.check(self.DAYS)
        later = datetime(2027, 5, 1, 12, tzinfo=timezone.utc)
        self.assertEqual(self.check(self.DAYS[10:], self.DAYS[10:], when=later), [])
        self.assertEqual(self.check(self.DAYS, sold_out=self.DAYS, when=later), [])

    def test_the_whole_command_sends_it_in_the_same_notification(self):
        config = replace(CONFIG, target_cents=60100)
        shown = []
        with (
            patch.object(commands, "open_database", return_value=self.db),
            patch.object(commands, "closing", contextlib.nullcontext),
            patch.object(commands, "update_report"),
            patch.object(commands, "export_history", return_value=[]),
            patch.object(commands, "write_log"),
            patch.object(commands, "show", side_effect=lambda *parts: shown.append(parts)),
            patch.object(commands, "get_calendar") as get_calendar,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.check(self.DAYS)
            leg = {day: Fare(day, "13:50", 30000) for day in self.DAYS}
            april = dict(list(leg.items())[:10])
            get_calendar.return_value = FareCalendar(april, april)
            commands.run_check(CONFIG)
            commands.run_check(CONFIG)
            self.assertEqual(len(shown), 1)
            self.assertEqual(shown[0][0], "HiSky flights are missing")
            self.assertIn("20 of 40 flights are gone", shown[0][1])
            self.assertIn("may have cut them", shown[0][1])

            get_calendar.return_value = FareCalendar(leg, leg)
            commands.run_check(CONFIG)
            get_calendar.return_value = FareCalendar(april, april)
            commands.run_check(config)
            self.assertEqual(len(shown), 2)
            self.assertEqual(shown[1][0], "HiSky: 1 fare update")
            self.assertIn("20 of 40 flights are gone", shown[1][1])


class SendingNotifications(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "fares.db"

    def run_command(self, *arguments, fares=None, show_error=None):
        """Run a real command. Returns the notifications shown."""
        config = replace(CONFIG, target_cents=65000)
        with (
            patch.object(store, "DB_PATH", self.path),
            patch.object(sys, "argv", ["tracker", *arguments]),
            patch.object(commands, "load_config", return_value=config),
            patch.object(commands, "get_calendar") as get_calendar,
            patch.object(commands, "show", side_effect=show_error) as show,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            get_calendar.return_value = fares
            get_calendar.side_effect = None if fares else CheckFailed("offline")
            commands.main()
        return [call.args for call in show.call_args_list]

    def test_everything_in_one_check_is_one_notification(self):
        self.assertEqual(
            self.run_command("check", fares=calendar(apr=660, jul=800, sep=700)), []
        )
        news = calendar(apr=640, jul=760, sep=690, nov=670)
        shown = self.run_command("check", fares=news)
        self.assertEqual(len(shown), 1)
        title, text, small_print = shown[0]
        self.assertEqual(title, "HiSky: 4 fare updates")
        self.assertEqual(len(text.splitlines()), 3)
        self.assertEqual(small_print, "All 4 are in alerts.log. Calendar price. Confirm on HiSky before booking")
        self.assertEqual(self.run_command("check", fares=news), [])

        log = self.path.with_name("alerts.log").read_text(encoding="utf-8")
        self.assertEqual(log.count("\n  - "), 4)
        self.assertIn("JFK to OTP: Nov 5. OTP to JFK: Nov 12", log)

    def test_a_blocked_notification_is_tried_again(self):
        self.run_command("check", fares=calendar(apr=700))
        news = calendar(apr=690)
        blocked = NotificationError("turned off")
        self.run_command("check", fares=news, show_error=blocked)
        self.assertEqual(len(self.run_command("check", fares=news)), 1)
        self.assertEqual(self.run_command("check", fares=news), [])
        log = self.path.with_name("alerts.log").read_text(encoding="utf-8")
        self.assertIn("NOT SHOWN: turned off", log)

    def test_news_survives_the_process_dying_at_any_point(self):
        news = calendar(apr=690)
        # Where it dies: was the check saved, and was the notification shown?
        for place, saved, shown in (
            ("tracker.store._result", False, False),  # halfway through saving
            ("tracker.__main__.show", True, False),
            ("tracker.__main__.write_log", True, True),
            ("tracker.__main__.mark_handled", True, True),
        ):
            with self.subTest(place), tempfile.TemporaryDirectory() as folder:
                self.path = Path(folder) / "fares.db"
                self.run_command("check", fares=calendar(apr=700))
                marker = Path(folder) / "shown"
                process = subprocess.run(
                    [sys.executable, "-c", DYING_CHECK, place, self.path, marker],
                    cwd=Path(__file__).parent.parent,
                    capture_output=True,
                )
                self.assertEqual(process.returncode, 9, process.stderr.decode())
                self.assertEqual(marker.exists(), shown)
                with contextlib.closing(store.open_database(self.path)) as db:
                    self.assertEqual(len(store.recent_checks(db, 9)), 1 + saved)

                self.assertEqual(len(self.run_command("check", fares=news)), 1)
                self.assertEqual(self.run_command("check", fares=news), [])

    def test_three_failures_send_one_notification(self):
        shown = [self.run_command("check") for _ in range(5)]
        self.assertEqual([len(s) for s in shown], [0, 0, 1, 0, 0])
        self.assertEqual(shown[2][0][0], "HiSky checks are failing")

    def test_test_notifications_never_touch_the_history(self):
        for kind in SCENARIOS:
            shown = self.run_command("test-notify", kind)
            self.assertEqual(len(shown), 1, kind)
            self.assertTrue(shown[0][0].startswith("TEST"), kind)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(run_scenario("several")), 4)
        self.assertEqual(build_message(run_scenario("low"))[0], "HiSky: 1 fare update")

    def test_history_saved_before_alerts_existed_still_works(self):
        fares = calendar(apr=700)
        with contextlib.closing(store.open_database(self.path)) as db:
            store.save_check(db, CONFIG, NOW, fares)
            db.execute("DROP TABLE alerts")
            db.execute("ALTER TABLE checks DROP COLUMN handled")
        shown = self.run_command("check", fares=calendar(apr=690))
        self.assertIn("was €700.00", shown[0][1])


if __name__ == "__main__":
    unittest.main()
