"""Reads config.toml and checks that the settings make sense."""

import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.toml"

TRIP_SETTINGS = {
    "earliest_departure",
    "latest_return",
    "min_nights",
    "max_nights",
    "count_nights_from",
}
ALERT_SETTINGS = {"target_price", "failed_checks_before_alert"}


class ConfigError(Exception):
    """config.toml is missing or has a setting that can't be used."""


@dataclass(frozen=True)
class Config:
    earliest_departure: date
    latest_return: date
    min_nights: int
    max_nights: int
    count_nights_from: str
    target_cents: int | None = None
    failed_checks_before_alert: int = 3


def load_config(path: Path = CONFIG_PATH) -> Config:
    try:
        # utf-8-sig also accepts files saved by older Windows editors.
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ConfigError(f"Can't find {path}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"Can't read {path.name}: {error}") from None

    trip = data.get("trip")
    if not isinstance(trip, dict):
        raise ConfigError("config.toml needs a [trip] section")

    alerts = data.get("alerts", {})
    if not isinstance(alerts, dict):
        raise ConfigError("alerts must be a section, written [alerts]")
    # Catch typing mistakes, which would otherwise be ignored without a word.
    for section, known in (
        (trip, TRIP_SETTINGS),
        (alerts, ALERT_SETTINGS),
        (data, {"trip", "alerts"}),
    ):
        for name in section.keys() - known:
            raise ConfigError(f"{name} isn't a setting in this section. Check the spelling")

    config = Config(
        earliest_departure=_date(trip, "earliest_departure"),
        latest_return=_date(trip, "latest_return"),
        min_nights=_whole_number(trip, "min_nights"),
        max_nights=_whole_number(trip, "max_nights"),
        count_nights_from=trip.get("count_nights_from", "arrival"),
        target_cents=_target(alerts),
        failed_checks_before_alert=_whole_number(
            alerts, "failed_checks_before_alert", 3
        ),
    )
    if config.earliest_departure >= config.latest_return:
        raise ConfigError("earliest_departure must be before latest_return")
    if config.min_nights > config.max_nights:
        raise ConfigError("min_nights can't be larger than max_nights")
    if config.count_nights_from not in ("arrival", "departure"):
        raise ConfigError('count_nights_from must be "arrival" or "departure"')
    return config


def _date(trip: dict, name: str) -> date:
    value = trip.get(name)
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ConfigError(f"{name} must be a date like 2027-03-29, without quotes")
    return value


def _target(alerts: dict) -> int | None:
    value = alerts.get("target_price")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
        0 < value < 100_000
    ):
        raise ConfigError("target_price must be a price in euros, like 550 or 549.99")
    return round(value * 100)


def _whole_number(section: dict, name: str, default: int | None = None) -> int:
    value = section.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ConfigError(f"{name} must be a whole number, 1 or more")
    return value
