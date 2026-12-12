"""Watch data: reading Health Connect's export, fetching it from Google Drive,
importing it and showing it in the reports. The export files here are built
by the tests with the layout of a real export (schema version 28)."""

import base64
import json
import shutil
import sqlite3
import uuid
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
import time_machine
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from recovery.db.models import User, WatchDailySteps, WatchSleepSession, WatchWorkout
from recovery.texts import ru
from recovery.watch.drive import SCOPE, DriveError, DriveFile, ServiceAccount
from recovery.watch.health_connect import DB_NAME, UnsupportedExport, extract_db, read_export
from recovery.watch.sync import Outcome, WatchSetup, WatchSyncError, sync, sync_all

Factory = async_sessionmaker[AsyncSession]
MI_FITNESS = "com.xiaomi.wearable"
PHONE = "com.android.healthconnect.phone.abc"
OFFSET = 4 * 3600  # the device's UTC offset, as Health Connect records it
EPOCH = date(1970, 1, 1)

SCHEMA = """
CREATE TABLE application_info_table (row_id INTEGER PRIMARY KEY, package_name TEXT, app_name TEXT);
CREATE TABLE sleep_session_record_table (
    row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER,
    start_time INTEGER, start_zone_offset INTEGER, end_time INTEGER, end_zone_offset INTEGER,
    local_date INTEGER, notes TEXT, title TEXT);
CREATE TABLE sleep_stages_table (
    parent_key INTEGER, stage_start_time INTEGER, stage_end_time INTEGER, stage_type INTEGER);
CREATE TABLE steps_record_table (
    row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER,
    start_time INTEGER, end_time INTEGER, local_date INTEGER, count INTEGER);
PRAGMA user_version = 28;
"""
# Tables a newer export also has; the import works with or without them.
ACTIVITY_SCHEMA = """
CREATE TABLE exercise_session_record_table (
    row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER,
    start_time INTEGER, start_zone_offset INTEGER, end_time INTEGER, end_zone_offset INTEGER,
    local_date INTEGER, notes TEXT, exercise_type INTEGER, title TEXT);
CREATE TABLE active_calories_burned_record_table (
    row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER,
    start_time INTEGER, end_time INTEGER, local_date INTEGER, energy REAL);
"""
LIGHT, DEEP, REM, AWAKE, UNKNOWN = 4, 5, 6, 1, 0
DANCING = 10


def at(day: int, hour: int, minute: int = 0) -> int:
    """Epoch millis of a November 2026 wall-clock time on the device (UTC+4)."""
    local = datetime(2026, 11, day, hour, minute, tzinfo=UTC)
    return int((local - timedelta(seconds=OFFSET)).timestamp() * 1000)


class ExportBuilder:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.db = sqlite3.connect(folder / DB_NAME)
        self.db.executescript(SCHEMA)
        self.apps = {MI_FITNESS: 6, PHONE: 4, "cc.other.app": 5}
        for package, row_id in self.apps.items():
            self.db.execute(
                "INSERT INTO application_info_table VALUES (?, ?, ?)", (row_id, package, package)
            )

    def sleep(
        self, start: int, end: int, stages: list[tuple[int, int]], app: str = MI_FITNESS
    ) -> str:
        """``stages``: (stage type, minutes), laid end to end from ``start``."""
        uid = uuid.uuid4()
        cursor = self.db.execute(
            "INSERT INTO sleep_session_record_table "
            "(uuid, app_info_id, start_time, start_zone_offset, end_time, end_zone_offset) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (uid.bytes, self.apps[app], start, OFFSET, end, OFFSET),
        )
        moment = start
        for kind, minutes in stages:
            self.db.execute(
                "INSERT INTO sleep_stages_table VALUES (?, ?, ?, ?)",
                (cursor.lastrowid, moment, moment + minutes * 60_000, kind),
            )
            moment += minutes * 60_000
        return uid.hex

    def steps(self, day: int, count: int, app: str = MI_FITNESS) -> None:
        epoch_days = (date(2026, 11, day) - EPOCH).days
        self.db.execute(
            "INSERT INTO steps_record_table (app_info_id, local_date, count) VALUES (?, ?, ?)",
            (self.apps[app], epoch_days, count),
        )

    def with_activity(self) -> "ExportBuilder":
        self.db.executescript(ACTIVITY_SCHEMA)
        return self

    def workout(
        self, start: int, end: int, kind: int = DANCING, title: str = "", app: str = MI_FITNESS
    ) -> None:
        self.db.execute(
            "INSERT INTO exercise_session_record_table (uuid, app_info_id, start_time, "
            "start_zone_offset, end_time, end_zone_offset, exercise_type, title) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().bytes, self.apps[app], start, OFFSET, end, OFFSET, kind, title),
        )

    def energy(self, day: int, calories: float, app: str = MI_FITNESS) -> None:
        """Health Connect stores (small) calories."""
        epoch_days = (date(2026, 11, day) - EPOCH).days
        self.db.execute(
            "INSERT INTO active_calories_burned_record_table (app_info_id, local_date, energy) "
            "VALUES (?, ?, ?)",
            (self.apps[app], epoch_days, calories),
        )

    def zip(self, name: str = "Health Connect.zip") -> Path:
        self.db.commit()
        self.db.close()
        path = self.folder / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(self.folder / DB_NAME, DB_NAME)
        return path


def night_and_nap(folder: Path) -> Path:
    """Mon 9 Nov: a night 00:35–08:01 with stages and a session without
    stages 09:03–10:53; 8 974 steps from the watch that day."""
    export = ExportBuilder(folder)
    export.sleep(at(9, 0, 35), at(9, 8, 1), [(LIGHT, 151), (DEEP, 174), (REM, 119), (AWAKE, 2)])
    export.sleep(at(9, 9, 3), at(9, 10, 53), [(UNKNOWN, 110)])
    export.sleep(at(9, 1, 0), at(9, 7, 0), [(LIGHT, 360)], app="cc.other.app")
    export.steps(9, 8000)
    export.steps(9, 974)
    export.steps(9, 7077, app=PHONE)
    return export.zip()


class FileSource:
    """A stand-in for the file on Drive."""

    def __init__(self, path: Path, modified: datetime) -> None:
        self.path, self.modified_at, self.downloads = path, modified, 0
        self.error: DriveError | None = None

    async def modified(self) -> datetime:
        if self.error:
            raise self.error
        return self.modified_at

    async def download(self, dest: Path) -> None:
        self.downloads += 1
        shutil.copyfile(self.path, dest)


# --- reading the export ---------------------------------------------------------------
def test_reads_sleep_and_steps_of_the_watch_app_only(tmp_path: Path) -> None:
    export = read_export(extract_db(night_and_nap(tmp_path), tmp_path), MI_FITNESS)
    assert export.schema_version == 28 and export.first_date == date(2026, 11, 9)

    night, nap = export.sleep  # the other app's session is not taken
    assert (night.local_start, night.local_end) == (
        datetime(2026, 11, 9, 0, 35),
        datetime(2026, 11, 9, 8, 1),
    )
    assert night.start_utc == datetime(2026, 11, 8, 20, 35, tzinfo=UTC)
    assert (night.has_stages, night.asleep_minutes, night.awake_minutes) == (True, 444, 2)
    assert len(night.uid) == 32
    # No stages written: the time asleep is unknown, not zero and not the whole span.
    assert (nap.has_stages, nap.asleep_minutes, nap.awake_minutes) == (False, None, None)

    [steps] = export.steps
    assert (steps.local_date, steps.steps) == (date(2026, 11, 9), 8974)  # phone steps not added


def test_reads_workouts_and_active_kilocalories_of_the_watch_app(tmp_path: Path) -> None:
    builder = ExportBuilder(tmp_path).with_activity()
    builder.workout(at(9, 17, 10), at(9, 17, 52))
    builder.workout(at(9, 11, 0), at(9, 12, 0), kind=53, app="cc.other.app")  # another app's walk
    builder.workout(at(9, 20, 0), at(9, 20, 0))  # no duration: not a workout
    builder.energy(9, 500_000.4)
    builder.energy(9, 370_000.0)
    builder.energy(9, 409_295.3, app=PHONE)
    builder.energy(10, 460_000)
    export = read_export(extract_db(builder.zip(), tmp_path), MI_FITNESS)

    [workout] = export.workouts
    assert (workout.local_start, workout.local_end) == (
        datetime(2026, 11, 9, 17, 10),
        datetime(2026, 11, 9, 17, 52),
    )
    assert workout.start_utc == datetime(2026, 11, 9, 13, 10, tzinfo=UTC)
    assert (workout.exercise_type, workout.title, len(workout.uid)) == (DANCING, None, 32)
    # Calories are summed per day for the watch's app only and given in kcal.
    assert [(e.local_date.day, e.active_kcal) for e in export.energy] == [(9, 870), (10, 460)]
    assert export.first_date == date(2026, 11, 9)


def test_an_export_without_the_activity_tables_is_still_read(tmp_path: Path) -> None:
    export = read_export(extract_db(night_and_nap(tmp_path), tmp_path), MI_FITNESS)
    assert (export.workouts, export.energy) == ([], [])
    assert len(export.sleep) == 2


def test_nothing_from_an_unknown_app(tmp_path: Path) -> None:
    export = read_export(extract_db(night_and_nap(tmp_path), tmp_path), "com.example.none")
    assert (export.sleep, export.steps, export.first_date) == ([], [], None)


def test_unexpected_files_are_refused(tmp_path: Path) -> None:
    not_zip = tmp_path / "a.zip"
    not_zip.write_bytes(b"not a zip")
    with pytest.raises(UnsupportedExport):
        extract_db(not_zip, tmp_path)

    other = tmp_path / "b.zip"
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("readme.txt", "hello")
    with pytest.raises(UnsupportedExport):
        extract_db(other, tmp_path)

    # A changed layout (a column gone) is refused rather than half-read.
    changed = tmp_path / "changed.db"
    db = sqlite3.connect(changed)
    db.executescript(SCHEMA.replace("stage_type INTEGER", "kind INTEGER"))
    db.close()
    with pytest.raises(UnsupportedExport, match="stage_type"):
        read_export(changed, MI_FITNESS)

    not_db = tmp_path / "garbage.db"
    not_db.write_bytes(b"garbage" * 100)
    with pytest.raises(UnsupportedExport):
        read_export(not_db, MI_FITNESS)


# --- Google Drive -----------------------------------------------------------------------
@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _credentials(key: rsa.RSAPrivateKey, token_uri: str) -> str:
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    info = {"client_email": "bot@project.iam.gserviceaccount.com", "private_key": pem}
    return base64.b64encode(json.dumps(info | {"token_uri": token_uri}).encode()).decode()


class FakeGoogle:
    """The two Google endpoints the bot talks to."""

    def __init__(self, key: rsa.RSAPrivateKey, content: bytes) -> None:
        self.key, self.content = key, content
        self.shared = True
        self.token_requests = 0
        app = web.Application()
        app.router.add_post("/token", self.token)
        app.router.add_get("/files/{file_id}", self.file)
        self.server = TestServer(app)

    async def token(self, request: web.Request) -> web.Response:
        self.token_requests += 1
        form = await request.post()
        assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        try:
            claims = jwt.decode(
                str(form["assertion"]),
                self.key.public_key(),
                algorithms=["RS256"],
                audience=str(self.server.make_url("/token")),
            )
        except jwt.PyJWTError:
            return web.json_response({"error": "invalid_grant"}, status=400)
        assert claims["scope"] == SCOPE
        assert claims["iss"] == "bot@project.iam.gserviceaccount.com"
        return web.json_response({"access_token": "tok-1", "expires_in": 3600})

    async def file(self, request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "Bearer tok-1"
        if not self.shared or request.match_info["file_id"] != "file-1":
            return web.json_response({"error": {"code": 404}}, status=404)
        if request.query.get("alt") == "media":
            return web.Response(body=self.content)
        assert request.query["fields"] == "modifiedTime"
        return web.json_response({"modifiedTime": "2026-11-28T07:56:10.089Z"})

    def drive_file(self, key: rsa.RSAPrivateKey, file_id: str = "file-1") -> DriveFile:
        return DriveFile(
            _credentials(key, str(self.server.make_url("/token"))),
            file_id,
            files_url=str(self.server.make_url("/files")),
        )


async def test_drive_file_is_read_as_the_service_account(
    key: rsa.RSAPrivateKey, tmp_path: Path
) -> None:
    google = FakeGoogle(key, b"zip bytes")
    async with google.server:
        drive = google.drive_file(key)
        assert await drive.modified() == datetime(2026, 11, 28, 7, 56, 10, 89000, tzinfo=UTC)
        await drive.download(tmp_path / "out.zip")
        assert (tmp_path / "out.zip").read_bytes() == b"zip bytes"
        assert google.token_requests == 1  # the token is reused between the two requests

        google.shared = False  # the folder is no longer shared with the account
        with pytest.raises(DriveError) as denied:
            await drive.modified()
        assert denied.value.reason == "access"


async def test_drive_refuses_a_wrong_key(key: rsa.RSAPrivateKey) -> None:
    google = FakeGoogle(key, b"")
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    async with google.server:
        with pytest.raises(DriveError) as refused:
            await google.drive_file(other_key).modified()
        assert refused.value.reason == "credentials"


async def test_drive_unreachable(key: rsa.RSAPrivateKey) -> None:
    drive = DriveFile(_credentials(key, "http://127.0.0.1:9/token"), "file-1", timeout_seconds=2)
    with pytest.raises(DriveError) as down:
        await drive.modified()
    assert down.value.reason == "unavailable"


def test_a_malformed_key_is_a_credentials_problem() -> None:
    for value in ("not base64!", base64.b64encode(b"{}").decode()):
        with pytest.raises(DriveError) as bad:
            ServiceAccount.from_b64(value)
        assert bad.value.reason == "credentials"
    assert WatchSetup.from_env(None, "x", MI_FITNESS) is None  # off unless both are set
    assert WatchSetup.from_env("file-1", None, MI_FITNESS) is None
    assert WatchSetup.from_env("file-1", "x", MI_FITNESS) is not None


# --- importing --------------------------------------------------------------------------
async def _user(client: Any, db: Factory) -> User:
    await client.send("/ping")  # creates the owner's row
    client.clear()
    async with db() as s:
        user = await s.scalar(select(User))
    assert user is not None
    return user


async def _count(db: Factory, model: Any) -> int:
    async with db() as s:
        return int(await s.scalar(select(func.count()).select_from(model)) or 0)


async def _sync(db: Factory, setup: WatchSetup, **kwargs: Any) -> Any:
    async with db() as s, s.begin():
        user = await s.scalar(select(User))
        assert user is not None
        return await sync(s, user, setup, **kwargs)


async def test_import_replaces_what_the_export_covers(
    make_client: Any, db: Factory, tmp_path: Path
) -> None:
    await _user(make_client(), db)
    first_dir, second_dir = tmp_path / "1", tmp_path / "2"
    first_dir.mkdir()
    second_dir.mkdir()
    source = FileSource(night_and_nap(first_dir), datetime(2026, 11, 10, 2, tzinfo=UTC))
    setup = WatchSetup(source)

    result = await _sync(db, setup)
    assert result.outcome == Outcome.UPDATED
    assert (result.sleep_until, result.steps_until) == (date(2026, 11, 9), date(2026, 11, 9))
    assert (await _count(db, WatchSleepSession), await _count(db, WatchDailySteps)) == (2, 1)

    # The same file again: nothing is downloaded, nothing changes.
    assert (await _sync(db, setup)).outcome == Outcome.UNCHANGED
    assert source.downloads == 1

    # The next export starts a day later (Health Connect dropped the 9th), has
    # the 10th with corrected steps and a new night: the 9th stays as it was.
    export = ExportBuilder(second_dir)
    export.sleep(at(10, 1, 33), at(10, 7, 14), [(LIGHT, 142), (REM, 92), (DEEP, 106)])
    export.steps(10, 14093)
    source.path, source.modified_at = export.zip(), datetime(2026, 11, 11, 2, tzinfo=UTC)
    result = await _sync(db, setup)
    assert result.outcome == Outcome.UPDATED and result.sleep_until == date(2026, 11, 10)
    assert (await _count(db, WatchSleepSession), await _count(db, WatchDailySteps)) == (3, 2)

    # Importing the very same export again (forced) creates no duplicates.
    await _sync(db, setup, force=True)
    assert (await _count(db, WatchSleepSession), await _count(db, WatchDailySteps)) == (3, 2)
    async with db() as s:
        nights = (
            await s.scalars(select(WatchSleepSession).order_by(WatchSleepSession.local_start))
        ).all()
        user = await s.scalar(select(User))
    assert [(n.wake_date, n.has_stages, n.asleep_minutes) for n in nights] == [
        (date(2026, 11, 9), True, 444),
        (date(2026, 11, 9), False, None),
        (date(2026, 11, 10), True, 340),
    ]
    assert user is not None and user.watch_file_modified_utc == source.modified_at


async def test_failures_leave_the_data_alone(make_client: Any, db: Factory, tmp_path: Path) -> None:
    await _user(make_client(), db)
    source = FileSource(night_and_nap(tmp_path), datetime(2026, 11, 10, 2, tzinfo=UTC))
    setup = WatchSetup(source)
    await _sync(db, setup)

    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip")
    source.path, source.modified_at = broken, datetime(2026, 11, 11, 2, tzinfo=UTC)
    with pytest.raises(WatchSyncError) as failed:
        await _sync(db, setup)
    assert failed.value.reason == "format"

    source.error = DriveError("access")
    with pytest.raises(WatchSyncError) as denied:
        await _sync(db, setup)
    assert denied.value.reason == "access"
    await sync_all(db, setup)  # the scheduled job swallows it and stays quiet

    assert (await _count(db, WatchSleepSession), await _count(db, WatchDailySteps)) == (2, 1)
    async with db() as s:
        user = await s.scalar(select(User))
    assert user is not None
    assert user.watch_file_modified_utc == datetime(2026, 11, 10, 2, tzinfo=UTC)


# --- the /watch command -----------------------------------------------------------------
async def test_watch_command(make_client: Any, db: Factory, tmp_path: Path) -> None:
    plain = make_client()
    await plain.send("/watch")
    assert plain.last_text() == ru.WATCH_NOT_CONFIGURED

    source = FileSource(night_and_nap(tmp_path), datetime(2026, 11, 10, 2, tzinfo=UTC))
    client = make_client(watch_setup=WatchSetup(source))
    until = ru.WATCH_UNTIL.format(sleep="9 ноября 2026", steps="9 ноября 2026")
    await client.send("/watch")
    assert client.last_text() == ru.WATCH_UPDATED.format(until=until)
    await client.send("/watch")
    assert client.last_text() == ru.WATCH_UNCHANGED.format(date="10 ноября 2026", until=until)

    source.error = DriveError("access")
    await client.send("/watch")
    assert client.last_text() == ru.WATCH_ERRORS["access"]

    empty = make_client(watch_setup=WatchSetup(source, package="com.example.none"))
    source.error, source.modified_at = None, datetime(2026, 11, 12, 2, tzinfo=UTC)
    await empty.send("/watch")
    assert empty.last_text() == ru.WATCH_EMPTY


# --- reports ----------------------------------------------------------------------------
async def test_watch_data_in_the_reports(make_client: Any, db: Factory, tmp_path: Path) -> None:
    export = ExportBuilder(tmp_path)
    export.sleep(at(9, 0, 35), at(9, 8, 1), [(LIGHT, 151), (DEEP, 174), (REM, 119), (AWAKE, 2)])
    export.sleep(at(9, 9, 3), at(9, 10, 53), [(UNKNOWN, 110)])
    export.sleep(at(9, 17, 4), at(9, 19, 3), [(UNKNOWN, 119)])  # an afternoon one
    export.sleep(at(10, 1, 33), at(10, 7, 14), [(LIGHT, 142), (REM, 92), (DEEP, 106)])
    export.steps(9, 8974)
    export.steps(10, 14093)
    source = FileSource(export.zip(), datetime(2026, 11, 10, 2, tzinfo=UTC))
    client = make_client(watch_setup=WatchSetup(source))

    with time_machine.travel(datetime(2026, 11, 8, 18, tzinfo=UTC), tick=False):
        await client.send("/evening")
        await client.click_button("Лучше")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(datetime(2026, 11, 9, 7, tzinfo=UTC), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(datetime(2026, 11, 10, 12, tzinfo=UTC), tick=False):
        await client.send("/watch")
        await client.send("/session")
        brief = client.documents()[-1].document.data.decode()
        await client.send("/week")
        week = client.documents()[-1].document.data.decode()
        await client.send("/export_all")
        dump = client.documents()[-1].document.data.decode()

    monday = (
        "### Пн, 9 ноября 2026\n\n"
        "**Часы**\n"
        "- Сон: 00:35–08:01, сна 7 ч 24 мин\n"
        "- Сон без стадий: 09:03–10:53\n"
        "- Сон без стадий: 17:04–19:03\n"
        "- Шаги: 8 974\n\n"
        "**Утро**\n"
        "- после сна: хорошо"
    )
    # A day with nothing from the owner still says so; the watch block follows.
    tuesday = (
        "### Вт, 10 ноября 2026\n"
        "_нет записей_\n\n"
        "**Часы**\n"
        "- Сон: 01:33–07:14, сна 5 ч 40 мин\n"
        "- Шаги: 14 093"
    )
    for text in (brief, week):
        assert monday in text and tuesday in text
        assert ru.WATCH_COVERAGE.format(nights=2, days=2, total=7) in text
        # Watch data doesn't count as the owner's records: 2 days of 7, not 3.
        assert "Записи есть за 2 из 7 дн." in text
        # Evening → next morning: the night and the return to sleep, not the afternoon.
        assert (
            "утро — сон по часам: 00:35–08:01 (7 ч 24 мин), 09:03–10:53 (без стадий), "
            "после сна: хорошо"
        ) in text
    assert '"watch_sleep_sessions"' in dump and '"watch_daily_steps"' in dump
    assert '"steps": 14093' in dump


async def test_workouts_and_active_kilocalories_in_the_reports(
    make_client: Any, db: Factory, tmp_path: Path
) -> None:
    export = ExportBuilder(tmp_path).with_activity()
    export.steps(9, 10412)
    export.energy(9, 870_000)
    export.workout(at(9, 17, 10), at(9, 17, 52))
    export.energy(10, 460_000)  # a day with active kcal and no steps
    source = FileSource(export.zip(), datetime(2026, 11, 10, 2, tzinfo=UTC))
    client = make_client(watch_setup=WatchSetup(source))

    with time_machine.travel(datetime(2026, 11, 9, 18, 30, tzinfo=UTC), tick=False):
        await client.send("/evening")
        await client.click_button("Лучше")
        await client.click_button("60%")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(datetime(2026, 11, 10, 7, tzinfo=UTC), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
        await client.send("/watch")
        await client.send("/session")
        brief = client.documents()[-1].document.data.decode()
        await client.send("/week")
        week = client.documents()[-1].document.data.decode()
        await client.send("/export_all")
        dump = client.documents()[-1].document.data.decode()

    async with db() as s:
        rows = (await s.scalars(select(WatchDailySteps).order_by(WatchDailySteps.local_date))).all()
    assert [(r.steps, r.active_kcal) for r in rows] == [(10412, 870), (None, 460)]
    for text in (brief, week):
        assert (
            "**Часы**\n"
            "- Шаги: 10 412\n"
            "- Активные ккал: 870\n"
            "- Тренировка по часам: 17:10–17:52 (42 мин)"
        ) in text
        assert "**Часы**\n- Активные ккал: 460\n\n**Утро**" in text  # no steps: no steps line
        assert ru.WORKOUT_COVERAGE.format(days=1, total=7) in text
        # The evening before the morning carries the day's training.
        assert "тренировка: по часам 17:10–17:52; утро — после сна: хорошо" in text
        assert ru.H_WORKOUT in text
        assert f"- {ru.H_WORKOUT_DAY}: 1 веч., утром заряд: — (данных недостаточно)" in text
    assert '"watch_workouts"' in dump and '"active_kcal": 870' in dump


async def test_reports_without_a_watch_are_unchanged(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(datetime(2026, 11, 9, 7, tzinfo=UTC), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
        await client.send("/week")
    week = client.documents()[-1].document.data.decode()
    assert "Часы" not in week and "Данные часов" not in week
    assert "ренировк" not in week and "Дневник питания" not in week


async def test_delete_me_removes_watch_data(make_client: Any, db: Factory, tmp_path: Path) -> None:
    source = FileSource(night_and_nap(tmp_path), datetime(2026, 11, 10, 2, tzinfo=UTC))
    client = make_client(watch_setup=WatchSetup(source))
    await client.send("/watch")
    assert await _count(db, WatchSleepSession) == 2
    await client.send("/delete_me")
    await client.click_button(ru.BTN_DELETE_YES)
    assert (await _count(db, WatchSleepSession), await _count(db, WatchDailySteps)) == (0, 0)
    assert await _count(db, WatchWorkout) == 0
