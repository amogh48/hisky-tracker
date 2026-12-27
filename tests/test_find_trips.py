"""Tests for matching flights into trips, using made-up fares."""

import unittest
from dataclasses import replace
from datetime import date

from tracker.config import Config
from tracker.pairs import cheapest_by_month, find_trips
from tracker.source import Fare, FareCalendar

CONFIG = Config(date(2027, 3, 29), date(2027, 12, 31), 4, 7, "arrival")
EARLY = date(2027, 1, 1)


def flights(prices):
    return {day: Fare(day, "13:50", cents) for day, cents in prices.items()}


def found(out, back, config=CONFIG, today=EARLY):
    calendar = FareCalendar(flights(out), flights(back))
    return [
        (t.outbound.flight_date, t.inbound.flight_date, t.nights, t.total_cents)
        for t in find_trips(calendar, config, today)
    ]


class FindingTrips(unittest.TestCase):
    def test_keeps_4_to_7_nights_in_romania(self):
        leave = date(2027, 3, 29)
        back = {date(2027, 4, day): 100 for day in range(1, 12)}
        nights = [trip[2] for trip in found({leave: 100}, back)]
        self.assertEqual(nights, [4, 5, 6, 7])  # returns on April 3 to 6

        away = replace(CONFIG, count_nights_from="departure")
        returns = [trip[1].day for trip in found({leave: 100}, back, away)]
        self.assertEqual(returns, [2, 3, 4, 5])

    def test_travel_window(self):
        out = {date(2027, 3, 28): 100, date(2027, 3, 29): 100, date(2027, 12, 26): 100}
        back = {date(2027, 4, 3): 100, date(2027, 12, 31): 100, date(2028, 1, 1): 100}
        self.assertEqual(
            [trip[:2] for trip in found(out, back)],
            [
                (date(2027, 3, 29), date(2027, 4, 3)),
                (date(2027, 12, 26), date(2027, 12, 31)),
            ],
        )

    def test_skips_past_and_sold_out_flights(self):
        out = {date(2027, 5, 3): 100, date(2027, 5, 5): None, date(2027, 5, 7): 100}
        back = {date(2027, 5, 10): 100, date(2027, 5, 12): None, date(2027, 5, 14): 100}
        trips = found(out, back, today=date(2027, 5, 4))
        self.assertEqual([t[:2] for t in trips], [(date(2027, 5, 7), date(2027, 5, 14))])

    def test_cheapest_first_and_cheapest_per_month(self):
        out = {date(2027, 4, 5): 30000, date(2027, 7, 5): 40000, date(2027, 7, 7): 35000}
        back = {date(2027, 4, 12): 30000, date(2027, 7, 12): 40050}
        calendar = FareCalendar(flights(out), flights(back))
        trips = find_trips(calendar, CONFIG, EARLY)
        self.assertEqual([t.total_cents for t in trips], [60000, 75050, 80050])
        months = {m: t.total_cents for m, t in cheapest_by_month(trips).items()}
        self.assertEqual(months, {"2027-04": 60000, "2027-07": 75050})


if __name__ == "__main__":
    unittest.main()
