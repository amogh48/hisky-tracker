"""Keeps the saved fares in CSV files too, and rebuilds the database from them.

There is one file per month, by the UTC time of the check. The files hold every row
that a successful check saved, including no_flight, because the alert for new dates
depends on those. They don't hold failed checks, sent alerts or rejected prices.
"""

import csv
import io
import os
import sqlite3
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


def rebuild_database(now: datetime) -> tuple[int, Path | None]:
    """Make a new fares.db from the CSV files. The old one is renamed, not deleted.

    Returns the number of checks, and where the old database went.
    """
    checks = _read_checks()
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
        with path.open(encoding="utf-8", newline="") as file:
            reader = csv.reader(file)
            if next(reader, None) != COLUMNS:
                raise HistoryError(
                    f"{path.name} doesn't start with the expected columns"
                )
            for row in reader:
                place = f"{path.name} line {reader.line_num}"
                try:
                    checked_at, direction, day, result, departs, cents, currency = row
                    if datetime.fromisoformat(checked_at).utcoffset() != timedelta(0):
                        raise ValueError("the time isn't in UTC")
                    if date.fromisoformat(day).isoformat() != day:
                        raise ValueError("the date isn't written as YYYY-MM-DD")
                    price = int(cents) if cents else None
                except (TypeError, ValueError) as error:
                    raise HistoryError(f"{place}: {error}") from None
                fare = (direction, day, result, departs or None, price, currency or None)
                checks.setdefault(checked_at, []).append((place, fare))
    if not checks:
        raise HistoryError("the CSV files have no checks in them")
    return checks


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
