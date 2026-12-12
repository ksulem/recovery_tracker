"""The food-diary snapshots: which file to take and how to read it.

The diary itself is kept elsewhere. Every morning a pair of CSV files appears
in a Google Drive folder; ``days_YYYY-MM-DD.csv`` holds one row per finished
day, up to the date in its name. Each file is a full snapshot, so only the
newest one is read — files of different dates are never combined (that would
duplicate days). The per-product journal next to it is not read at all.

Format: UTF-8, comma-separated, a header row, dates ``YYYY-MM-DD``, a point as
the decimal separator. An empty cell means "no data", never zero. Columns are
found by name; a file that doesn't look like this raises ``UnsupportedSnapshot``
rather than producing half-right numbers.

Steps, distance and active kilocalories in the file come from the same Health
Connect export the bot already reads directly, so they are not taken here.
"""

import csv
import io
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

DAYS_FILE = re.compile(r"days_(\d{4}-\d{2}-\d{2})\.csv")
REQUIRED = ("date", "kcal_total")
NUMBERS = ("kcal_total", "protein_g", "fat_g", "carbs_g")
MEALS = {
    "kcal_breakfast": "breakfast",
    "kcal_lunch": "lunch",
    "kcal_snacks": "snacks",
    "kcal_dinner": "dinner",
    "kcal_drinks": "drinks",
}


class UnsupportedSnapshot(Exception):
    """The file is not a daily snapshot this code can read."""


class Named(Protocol):
    @property
    def name(self) -> str: ...


@dataclass(frozen=True)
class DayRow:
    day: date
    kcal_total: float | None = None
    protein_g: float | None = None
    fat_g: float | None = None
    carbs_g: float | None = None
    meals: dict[str, float] = field(default_factory=dict)  # kcal by meal, only those given
    workout: str | None = None


def snapshot_date(name: str) -> date | None:
    """The date in ``days_YYYY-MM-DD.csv``; None for any other file."""
    match = DAYS_FILE.fullmatch(name)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def latest[T: Named](entries: Iterable[T]) -> T | None:
    """The daily snapshot with the latest date in its name."""
    dated = [(day, entry) for entry in entries if (day := snapshot_date(entry.name)) is not None]
    return max(dated, key=lambda pair: pair[0])[1] if dated else None


def _number(cell: str | None, where: str) -> float | None:
    text = (cell or "").strip()
    if not text:
        return None  # an empty cell: no data, not zero
    try:
        value = float(text)
    except ValueError as exc:
        raise UnsupportedSnapshot(f"{where}: not a number") from exc
    if not math.isfinite(value) or value < 0:
        raise UnsupportedSnapshot(f"{where}: not a usable number")
    return value


def read_days(content: bytes) -> list[DayRow]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UnsupportedSnapshot("not UTF-8 text") from exc
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        columns = set(reader.fieldnames or [])
        if missing := [name for name in REQUIRED if name not in columns]:
            raise UnsupportedSnapshot(f"no column {', '.join(missing)}")
        days: dict[date, DayRow] = {}
        for number, row in enumerate(reader, start=2):
            if not any((value or "").strip() for value in row.values() if isinstance(value, str)):
                continue  # a blank line
            try:
                day = date.fromisoformat((row.get("date") or "").strip())
            except ValueError as exc:
                raise UnsupportedSnapshot(f"line {number}: the date is not YYYY-MM-DD") from exc
            if day in days:
                raise UnsupportedSnapshot(f"line {number}: the day is in the file twice")
            numbers = {name: _number(row.get(name), f"line {number}, {name}") for name in NUMBERS}
            meals = {
                meal: value
                for column, meal in MEALS.items()
                if (value := _number(row.get(column), f"line {number}, {column}")) is not None
            }
            days[day] = DayRow(
                day=day,
                **numbers,
                meals=meals,
                workout=(row.get("workout") or "").strip() or None,
            )
    except csv.Error as exc:
        raise UnsupportedSnapshot("not a CSV file") from exc
    return [days[day] for day in sorted(days)]
