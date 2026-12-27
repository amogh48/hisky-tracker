"""Made-up checks for trying out notifications.

They go through the real alert rules, but in a temporary database held in
memory, so your saved history is never touched.
"""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from .alerts import Alert, find_alerts, find_failure_alert
from .config import Config
from .pairs import find_trips
from .source import Fare, FareCalendar
from .store import mark_handled, open_database, save_check

SCENARIOS = {
    "low": "July gets cheaper, while April stays the cheapest month",
    "target": "April is below a target you just set",
    "dates": "HiSky adds November flights",
    "failures": "three checks in a row fail",
    "several": "all kinds of fare news in one check",
}


def run_scenario(name: str) -> list[Alert]:
    now = datetime.now(timezone.utc)
    year = now.year + 1
    config = Config(date(year, 3, 1), date(year, 12, 31), 4, 7, "arrival")
    # Leave on the 5th and return on the 12th: {month: (outbound, return)} in cents.
    prices = {4: (30000, 30000), 7: (40000, 40000), 9: (35000, 35000)}

    with closing(open_database(Path(":memory:"))) as database:
        _check(database, config, now, _calendar(year, prices))
        if name == "failures":
            for _ in range(config.failed_checks_before_alert):
                save_check(database, config, now, None, "made-up failure")
            return find_failure_alert(database, config, "made-up failure")

        if name in ("low", "several"):
            prices[7] = (37000, 39000)
        if name in ("target", "several"):
            config = replace(config, target_cents=65000)
        if name in ("dates", "several"):
            prices[11] = (33000, 34000)
        if name == "several":
            prices[9] = (33000, 34000)
        return _check(database, config, now, _calendar(year, prices))


def _check(database, config, now, calendar) -> list[Alert]:
    check_id = save_check(database, config, now, calendar)
    trips = find_trips(calendar, config, now.date())
    alerts = find_alerts(database, config, check_id, calendar, trips)
    mark_handled(database, check_id, alerts)
    return alerts


def _calendar(year: int, prices: dict[int, tuple[int, int]]) -> FareCalendar:
    outbound, inbound = {}, {}
    for month, (out_cents, back_cents) in prices.items():
        leave, come_back = date(year, month, 5), date(year, month, 12)
        outbound[leave] = Fare(leave, "13:50", out_cents)
        inbound[come_back] = Fare(come_back, "09:30", back_cents)
    return FareCalendar(outbound, inbound)
