"""Builds report.html: price history and the cheapest trips, from saved checks only."""

import json
import os
import sqlite3
from datetime import date, datetime
from html import escape
from pathlib import Path

from . import store
from .alerts import euros
from .config import Config
from .pairs import Trip, cheapest_by_month, find_trips
from .source import URL

TEMPLATE = Path(__file__).with_name("report_template.html")
LEG_NAMES = {store.OUTBOUND: "JFK → Bucharest", store.INBOUND: "Bucharest → JFK"}


def write_report(
    database: sqlite3.Connection, config: Config, path: Path, now: datetime
) -> None:
    """Replace the page in one go, so a crash can't leave half a page behind."""
    page = build_report(database, config, now)
    unfinished = path.with_suffix(".tmp")
    unfinished.write_text(page, encoding="utf-8")
    os.replace(unfinished, path)


def build_report(database: sqlite3.Connection, config: Config, now: datetime) -> str:
    checks = store.all_checks(database)
    worked = [check for check in checks if check["result"] == "ok"]
    # Lows are worked out from saved fares each time, so they follow today's
    # config.toml and leave out rejected prices.
    lows = {
        check.check_id: check.lows
        for check in store.month_lows(database, config, before_check=2**62)
    }
    # "listed" includes rejected flights at the price you entered. Everything but
    # the list of date pairs uses "trips", which only has calendar prices.
    rejections = store.open_rejections(database)
    trips: list[Trip] = []
    listed: list[Trip] = []
    if worked:
        calendar = store.saved_calendar(database, worked[-1]["id"])
        today = now.astimezone().date()
        trips = find_trips(
            store.without_rejected(calendar, rejections), config, today
        )
        listed = find_trips(
            store.with_booking_prices(calendar, rejections), config, today
        )

    months = sorted(
        {month for low in lows.values() for month in low}
        | {trip.month for trip in listed}
    )
    parts = {
        "status": _status(checks, worked),
        "headline": _headline(trips, listed, lows, checks),
        "months": _months_table(trips, listed, lows, worked, months),
        "options": "".join(
            f'<option value="{month}">{_month_name(month)}</option>' for month in months
        ),
        "rejections": _rejections(rejections),
        "trips": "".join(_trip_row(trip) for trip in listed),
        "history": _history_table(checks, lows, months),
        "window": escape(_window(config)),
        "url": escape(URL),
        "data": _chart_data(checks, lows, config),
    }
    page = TEMPLATE.read_text(encoding="utf-8")
    for name, value in parts.items():
        page = page.replace(f"<!--{name}-->", value, 1)
    return page


def _status(checks: list[sqlite3.Row], worked: list[sqlite3.Row]) -> str:
    if not checks:
        return "<p>No checks saved yet. Run a check first.</p>"
    if not worked:
        text = "No check has worked yet."
    else:
        when = worked[-1]["checked_at"]
        text = (
            f'Prices from <time id="checked" datetime="{escape(when)}">'
            f"{_when(when)}</time>."
        )
    failed = 0
    for check in reversed(checks):
        if check["result"] == "ok":
            break
        failed += 1
    warning = ""
    if failed:
        last = "The last check" if failed == 1 else f"The last {failed} checks"
        reason = escape(checks[-1]["error"] or "unknown")
        warning = f'<p class="warning">⚠ {last} failed. Latest reason: {reason}</p>'
    return f"<p>{text}</p>{warning}"


def _headline(
    trips: list[Trip],
    listed: list[Trip],
    lows: dict[int, dict[str, int]],
    checks: list[sqlite3.Row],
) -> str:
    if not lows:
        return "<p>No prices yet.</p>"
    if not listed:
        return "<p>No trips that fit config.toml were on sale at that check.</p>"
    if not trips:
        return "<p>Every trip on sale uses a calendar price you rejected.</p>"
    best = trips[0]
    ties = sum(trip.total_cents == best.total_cents for trip in trips)
    if ties == 1:
        dates = f"{_day(best.outbound.flight_date)} → {_day(best.inbound.flight_date)}"
    else:
        dates = f"{ties} date pairs at this price"
    if len(listed) > len(trips):
        dates += ", not counting rejected ones"
    tiles = [("Cheapest calendar price now", euros(best.total_cents), dates)]

    times = {check["id"]: check["checked_at"] for check in checks}
    seen = [(min(low.values()), number) for number, low in lows.items() if low]
    lowest, number = min(seen)
    tiles.append(
        ("Lowest seen so far", euros(lowest), f"First seen {_when(times[number])}")
    )
    tiles.append(("Date pairs on sale", f"{len(listed):,}", "that fit your trip"))
    return "".join(
        f'<div class="tile"><h2>{label}</h2><p class="value">{value}</p>'
        f"<p>{note}</p></div>"
        for label, value, note in tiles
    )


def _months_table(
    trips: list[Trip],
    listed: list[Trip],
    lows: dict[int, dict[str, int]],
    worked: list[sqlite3.Row],
    months: list[str],
) -> str:
    now = cheapest_by_month(trips)
    months_on_sale = {trip.month for trip in listed}
    previous = lows[worked[-2]["id"]] if len(worked) > 1 else {}
    rows = []
    for month in months:
        seen = [low[month] for low in lows.values() if month in low]
        lowest = euros(min(seen)) if seen else "–"
        trip = now.get(month)
        if trip is None:
            why = "price rejected" if month in months_on_sale else "not on sale"
            cells = f'<td class="number">{why}</td><td></td><td></td>'
        else:
            dates = (
                f"{_day(trip.outbound.flight_date)} → {_day(trip.inbound.flight_date)}"
            )
            cells = (
                f'<td class="number">{euros(trip.total_cents)}</td><td>{dates}</td>'
                f'<td class="number">{_change(trip.total_cents, previous.get(month))}</td>'
            )
        rows.append(
            f'<tr><th scope="row">{_month_name(month)}</th>{cells}'
            f'<td class="number">{lowest}</td></tr>'
        )
    return "".join(rows)


def _change(total: int, previous: int | None) -> str:
    if previous is None:
        return "new"
    if total == previous:
        return "same"
    arrow = "▼" if total < previous else "▲"
    return f"{arrow} {euros(abs(total - previous))}"


def _trip_row(trip: Trip) -> str:
    out, back = trip.outbound, trip.inbound
    out_price, back_price = (
        "unknown" if fare.price_cents is None else euros(fare.price_cents)
        for fare in (out, back)
    )
    total = "price unknown" if trip.total_cents is None else euros(trip.total_cents)
    return (
        f'<tr data-month="{trip.month}"><td>{_day(out.flight_date)}</td>'
        f'<td>{_day(back.flight_date)}</td><td class="number">{trip.nights}</td>'
        f'<td class="number">{out_price}</td>'
        f'<td class="number">{back_price}</td>'
        f'<td class="number total">{total}</td>'
        f"<td>{trip.price_source}</td></tr>"
    )


def _rejections(rejections: list[sqlite3.Row]) -> str:
    if not rejections:
        return ""
    items = []
    for row in rejections:
        booking = row["booking_price_cents"]
        note = "" if booking is None else f" (booking page: {euros(booking)})"
        until = store.rejection_expires(row).isoformat()
        items.append(
            f"<li>{LEG_NAMES[row['direction']]} on "
            f"{_day(date.fromisoformat(row['flight_date']))}, calendar price "
            f"{euros(row['price_cents'])}{note}, rejected until {_when(until)}</li>"
        )
    return (
        "<p>You rejected these calendar prices. They, and the prices you entered "
        "instead, don't count in the lows or the price history:</p>"
        f"<ul>{''.join(items)}</ul>"
    )


def _history_table(
    checks: list[sqlite3.Row], lows: dict[int, dict[str, int]], months: list[str]
) -> str:
    names = "".join(
        f'<th scope="col" class="number">{_month_name(month)}</th>' for month in months
    )
    rows = []
    for check in reversed(checks):
        if check["result"] == "ok":
            low = lows[check["id"]]
            values = [min(low.values()) if low else None, *map(low.get, months)]
            cells = "".join(
                f'<td class="number">{"–" if value is None else euros(value)}</td>'
                for value in values
            )
        else:
            cells = f'<td colspan="{len(months) + 1}">check failed</td>'
        rows.append(f'<tr><th scope="row">{_when(check["checked_at"])}</th>{cells}</tr>')
    return (
        '<thead><tr><th scope="col">Check</th>'
        f'<th scope="col" class="number">Any month</th>{names}</tr></thead>'
        f"<tbody>{''.join(rows)}</tbody>"
    )


def _chart_data(
    checks: list[sqlite3.Row], lows: dict[int, dict[str, int]], config: Config
) -> str:
    data = {
        "target": config.target_cents,
        # A failed check has no lows, which leaves a gap in the line.
        "checks": [
            {
                "time": int(datetime.fromisoformat(check["checked_at"]).timestamp()),
                "label": _when(check["checked_at"]),
                "failed": check["result"] != "ok",
                "lows": lows.get(check["id"], {}),
            }
            for check in checks
        ],
    }
    # "<" could otherwise end the script block early.
    return json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")


def _window(config: Config) -> str:
    return (
        f"Leaving JFK from {_day(config.earliest_departure)}, back by "
        f"{_day(config.latest_return)}, {config.min_nights} to {config.max_nights} "
        f"nights counted from {config.count_nights_from}"
    )


def _when(saved: str) -> str:
    return f"{datetime.fromisoformat(saved).astimezone():%b %d, %Y, %H:%M}"


def _day(day: date) -> str:
    return f"{day:%a, %b} {day.day}, {day.year}"


def _month_name(month: str) -> str:
    return f"{date.fromisoformat(month + '-01'):%B %Y}"
