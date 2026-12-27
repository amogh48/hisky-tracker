"""Keeps the saved fares in CSV files too, and rebuilds the database from them.

There is one file per month, by the UTC time of the check. The files hold every row
that a successful check saved, including no_flight, because the alert for new dates
depends on those. Rejected prices are in rejections.csv. Failed checks and sent
alerts aren't saved here.
"""

import csv
import io
import os
import sqlite3
from bisect import bisect_left
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from . import store

FOLDER = Path(__file__).resolve().parent.parent / "history"
# A check is identified by its time, because its number can change in a rebuild.
COLUMNS = [
    "checked_at",
    "direction",
    "flight_date",
    "result",
    "departure_time",
    "price_cents",
    "currency",
]
HEADER = ",".join(COLUMNS)
REJECTION_COLUMNS = [
    "rejected_at",
    "direction",
    "flight_date",
    "price_cents",
    "booking_price_cents",
    "first_checked_at",
    "ended_checked_at",
    "end_reason",
]


class HistoryError(Exception):
    """The CSV files can't be used."""


def export_checks(database: sqlite3.Connection) -> int:
    """Append every successful check the CSV files don't have yet.

    That is normally just the latest one. If an earlier export failed, for example
    because the file was open in Excel, this catches up. Returns how many it added.
    """
    months: dict[str, list[sqlite3.Row]] = {}
    for check in store.all_checks(database):
        if check["result"] == "ok":
            months.setdefault(check["checked_at"][:7], []).append(check)

    added = 0
    for month, checks in months.items():
        path = FOLDER / f"fares-{month}.csv"
        text = path.read_text(encoding="utf-8") if path.exists() else f"{HEADER}\n"
        header, *lines = text.splitlines()
        if header != HEADER:
            raise HistoryError(f"{path.name} doesn't start with the expected columns")
        saved = {line.split(",", 1)[0] for line in lines}
        missing = [check for check in checks if check["checked_at"] not in saved]
        if missing:
            rows = io.StringIO()
            writer = csv.writer(rows, lineterminator="\n")
            for check in missing:
                writer.writerows(_rows(database, check))
            _replace(path, text.rstrip("\n") + "\n" + rows.getvalue())
            added += len(missing)
    return added


def export_rejections(database: sqlite3.Connection) -> None:
    """Bring rejections.csv up to date.

    Rejections that this database doesn't have stay in the file. Otherwise starting
    with an empty database would wipe them before you could rebuild.
    """
    path = FOLDER / "rejections.csv"
    before = [row for _, row in _read_rows(path, REJECTION_COLUMNS)]
    merged = {tuple(row[:3]): row for row in before}
    for row in database.execute(
        """
        SELECT rejected_at, direction, flight_date, price_cents, booking_price_cents,
               first_check.checked_at, ended_check.checked_at, end_reason
        FROM rejected_fares
        JOIN checks AS first_check ON first_check.id = first_check_id
        LEFT JOIN checks AS ended_check ON ended_check.id = ended_check_id
        ORDER BY rejected_fares.id
        """
    ):
        merged[tuple(row[:3])] = ["" if value is None else str(value) for value in row]
    after = sorted(merged.values())
    if after != sorted(before):
        text = io.StringIO()
        csv.writer(text, lineterminator="\n").writerows([REJECTION_COLUMNS, *after])
        _replace(path, text.getvalue())


def rebuild_database(now: datetime) -> tuple[int, Path | None]:
    """Make a new fares.db from the CSV files. The old one is renamed, not deleted.

    Returns the number of checks, and where the old database went.
    """
    checks = _read_checks()
    rejections = _read_rejections()
    path = store.DB_PATH
    unfinished = path.with_name("fares.rebuilding.db")
    unfinished.unlink(missing_ok=True)
    try:
        with closing(store.open_database(unfinished)) as database, database:
            for number, (checked_at, rows) in enumerate(sorted(checks.items()), 1):
                # Handled, so that old news isn't announced again.
                database.execute(
                    "INSERT INTO checks (id, checked_at, result, handled)"
                    " VALUES (?, ?, 'ok', 1)",
                    (number, checked_at),
                )
                for place, row in rows:
                    try:
                        database.execute(
                            "INSERT INTO fares VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (number, *row),
                        )
                    except sqlite3.IntegrityError as error:
                        raise HistoryError(f"{place}: {error}") from None
            _restore_rejections(database, sorted(checks), rejections)
        old = path.with_name(f"fares-before-rebuild-{now.astimezone():%Y%m%d-%H%M%S}.db")
        moved = _move_database(path, old)
        try:
            os.rename(unfinished, path)
        except BaseException:
            if moved:
                _move_database(old, path)
            raise
    finally:
        unfinished.unlink(missing_ok=True)
    return len(checks), old if moved else None


def _rows(database: sqlite3.Connection, check: sqlite3.Row) -> list[tuple]:
    return [
        (check["checked_at"], *row)
        for row in database.execute(
            "SELECT direction, flight_date, result, departure_time, price_cents,"
            " currency FROM fares WHERE check_id = ? ORDER BY direction, flight_date",
            (check["id"],),
        )
    ]


def _replace(path: Path, text: str) -> None:
    """Swap in the longer file in one go, so a crash can't leave half a check."""
    path.parent.mkdir(parents=True, exist_ok=True)
    unfinished = path.with_suffix(".tmp")
    try:
        unfinished.write_text(text, encoding="utf-8", newline="\n")
        os.replace(unfinished, path)
    finally:
        unfinished.unlink(missing_ok=True)


def _read_checks() -> dict[str, list[tuple[str, tuple]]]:
    """Every check in the CSV files: its time, then its rows and where they were."""
    paths = sorted(FOLDER.glob("fares-*.csv"))
    if not paths:
        raise HistoryError(f"there are no fares-YYYY-MM.csv files in {FOLDER}")
    checks: dict[str, list[tuple[str, tuple]]] = {}
    for path in paths:
        for place, row in _read_rows(path, COLUMNS):
            checked_at, direction, day, result, departs, cents, currency = row
            try:
                _check_time(checked_at)
                _check_date(day)
                price = int(cents) if cents else None
            except (TypeError, ValueError) as error:
                raise HistoryError(f"{place}: {error}") from None
            fare = (direction, day, result, departs or None, price, currency or None)
            checks.setdefault(checked_at, []).append((place, fare))
    if not checks:
        raise HistoryError("the CSV files have no checks in them")
    return checks


def _read_rejections() -> list[tuple[str, tuple]]:
    """Every rejection, by the first check it covers, and where it was in the file."""
    rejections = []
    for place, row in _read_rows(FOLDER / "rejections.csv", REJECTION_COLUMNS):
        rejected_at, direction, day, cents, booking, first, ended, reason = row
        try:
            for time in filter(None, (rejected_at, first, ended)):
                _check_time(time)
            _check_date(day)
            price, booking_price = int(cents), int(booking) if booking else None
            if price <= 0 or (booking_price is not None and booking_price <= 0):
                raise ValueError("a price must be more than 0")
            if not (rejected_at and first):
                raise ValueError("a time is missing")
        except (TypeError, ValueError) as error:
            raise HistoryError(f"{place}: {error}") from None
        rejections.append(
            (
                place,
                (
                    rejected_at,
                    direction,
                    day,
                    price,
                    booking_price,
                    first,
                    ended or None,
                    reason or None,
                ),
            )
        )
    # Not by when you rejected them: that can be long after the price disappeared.
    return sorted(rejections, key=lambda item: (item[1][5], item[1][0]))


def _restore_rejections(
    database: sqlite3.Connection, times: list[str], rejections: list[tuple[str, tuple]]
) -> None:
    def number_at(time: str | None) -> int | None:
        """The check at this time, or the next one if it isn't in the CSV files."""
        position = len(times) if time is None else bisect_left(times, time)
        return position + 1 if position < len(times) else None

    for place, row in rejections:
        rejected_at, direction, day, price, booking_price, first, ended, reason = row
        first_id, ended_id = number_at(first), number_at(ended)
        if first_id is None:
            continue  # none of the restored checks have this price
        try:
            # Two rejections must never cover the same check.
            database.execute(
                "UPDATE rejected_fares SET ended_check_id = ?"
                " WHERE direction = ? AND flight_date = ?"
                " AND (ended_check_id IS NULL OR ended_check_id > ?)",
                (first_id, direction, day, first_id),
            )
            number = database.execute(
                "INSERT INTO rejected_fares (direction, flight_date, price_cents,"
                " booking_price_cents, rejected_at, first_check_id, ended_check_id,"
                " end_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    direction,
                    day,
                    price,
                    booking_price,
                    rejected_at,
                    first_id,
                    ended_id,
                    reason if ended_id else None,
                ),
            ).lastrowid
        except sqlite3.IntegrityError as error:
            raise HistoryError(f"{place}: {error}") from None
        if ended_id is None:
            _end_if_outdated(database, number)


def _end_if_outdated(database: sqlite3.Connection, number: int) -> None:
    """End a rejection where a later check should have, if the file missed that."""
    rejection = database.execute(
        "SELECT * FROM rejected_fares WHERE id = ?", (number,)
    ).fetchone()
    for check in database.execute(
        "SELECT id, checked_at, price_cents FROM checks LEFT JOIN fares"
        " ON check_id = id AND direction = ? AND flight_date = ?"
        " WHERE id >= ? ORDER BY id",
        (
            rejection["direction"],
            rejection["flight_date"],
            rejection["first_check_id"],
        ),
    ).fetchall():
        checked_at = datetime.fromisoformat(check["checked_at"])
        reason = store.why_rejection_ends(rejection, check["price_cents"], checked_at)
        if reason:
            database.execute(
                "UPDATE rejected_fares SET ended_check_id = ?, end_reason = ?"
                " WHERE id = ?",
                (check["id"], reason, number),
            )
            return


def _read_rows(path: Path, columns: list[str]) -> list[tuple[str, list[str]]]:
    """A file's rows, each with its place for error messages. Empty if it's missing."""
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8", newline="") as file:
        reader = csv.reader(file)
        if next(reader, None) != columns:
            raise HistoryError(f"{path.name} doesn't start with the expected columns")
        for row in reader:
            place = f"{path.name} line {reader.line_num}"
            if len(row) != len(columns):
                raise HistoryError(f"{place}: {len(row)} columns, not {len(columns)}")
            rows.append((place, row))
    return rows


def _check_time(text: str) -> None:
    if datetime.fromisoformat(text).utcoffset() != timedelta(0):
        raise ValueError("the time isn't in UTC")


def _check_date(text: str) -> None:
    if date.fromisoformat(text).isoformat() != text:
        raise ValueError("the date isn't written as YYYY-MM-DD")


def _move_database(path: Path, new_path: Path) -> bool:
    """Rename a database. Returns False if there isn't one."""
    if not path.exists():
        return False
    os.rename(path, new_path)
    # SQLite leaves this file after a crash. It belongs to the database it was next to,
    # and would damage a new one.
    journal = path.with_name(f"{path.name}-journal")
    if journal.exists():
        os.rename(journal, new_path.with_name(f"{new_path.name}-journal"))
    return True
