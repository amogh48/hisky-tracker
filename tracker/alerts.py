"""Decides what is worth telling you about after each check.

A check is compared with earlier checks that were "handled": their news, if any,
was shown to you. If a notification can't be shown, the check stays unhandled and
its news comes up again next time, as long as it's still true.
"""

import sqlite3
from dataclasses import dataclass, replace
from datetime import date

from . import store
from .config import Config
from .pairs import Trip, cheapest_by_month
from .source import FareCalendar


# Warn when this many flights disappear between two checks. A month is about 14% of the
# calendar, so a canceled month counts, but a few flights sold or moved don't.
MISSING_FLIGHTS = 5
MISSING_SHARE = 0.1
MAX_SAME_PRICE = 3  # name this many other date pairs, and count them beyond that


@dataclass(frozen=True)
class Alert:
    # "price", "new_dates" or "failures". Problems that aren't saved in the database
    # are "missing", "warning" or "stopped".
    kind: str
    text: str
    detail: str = ""  # for the log, and the notification if there's room
    month: str | None = None
    total_cents: int | None = None
    target_cents: int | None = None  # set when the price is below your target


def find_alerts(
    database: sqlite3.Connection,
    config: Config,
    check_id: int,
    calendar: FareCalendar,
    trips: list[Trip],
) -> list[Alert]:
    """News from a check that worked, biggest first.

    Leave rejected fares out of the calendar and trips. Trips are cheapest first.
    """
    history = store.month_lows(database, config, check_id)
    lows: dict[str, int] = {}
    for check in history:
        if check.handled:
            for month, total in check.lows.items():
                lows[month] = min(total, lows.get(month, total))

    # Only the cheapest trip of all can be a new overall low.
    best = trips[0] if trips else None
    if best and not (lows and best.total_cents < min(lows.values())):
        best = None

    before = store.last_prices(database, check_id)
    prices = []
    for month, trip in cheapest_by_month(trips).items():
        alert = _price_alert(database, config, history, lows.get(month), trip, best)
        if alert:
            detail = _explain_price(trip, trips, calendar, before)
            alert = replace(alert, detail=detail)
            drop = lows.get(month, trip.total_cents) - trip.total_cents
            prices.append((trip is not best, -drop, month, alert))
    alerts = [alert for *_, alert in sorted(prices, key=lambda item: item[:3])]

    alerts += _recheck_alerts(database, check_id)
    new_dates = _new_dates_alert(database, check_id, calendar, trips, lows, best)
    if new_dates:
        alerts.append(new_dates)
    return alerts


def find_failure_alert(
    database: sqlite3.Connection, config: Config, reason: str
) -> list[Alert]:
    """One alert when checks keep failing, then silence until one works."""
    failures, already_told = store.failures_in_a_row(database)
    if failures < config.failed_checks_before_alert or already_told:
        return []
    checks = "check" if failures == 1 else f"{failures} checks"
    text = f"The last {checks} failed, so prices may be out of date"
    return [Alert("failures", text, f"Latest reason: {reason}")]


def find_missing_flights(database: sqlite3.Connection, check_id: int) -> list[Alert]:
    """A warning when a large part of the calendar disappears.

    The page can be readable and still incomplete, or HiSky may have cut flights. The
    prices that are left still count, so this doesn't fail the check.
    """
    flights = store.flights_still_listed(database, check_id)
    missing = sorted(day for day, is_listed in flights if not is_listed)
    if len(missing) < max(MISSING_FLIGHTS, MISSING_SHARE * len(flights)):
        return []
    first, last = f"{missing[0]:%b %Y}", f"{missing[-1]:%b %Y}"
    months = first if first == last else f"{first} to {last}"
    text = f"{len(missing)} of {len(flights)} flights are gone from the calendar ({months})"
    detail = "HiSky may have cut them, or the page was incomplete"
    return [Alert("missing", text, detail)]


def _recheck_alerts(database: sqlite3.Connection, check_id: int) -> list[Alert]:
    """Reminders for prices you rejected a day ago that are still on the calendar.

    They stay rejected, so missing a reminder can't make a wrong price count.
    """
    alerts = []
    for row in store.rejections_to_recheck(database, check_id):
        text = (
            f"Recheck {_day(date.fromisoformat(row['flight_date']))} "
            f"{row['direction']}: calendar still says {euros(row['price_cents'])}"
        )
        if row["booking_price_cents"] is not None:
            text += f", booking page said {euros(row['booking_price_cents'])}"
        detail = "It stays rejected. If HiSky now charges that price, unreject it"
        alerts.append(Alert("price", text, detail))
    return alerts


def _price_alert(
    database: sqlite3.Connection,
    config: Config,
    history: list[store.MonthLows],
    previous_low: int | None,
    trip: Trip,
    best: Trip | None,
) -> Alert | None:
    total = trip.total_cents
    # A month's first prices are its starting point, not a new low.
    new_low = previous_low is not None and total < previous_low
    target = config.target_cents
    below_target = target is not None and total < target

    if not new_low and not (
        below_target and _target_is_news(database, history, trip, target)
    ):
        return None

    month = f"{trip.outbound.flight_date:%b}"
    dates = _date_range(trip.outbound.flight_date, trip.inbound.flight_date)
    if new_low:
        label = "new overall low" if trip is best else "new low"
        text = f"{month} {label} {euros(total)} ({dates}), was {euros(previous_low)}"
        if below_target:
            text += ", below target"
    else:
        text = f"{month} {euros(total)} is below your target ({dates})"
    return Alert(
        "price",
        text,
        month=trip.month,
        total_cents=total,
        target_cents=target if below_target else None,
    )


def _explain_price(
    trip: Trip,
    trips: list[Trip],
    calendar: FareCalendar,
    before: dict[tuple[str, str], int],
) -> str:
    """Which flight to check on HiSky, and other dates at the same price.

    A flight that drops while no other does is worth a closer look: the first wrong
    prices in the calendar looked like that.
    """
    dropped = {
        (direction, day)
        for direction, fares in (
            (store.OUTBOUND, calendar.outbound),
            (store.INBOUND, calendar.inbound),
        )
        for day, fare in fares.items()
        if not fare.sold_out
        and fare.price_cents < before.get((direction, day.isoformat()), 0)
    }
    changes = []
    for name, direction, fare in (
        ("outbound", store.OUTBOUND, trip.outbound),
        ("return", store.INBOUND, trip.inbound),
    ):
        if (direction, fare.flight_date) in dropped:
            dropped.remove((direction, fare.flight_date))
            was = before[direction, fare.flight_date.isoformat()]
            changes.append(
                f"{_day(fare.flight_date)} {name} dropped: "
                f"{euros(fare.price_cents)}, was {euros(was)}"
            )

    sentences = changes
    if len(changes) == 1 and not dropped:
        sentences = [f"Only the {changes[0]}"]
    elif changes and dropped:
        flights = "flight" if len(dropped) == 1 else "flights"
        sentences = [*changes, f"{len(dropped)} other {flights} dropped too"]

    same = [
        _date_range(other.outbound.flight_date, other.inbound.flight_date)
        for other in trips
        if other.month == trip.month
        and other.total_cents == trip.total_cents
        and other is not trip
    ]
    if len(same) > MAX_SAME_PRICE:
        sentences = [*sentences, f"Also {len(same)} other date pairs"]
    elif same:
        sentences = [*sentences, f"Also {', '.join(same)}"]
    return ". ".join(sentences)


def _target_is_news(
    database: sqlite3.Connection,
    history: list[store.MonthLows],
    trip: Trip,
    target: int,
) -> bool:
    lows = {check.check_id: check.lows.get(trip.month) for check in history}
    # Skip alerts whose price no longer counts, because you rejected it since.
    last = next(
        (
            alert
            for alert in store.target_alerts(database, trip.month, target)
            if lows.get(alert["check_id"]) == alert["total_cents"]
        ),
        None,
    )
    if last is None or trip.total_cents < last["total_cents"]:
        return True
    # Did the price go back above the target since we last told you?
    return any(
        check.lows.get(trip.month, target) >= target
        for check in history
        if check.check_id > last["check_id"]
    )


def _new_dates_alert(
    database: sqlite3.Connection,
    check_id: int,
    calendar: FareCalendar,
    trips: list[Trip],
    lows: dict[str, int],
    best: Trip | None,
) -> Alert | None:
    never_on_sale = store.dates_never_on_sale(database, check_id)
    new_out, new_back = (
        [
            day
            for day, fare in sorted(fares.items())
            if not fare.sold_out and (direction, day.isoformat()) in never_on_sale
        ]
        for direction, fares in (
            (store.OUTBOUND, calendar.outbound),
            (store.INBOUND, calendar.inbound),
        )
    )
    days = sorted({*new_out, *new_back})
    if not days:
        return None

    if len(days) == 1:
        text = f"1 new date on sale ({_day(days[0])})"
    else:
        text = f"{len(days)} new dates on sale ({_day(days[0])} to {_day(days[-1])})"
    cheapest = next(
        (
            trip
            for trip in trips
            if trip.outbound.flight_date in new_out
            or trip.inbound.flight_date in new_back
        ),
        None,
    )
    if cheapest:
        text += f", from {euros(cheapest.total_cents)}"
        if cheapest is best and cheapest.month not in lows:
            text += ", new overall low"

    detail = ". ".join(
        f"{name}: {', '.join(map(_day, dates))}"
        for name, dates in (("JFK to OTP", new_out), ("OTP to JFK", new_back))
        if dates
    )
    return Alert("new_dates", text, detail)


def euros(cents: int) -> str:
    return f"€{cents // 100:,}.{cents % 100:02}"


def _day(day: date) -> str:
    return f"{day:%b} {day.day}"


def _date_range(first: date, last: date) -> str:
    same_month = (first.year, first.month) == (last.year, last.month)
    return f"{_day(first)} → {last.day if same_month else _day(last)}"
