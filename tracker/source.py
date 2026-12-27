"""Downloads HiSky's homepage and reads the fare calendar stored inside it.

The page holds one price list per direction, such as:
    var prices_JFKOTP=JSON.parse( JSON.stringify([{"date":"29.03.2027", ...}]));

Anything unexpected raises CheckFailed, so a changed or broken page is never
mistaken for "no flights".
"""

import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import requests

URL = "https://hisky.aero/en"
USER_AGENT = "fare-tracker-personal/0.1"
CURRENCY = "EUR"  # the calendar only comes in euros
TIMEOUT_SECONDS = 60
RETRY_WAITS_SECONDS = (15, 60)

PRICE_PATTERN = re.compile(r"(\d+|\d{1,3}(,\d{3})+)(\.\d{1,2})?")
EURO_LABEL_PATTERN = re.compile(r"'€'\s*\+\s*price")


class CheckFailed(Exception):
    """The fares couldn't be read, so we don't know what is on sale."""


@dataclass(frozen=True)
class Fare:
    flight_date: date
    departure_time: str
    price_cents: int | None  # None means sold out, or unknown if it was rejected
    # Set when you rejected the calendar price. The price is then the one you entered.
    rejected_on: date | None = None

    @property
    def sold_out(self) -> bool:
        return self.price_cents is None and self.rejected_on is None


@dataclass(frozen=True)
class FareCalendar:
    outbound: dict[date, Fare]  # JFK to Bucharest
    inbound: dict[date, Fare]  # Bucharest to JFK


def get_calendar() -> FareCalendar:
    return parse_calendar(download_page())


def download_page() -> str:
    """Get the homepage. Retries network and server errors, never a refusal."""
    for wait in (*RETRY_WAITS_SECONDS, None):
        try:
            # Redirects are off so the tracker can't be sent to another site.
            response = requests.get(
                URL,
                headers={"User-Agent": USER_AGENT},
                timeout=TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            problem = f"couldn't reach hisky.aero ({type(error).__name__})"
        else:
            if response.status_code == 200:
                return response.content.decode("utf-8", errors="replace")
            problem = f"hisky.aero answered with HTTP {response.status_code}"
            if response.status_code < 500:
                raise CheckFailed(problem)
        if wait is not None:
            print(f"{problem}; trying again in {wait} seconds", file=sys.stderr)
            time.sleep(wait)
    raise CheckFailed(f"{problem}, after {len(RETRY_WAITS_SECONDS) + 1} tries")


def parse_calendar(page: str) -> FareCalendar:
    if not EURO_LABEL_PATTERN.search(page):
        raise CheckFailed("the page no longer labels its calendar prices in euros")
    return FareCalendar(
        outbound=_read_direction(page, "JFK", "OTP"),
        inbound=_read_direction(page, "OTP", "JFK"),
    )


def _read_direction(page: str, origin: str, destination: str) -> dict[date, Fare]:
    name = f"prices_{origin}{destination}"
    starts = list(
        re.finditer(rf"\b{name}\s*=\s*JSON\.parse\(\s*JSON\.stringify\(\s*", page)
    )
    if len(starts) != 1:
        raise CheckFailed(f"expected one {name} list on the page, found {len(starts)}")

    text = page[starts[0].end():]
    try:
        rows, _ = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError as error:
        raise CheckFailed(f"{name} isn't readable: {error}") from None
    if not isinstance(rows, list) or not rows:
        raise CheckFailed(f"{name} is empty")

    # Count the dates in the raw text separately, to prove none were skipped.
    block = re.split(r"\bvar\s|</script", text, maxsplit=1)[0]
    raw_count = len(re.findall(r'"date"\s*:', block))
    if raw_count != len(rows):
        raise CheckFailed(f"{name} has {raw_count} dates but {len(rows)} were read")

    fares: dict[date, Fare] = {}
    for row in rows:
        fare = _read_row(row, name, origin, destination)
        if fare.flight_date in fares:
            raise CheckFailed(f"{name} lists {fare.flight_date} twice")
        fares[fare.flight_date] = fare
    return fares


def _read_row(row: object, name: str, origin: str, destination: str) -> Fare:
    try:
        route = (row["tour"], row["retour"])
        flight_date = datetime.strptime(row["date"], "%d.%m.%Y").date()
        price_text = row["price"]
        departure_time = row["departure"]
        if not PRICE_PATTERN.fullmatch(price_text):
            raise ValueError("price")
    except (KeyError, TypeError, ValueError):
        raise CheckFailed(f"{name} has a row that isn't readable: {row}") from None
    if route != (origin, destination):
        raise CheckFailed(f"{name} has a row for another route: {row}")

    price = Decimal(price_text.replace(",", ""))
    # HiSky's own calendar shows "Sold" when the price is 0 or 1.
    price_cents = None if price in (0, 1) else int(price * 100)
    return Fare(flight_date, departure_time, price_cents)
