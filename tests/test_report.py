"""Tests for report.html."""

import contextlib
import io
import json
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from tests.test_alerts import CONFIG, NOW, calendar
from tracker import __main__ as commands
from tracker import store
from tracker.report import build_report, write_report
from tracker.source import CheckFailed


def chart_data(page):
    return json.loads(re.search(r'id="data">(.*?)</script>', page, re.S)[1])


def table_rows(page, before, after):
    body = page.split(before, 1)[1].split(after, 1)[0]
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S)
    return [re.sub(r"<[^>]+>", "|", row) for row in rows]


class ReportPage(unittest.TestCase):
    def setUp(self):
        self.db = store.open_database(Path(":memory:"))
        self.addCleanup(self.db.close)

    def check(self, fares, hours=0, error=None):
        when = NOW + timedelta(hours=hours)
        return store.save_check(self.db, CONFIG, when, fares, error)

    def page(self, config=CONFIG, now=NOW):
        return build_report(self.db, config, now)

    def test_prices_history_and_pairs(self):
        self.check(calendar(apr=620, jul=800))
        self.check(calendar(apr=600, jul=840), hours=12)
        page = self.page()
        self.assertIn('<p class="value">€600.00</p>', page)
        lows = [check["lows"] for check in chart_data(page)["checks"]]
        self.assertEqual(
            lows,
            [{"2027-04": 62000, "2027-07": 80000}, {"2027-04": 60000, "2027-07": 84000}],
        )
        april, july = table_rows(page, "Lowest seen</th></tr></thead>", "</table>")
        self.assertIn("▼ €20.00", april)
        self.assertIn("▲ €40.00", july)
        self.assertTrue(july.endswith("€800.00|"), july)
        trips = table_rows(page.split('id="trips"')[1], "<tbody>", "</tbody>")
        self.assertEqual(len(trips), 2)
        self.assertIn("€300.00||€300.00||€600.00", trips[0])

    def test_nothing_is_left_unfilled_and_nothing_is_loaded_from_elsewhere(self):
        self.check(calendar(apr=600))
        page = self.page()
        self.assertNotIn("<!--", page)
        self.assertIsNone(re.search(r"<link|<img|\bsrc=|@import|url\(|fetch\(", page))

    def test_a_failed_check_warns_and_keeps_the_last_prices(self):
        self.check(calendar(apr=600))
        self.check(None, hours=12, error="</script><b>offline</b>")
        page = self.page()
        self.assertIn("The last check failed", page)
        self.assertIn("&lt;b&gt;offline", page)
        self.assertNotIn("<b>offline", page)
        self.assertIn('<p class="value">€600.00</p>', page)
        last = chart_data(page)["checks"][-1]
        self.assertEqual((last["failed"], last["lows"]), (True, {}))

    def test_rejected_prices_are_replaced_in_the_list_and_never_counted(self):
        self.check(calendar(apr=600, jul=800))
        store.reject_fare(self.db, store.OUTBOUND, date(2027, 4, 5), 35000, NOW)
        page = self.page()
        self.assertIn("booking page: €350.00", page)
        self.assertNotIn("€600.00", page)
        self.assertEqual(chart_data(page)["checks"][0]["lows"], {"2027-07": 80000})
        self.assertIn("€650.00</td><td>checked by hand", page)

    def test_empty_histories(self):
        self.assertIn("No checks saved yet", self.page())
        self.assertNotIn("No trips that fit", self.page())
        self.check(None, error="offline")
        self.assertIn("No check has worked yet", self.page())
        self.check(calendar(apr=None))
        page = self.page()
        self.assertIn("No trips that fit", page)
        self.assertNotIn("<!--", page)

    def test_it_follows_the_config_and_todays_date(self):
        self.check(calendar(apr=600, jul=800))
        page = self.page(replace(CONFIG, target_cents=65000))
        self.assertEqual(chart_data(page)["target"], 65000)
        page = self.page(replace(CONFIG, min_nights=7, max_nights=9))
        self.assertIn("No trips that fit", page)
        page = self.page(now=NOW + timedelta(days=150))  # April has passed
        self.assertIn('<p class="value">€800.00</p>', page)
        self.assertIn("not on sale", page)


class ReportFile(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "report.html"
        self.enterContext(
            patch.object(store, "DB_PATH", self.path.with_name("fares.db"))
        )
        self.enterContext(patch.object(commands, "show"))
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.enterContext(contextlib.redirect_stderr(self.output))

    def test_every_check_updates_it_even_a_failed_one(self):
        with patch.object(commands, "get_calendar", return_value=calendar(apr=600)):
            self.assertEqual(commands.run_check(CONFIG), 0)
        self.assertIn("€600.00", self.path.read_text(encoding="utf-8"))
        failure = CheckFailed("offline")
        with (
            patch.object(commands, "get_calendar", side_effect=failure),
            self.assertRaises(CheckFailed),
        ):
            commands.run_check(CONFIG)
        self.assertIn("last check failed", self.path.read_text(encoding="utf-8"))
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_a_page_problem_does_not_spoil_the_check(self):
        with (
            patch.object(commands, "get_calendar", return_value=calendar(apr=600)),
            patch.object(commands, "write_report", side_effect=PermissionError("open")),
        ):
            self.assertEqual(commands.run_check(CONFIG), 0)
        self.assertIn("Couldn't update report.html", self.output.getvalue())
        with contextlib.closing(store.open_database()) as database:
            self.assertEqual(database.execute("SELECT handled FROM checks").fetchone()[0], 1)

    def test_a_crash_while_writing_keeps_the_old_page(self):
        self.path.write_text("old page", encoding="utf-8")
        with (
            contextlib.closing(store.open_database()) as database,
            patch("tracker.report.os.replace", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            write_report(database, CONFIG, self.path, NOW)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "old page")


if __name__ == "__main__":
    unittest.main()
