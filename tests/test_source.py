"""Tests for reading the calendar. They use made-up data and no internet."""

import json
import unittest
from datetime import date
from unittest.mock import Mock, patch

import requests

from tracker import source
from tracker.source import CheckFailed, parse_calendar


def row(origin, destination, day, price):
    return {
        "tour": origin,
        "retour": destination,
        "date": day,
        "price": price,
        "departure": "13:50",
        "type": "normal",
    }


OUT = [
    row("JFK", "OTP", "29.03.2027", "302.99"),
    row("JFK", "OTP", "31.03.2027", "1,499.99"),
    row("JFK", "OTP", "02.04.2027", "0.00"),
]
BACK = [row("OTP", "JFK", "05.04.2027", "299.99")]


def price_list(name, rows):
    return f"var {name}=JSON.parse( JSON.stringify({json.dumps(rows)}));\n"


def page(out=OUT, back=BACK):
    return (
        "<script>\n"
        + price_list("prices_JFKOTP", out)
        + price_list("prices_OTPJFK", back)
        + "</script><script>return '€' + price;</script>"
    )


class ReadingTheCalendar(unittest.TestCase):
    def test_reads_every_date_and_price(self):
        calendar = parse_calendar(page())
        self.assertEqual(
            {day: fare.price_cents for day, fare in calendar.outbound.items()},
            {
                date(2027, 3, 29): 30299,
                date(2027, 3, 31): 149999,
                date(2027, 4, 2): None,
            },
        )
        self.assertEqual(calendar.inbound[date(2027, 4, 5)].price_cents, 29999)

    def test_zero_and_one_mean_sold_out(self):
        for price in ("0", "0.00", "1", "1.00"):
            calendar = parse_calendar(
                page(out=[row("JFK", "OTP", "29.03.2027", price)])
            )
            self.assertTrue(calendar.outbound[date(2027, 3, 29)].sold_out)

    def assert_fails(self, text, message):
        with self.assertRaisesRegex(CheckFailed, message):
            parse_calendar(text)

    def test_missing_list_fails(self):
        self.assert_fails(page().replace("prices_OTPJFK", "fares"), "found 0")

    def test_empty_list_fails(self):
        self.assert_fails(page(back=[]), "is empty")

    def test_cut_off_page_fails(self):
        self.assert_fails("'€' + price " + page()[:150], "isn't readable")

    def test_skipped_dates_fail(self):
        extra = ', "more": [{"date": "09.04.2027"}]'
        text = page().replace("));\nvar prices_OTPJFK", f"){extra});\nvar prices_OTPJFK")
        self.assert_fails(text, "has 4 dates but 3 were read")

    def test_unreadable_rows_fail(self):
        for bad in (
            row("JFK", "OTP", "2027-03-29", "302.99"),
            row("JFK", "OTP", "29.03.2027", "1.499,99"),
            row("JFK", "OTP", "29.03.2027", ""),
            row("JFK", "OTP", "29.03.2027", None),
        ):
            self.assert_fails(page(out=[bad]), "isn't readable")

    def test_wrong_route_fails(self):
        wrong = [row("JFK", "RMO", "29.03.2027", "302.99")]
        self.assert_fails(page(out=wrong), "another route")

    def test_duplicate_date_fails(self):
        self.assert_fails(page(back=BACK * 2), "twice")

    def test_other_currency_fails(self):
        self.assert_fails(page().replace("€", "$"), "euros")


@patch("tracker.source.time.sleep")
@patch("tracker.source.requests.get")
class DownloadingThePage(unittest.TestCase):
    def test_retries_network_and_server_errors(self, get, sleep):
        get.side_effect = [
            requests.ConnectionError(),
            Mock(status_code=503),
            Mock(status_code=200, content="€".encode()),
        ]
        self.assertEqual(source.download_page(), "€")
        self.assertEqual(sleep.call_count, 2)

    def test_gives_up_after_three_tries(self, get, sleep):
        get.side_effect = requests.Timeout()
        with self.assertRaisesRegex(CheckFailed, "after 3 tries"):
            source.download_page()
        self.assertEqual(get.call_count, 3)

    def test_never_retries_a_refusal_or_follows_a_redirect(self, get, sleep):
        for status in (302, 403, 429):
            get.reset_mock()
            get.return_value = Mock(status_code=status)
            with self.assertRaisesRegex(CheckFailed, str(status)):
                source.download_page()
            self.assertEqual(get.call_count, 1)
            self.assertFalse(get.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
