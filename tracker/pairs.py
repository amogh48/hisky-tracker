"""Combines outbound and return flights into trips that fit config.toml."""

from dataclasses import dataclass
from datetime import date

from .config import Config
from .source import Fare, FareCalendar

# The JFK-Bucharest flight leaves in the afternoon and lands the next morning.
OUTBOUND_ARRIVES_DAYS_LATER = 1


@dataclass(frozen=True)
class Trip:
    outbound: Fare
    inbound: Fare
    nights: int

    @property
    def total_cents(self) -> int:
        return self.outbound.price_cents + self.inbound.price_cents

    @property
    def month(self) -> str:
        """The month you leave JFK, like 2027-07."""
        return f"{self.outbound.flight_date:%Y-%m}"


def uncounted_nights(count_from: str) -> int:
    """Nights between the two flight dates that don't count towards your stay."""
    return OUTBOUND_ARRIVES_DAYS_LATER if count_from == "arrival" else 0


def count_nights(outbound: date, inbound: date, count_from: str) -> int:
    return (inbound - outbound).days - uncounted_nights(count_from)


def find_trips(calendar: FareCalendar, config: Config, today: date) -> list[Trip]:
    """Every trip on sale that fits the config, cheapest first."""
    first_day = max(config.earliest_departure, today)
    trips = []
    for out_day, out_fare in calendar.outbound.items():
        if out_day < first_day or out_fare.sold_out:
            continue
        for back_day, back_fare in calendar.inbound.items():
            if back_day > config.latest_return or back_fare.sold_out:
                continue
            nights = count_nights(out_day, back_day, config.count_nights_from)
            if config.min_nights <= nights <= config.max_nights:
                trips.append(Trip(out_fare, back_fare, nights))
    return sorted(
        trips,
        key=lambda t: (t.total_cents, t.outbound.flight_date, t.inbound.flight_date),
    )


def cheapest_by_month(trips: list[Trip]) -> dict[str, Trip]:
    """The cheapest trip for each month you could leave JFK, in month order."""
    cheapest: dict[str, Trip] = {}
    for trip in trips:
        best = cheapest.get(trip.month)
        if best is None or trip.total_cents < best.total_cents:
            cheapest[trip.month] = trip
    return dict(sorted(cheapest.items()))
