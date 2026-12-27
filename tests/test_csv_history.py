"""Tests for the CSV copy of the history, and for rebuilding the database from it."""

import contextlib
import io
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_alerts import CONFIG, NOW, calendar
from tracker import __main__ as commands
from tracker import csv_history, store
from tracker.csv_history import HistoryError, export_checks, rebuild_database


class CsvHistory(unittest.TestCase):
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
            result = commands.run_check(CONFIG)
        return result, show.call_args and show.call_args.args, output.getvalue()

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
        self.assertRegex(text, r"^Apr new overall low €550\.00.*\nCouldn't add this check")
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
            self.assertIn("reject it again", output.getvalue())
            self.december.write_text("nonsense")
            self.assertEqual(commands.main(), 1)
        self.assertIn("Nothing rebuilt", output.getvalue())

    def test_a_wrong_price_can_be_rejected_again_after_a_rebuild(self):
        self.save(calendar(apr=600))
        self.save(calendar(apr=500), NOW + timedelta(days=1))
        self.export()
        rebuild_database(NOW)
        with contextlib.closing(store.open_database()) as database:
            day = date(2027, 4, 5)
            store.reject_fare(database, store.OUTBOUND, day, 30000, NOW)
            lows = [check.lows for check in store.month_lows(database, CONFIG, 99)]
        self.assertEqual(lows, [{"2027-04": 60000}, {}])


if __name__ == "__main__":
    unittest.main()
