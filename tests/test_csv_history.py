"""Tests for the CSV copy of the history, and for rebuilding the database from it."""

import contextlib
import io
import random
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_alerts import CONFIG, NOW, calendar
from tests.test_reject import MAY_5, may
from tracker import __main__ as commands
from tracker import csv_history, store
from tracker.config import load_config
from tracker.csv_history import (
    HistoryError,
    export_checks,
    export_rejections,
    rebuild_database,
)
from tracker.notify import NotificationError
from tracker.source import CheckFailed


class TemporaryFiles(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name) / "history"
        self.path = Path(temporary.name) / "data" / "fares.db"
        self.enterContext(patch.object(csv_history, "FOLDER", self.folder))
        self.enterContext(patch.object(store, "DB_PATH", self.path))
        self.december = self.folder / "fares-2026-12.csv"

    def save(self, fares, when=NOW, error=None):
        with contextlib.closing(store.open_database()) as database:
            check_id = store.save_check(database, CONFIG, when, fares, error)
            store.mark_handled(database, check_id, [])

    def export(self):
        with contextlib.closing(store.open_database()) as database:
            return export_checks(database)

    def saved(self, path=None):
        """Everything in the database that the CSV files should be able to restore."""
        with contextlib.closing(sqlite3.connect(path or self.path)) as database:
            return (
                database.execute("SELECT * FROM checks ORDER BY id").fetchall(),
                database.execute("SELECT * FROM fares ORDER BY 1, 2, 3").fetchall(),
            )

    def run_check(self, fares, when):
        """Run the whole command. Returns its result, the notification and output."""
        output = io.StringIO()
        with (
            patch.object(commands, "get_calendar", return_value=fares),
            patch.object(commands, "show") as show,
            patch.object(commands, "datetime") as clock,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            clock.now.return_value = when
            clock.fromisoformat = datetime.fromisoformat
            result = commands.run_check(CONFIG)
        return result, show.call_args and show.call_args.args, output.getvalue()


class CsvHistory(TemporaryFiles):
    def test_each_check_is_appended_to_the_file_for_its_month(self):
        last_of_december = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
        self.save(calendar(apr=600))
        self.assertEqual(self.export(), 1)
        first = self.december.read_bytes()
        self.save(calendar(apr=590), last_of_december)
        self.save(calendar(apr=580), last_of_december + timedelta(minutes=1))
        self.assertEqual(self.export(), 2)
        self.assertTrue(self.december.read_bytes().startswith(first))
        names = [path.name for path in sorted(self.folder.iterdir())]
        self.assertEqual(names, ["fares-2026-12.csv", "fares-2027-01.csv"])
        self.assertEqual(self.export(), 0)
        line = "2026-12-27T12:00:00+00:00,JFK-OTP,2027-04-05,fare_found,13:50,30000,EUR"
        self.assertIn(line, first.decode().splitlines())

    def test_failed_checks_are_not_exported(self):
        self.save(None, error="offline")
        self.assertEqual(self.export(), 0)
        self.assertFalse(self.folder.exists())

    def test_a_locked_file_warns_once_and_the_next_check_catches_up(self):
        day = timedelta(days=1)
        self.assertEqual(self.run_check(calendar(apr=600), NOW)[:2], (0, None))
        before = self.december.read_bytes()
        with self.december.open():  # Windows won't replace a file that is open
            result, message, output = self.run_check(calendar(apr=550), NOW + day)
        self.assertEqual(result, 0)
        title, text, _ = message  # one notification, with the news first
        self.assertEqual(title, "HiSky: 1 fare update")
        self.assertRegex(text, r"^Apr new overall low €550\.00.*\n.*\nCouldn't update the CSV")
        self.assertIn("Couldn't update the CSV history", output)
        self.assertEqual(self.december.read_bytes(), before)
        self.assertEqual(list(self.folder.glob("*.tmp")), [])
        checks, _ = self.saved()
        self.assertEqual([check[-1] for check in checks], [1, 1])  # both handled

        self.assertEqual(self.run_check(calendar(apr=550), NOW + 2 * day)[:2], (0, None))
        self.assertEqual(self.december.read_text().count("JFK-OTP,2027-04-05"), 3)

    def test_a_warning_on_its_own(self):
        with patch.object(csv_history, "export_checks", side_effect=OSError("disk full")):
            result, message, _ = self.run_check(calendar(apr=600), NOW)
        self.assertEqual(result, 0)
        self.assertEqual(message[0], "HiSky tracker problem")
        log = self.path.with_name("alerts.log").read_text(encoding="utf-8")
        self.assertIn("disk full", log)

    def test_a_crash_while_exporting_leaves_whole_checks_only(self):
        self.save(calendar(apr=600))
        self.export()
        before = self.december.read_bytes()
        self.save(calendar(apr=590), NOW + timedelta(days=1))
        with (
            patch("tracker.csv_history.os.replace", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.export()
        self.assertEqual(self.december.read_bytes(), before)

    def test_a_rebuild_restores_every_fare_and_keeps_the_old_database(self):
        self.save(calendar(apr=600, jul=None))
        self.save(calendar(apr=570, jul=800), NOW + timedelta(days=10))
        self.export()
        before = self.saved()
        count, old = rebuild_database(NOW)
        self.assertEqual(count, 2)
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.saved(old), before)
        self.assertEqual(self.export(), 0)

        # The alert rules still know the old low and which dates were on sale.
        later = NOW + timedelta(days=11)
        self.assertIsNone(self.run_check(calendar(apr=580, jul=800), later)[1])
        later += timedelta(hours=12)
        text = self.run_check(calendar(apr=560, jul=800, sep=900), later)[1][1]
        self.assertIn("Apr new overall low €560.00", text)
        self.assertIn("2 new dates on sale", text)

    def test_a_rebuild_without_a_database_and_with_windows_line_ends(self):
        self.save(calendar(apr=600))
        self.save(None, NOW + timedelta(hours=1), "offline")
        self.save(calendar(apr=590), NOW + timedelta(hours=2))
        self.export()
        fares = [row[1:] for row in self.saved()[1] if row[0] != 2]
        self.path.unlink()
        text = self.december.read_bytes()
        self.december.write_bytes(text.replace(b"\n", b"\r\n"))  # as Git may do
        self.assertEqual(rebuild_database(NOW), (2, None))
        checks, rebuilt = self.saved()
        self.assertEqual([check[0] for check in checks], [1, 2])
        self.assertEqual([row[1:] for row in rebuilt], fares)

    def test_a_new_database_without_a_rebuild_still_adds_to_the_files(self):
        self.save(calendar(apr=600))
        self.export()
        self.path.unlink()
        self.save(calendar(apr=590), NOW + timedelta(days=1))  # check number 1 again
        self.assertEqual(self.export(), 1)
        self.assertEqual(rebuild_database(NOW)[0], 2)

    def test_bad_files_change_nothing(self):
        with self.assertRaisesRegex(HistoryError, "no fares-YYYY-MM.csv"):
            rebuild_database(NOW)
        self.save(calendar(apr=600))
        self.export()
        good = self.december.read_text()
        before = self.path.read_bytes()
        lines = good.splitlines(keepends=True)
        april = next(line for line in lines if "fare_found" in line)
        problems = {
            "unexpected header": (good.replace("price_cents", "price"), "columns"),
            "same check twice": (good + "".join(lines[1:]), "UNIQUE"),
            "price changed to text": (good.replace(",30000,", ",300.00,"), "line"),
            "price removed": (good.replace(",30000,", ",,"), "CHECK"),
            "Excel dates": (good.replace("2027-04-05", "4/5/2027"), "line"),
            "cut off": (good + april[:40], "line"),
            "empty": (lines[0], "no checks"),
        }
        for name, (text, message) in problems.items():
            with self.subTest(name):
                self.december.write_text(text)
                with self.assertRaisesRegex(HistoryError, message):
                    rebuild_database(NOW)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(len(list(self.path.parent.iterdir())), 1)

    def test_the_old_database_comes_back_if_the_swap_fails(self):
        self.save(calendar(apr=600))
        self.export()
        before = self.path.read_bytes()
        journal = self.path.with_name("fares.db-journal")
        journal.write_bytes(b"left by a crash")
        rename = csv_history.os.rename

        def fail_for_new(source, target):
            if Path(source).name == "fares.rebuilding.db":
                raise PermissionError("in use")
            rename(source, target)

        with (
            patch("tracker.csv_history.os.rename", side_effect=fail_for_new),
            self.assertRaises(PermissionError),
        ):
            rebuild_database(NOW)
        self.assertEqual(self.path.read_bytes(), before)
        names = {path.name for path in self.path.parent.iterdir()}
        self.assertEqual(names, {"fares.db", "fares.db-journal"})

        # When it works, the leftover file moves along with the old database.
        _, old = rebuild_database(NOW)
        self.assertFalse(journal.exists())
        self.assertTrue(old.with_name(f"{old.name}-journal").exists())

    def test_the_rebuild_command(self):
        output = io.StringIO()
        self.save(calendar(apr=600))
        self.export()
        with (
            patch("sys.argv", ["tracker", "rebuild"]),
            patch.object(commands, "load_config", return_value=CONFIG),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            self.assertEqual(commands.main(), 0)
            self.assertIn("with 1 checks", output.getvalue())
            self.assertIn("Rejections still in force: 0", output.getvalue())
            self.december.write_text("nonsense")
            self.assertEqual(commands.main(), 1)
        self.assertIn("Nothing rebuilt", output.getvalue())

    def test_without_a_rejections_file_a_wrong_price_can_be_rejected_again(self):
        self.save(calendar(apr=600))
        self.save(calendar(apr=500), NOW + timedelta(days=1))
        self.export()
        rebuild_database(NOW)
        with contextlib.closing(store.open_database()) as database:
            day = date(2027, 4, 5)
            store.reject_fare(database, store.OUTBOUND, day, 30000, NOW)
            lows = [check.lows for check in store.month_lows(database, CONFIG, 99)]
        self.assertEqual(lows, [{"2027-04": 60000}, {}])


class RejectionsInCsv(TemporaryFiles):
    """Prices are for JFK-OTP on May 5. 247 is wrong, 303 is right."""

    def check(self, price, hours):
        self.save(may(price), NOW + timedelta(hours=hours))

    def fail_check(self, hours):
        self.save(None, NOW + timedelta(hours=hours), "offline")

    def reject(self, hours, price=30300, was=None):
        with contextlib.closing(store.open_database()) as database:
            when = NOW + timedelta(hours=hours)
            store.reject_fare(database, store.OUTBOUND, MAY_5, price, when, was)

    def export(self):
        with contextlib.closing(store.open_database()) as database:
            export_checks(database)
            export_rejections(database)

    def rejections(self):
        """Every rejection, with check times instead of numbers."""
        with contextlib.closing(store.open_database()) as database:
            times = {row["id"]: row["checked_at"] for row in store.all_checks(database)}
            return [
                (*row[:5], times[row[5]], times.get(row[6]), row[7])
                for row in database.execute(
                    "SELECT direction, flight_date, price_cents, booking_price_cents,"
                    " rejected_at, first_check_id, ended_check_id, end_reason"
                    " FROM rejected_fares ORDER BY first_check_id, rejected_at"
                )
            ]

    def lows(self):
        with contextlib.closing(store.open_database()) as database:
            return [
                check.lows.get("2027-05")
                for check in store.month_lows(database, CONFIG, 999)
            ]

    def assert_no_check_is_covered_twice(self):
        with contextlib.closing(store.open_database()) as database:
            rows = store.date_history(database, MAY_5, 999)
            keys = [(row["id"], row["direction"]) for row in rows]
            self.assertEqual(len(keys), len(set(keys)))
            wrong = database.execute(
                "SELECT COUNT(*) FROM fares JOIN rejected_fares AS rejected"
                f" ON {store.REJECTION_COVERS_FARE}"
                " WHERE fares.price_cents IS NOT rejected.price_cents"
            ).fetchone()[0]
            self.assertEqual(wrong, 0)  # only the rejected price is ever left out

    def test_an_old_wrong_price_no_longer_hides_a_real_drop_after_a_rebuild(self):
        # The case that couldn't be repaired: the calendar has moved on.
        self.check(30300, 0)
        self.check(24700, 12)
        self.reject(13)
        self.fail_check(20)
        self.check(30300, 24)
        self.export()
        before = self.rejections()
        self.path.unlink()
        rebuild_database(NOW)
        self.assertEqual(self.rejections(), before)
        self.assertEqual(self.lows(), [60300, 70000, 60300])
        text = self.run_check(may(28000), NOW + timedelta(hours=36))[1][1]
        self.assertIn("May new overall low €580.00", text)

    def test_a_late_rejection_of_older_checks_survives_a_rebuild(self):
        self.check(24700, 0)
        self.check(30300, 12)
        self.check(25000, 24)
        self.reject(25)
        self.reject(26, was=24700)
        self.export()
        before = (self.rejections(), self.lows())
        self.assertEqual(before[1], [70000, 60300, 70000])
        rebuild_database(NOW)
        self.assertEqual((self.rejections(), self.lows()), before)

    # Four separate tests, so that they can run at the same time.
    def test_random_histories_1(self):
        self.compare_random_histories(range(15))

    def test_random_histories_2(self):
        self.compare_random_histories(range(15, 30))

    def test_random_histories_3(self):
        self.compare_random_histories(range(30, 45))

    def test_random_histories_4(self):
        self.compare_random_histories(range(45, 60))

    def compare_random_histories(self, seeds):
        """Everything must be the same after a rebuild."""
        # Only May, and without waiting for the disk, to keep 60 histories quick.
        connect = sqlite3.connect

        def connect_without_waiting(path):
            database = connect(path)
            database.execute("PRAGMA synchronous = OFF")
            return database

        self.enterContext(
            patch.object(store.sqlite3, "connect", connect_without_waiting)
        )
        config = replace(
            CONFIG, earliest_departure=date(2027, 5, 1), latest_return=date(2027, 5, 31)
        )
        for seed in seeds:
            with self.subTest(seed):
                self.delete_files()
                chance = random.Random(seed)
                with contextlib.closing(store.open_database()) as database:
                    for hour in range(0, 200, 8):
                        self.random_step(database, config, chance, hour)
                    export_checks(database)
                    export_rejections(database)
                before = (self.rejections(), self.lows())
                rebuild_database(NOW)
                self.assertEqual((self.rejections(), self.lows()), before)
                self.assert_no_check_is_covered_twice()

    def random_step(self, database, config, chance, hour):
        """One check, and perhaps a rejection, a take-back and an export."""
        when = NOW + timedelta(hours=hour)
        if chance.random() < 0.15:
            store.save_check(database, config, when, None, "offline")
        else:
            price = chance.choice([24700, 24700, 30300, None])
            store.save_check(database, config, when, may(price))
        with contextlib.suppress(store.RejectError):
            if chance.random() < 0.4:
                price = chance.choice([None, 31000])
                when += timedelta(hours=1)
                was = chance.choice([None, 24700, 30300])
                store.reject_fare(database, store.OUTBOUND, MAY_5, price, when, was)
            if chance.random() < 0.15:
                was = chance.choice([None, 24700, 30300])
                store.unreject_fare(database, store.OUTBOUND, MAY_5, was)
        if chance.random() < 0.7:  # some exports fail
            export_checks(database)
            export_rejections(database)

    def delete_files(self):
        for folder in (self.path.parent, self.folder):
            if folder.exists():
                for path in folder.iterdir():
                    path.unlink()

    def test_a_new_empty_database_cannot_wipe_the_file(self):
        self.check(24700, 0)
        self.reject(1)
        self.export()
        self.path.unlink()
        self.check(24700, 12)
        self.export()
        self.assertEqual(self.rejections(), [])
        rebuild_database(NOW)
        self.assertEqual(len(self.rejections()), 1)
        self.assertEqual(self.lows(), [70000, 70000])

    def test_rejecting_again_in_a_new_database_does_not_overlap(self):
        self.check(24700, 0)
        self.reject(1)
        self.export()
        self.path.unlink()
        self.check(24700, 12)
        self.reject(13, 31000)
        self.export()
        rebuild_database(NOW)
        self.assert_no_check_is_covered_twice()
        self.assertEqual(self.lows(), [70000, 70000])
        with contextlib.closing(store.open_database()) as database:
            (row,) = store.open_rejections(database)
        self.assertEqual(row["booking_price_cents"], 31000)

    def test_a_rejection_the_file_still_has_open_ends_where_it_should(self):
        for price, hours, reason in ((30300, 12, "changed"), (24700, 30, None)):
            with self.subTest(reason):
                self.delete_files()
                self.check(24700, 0)
                self.reject(1)
                self.export()
                self.check(price, hours)
                with contextlib.closing(store.open_database()) as database:
                    export_checks(database)  # but rejections.csv was locked
                rebuild_database(NOW)
                self.assertEqual(self.rejections()[0][-1], reason)
                self.assert_no_check_is_covered_twice()

    def test_rejections_for_checks_that_are_not_in_the_files(self):
        self.check(30300, 0)
        self.export()
        self.check(24700, 12)
        self.reject(13)
        self.check(30300, 24)
        with contextlib.closing(store.open_database()) as database:
            export_rejections(database)  # but the fares file was locked
        rebuild_database(NOW)
        self.assertEqual((self.rejections(), self.lows()), ([], [60300]))

    def test_the_file_is_only_written_when_something_changed(self):
        self.check(24700, 0)
        self.export()
        path = self.folder / "rejections.csv"
        self.assertFalse(path.exists())
        self.reject(1)
        self.export()
        with patch.object(csv_history, "_replace") as write:
            self.export()
        write.assert_not_called()

    def test_a_damaged_file_changes_nothing(self):
        self.check(24700, 0)
        self.reject(1)
        self.export()
        path = self.folder / "rejections.csv"
        good, before = path.read_text(), self.path.read_bytes()
        for bad in (
            good.replace("price_cents", "price", 1),
            good.replace("24700", "247.00"),
            good.replace("JFK-OTP", "JFK-LHR"),
            good.replace("2027-05-05", "5/5/2027"),
            good.replace("30300", "0"),
            good.rstrip()[:-20],
        ):
            with self.subTest(bad):
                path.write_text(bad)
                with self.assertRaises(HistoryError):
                    rebuild_database(NOW)
                self.assertEqual(self.path.read_bytes(), before)

    def test_the_reject_commands_save_it_at_once(self):
        self.check(24700, 0)
        path = self.folder / "rejections.csv"
        with (
            patch.object(commands, "load_config", return_value=CONFIG),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            commands.run_reject(store.OUTBOUND, MAY_5, 30300)
            self.assertIn(",24700,30300,", path.read_text())
            commands.run_unreject(store.OUTBOUND, MAY_5)
        self.assertIn("unrejected", path.read_text())

    def test_one_locked_file_does_not_stop_the_other(self):
        self.check(24700, 0)
        self.reject(1)
        self.export()
        with self.december.open():
            result, message, _ = self.run_check(may(30300), NOW + timedelta(hours=12))
        self.assertEqual(result, 0)
        self.assertIn("Couldn't update the CSV history", message[1])
        self.assertIn("changed", (self.folder / "rejections.csv").read_text())


class ChecksThatCannotRun(TemporaryFiles):
    def main(self, config_text=None, show_error=None, **patches):
        """Run the check command with a real config file."""
        config = self.path.parent.parent / "config.toml"
        config.write_text(config_text or Path("config.toml").read_text("utf-8"), "utf-8")
        output = io.StringIO()
        with (
            patch("sys.argv", ["tracker", "check"]),
            patch.object(commands, "load_config", lambda: load_config(config)),
            patch.object(commands, "get_calendar", **patches),
            patch.object(commands, "show", side_effect=show_error) as show,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            try:
                result = commands.main()
            except Exception as error:
                result = error
        return result, [call.args for call in show.call_args_list], output.getvalue()

    def test_a_typo_in_the_config_notifies_every_time(self):
        text = Path("config.toml").read_text("utf-8")
        for bad, reason in (
            (text.replace("min_nights", "min_nigths"), "min_nigths isn't a setting"),
            (text.replace("2027-03-29", "2027-3-29"), "Can't read config.toml"),
        ):
            for _ in range(2):
                result, shown, _ = self.main(bad)
                self.assertEqual((result, len(shown)), (1, 1))
                title, message, small_print = shown[0]
                self.assertEqual(title, "HiSky check didn't finish")
                self.assertIn(reason, message)
                self.assertIn("miss fare alerts", small_print)
        log = self.path.with_name("alerts.log").read_text("utf-8")
        self.assertEqual(log.count("Problem in config.toml"), 4)
        self.assertFalse(self.path.exists())  # no check was saved

    def test_a_damaged_database_notifies(self):
        self.path.parent.mkdir()
        self.path.write_text("this is not a database, " * 50)
        result, shown, _ = self.main()
        self.assertEqual((result, len(shown)), (1, 1))
        self.assertIn("Problem with the saved history", shown[0][1])

    def test_a_bug_notifies_and_still_shows_the_details(self):
        result, shown, _ = self.main(side_effect=KeyError("price"))
        self.assertIsInstance(result, KeyError)
        self.assertIn("Unexpected problem: KeyError", shown[0][1])

    def test_a_site_that_is_down_keeps_its_own_rule(self):
        counts = [len(self.main(side_effect=CheckFailed("offline"))[1]) for _ in range(4)]
        self.assertEqual(counts, [0, 0, 1, 0])

    def test_if_the_notification_fails_too_the_log_has_it(self):
        result, _, output = self.main("[trip", NotificationError("turned off"))
        self.assertEqual(result, 1)
        self.assertIn("Problem in config.toml", output)
        log = self.path.with_name("alerts.log").read_text("utf-8")
        self.assertIn("NOT SHOWN: turned off", log)


if __name__ == "__main__":
    unittest.main()
