"""Reads Health Connect's export (the scheduled backup Android writes to cloud
storage): a ZIP holding one SQLite database, ``health_connect_export.db``.

The database is Health Connect's own internal store. Its layout is not a
documented format and can change with a system update, so nothing here trusts
it: every table and column used is checked first, and an export that doesn't
look as expected raises ``UnsupportedExport`` instead of producing half-right
numbers. Written against schema version 28 (November 2026).

Only these are taken, and only from one writing app (the watch's):

* sleep sessions — start, end, and minutes asleep / awake when the watch wrote
  stages. Sessions without stages keep ``asleep_minutes`` empty;
* steps per local day. The phone counts steps too; the two sources are never
  added together;
* workouts the watch recorded — start and end as recorded (a watch started
  late records only part of the class; nothing is corrected here);
* active kilocalories per local day.

The last two are optional: an export without those tables is still read.
"""

import shutil
import sqlite3
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

DB_NAME = "health_connect_export.db"
EPOCH = date(1970, 1, 1)

# SleepSessionRecord stage types (Health Connect constants).
ASLEEP_STAGES = {2, 4, 5, 6}  # sleeping, light, deep, REM
AWAKE_STAGES = {1, 3, 7}  # awake, out of bed, awake in bed

REQUIRED = {
    "application_info_table": {"row_id", "package_name"},
    "sleep_session_record_table": {
        "row_id",
        "uuid",
        "app_info_id",
        "start_time",
        "start_zone_offset",
        "end_time",
        "end_zone_offset",
    },
    "sleep_stages_table": {"parent_key", "stage_start_time", "stage_end_time", "stage_type"},
    "steps_record_table": {"app_info_id", "local_date", "count"},
}


# Read when present; an export that lacks them simply has no such data.
OPTIONAL = {
    "exercise_session_record_table": {
        "uuid",
        "app_info_id",
        "start_time",
        "start_zone_offset",
        "end_time",
        "end_zone_offset",
    },
    "active_calories_burned_record_table": {"app_info_id", "local_date", "energy"},
}
CALORIES_IN_KCAL = 1000  # Health Connect stores energy in (small) calories


class UnsupportedExport(Exception):
    """The file is not a Health Connect export this code can read."""


@dataclass(frozen=True)
class SleepSession:
    uid: str
    start_utc: datetime
    end_utc: datetime
    local_start: datetime  # wall clock, from the offset the device recorded
    local_end: datetime
    has_stages: bool
    asleep_minutes: int | None
    awake_minutes: int | None


@dataclass(frozen=True)
class DailySteps:
    local_date: date
    steps: int


@dataclass(frozen=True)
class Workout:
    uid: str
    start_utc: datetime
    end_utc: datetime
    local_start: datetime
    local_end: datetime
    exercise_type: int | None  # Health Connect's code, kept as recorded
    title: str | None


@dataclass(frozen=True)
class DailyEnergy:
    local_date: date
    active_kcal: int


@dataclass(frozen=True)
class Export:
    schema_version: int
    package: str  # the app whose records these are
    sleep: list[SleepSession]
    steps: list[DailySteps]
    workouts: list[Workout] = field(default_factory=list)
    energy: list[DailyEnergy] = field(default_factory=list)

    @property
    def first_date(self) -> date | None:
        """The earliest local day the export has anything for."""
        days = (
            [s.local_start.date() for s in self.sleep]
            + [d.local_date for d in self.steps]
            + [w.local_start.date() for w in self.workouts]
            + [e.local_date for e in self.energy]
        )
        return min(days) if days else None


def extract_db(zip_path: Path, dest_dir: Path) -> Path:
    """Unpack the database from the export archive (streamed, never in memory)."""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            try:
                member = archive.getinfo(DB_NAME)
            except KeyError as exc:
                raise UnsupportedExport(f"no {DB_NAME} in the archive") from exc
            target = dest_dir / DB_NAME
            with archive.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            return target
    except zipfile.BadZipFile as exc:
        raise UnsupportedExport("not a ZIP archive") from exc


def _check_layout(db: sqlite3.Connection) -> None:
    for table, columns in REQUIRED.items():
        found = {row[1] for row in db.execute(f'PRAGMA table_xinfo("{table}")')}
        if not found:
            raise UnsupportedExport(f"table {table} is missing")
        if missing := columns - found:
            raise UnsupportedExport(f"table {table} lacks {', '.join(sorted(missing))}")


def _has(db: sqlite3.Connection, table: str) -> bool:
    found = {row[1] for row in db.execute(f'PRAGMA table_xinfo("{table}")')}
    return OPTIONAL[table] <= found


def _moment(epoch_millis: int) -> datetime:
    return datetime.fromtimestamp(epoch_millis / 1000, UTC)


def _local(moment: datetime, offset_seconds: int | None) -> datetime:
    return (moment + timedelta(seconds=offset_seconds or 0)).replace(tzinfo=None)


def _minutes(millis: int) -> int:
    return round(millis / 60_000)


def read_export(db_path: Path, package: str) -> Export:
    """Sleep sessions and daily steps written by ``package`` (e.g. Mi Fitness)."""
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise UnsupportedExport("cannot open the database") from exc
    try:
        db.row_factory = sqlite3.Row
        try:
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
            _check_layout(db)
            return Export(
                version,
                package,
                _sleep(db, package),
                _steps(db, package),
                _workouts(db, package),
                _energy(db, package),
            )
        except sqlite3.Error as exc:
            raise UnsupportedExport(f"cannot read the database: {exc}") from exc
    finally:
        db.close()


def _sleep(db: sqlite3.Connection, package: str) -> list[SleepSession]:
    stages: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for row in db.execute(
        "SELECT parent_key, stage_type, stage_end_time - stage_start_time AS millis "
        "FROM sleep_stages_table"
    ):
        stages[row["parent_key"]][row["stage_type"]] += max(0, row["millis"])

    sessions = []
    for row in db.execute(
        "SELECT s.* FROM sleep_session_record_table s "
        "JOIN application_info_table a ON a.row_id = s.app_info_id "
        "WHERE a.package_name = ? ORDER BY s.start_time",
        (package,),
    ):
        if row["end_time"] <= row["start_time"]:
            continue
        by_type = stages.get(row["row_id"], {})
        asleep = sum(ms for kind, ms in by_type.items() if kind in ASLEEP_STAGES)
        awake = sum(ms for kind, ms in by_type.items() if kind in AWAKE_STAGES)
        has_stages = asleep > 0
        start, end = _moment(row["start_time"]), _moment(row["end_time"])
        uid = row["uuid"]
        sessions.append(
            SleepSession(
                uid=_uid(uid),
                start_utc=start,
                end_utc=end,
                local_start=_local(start, row["start_zone_offset"]),
                local_end=_local(end, row["end_zone_offset"]),
                has_stages=has_stages,
                asleep_minutes=_minutes(asleep) if has_stages else None,
                awake_minutes=_minutes(awake) if has_stages else None,
            )
        )
    return sessions


def _steps(db: sqlite3.Connection, package: str) -> list[DailySteps]:
    rows = db.execute(
        "SELECT s.local_date AS day, SUM(s.count) AS steps FROM steps_record_table s "
        "JOIN application_info_table a ON a.row_id = s.app_info_id "
        "WHERE a.package_name = ? GROUP BY s.local_date ORDER BY s.local_date",
        (package,),
    )
    return [
        DailySteps(EPOCH + timedelta(days=row["day"]), int(row["steps"]))
        for row in rows
        if row["steps"] is not None
    ]


def _uid(value: object) -> str:
    return value.hex() if isinstance(value, bytes) else str(value)


def _workouts(db: sqlite3.Connection, package: str) -> list[Workout]:
    table = "exercise_session_record_table"
    if not _has(db, table):
        return []
    workouts = []
    for row in db.execute(
        f"SELECT e.* FROM {table} e "
        "JOIN application_info_table a ON a.row_id = e.app_info_id "
        "WHERE a.package_name = ? ORDER BY e.start_time",
        (package,),
    ):
        if row["end_time"] <= row["start_time"]:
            continue
        start, end = _moment(row["start_time"]), _moment(row["end_time"])
        keys = row.keys()
        kind = row["exercise_type"] if "exercise_type" in keys else None
        title = str(row["title"]).strip() if "title" in keys and row["title"] else ""
        workouts.append(
            Workout(
                uid=_uid(row["uuid"]),
                start_utc=start,
                end_utc=end,
                local_start=_local(start, row["start_zone_offset"]),
                local_end=_local(end, row["end_zone_offset"]),
                exercise_type=int(kind) if kind is not None else None,
                title=title or None,
            )
        )
    return workouts


def _energy(db: sqlite3.Connection, package: str) -> list[DailyEnergy]:
    table = "active_calories_burned_record_table"
    if not _has(db, table):
        return []
    rows = db.execute(
        f"SELECT s.local_date AS day, SUM(s.energy) AS energy FROM {table} s "
        "JOIN application_info_table a ON a.row_id = s.app_info_id "
        "WHERE a.package_name = ? GROUP BY s.local_date ORDER BY s.local_date",
        (package,),
    )
    return [
        DailyEnergy(EPOCH + timedelta(days=row["day"]), round(row["energy"] / CALORIES_IN_KCAL))
        for row in rows
        if row["energy"] is not None
    ]
