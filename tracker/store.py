"""Saves every check to data/fares.db, a SQLite database in a single file.

checks: one row per check, with its time (UTC) and whether it worked.
fares:  one row per check, direction and date in your travel window. "result" is
        fare_found, sold_out, no_flight (not on the calendar) or check_failed
        (we couldn't look, so we don't know).
alerts: the news you were shown. checks.handled is 1 once a check's news was shown,
        or if it had none.
rejected_fares: calendar prices you found to be wrong. One applies from the check
        where that price first appeared until just before ended_check_id. It ends when
        the calendar shows something else (changed), when you reject the same price
        again after its reminder (expired, and a new row takes over), or when you take
        it back (unrejected). Time alone never ends it. The rows in fares are never
        changed.
"""

import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Config
from .pairs import uncounted_nights
from .source import CURRENCY, Fare, FareCalendar

if TYPE_CHECKING:
    from .alerts import Alert

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "fares.db"

OUTBOUND = "JFK-OTP"
INBOUND = "OTP-JFK"

RECHECK_AFTER = timedelta(hours=24)

SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    id         INTEGER PRIMARY KEY,
    checked_at TEXT NOT NULL,
    result     TEXT NOT NULL CHECK (result IN ('ok', 'check_failed')),
    error      TEXT,
    handled    INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS fares (
    check_id       INTEGER NOT NULL REFERENCES checks (id),
    direction      TEXT NOT NULL CHECK (direction IN ('JFK-OTP', 'OTP-JFK')),
    flight_date    TEXT NOT NULL,
    result         TEXT NOT NULL CHECK (
        result IN ('fare_found', 'sold_out', 'no_flight', 'check_failed')
    ),
    departure_time TEXT,
    price_cents    INTEGER,
    currency       TEXT,
    PRIMARY KEY (check_id, direction, flight_date),
    -- A price and currency are saved exactly when a fare was found.
    CHECK ((result = 'fare_found') = (price_cents IS NOT NULL)),
    CHECK ((result = 'fare_found') = (currency IS NOT NULL))
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alerts (
    id           INTEGER PRIMARY KEY,
    check_id     INTEGER NOT NULL REFERENCES checks (id),
    kind         TEXT NOT NULL CHECK (kind IN ('price', 'new_dates', 'failures')),
    text         TEXT NOT NULL,
    month        TEXT,
    total_cents  INTEGER,
    target_cents INTEGER
);
CREATE TABLE IF NOT EXISTS rejected_fares (
    id                  INTEGER PRIMARY KEY,
    direction           TEXT NOT NULL CHECK (direction IN ('JFK-OTP', 'OTP-JFK')),
    flight_date         TEXT NOT NULL,
    price_cents         INTEGER NOT NULL,
    booking_price_cents INTEGER,
    rejected_at         TEXT NOT NULL,
    first_check_id      INTEGER NOT NULL REFERENCES checks (id),
    ended_check_id      INTEGER REFERENCES checks (id),
    end_reason          TEXT CHECK (end_reason IN ('changed', 'expired', 'unrejected'))
);
-- A flight can have only one rejection in force at a time.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_rejection
    ON rejected_fares (direction, flight_date) WHERE ended_check_id IS NULL;
"""

# Joins a row of "fares" to the rejection that covers it, if there is one.
REJECTION_COVERS_FARE = """
    rejected.direction = fares.direction
    AND rejected.flight_date = fares.flight_date
    AND fares.check_id >= rejected.first_check_id
    AND (rejected.ended_check_id IS NULL OR fares.check_id < rejected.ended_check_id)
"""


class RejectError(Exception):
    """The price can't be rejected. There may be an earlier price you meant instead."""

    def __init__(self, message: str, earlier_price: int | None = None):
        super().__init__(message)
        self.earlier_price = earlier_price


@dataclass(frozen=True)
class PriceRun:
    """Successful checks in a row that found the same price for a flight."""

    price_cents: int | None  # None if there was no flight, or it was sold out
    rejected: bool
    first_check_id: int
    first_checked_at: str
    last_check_id: int
    next_check_id: int | None  # the check that found something else, if any


@dataclass(frozen=True)
class MonthLows:
    """The cheapest total one check found for each departure month."""

    check_id: int
    handled: bool
    lows: dict[str, int]


def open_database(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(path)
    try:
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA foreign_keys = ON")
        database.executescript(SCHEMA)
        # Bring a history saved by an earlier version up to date.
        _add_column(database, "checks", "handled", "INTEGER NOT NULL DEFAULT 1")
        _add_column(database, "rejected_fares", "end_reason", "TEXT")
    except BaseException:
        database.close()  # or a damaged file stays locked
        raise
    return database


def _add_column(
    database: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    columns = {row["name"] for row in database.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        database.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def save_check(
    database: sqlite3.Connection,
    config: Config,
    checked_at: datetime,
    calendar: FareCalendar | None,
    error: str | None = None,
) -> int:
    """Save one check and return its number. No calendar means it failed."""
    first_day = max(config.earliest_departure, checked_at.astimezone().date())
    days = [
        first_day + timedelta(days=n)
        for n in range((config.latest_return - first_day).days + 1)
    ]
    # "with database" saves everything together, or nothing if it is interrupted.
    with database:
        check_id = database.execute(
            "INSERT INTO checks (checked_at, result, error, handled)"
            " VALUES (?, ?, ?, 0)",
            (
                checked_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "check_failed" if calendar is None else "ok",
                error,
            ),
        ).lastrowid
        for direction in (OUTBOUND, INBOUND):
            if calendar is None:
                rows = [("check_failed", None, None, None)] * len(days)
            else:
                fares = (
                    calendar.outbound if direction == OUTBOUND else calendar.inbound
                )
                rows = [_result(fares.get(day)) for day in days]
            database.executemany(
                "INSERT INTO fares VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (check_id, direction, day.isoformat(), *row)
                    for day, row in zip(days, rows)
                ],
            )
        if calendar is not None:
            _end_old_rejections(database, check_id, calendar)
    return check_id


def price_runs(
    database: sqlite3.Connection, direction: str, day: date
) -> list[PriceRun]:
    """A flight's saved prices, oldest first. Rejected and counted checks are apart."""
    rows = database.execute(
        f"""
        SELECT check_id, checked_at, price_cents, EXISTS (
                   SELECT 1 FROM rejected_fares AS rejected
                   WHERE {REJECTION_COVERS_FARE}
               ) AS is_rejected
        FROM fares JOIN checks ON checks.id = fares.check_id
        WHERE checks.result = 'ok' AND direction = ? AND flight_date = ?
        ORDER BY check_id
        """,
        (direction, day.isoformat()),
    )
    groups = [
        (price, bool(is_rejected), list(group))
        for (price, is_rejected), group in groupby(
            rows, key=lambda row: (row["price_cents"], row["is_rejected"])
        )
    ]
    next_ids = [checks[0]["check_id"] for *_, checks in groups[1:]] + [None]
    return [
        PriceRun(
            price,
            rejected,
            first_check_id=checks[0]["check_id"],
            first_checked_at=checks[0]["checked_at"],
            last_check_id=checks[-1]["check_id"],
            next_check_id=next_id,
        )
        for (price, rejected, checks), next_id in zip(groups, next_ids)
    ]


def last_counted_run(
    runs: list[PriceRun], price_cents: int | None = None, below: int | None = None
) -> PriceRun | None:
    """The latest run that isn't rejected, at this price or below another one."""
    return next(
        (
            run
            for run in reversed(runs)
            if run.price_cents is not None
            and not run.rejected
            and price_cents in (None, run.price_cents)
            and (below is None or run.price_cents < below)
        ),
        None,
    )


def reject_fare(
    database: sqlite3.Connection,
    direction: str,
    day: date,
    booking_price_cents: int | None,
    rejected_at: datetime,
    was: int | None = None,
) -> PriceRun:
    """Reject the latest calendar price for a flight, or an earlier one ("was").

    The price may have been wrong for several checks, so the whole run is rejected.
    Once a reminder is due, rejecting the price again records your newer look at it.
    """
    runs = price_runs(database, direction, day)
    if was is None:
        earlier = last_counted_run(runs[:-1], below=booking_price_cents)
        earlier_price = earlier and earlier.price_cents
        if not runs or runs[-1].price_cents is None:
            raise RejectError(
                f"there's no saved {direction} price for {day}", earlier_price
            )
        run = runs[-1]
        if run.price_cents == booking_price_cents:
            raise RejectError(
                "the booking price is the same as the calendar price", earlier_price
            )
    else:
        if was == booking_price_cents:
            raise RejectError("the booking price is the same as the one to reject")
        run = last_counted_run(runs, was)
        if run is None and all(run.price_cents != was for run in runs):
            raise RejectError(f"no check found that {direction} price for {day}")
    renewed = None
    if run is None or run.rejected:
        renewed = next(
            (
                row
                for row in open_rejections(database)
                if (row["direction"], row["flight_date"]) == (direction, day.isoformat())
                and was in (None, row["price_cents"])
                and rejected_at >= recheck_due(row)
            ),
            None,
        )
        if renewed is None:
            raise RejectError(
                "that price is already rejected (to change your booking price,"
                " unreject it first)"
            )
        run = replace(runs[-1], first_check_id=runs[-1].last_check_id)

    with database:
        if renewed:
            # The new row takes over at the latest check, so they never overlap.
            database.execute(
                "UPDATE rejected_fares SET ended_check_id = ?, end_reason = 'expired'"
                " WHERE id = ?",
                (run.first_check_id, renewed["id"]),
            )
        database.execute(
            "INSERT INTO rejected_fares (direction, flight_date, price_cents,"
            " booking_price_cents, rejected_at, first_check_id, ended_check_id,"
            " end_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                direction,
                day.isoformat(),
                run.price_cents,
                booking_price_cents,
                rejected_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
                run.first_check_id,
                run.next_check_id,
                None if run.next_check_id is None else "changed",
            ),
        )
    return run


def unreject_fare(
    database: sqlite3.Connection, direction: str, day: date, was: int | None = None
) -> int:
    """Take back a rejection, as if it never happened. Returns the price.

    That is the one in force now, or the latest one for an earlier price ("was").
    """
    which = "ended_check_id IS NULL"
    if was is not None:
        which = "price_cents = :was AND ended_check_id IS NOT first_check_id"
    with database:
        row = database.execute(
            f"""
            UPDATE rejected_fares
            SET ended_check_id = first_check_id, end_reason = 'unrejected'
            WHERE id = (
                SELECT id FROM rejected_fares
                WHERE direction = :direction AND flight_date = :day AND {which}
                ORDER BY first_check_id DESC LIMIT 1
            )
            RETURNING price_cents
            """,
            {"direction": direction, "day": day.isoformat(), "was": was},
        ).fetchone()
    if row is None:
        when = "right now" if was is None else "at that price"
        raise RejectError(f"no {direction} price for {day} is rejected {when}")
    return row["price_cents"]


def recheck_due(rejection: sqlite3.Row) -> datetime:
    return datetime.fromisoformat(rejection["rejected_at"]) + RECHECK_AFTER


def rejections_to_recheck(
    database: sqlite3.Connection, check_id: int
) -> list[sqlite3.Row]:
    """Rejections in force for a day that you haven't been reminded about yet.

    They come up until a check that worked is handled, so a notification that
    couldn't be shown is tried again.
    """
    due = []
    for row in open_rejections(database):
        # Times are saved in UTC in one format, so they sort as text.
        since = recheck_due(row).isoformat(timespec="seconds")
        first_to_remind = database.execute(
            """
            SELECT EXISTS (SELECT 1 FROM checks WHERE id = :id AND checked_at >= :since)
               AND NOT EXISTS (
                   SELECT 1 FROM checks
                   WHERE result = 'ok' AND handled = 1
                     AND id < :id AND checked_at >= :since
               )
            """,
            {"id": check_id, "since": since},
        ).fetchone()[0]
        if first_to_remind:
            due.append(row)
    return due


def open_rejections(database: sqlite3.Connection) -> list[sqlite3.Row]:
    """The rejections still in force."""
    return database.execute(
        "SELECT * FROM rejected_fares WHERE ended_check_id IS NULL"
        " ORDER BY flight_date, direction"
    ).fetchall()


def without_rejected(
    calendar: FareCalendar, rejections: list[sqlite3.Row]
) -> FareCalendar:
    """The calendar minus prices you rejected, for lows and alerts.

    Call it after save_check, which ends rejections that no longer apply.
    """
    rejected = {(row["direction"], row["flight_date"]) for row in rejections}
    outbound, inbound = (
        {
            day: fare
            for day, fare in fares.items()
            if (direction, day.isoformat()) not in rejected
        }
        for direction, fares in (
            (OUTBOUND, calendar.outbound),
            (INBOUND, calendar.inbound),
        )
    )
    return FareCalendar(outbound, inbound)


def with_booking_prices(
    calendar: FareCalendar, rejections: list[sqlite3.Row]
) -> FareCalendar:
    """The calendar with rejected prices replaced by yours. Only for lists of trips.

    Lows and alerts need without_rejected, so that they never use these prices.
    """
    listed = FareCalendar(dict(calendar.outbound), dict(calendar.inbound))
    for row in rejections:
        leg = listed.outbound if row["direction"] == OUTBOUND else listed.inbound
        day = date.fromisoformat(row["flight_date"])
        if day in leg:
            leg[day] = replace(
                leg[day],
                price_cents=row["booking_price_cents"],
                rejected_on=datetime.fromisoformat(row["rejected_at"])
                .astimezone()
                .date(),
            )
    return listed


def why_rejection_ends(rejection: sqlite3.Row, price_cents: int | None) -> str | None:
    """Whether a check that found this price ends a rejection, and why."""
    return "changed" if price_cents != rejection["price_cents"] else None


def _end_old_rejections(
    database: sqlite3.Connection,
    check_id: int,
    calendar: FareCalendar,
) -> None:
    for row in open_rejections(database):
        fares = calendar.outbound if row["direction"] == OUTBOUND else calendar.inbound
        fare = fares.get(date.fromisoformat(row["flight_date"]))
        reason = why_rejection_ends(row, fare and fare.price_cents)
        if reason:
            database.execute(
                "UPDATE rejected_fares SET ended_check_id = ?, end_reason = ?"
                " WHERE id = ?",
                (check_id, reason, row["id"]),
            )


def mark_handled(
    database: sqlite3.Connection, check_id: int, alerts: "list[Alert]"
) -> None:
    """Record that a check's news was shown, or that it had none."""
    with database:
        database.executemany(
            "INSERT INTO alerts (check_id, kind, text, month, total_cents, target_cents)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (check_id, a.kind, a.text, a.month, a.total_cents, a.target_cents)
                for a in alerts
            ],
        )
        database.execute("UPDATE checks SET handled = 1 WHERE id = ?", (check_id,))


def month_lows(
    database: sqlite3.Connection, config: Config, before_check: int
) -> list[MonthLows]:
    """Monthly lows in each earlier check that worked, for trips that fit config."""
    checks = {
        row["id"]: MonthLows(row["id"], bool(row["handled"]), {})
        for row in database.execute(
            "SELECT id, handled FROM checks WHERE result = 'ok' AND id < ? ORDER BY id",
            (before_check,),
        )
    }
    uncounted = uncounted_nights(config.count_nights_from)
    rows = database.execute(
        f"""
        WITH trusted AS (
            SELECT * FROM fares
            WHERE result = 'fare_found' AND NOT EXISTS (
                SELECT 1 FROM rejected_fares AS rejected WHERE {REJECTION_COVERS_FARE}
            )
        )
        SELECT out.check_id, substr(out.flight_date, 1, 7) AS month,
               MIN(out.price_cents + back.price_cents) AS low
        FROM trusted AS out JOIN trusted AS back
          ON back.check_id = out.check_id
         AND back.direction = 'OTP-JFK'
         AND back.flight_date BETWEEN date(out.flight_date, :shortest)
                                  AND date(out.flight_date, :longest)
        WHERE out.direction = 'JFK-OTP'
          AND out.check_id < :before_check
          AND out.flight_date >= :earliest AND back.flight_date <= :latest
        GROUP BY out.check_id, month
        """,
        {
            "shortest": f"+{config.min_nights + uncounted} days",
            "longest": f"+{config.max_nights + uncounted} days",
            "before_check": before_check,
            "earliest": config.earliest_departure.isoformat(),
            "latest": config.latest_return.isoformat(),
        },
    )
    for row in rows:
        checks[row["check_id"]].lows[row["month"]] = row["low"]
    return list(checks.values())


def target_alerts(
    database: sqlite3.Connection, month: str, target_cents: int
) -> list[sqlite3.Row]:
    """Times you were told a month was below this target, newest first."""
    return database.execute(
        "SELECT check_id, total_cents FROM alerts"
        " WHERE month = ? AND target_cents = ? ORDER BY id DESC",
        (month, target_cents),
    ).fetchall()


def last_prices(
    database: sqlite3.Connection, before_check: int
) -> dict[tuple[str, str], int]:
    """Each flight's latest price in earlier handled checks, minus rejected ones."""
    # With MAX, SQLite takes the other columns from the row that has the maximum.
    rows = database.execute(
        f"""
        SELECT direction, flight_date, price_cents, MAX(check_id)
        FROM fares JOIN checks ON checks.id = fares.check_id
        WHERE checks.result = 'ok' AND handled = 1 AND checks.id < ?
          AND fares.result = 'fare_found' AND NOT EXISTS (
              SELECT 1 FROM rejected_fares AS rejected WHERE {REJECTION_COVERS_FARE}
          )
        GROUP BY direction, flight_date
        """,
        (before_check,),
    )
    return {(row["direction"], row["flight_date"]): row["price_cents"] for row in rows}


def dates_never_on_sale(
    database: sqlite3.Connection, before_check: int
) -> set[tuple[str, str]]:
    """(direction, date) pairs that earlier checks looked for but never found."""
    rows = database.execute(
        """
        SELECT direction, flight_date
        FROM fares JOIN checks ON checks.id = fares.check_id
        WHERE checks.result = 'ok' AND handled = 1 AND checks.id < ?
        GROUP BY direction, flight_date
        HAVING SUM(fares.result = 'fare_found') = 0
        """,
        (before_check,),
    )
    return {(row["direction"], row["flight_date"]) for row in rows}


def flights_still_listed(
    database: sqlite3.Connection, check_id: int
) -> list[tuple[date, bool]]:
    """Each flight that the last handled check listed, and if this check has it too.

    Sold-out flights are listed. Dates that have passed since are left out, because
    a check only saves dates from its own day on.
    """
    rows = database.execute(
        """
        SELECT flight_date, now.result != 'no_flight' AS is_listed
        FROM fares AS before JOIN fares AS now USING (direction, flight_date)
        WHERE now.check_id = :id AND before.result IN ('fare_found', 'sold_out')
          AND before.check_id = (
              SELECT MAX(id) FROM checks
              WHERE result = 'ok' AND handled = 1 AND id < :id
          )
        """,
        {"id": check_id},
    )
    return [
        (date.fromisoformat(row["flight_date"]), bool(row["is_listed"])) for row in rows
    ]


def failures_in_a_row(database: sqlite3.Connection) -> tuple[int, bool]:
    """Failed checks since the last one that worked, and if you've been told."""
    row = database.execute(
        """
        WITH last_ok AS (
            SELECT COALESCE(MAX(id), 0) AS id FROM checks WHERE result = 'ok'
        )
        SELECT (SELECT COUNT(*) FROM checks WHERE id > last_ok.id) AS failures,
               EXISTS (SELECT 1 FROM alerts WHERE kind = 'failures'
                       AND check_id > last_ok.id) AS told
        FROM last_ok
        """
    ).fetchone()
    return row["failures"], bool(row["told"])


def recent_checks(database: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """The latest checks, newest first, with how many dates had each result."""
    return database.execute(
        """
        SELECT checks.id, checked_at, checks.result, error,
               COALESCE(SUM(fares.result = 'fare_found'), 0)   AS fare_found,
               COALESCE(SUM(fares.result = 'sold_out'), 0)     AS sold_out,
               COALESCE(SUM(fares.result = 'no_flight'), 0)    AS no_flight,
               COALESCE(SUM(fares.result = 'check_failed'), 0) AS check_failed
        FROM checks LEFT JOIN fares ON fares.check_id = checks.id
        GROUP BY checks.id ORDER BY checks.id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()


def all_checks(database: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every check, oldest first."""
    return database.execute(
        "SELECT id, checked_at, result, error FROM checks ORDER BY id"
    ).fetchall()


def saved_calendar(database: sqlite3.Connection, check_id: int) -> FareCalendar:
    """The prices one check found."""
    calendar = FareCalendar({}, {})
    for row in database.execute(
        "SELECT direction, flight_date, departure_time, price_cents FROM fares"
        " WHERE check_id = ? AND result = 'fare_found'",
        (check_id,),
    ):
        day = date.fromisoformat(row["flight_date"])
        leg = calendar.outbound if row["direction"] == OUTBOUND else calendar.inbound
        leg[day] = Fare(day, row["departure_time"], row["price_cents"])
    return calendar


def date_history(
    database: sqlite3.Connection, day: date, limit: int
) -> list[sqlite3.Row]:
    """What the latest checks found for one flight date, newest first."""
    return database.execute(
        f"""
        SELECT checks.id, checked_at, fares.direction, fares.result,
               fares.price_cents, currency, rejected.id AS rejection_id,
               rejected.booking_price_cents
        FROM fares JOIN checks ON checks.id = fares.check_id
        LEFT JOIN rejected_fares AS rejected ON {REJECTION_COVERS_FARE}
        WHERE fares.flight_date = ?
        ORDER BY checks.id DESC, fares.direction LIMIT ?
        """,
        (day.isoformat(), limit * 2),
    ).fetchall()


def _result(fare: Fare | None) -> tuple[str, str | None, int | None, str | None]:
    if fare is None:
        return ("no_flight", None, None, None)
    if fare.sold_out:
        return ("sold_out", fare.departure_time, None, None)
    return ("fare_found", fare.departure_time, fare.price_cents, CURRENCY)
