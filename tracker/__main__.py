"""Commands. Run with .venv\\Scripts\\python.exe -m tracker, followed by:

    check                  list every trip that fits config.toml, and save the check
    history                show the latest saved checks
    history 2027-07-21     show the saved prices for one flight date
    pair OUT BACK          price one trip, for example 2027-03-29 2027-04-05
    reject out DATE PRICE  ignore a calendar price that the booking page doesn't honor
    unreject out DATE      take a rejection back
                           (both take --was PRICE, for a price that has changed since)
    report                 rebuild report.html from the saved checks and open it
    rebuild                make a new fares.db from the CSV files in history
    test-notify            show a notification using made-up data
"""

import argparse
import re
import sqlite3
import sys
import webbrowser
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal

from . import csv_history, store
from .alerts import Alert, find_alerts, find_failure_alert, find_missing_flights
from .config import Config, ConfigError, load_config
from .demo import SCENARIOS, run_scenario
from .notify import NotificationError, build_message, show, write_log
from .pairs import Trip, cheapest_by_month, count_nights, find_trips
from .report import write_report
from .source import CURRENCY, CheckFailed, Fare, FareCalendar, get_calendar
from .store import (
    date_history,
    mark_handled,
    open_database,
    recent_checks,
    save_check,
)

HISTORY_LENGTH = 20
LEGS = {"out": store.OUTBOUND, "back": store.INBOUND}


def main() -> int:
    parser = argparse.ArgumentParser(prog="tracker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check", help="list every trip that fits config.toml, and save the check"
    )
    history = commands.add_parser("history", help="show the latest saved checks")
    history.add_argument(
        "date",
        nargs="?",
        type=_date_argument,
        metavar="DATE",
        help="show the saved prices for this flight date instead",
    )
    pair = commands.add_parser("pair", help="price one or more date pairs")
    pair.add_argument(
        "dates",
        nargs="+",
        type=_date_argument,
        metavar="DATE",
        help="outbound then return date, like 2027-03-29 2027-04-05",
    )
    reject = commands.add_parser(
        "reject",
        help="ignore a flight's calendar price until it changes",
    )
    unreject = commands.add_parser("unreject", help="take a rejection back")
    for command in (reject, unreject):
        command.add_argument(
            "leg", choices=LEGS, help="out is JFK to OTP, back is OTP to JFK"
        )
        command.add_argument("date", type=_date_argument, metavar="DATE")
        command.add_argument(
            "--was",
            type=_price_argument,
            metavar="PRICE",
            help="an earlier calendar price, if it has changed since",
        )
    reject.add_argument(
        "booking_price",
        nargs="?",
        type=_price_argument,
        metavar="PRICE",
        help="what the booking page charges for this flight, like 302.99",
    )
    commands.add_parser("report", help="rebuild report.html and open it")
    commands.add_parser(
        "rebuild", help="make a new fares.db from the CSV files in history"
    )
    test = commands.add_parser(
        "test-notify", help="show a notification using made-up data"
    )
    test.add_argument("kind", nargs="?", choices=SCENARIOS, default="several")
    args = parser.parse_args()

    date_pairs = []
    if args.command == "pair":
        if len(args.dates) % 2:
            parser.error("dates come in pairs: an outbound date, then a return date")
        date_pairs = list(zip(args.dates[::2], args.dates[1::2]))
        for outbound, inbound in date_pairs:
            if inbound <= outbound:
                parser.error(
                    f"the return {inbound} must be after the outbound {outbound}"
                )

    try:
        if args.command == "history":
            return run_history(args.date)
        if args.command == "reject":
            return run_reject(
                LEGS[args.leg], args.date, args.booking_price, args.was
            )
        if args.command == "unreject":
            return run_unreject(LEGS[args.leg], args.date, args.was)
        if args.command == "rebuild":
            return run_rebuild()
        if args.command == "test-notify":
            return run_test_notification(args.kind)
        if args.command == "check":
            return check_or_notify()
        config = load_config()
        if args.command == "report":
            return run_report(config)
        return run_pairs(config, date_pairs)
    except (ConfigError, sqlite3.Error) as error:
        print(_describe_problem(error), file=sys.stderr)
    except CheckFailed as error:
        print(f"CHECK FAILED: {error}", file=sys.stderr)
        print("This does not mean there are no flights.", file=sys.stderr)
    except store.RejectError as error:
        print(f"Nothing changed: {error}", file=sys.stderr)
        if error.earlier_price is not None:
            print(
                f"The calendar showed {_money(error.earlier_price)} before. If that's"
                " the wrong price, reject it with:\n  "
                + _reject_command(
                    LEGS[args.leg], args.date, args.booking_price, error.earlier_price
                ),
                file=sys.stderr,
            )
    except csv_history.HistoryError as error:
        print(f"Nothing rebuilt: {error}", file=sys.stderr)
    return 1


def check_or_notify() -> int:
    """Run a check. If it can't run, say so, because nobody sees a scheduled one."""
    try:
        return run_check(load_config())
    except CheckFailed:
        raise  # it was saved, and repeated failures have their own alert
    except Exception as error:
        problem = Alert("stopped", _describe_problem(error))
        shown = None
        try:
            show(*build_message([problem]))
        except NotificationError as notification_error:
            shown = str(notification_error)
            print(f"Couldn't show the notification: {shown}", file=sys.stderr)
        try:
            log_path = store.DB_PATH.with_name("alerts.log")
            log_path.parent.mkdir(exist_ok=True)
            write_log(log_path, datetime.now(timezone.utc), [problem], shown)
        except OSError as log_error:
            print(f"Couldn't write alerts.log: {log_error}", file=sys.stderr)
        raise


def run_check(config: Config) -> int:
    with closing(open_database()) as database:
        checked_at = datetime.now(timezone.utc)
        try:
            calendar = get_calendar()
        except CheckFailed as error:
            check_id = save_check(database, config, checked_at, None, str(error))
            print(f"Saved as check {check_id}, marked check_failed.")
            alerts = find_failure_alert(database, config, str(error))
            send_alerts(database, check_id, checked_at, alerts)
            update_report(database, config)
            raise
        check_id = save_check(database, config, checked_at, calendar)

        # The rows above keep what the calendar said. The list shows rejected flights
        # at the price you entered, but alerts only ever see calendar prices.
        rejections = store.open_rejections(database)
        listed = store.with_booking_prices(calendar, rejections)
        calendar = store.without_rejected(calendar, rejections)
        trips = find_trips(calendar, config, date.today())
        print_heading()
        print_trips(find_trips(listed, config, date.today()), trips, config)
        print_rejections(rejections)
        print(f"Saved as check {check_id}.")
        # Export first, so that a problem can go in this check's one notification.
        warnings = find_missing_flights(database, check_id) + export_history(database)
        alerts = find_alerts(database, config, check_id, calendar, trips)
        send_alerts(database, check_id, checked_at, alerts, warnings)
        if not alerts and not warnings:
            print("Nothing new to tell you about.")
        update_report(database, config)
    return 0


def export_history(database: sqlite3.Connection) -> list[Alert]:
    """Bring the CSV files up to date. Problems become one warning."""
    problems = []
    # One file being locked shouldn't stop the other from being saved.
    for export in (csv_history.export_checks, csv_history.export_rejections):
        try:
            export(database)
        except Exception as error:
            problems.append(str(error))
    if not problems:
        return []
    reasons = "; ".join(problems)
    print(f"Couldn't update the CSV history: {reasons}", file=sys.stderr)
    detail = f"The next check will try again. Reason: {reasons}"
    return [Alert("warning", "Couldn't update the CSV history", detail)]


def update_report(database: sqlite3.Connection, config: Config) -> None:
    """Rebuild the page. A problem here never spoils a check that is already saved."""
    path = store.DB_PATH.with_name("report.html")
    try:
        write_report(database, config, path, datetime.now(timezone.utc))
    except Exception as error:
        print(f"Couldn't update report.html: {error!r}", file=sys.stderr)
    else:
        print(f"Updated {path}")


def run_report(config: Config) -> int:
    path = store.DB_PATH.with_name("report.html")
    with closing(open_database()) as database:
        try:
            write_report(database, config, path, datetime.now(timezone.utc))
        except OSError as error:
            print(f"Couldn't write report.html: {error}", file=sys.stderr)
            return 1
    print(f"Opening {path}")
    webbrowser.open(path.as_uri())
    return 0


def send_alerts(
    database: sqlite3.Connection,
    check_id: int,
    checked_at: datetime,
    alerts: list[Alert],
    warnings: list[Alert] | None = None,
) -> None:
    """Show a check's alerts as one notification, and log the full list.

    The check is already saved, but only marked as handled at the very end. If the
    process dies in between, the next check compares prices as if this one never
    happened. That can repeat an alert, but doesn't skip news that is still true.
    Warnings are shown too, but they aren't saved in the database.
    """
    messages = [*alerts, *(warnings or [])]
    if messages:
        print_alerts(messages)
        problem = None
        try:
            show(*build_message(messages))
        except NotificationError as error:
            problem = str(error)
        try:
            log_path = store.DB_PATH.with_name("alerts.log")
            write_log(log_path, checked_at, messages, problem)
        except OSError as error:
            print(f"Couldn't write alerts.log: {error}", file=sys.stderr)
        if problem:
            # Leaving the check unhandled makes the next check try again.
            print(f"Couldn't show the notification: {problem}", file=sys.stderr)
            return
        print("Notification sent.")
    mark_handled(database, check_id, alerts)


def run_reject(
    direction: str, day: date, booking_price_cents: int | None, was: int | None = None
) -> int:
    with closing(open_database()) as database:
        now = datetime.now(timezone.utc)
        run = store.reject_fare(database, direction, day, booking_price_cents, now, was)
        price = run.price_cents
        print(f"Rejected {direction} on {_day(day)} at {_money(price)}.")
        if run.next_check_id is None:
            print("It won't count until the calendar shows something else.")
            print("If it's still there after 24 hours, you'll get one reminder.")
        else:
            print("The calendar has changed since, so this only corrects the lows.")
        other = store.last_counted_run(store.price_runs(database, direction, day), price)
        if other:
            print(
                f"It had the same price from {_local_time(other.first_checked_at)}, and"
                " that still counts. To reject that too:\n  "
                + _reject_command(direction, day, booking_price_cents, price)
            )
        export_history(database)
        update_report(database, load_config())
    return 0


def run_unreject(direction: str, day: date, was: int | None = None) -> int:
    with closing(open_database()) as database:
        price = store.unreject_fare(database, direction, day, was)
        print(f"{direction} on {_day(day)} at {_money(price)} counts again.")
        export_history(database)
        update_report(database, load_config())
    return 0


def run_rebuild() -> int:
    try:
        count, old = csv_history.rebuild_database(datetime.now(timezone.utc))
    except OSError as error:
        print(f"Nothing rebuilt: {error}", file=sys.stderr)
        return 1
    print(f"Rebuilt {store.DB_PATH} with {count} checks.")
    if old:
        print(f"The old database is now {old}")
    print("The CSV files don't have failed checks or sent alerts.")
    with closing(open_database()) as database:
        rejections = store.open_rejections(database)
        print(f"Rejections still in force: {len(rejections)}")
        print_rejections(rejections)
        update_report(database, load_config())
    return 0


def print_rejections(rejections: list[sqlite3.Row]) -> None:
    for row in rejections:
        day = date.fromisoformat(row["flight_date"])
        print(
            f"Rejected: {row['direction']} on {_day(day)}, calendar price "
            f"{_money(row['price_cents'])}{_booking_note(row['booking_price_cents'])}"
            f", rejected on {_local_time(row['rejected_at'])}"
        )


def run_test_notification(kind: str) -> int:
    print(f"Made-up example: {SCENARIOS[kind]}")
    alerts = run_scenario(kind)
    print_alerts(alerts)
    try:
        show(*build_message(alerts, test=True))
    except NotificationError as error:
        print(f"Couldn't show the notification: {error}", file=sys.stderr)
        return 1
    print("Notification sent. Your saved history was not touched.")
    return 0


def run_pairs(config: Config, date_pairs: list[tuple[date, date]]) -> int:
    calendar = get_calendar()
    print_heading()
    all_priced = True
    for outbound, inbound in date_pairs:
        all_priced &= print_pair(calendar, config, outbound, inbound)
    print_date_counts(calendar, config)
    return 0 if all_priced else 1


def run_history(day: date | None) -> int:
    with closing(open_database()) as database:
        if day is None:
            print_checks(recent_checks(database, HISTORY_LENGTH))
        else:
            print_date_history(day, date_history(database, day, HISTORY_LENGTH))
    return 0


def print_heading() -> None:
    print(f"HiSky fare calendar, checked {datetime.now():%Y-%m-%d %H:%M}")
    print("1 adult, Basic fare, taxes included, no extras")


def print_alerts(alerts: list[Alert]) -> None:
    for alert in alerts:
        print(f"  * {alert.text}")
        if alert.detail:
            print(f"    {alert.detail}")


def print_checks(checks: list[sqlite3.Row]) -> None:
    if not checks:
        print("No checks saved yet.")
        return
    print("Latest checks, newest first. Numbers count flight dates, both directions.")
    print("  Check  Time              fare_found  sold_out  no_flight  check_failed")
    for row in checks:
        print(
            f"  {row['id']:>5}  {_local_time(row['checked_at'])}  "
            f"{row['fare_found']:>10}  {row['sold_out']:>8}  "
            f"{row['no_flight']:>9}  {row['check_failed']:>12}"
        )
        if row["error"]:
            print(f"         Reason: {row['error']}")


def print_date_history(day: date, rows: list[sqlite3.Row]) -> None:
    if not rows:
        print(f"Nothing saved for {day}. Only dates in your travel window are saved.")
        return
    print(f"Saved prices for flights on {_day(day)}, newest first")
    print("  Check  Time              Flight   Result        Price")
    for row in rows:
        price = ""
        if row["price_cents"] is not None:
            price = _money(row["price_cents"], row["currency"])
            if row["rejection_id"] is not None:
                price += f"  rejected{_booking_note(row['booking_price_cents'])}"
        print(
            f"  {row['id']:>5}  {_local_time(row['checked_at'])}  {row['direction']}  "
            f"{row['result']:<12}  {price}".rstrip()
        )


def print_trips(listed: list[Trip], trips: list[Trip], config: Config) -> None:
    """Print every trip, then the cheapest ones by calendar price."""
    print(
        f"\nLeaving from {config.earliest_departure}, back by {config.latest_return}, "
        f"{config.min_nights} to {config.max_nights} nights {_place(config)}"
    )
    if not listed:
        print("No trips on sale fit these settings.")
        return

    heading = (
        "  Leave JFK         Leave Bucharest   Nights"
        "         Out        Back          Total"
    )
    print("\nEvery trip, cheapest first")
    print(heading)
    for trip in listed:
        print(f"  {_trip_row(trip)}")

    if trips:
        print("\nCheapest calendar price for each departure month")
        print(heading)
        for trip in cheapest_by_month(trips).values():
            print(f"  {_trip_row(trip)}")

    cheapest = _money(trips[0].total_cents) if trips else "none"
    print(f"\n{len(listed)} trips fit. Cheapest calendar price: {cheapest}")


def print_pair(
    calendar: FareCalendar, config: Config, outbound: date, inbound: date
) -> bool:
    """Print one date pair. Returns False if either flight has no price."""
    nights = count_nights(outbound, inbound, config.count_nights_from)
    out_fare = calendar.outbound.get(outbound)
    back_fare = calendar.inbound.get(inbound)

    print(f"\n{_day(outbound)} to {_day(inbound)} ({nights} nights {_place(config)})")
    print(f"  JFK to OTP  {_day(outbound)}  {_describe(out_fare)}")
    print(f"  OTP to JFK  {_day(inbound)}  {_describe(back_fare)}")

    priced = all(fare and not fare.sold_out for fare in (out_fare, back_fare))
    if priced:
        total = _money(out_fare.price_cents + back_fare.price_cents)
        print(f"  {'Round-trip total':<34}{total}")
    else:
        print("  No round-trip total, because a flight is missing or sold out")

    if (
        outbound < config.earliest_departure
        or inbound > config.latest_return
        or not config.min_nights <= nights <= config.max_nights
    ):
        print("  Note: this trip is outside your config.toml settings")
    return priced


def print_date_counts(calendar: FareCalendar, config: Config) -> None:
    first = max(config.earliest_departure, date.today())
    last = config.latest_return
    out_months, back_months = (
        Counter(day.strftime("%Y-%m") for day in fares if first <= day <= last)
        for fares in (calendar.outbound, calendar.inbound)
    )
    print(f"\nDates on the calendar, {first} to {last}")
    print("  Month    JFK to OTP  OTP to JFK")
    for month in sorted(out_months | back_months):
        print(f"  {month}  {out_months[month]:>10}  {back_months[month]:>10}")
    print(f"  Total    {out_months.total():>10}  {back_months.total():>10}")


def _describe_problem(error: Exception) -> str:
    if isinstance(error, ConfigError):
        return f"Problem in config.toml: {error}"
    if isinstance(error, sqlite3.Error):
        return f"Problem with the saved history: {error}"
    return f"Unexpected problem: {type(error).__name__}: {error}"


def _date_argument(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't a date like 2027-03-29"
        ) from None


def _place(config: Config) -> str:
    return "in Romania" if config.count_nights_from == "arrival" else "away"


def _trip_row(trip: Trip) -> str:
    out, back = trip.outbound, trip.inbound
    out_price, back_price = (
        "unknown" if fare.price_cents is None else _money(fare.price_cents)
        for fare in (out, back)
    )
    total = trip.total_cents
    source = trip.price_source
    return (
        f"{_day(out.flight_date)}  {_day(back.flight_date)}  {trip.nights:>6}  "
        f"{out_price:>10}  {back_price:>10}  "
        f"{'price unknown' if total is None else _money(total):>13}"
        f"{'' if source == 'calendar' else f'  {source}'}"
    )


def _price_argument(text: str) -> int:
    """A price in euros, as cents."""
    if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", text):
        raise argparse.ArgumentTypeError(f"{text!r} isn't a price like 302.99")
    cents = int(Decimal(text) * 100)
    if cents == 0:
        raise argparse.ArgumentTypeError("the price must be more than 0")
    return cents


def _reject_command(
    direction: str, day: date, booking_price_cents: int | None, was: int
) -> str:
    leg = next(name for name, value in LEGS.items() if value == direction)
    booking, was_text = (
        "" if cents is None else f" {cents // 100}.{cents % 100:02}"
        for cents in (booking_price_cents, was)
    )
    return (
        rf".\.venv\Scripts\python.exe -m tracker reject {leg} {day}{booking}"
        f" --was{was_text}"
    )


def _booking_note(cents: int | None) -> str:
    return "" if cents is None else f" (booking page: {_money(cents)})"


def _day(day: date) -> str:
    return day.strftime("%a %b %d, %Y")


def _local_time(saved: str) -> str:
    return f"{datetime.fromisoformat(saved).astimezone():%Y-%m-%d %H:%M}"


def _money(cents: int, currency: str = CURRENCY) -> str:
    return f"{currency} {cents // 100:,}.{cents % 100:02}"


def _describe(fare: Fare | None) -> str:
    if fare is None:
        return "no flight listed"
    if fare.sold_out:
        return f"{fare.departure_time}  sold out"
    return f"{fare.departure_time}  {_money(fare.price_cents)}"


if __name__ == "__main__":
    sys.exit(main())
