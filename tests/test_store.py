"""Tests for saving checks. Each test uses its own temporary database."""

import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_source import page
from tracker import __main__ as commands
from tracker import source, store
from tracker.config import Config
from tracker.source import parse_calendar

CONFIG = Config(date(2027, 3, 29), date(2027, 4, 5), 4, 7, "arrival")
NOW = datetime(2026, 12, 27, 2, 30, tzinfo=timezone.utc)


class SavingChecks(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "data" / "fares.db"
        self.db = store.open_database(self.path)
        self.addCleanup(self.db.close)

    def fares(self, check_id):
        rows = self.db.execute("SELECT * FROM fares WHERE check_id = ?", (check_id,))
        return {
            (row["direction"], row["flight_date"]): (
                row["result"],
                row["price_cents"],
                row["currency"],
            )
            for row in rows
        }

    def test_saves_every_date_with_its_own_result(self):
        check_id = store.save_check(self.db, CONFIG, NOW, parse_calendar(page()))
        fares = self.fares(check_id)
        self.assertEqual(len(fares), 16)  # 8 days, both directions
        self.assertEqual(
            fares["JFK-OTP", "2027-03-31"], ("fare_found", 149999, "EUR")
        )
        self.assertEqual(fares["JFK-OTP", "2027-04-02"], ("sold_out", None, None))
        self.assertEqual(fares["JFK-OTP", "2027-03-30"], ("no_flight", None, None))
        self.assertEqual(fares["OTP-JFK", "2027-04-05"], ("fare_found", 29999, "EUR"))
        check = store.recent_checks(self.db, 1)[0]
        self.assertEqual(check["checked_at"], "2026-12-27T02:30:00+00:00")
        self.assertEqual((check["result"], check["error"]), ("ok", None))

    def test_a_failed_check_is_never_saved_as_no_flight(self):
        check_id = store.save_check(self.db, CONFIG, NOW, None, "no internet")
        self.assertEqual(
            set(self.fares(check_id).values()), {("check_failed", None, None)}
        )
        check = store.recent_checks(self.db, 1)[0]
        self.assertEqual(
            (check["result"], check["error"], check["check_failed"], check["no_flight"]),
            ("check_failed", "no internet", 16, 0),
        )

    def test_past_dates_are_not_saved(self):
        later = datetime(2027, 4, 4, 16, tzinfo=timezone.utc)
        calendar = parse_calendar(page())
        self.assertEqual(
            len(self.fares(store.save_check(self.db, CONFIG, later, calendar))), 4
        )
        over = replace(CONFIG, latest_return=date(2027, 3, 30))
        self.assertEqual(self.fares(store.save_check(self.db, over, later, None)), {})
        self.assertEqual(len(store.recent_checks(self.db, 10)), 2)

    def test_history_survives_reopening_and_lists_newest_first(self):
        calendar = parse_calendar(page())
        cheaper = parse_calendar(page().replace("302.99", "289.99"))
        store.save_check(self.db, CONFIG, NOW, calendar)
        store.save_check(self.db, CONFIG, NOW, cheaper)
        with contextlib.closing(store.open_database(self.path)) as again:
            rows = store.date_history(again, date(2027, 3, 29), 10)
        self.assertEqual(
            [(r["id"], r["direction"], r["price_cents"]) for r in rows],
            [
                (2, "JFK-OTP", 28999),
                (2, "OTP-JFK", None),
                (1, "JFK-OTP", 30299),
                (1, "OTP-JFK", None),
            ],
        )

    def test_an_interrupted_save_leaves_nothing_behind(self):
        with patch.object(store, "_result", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                store.save_check(self.db, CONFIG, NOW, parse_calendar(page()))
        self.assertEqual(store.recent_checks(self.db, 10), [])

    def test_database_rejects_a_fare_without_a_price(self):
        store.save_check(self.db, CONFIG, NOW, None, "x")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE fares SET result = 'fare_found'")

    def run_command(self, *arguments, download):
        output = io.StringIO()
        with (
            patch.object(store, "DB_PATH", self.path),
            patch.object(sys, "argv", ["tracker", *arguments]),
            patch.object(source, "download_page", download),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            return commands.main(), output.getvalue()

    def test_check_and_history_commands(self):
        def offline():
            raise source.CheckFailed("couldn't reach hisky.aero")

        code, text = self.run_command("check", download=page)
        self.assertEqual(code, 0)
        self.assertIn("Saved as check 1.", text)

        code, text = self.run_command("check", download=offline)
        self.assertEqual(code, 1)
        self.assertIn("Saved as check 2, marked check_failed.", text)
        self.assertIn("CHECK FAILED: couldn't reach hisky.aero", text)

        code, text = self.run_command("history", download=None)
        self.assertEqual(code, 0)
        self.assertIn("Reason: couldn't reach hisky.aero", text)

        code, text = self.run_command("history", "2027-03-29", download=None)
        self.assertIn("EUR 302.99", text)

        self.run_command("pair", "2027-03-29", "2027-04-05", download=page)
        self.assertEqual(len(store.recent_checks(self.db, 10)), 2)


if __name__ == "__main__":
    unittest.main()
