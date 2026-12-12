"""The food diary: choosing and reading a daily snapshot, listing the folder on
Google Drive, importing, and what the reports show. The files here are built
by the tests in the layout of the real snapshots; the numbers are made up."""

import base64
import json
from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from recovery.db.models import FoodDay, User
from recovery.foodlog.snapshot import UnsupportedSnapshot, latest, read_days, snapshot_date
from recovery.foodlog.sync import FoodSetup, FoodSyncError, Outcome, sync, sync_all
from recovery.texts import ru
from recovery.watch.drive import DriveError, DriveFolder, Entry

Factory = async_sessionmaker[AsyncSession]

# The real column order: the workout and the note sit before active_kcal.
HEADER = (
    "date,kcal_total,protein_g,fat_g,carbs_g,protein_pct,fat_pct,carbs_pct,"
    "kcal_breakfast,kcal_lunch,kcal_snacks,kcal_dinner,kcal_drinks,"
    "steps,distance_km,workout,note,active_kcal"
)
MON = (
    "2026-11-16,1804.4,90.6,61.2,210.3,20.1,30.5,49.4,0,640.2,310,654.2,200,8000,5.1,,"
    '"обычный день, оценка",700'
)
TUE = (
    "2026-11-17,2246.6,118.4,80,250,21,32,47,500.5,0,400,1146.1,200,9100,6,"
    '"йога, 1 час (18:00–19:00)",обеда не было,880'
)
WED_EMPTY = "2026-11-18,,,,,,,,,,,,,,,,еда не записана,"


def days_csv(*rows: str) -> bytes:
    return ("\n".join([HEADER, *rows]) + "\n").encode()


class Folder:
    """A stand-in for the folder on Drive."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[Entry, bytes]] = {}
        self.reads = 0
        self.error: DriveError | None = None

    def put(self, name: str, content: bytes, modified: datetime | None = None) -> None:
        entry = Entry(f"id-{name}", name, modified or datetime(2026, 11, 18, 5, 30, tzinfo=UTC))
        self.files[entry.file_id] = (entry, content)

    async def entries(self) -> list[Entry]:
        if self.error:
            raise self.error
        return [entry for entry, _ in self.files.values()]

    async def read(self, file_id: str) -> bytes:
        self.reads += 1
        return self.files[file_id][1]


# --- the snapshot -----------------------------------------------------------------------
def test_only_the_newest_daily_snapshot_is_taken() -> None:
    names = ["journal_2026-11-19.csv", "days_2026-11-17.csv", "days_2026-11-18.csv", "notes.txt"]
    entries = [Entry(n, n, datetime(2026, 11, 1, tzinfo=UTC)) for n in names]
    newest = latest(entries)
    assert newest is not None and newest.name == "days_2026-11-18.csv"
    assert snapshot_date("days_2026-11-18.csv") == date(2026, 11, 18)
    # Not a daily snapshot: the journal, a copy, an impossible date.
    for name in ("journal_2026-11-18.csv", "days_2026-11-18 (1).csv", "days_2026-13-40.csv"):
        assert snapshot_date(name) is None
    assert latest([]) is None


def test_days_are_read_by_column_name_and_empty_cells_stay_empty() -> None:
    monday, tuesday, wednesday = read_days(b"\xef\xbb\xbf" + days_csv(MON, TUE, WED_EMPTY))
    assert (monday.day, monday.kcal_total, monday.protein_g) == (date(2026, 11, 16), 1804.4, 90.6)
    assert monday.workout is None
    # A meal given as 0 is kept as 0 (it was not eaten); nothing is invented.
    assert monday.meals == {
        "breakfast": 0,
        "lunch": 640.2,
        "snacks": 310,
        "dinner": 654.2,
        "drinks": 200,
    }
    assert tuesday.workout == "йога, 1 час (18:00–19:00)"
    assert (tuesday.fat_g, tuesday.carbs_g) == (80, 250)
    # No data is no data — not zero.
    assert (wednesday.kcal_total, wednesday.protein_g, wednesday.meals) == (None, None, {})


@pytest.mark.parametrize(
    "content",
    [
        b"\xff\xfe not utf-8",
        b"day,kcal\n2026-11-16,1800\n",  # other columns
        days_csv("16.11.2026,1800,,,,,,,,,,,,,,,,"),  # another date format
        days_csv('2026-11-16,"1 804,4",,,,,,,,,,,,,,,,'),  # a decimal comma
        days_csv("2026-11-16,-5,,,,,,,,,,,,,,,,"),
        days_csv(MON, MON),  # the same day twice
    ],
)
def test_a_file_that_does_not_look_right_is_refused(content: bytes) -> None:
    with pytest.raises(UnsupportedSnapshot):
        read_days(content)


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


class FakeDrive:
    """The token endpoint, the folder listing (two pages) and one file."""

    def __init__(self) -> None:
        self.shared = True
        self.queries: list[str] = []
        app = web.Application()
        app.router.add_post("/token", self.token)
        app.router.add_get("/files", self.listing)
        app.router.add_get("/files/{file_id}", self.file)
        self.server = TestServer(app)

    async def token(self, request: web.Request) -> web.Response:
        return web.json_response({"access_token": "tok-1", "expires_in": 3600})

    async def listing(self, request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "Bearer tok-1"
        self.queries.append(request.query["q"])
        if not self.shared:
            return web.json_response({"error": {"code": 404}}, status=404)
        if request.query.get("pageToken") == "page-2":
            files = [
                {"id": "f2", "name": "days_2026-11-18.csv", "modifiedTime": "2026-11-18T05:31:00Z"}
            ]
            return web.json_response({"files": files})
        files = [
            {"id": "f1", "name": "days_2026-11-17.csv", "modifiedTime": "2026-11-17T05:30:10.5Z"}
        ]
        return web.json_response({"files": files, "nextPageToken": "page-2"})

    async def file(self, request: web.Request) -> web.Response:
        assert request.query["alt"] == "media"
        if request.match_info["file_id"] != "f2":
            return web.json_response({"error": {"code": 404}}, status=404)
        return web.Response(body=days_csv(MON))

    def folder(self, key: rsa.RSAPrivateKey) -> DriveFolder:
        return DriveFolder(
            _credentials(key, str(self.server.make_url("/token"))),
            "folder-1",
            files_url=str(self.server.make_url("/files")),
        )


async def test_the_folder_is_listed_and_a_file_read(key: rsa.RSAPrivateKey) -> None:
    drive = FakeDrive()
    async with drive.server:
        folder = drive.folder(key)
        entries = await folder.entries()
        assert [(e.file_id, e.name) for e in entries] == [
            ("f1", "days_2026-11-17.csv"),
            ("f2", "days_2026-11-18.csv"),
        ]
        assert entries[0].modified == datetime(2026, 11, 17, 5, 30, 10, 500000, tzinfo=UTC)
        assert drive.queries[0] == "'folder-1' in parents and trashed = false"
        assert await folder.read("f2") == days_csv(MON)
        with pytest.raises(DriveError) as too_big:
            await folder.read("f2", limit=10)
        assert too_big.value.reason == "unavailable"
        with pytest.raises(DriveError) as missing:
            await folder.read("f1")
        assert missing.value.reason == "access"

        drive.shared = False  # the folder is not shared with the account
        with pytest.raises(DriveError) as denied:
            await folder.entries()
        assert denied.value.reason == "access"


def test_a_folder_id_that_could_break_the_query_is_refused(key: rsa.RSAPrivateKey) -> None:
    with pytest.raises(DriveError):
        DriveFolder("x", "abc' or name contains '")
    # Without a usable id (or without a key) the feature is simply off.
    assert FoodSetup.from_env("abc' or '", "x") is None
    assert FoodSetup.from_env(None, "x") is None and FoodSetup.from_env("folder-1", None) is None


# --- importing --------------------------------------------------------------------------
async def _user(client: Any, db: Factory) -> User:
    await client.send("/ping")  # creates the owner's row
    client.clear()
    async with db() as s:
        user = await s.scalar(select(User))
    assert user is not None
    return user


async def _days(db: Factory) -> list[tuple[int, float | None, str]]:
    async with db() as s:
        rows = (await s.scalars(select(FoodDay).order_by(FoodDay.local_date))).all()
    return [(r.local_date.day, r.kcal_total, r.source_file) for r in rows]


async def _sync(db: Factory, setup: FoodSetup) -> Any:
    async with db() as s, s.begin():
        user = await s.scalar(select(User))
        assert user is not None
        return await sync(s, user, setup)


async def test_a_newer_snapshot_replaces_the_days_it_covers(make_client: Any, db: Factory) -> None:
    await _user(make_client(), db)
    folder = Folder()
    folder.put("days_2026-11-17.csv", days_csv(MON, TUE))
    setup = FoodSetup(folder)

    first = await _sync(db, setup)
    assert (first.outcome, first.days, first.until) == (Outcome.UPDATED, 2, date(2026, 11, 17))
    again = await _sync(db, setup)  # the same file: not read a second time
    assert (again.outcome, again.days, folder.reads) == (Outcome.UNCHANGED, 2, 1)

    # The next morning's snapshot no longer carries Monday, corrects Tuesday and
    # adds Wednesday. An older snapshot left in the folder is not looked at.
    corrected = TUE.replace("2246.6", "2300")
    folder.put(
        "days_2026-11-18.csv",
        days_csv(corrected, WED_EMPTY),
        datetime(2026, 11, 19, 5, 30, tzinfo=UTC),
    )
    third = await _sync(db, setup)
    assert (third.outcome, third.days, third.until) == (Outcome.UPDATED, 3, date(2026, 11, 18))
    assert await _days(db) == [
        (16, 1804.4, "days_2026-11-17.csv"),  # kept: the new file starts later
        (17, 2300.0, "days_2026-11-18.csv"),
        (18, None, "days_2026-11-18.csv"),
    ]

    # The same name written again with other content is a new snapshot.
    folder.put("days_2026-11-18.csv", days_csv(TUE), datetime(2026, 11, 19, 9, tzinfo=UTC))
    assert (await _sync(db, setup)).outcome == Outcome.UPDATED
    assert await _days(db) == [
        (16, 1804.4, "days_2026-11-17.csv"),
        (17, 2246.6, "days_2026-11-18.csv"),
    ]


async def test_failures_leave_the_data_alone(make_client: Any, db: Factory) -> None:
    await _user(make_client(), db)
    folder = Folder()
    setup = FoodSetup(folder)
    with pytest.raises(FoodSyncError) as nothing:
        await _sync(db, setup)
    assert nothing.value.reason == "nofile"

    folder.put("days_2026-11-17.csv", days_csv(MON, TUE))
    await _sync(db, setup)
    folder.put("days_2026-11-18.csv", b"date;kcal\n", datetime(2026, 11, 19, 5, tzinfo=UTC))
    with pytest.raises(FoodSyncError) as unreadable:
        await _sync(db, setup)
    assert unreadable.value.reason == "format"
    folder.error = DriveError("access")
    with pytest.raises(FoodSyncError) as denied:
        await _sync(db, setup)
    assert denied.value.reason == "access"
    await sync_all(db, setup)  # the scheduled job swallows the failure
    assert [day for day, _, _ in await _days(db)] == [16, 17]


async def test_food_command(make_client: Any, db: Factory) -> None:
    plain = make_client()
    await plain.send("/food")
    assert plain.last_text() == ru.FOOD_NOT_CONFIGURED

    folder = Folder()
    client = make_client(food_setup=FoodSetup(folder))
    await client.send("/food")
    assert client.last_text() == ru.FOOD_ERRORS["nofile"]
    folder.put("days_2026-11-17.csv", days_csv(MON, TUE))
    await client.send("/food")
    described = {"name": "days_2026-11-17.csv", "days": 2, "until": "17 ноября 2026"}
    assert client.last_text() == ru.FOOD_UPDATED.format(**described)
    await client.send("/food")
    assert client.last_text() == ru.FOOD_UNCHANGED.format(**described)
    folder.error = DriveError("unavailable")
    await client.send("/food")
    assert client.last_text() == ru.FOOD_ERRORS["unavailable"]


async def test_a_snapshot_without_days_says_so(make_client: Any, db: Factory) -> None:
    folder = Folder()
    folder.put("days_2026-11-17.csv", days_csv())
    client = make_client(food_setup=FoodSetup(folder))
    await client.send("/food")
    assert client.last_text() == ru.FOOD_EMPTY.format(name="days_2026-11-17.csv")


# --- reports ----------------------------------------------------------------------------
async def test_food_diary_in_the_reports(make_client: Any, db: Factory) -> None:
    folder = Folder()
    folder.put("days_2026-11-18.csv", days_csv(MON, TUE, WED_EMPTY))
    client = make_client(food_setup=FoodSetup(folder))

    with time_machine.travel(datetime(2026, 11, 17, 19, 30, tzinfo=UTC), tick=False):
        await client.send("/evening")
        await client.click_button("Лучше")
        await client.click_button("60%")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(datetime(2026, 11, 18, 7, tzinfo=UTC), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(datetime(2026, 11, 19, 12, tzinfo=UTC), tick=False):
        await client.send("/food")
        await client.send("/session")
        brief = client.documents()[-1].document.data.decode()
        await client.send("/week")
        week = client.documents()[-1].document.data.decode()
        await client.send("/export_all")
        dump = client.documents()[-1].document.data.decode()

    # The week file is the owner's own: food rounded, a meal with 0 kcal not listed.
    assert (
        "### Пн, 16 ноября 2026\n"
        "_нет записей_\n\n"
        "**Дневник питания**\n"
        "- Питание: ~1 800 ккал · белки 91 г · жиры 61 г · углеводы 210 г\n"
        "- По приёмам пищи, ккал: обед 640 · перекусы 310 · ужин 650 · напитки 200"
    ) in week
    assert (
        "**Дневник питания**\n"
        "- Тренировка: йога, 1 час (18:00–19:00)\n"
        "- Питание: ~2 250 ккал · белки 118 г · жиры 80 г · углеводы 250 г\n"
        "- По приёмам пищи, ккал: завтрак 500 · перекусы 400 · ужин 1 150 · напитки 200\n\n"
        "**Вечер**"
    ) in week
    assert ru.FOOD_COVERAGE.format(days=2, total=7) in week  # the 18th has no numbers
    assert "### Ср, 18 ноября 2026\n\n**Утро**" in week  # nothing to show for the 18th

    # The brief is read by the psychologist: the training is there, the food is not.
    assert "**Дневник питания**\n- Тренировка: йога, 1 час (18:00–19:00)\n\n**Вечер**" in brief
    for word in ("ккал", "белки", "Питание:", "По приёмам пищи"):
        assert word not in brief
    assert "Дневник питания:" not in brief  # no coverage line about food either

    for text in (brief, week):
        assert "Записи есть за 2 из 7 дн." in text  # the diary doesn't count as records
        assert ru.WORKOUT_COVERAGE.format(days=1, total=7) in text
        assert "тренировка: йога, 1 час (18:00–19:00); утро — после сна: хорошо" in text
        assert ru.H_WORKOUT in text
    assert '"food_days"' in dump and '"kcal_total": 2246.6' in dump


async def test_reports_without_the_diary_are_unchanged(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(datetime(2026, 11, 18, 7, tzinfo=UTC), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
        await client.send("/week")
    week = client.documents()[-1].document.data.decode()
    assert "Дневник питания" not in week and "ренировк" not in week


async def test_delete_me_removes_the_food_diary(make_client: Any, db: Factory) -> None:
    folder = Folder()
    folder.put("days_2026-11-17.csv", days_csv(MON, TUE))
    client = make_client(food_setup=FoodSetup(folder))
    await client.send("/food")
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(FoodDay)) == 2
    await client.send("/delete_me")
    await client.click_button(ru.BTN_DELETE_YES)
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(FoodDay)) == 0
