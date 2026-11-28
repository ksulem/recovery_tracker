from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from recovery import cycle
from recovery.db.models import CycleStart, User
from recovery.texts import ru

Factory = async_sessionmaker[AsyncSession]


def noon(day: int, month: int = 11) -> datetime:
    return datetime(2026, month, day, 12, tzinfo=UTC)


async def _marks(db: Factory) -> list[date]:
    async with db() as s:
        return list((await s.scalars(select(CycleStart.start_date).order_by("start_date"))).all())


async def _enable(client: Any) -> None:
    """Cycle days are off by default; /cycle itself offers to turn them on."""
    await client.send("/cycle")
    assert client.last_text() == ru.CYCLE_OFF
    await client.click_button(ru.BTN_CYCLE_ENABLE)
    assert client.last_text() == ru.CYCLE_NONE


# --- counting days ----------------------------------------------------------------------
def test_cycle_day_counts_from_the_last_mark() -> None:
    marks = [date(2026, 10, 27), date(2026, 11, 24)]
    assert cycle.cycle_day(marks, date(2026, 10, 26)) is None  # before any mark
    assert cycle.cycle_day(marks, date(2026, 10, 27)) == 1
    assert cycle.cycle_day(marks, date(2026, 11, 23)) == 28
    assert cycle.cycle_day(marks, date(2026, 11, 24)) == 1  # the next cycle starts over
    assert cycle.cycle_day(marks, date(2026, 11, 28)) == 5
    assert cycle.cycle_day([], date(2026, 11, 28)) is None


def test_an_old_mark_is_not_counted_from_forever() -> None:
    marks = [date(2026, 9, 1)]
    assert cycle.cycle_day(marks, date(2026, 10, 30)) == cycle.MAX_CYCLE_DAY
    assert cycle.cycle_day(marks, date(2026, 10, 31)) is None  # a mark was probably missed


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("24.11", [date(2026, 11, 24)]),
        ("24.11.2026", [date(2026, 11, 24)]),
        ("24/11/26", [date(2026, 11, 24)]),
        ("2026-11-24", [date(2026, 11, 24)]),
        ("27.10, 24.11", [date(2026, 10, 27), date(2026, 11, 24)]),
        ("24.11\n27.10 24.11", [date(2026, 10, 27), date(2026, 11, 24)]),
        ("29.11", [date(2025, 11, 29)]),  # no year: the latest one that isn't in the future
        ("29.11.2026", None),  # tomorrow
        ("31.02", None),
        ("позавчера", None),
        ("24.11, вчера", None),  # one bad token: nothing is taken
        ("", None),
    ],
)
def test_parse_dates(text: str, expected: list[date] | None) -> None:
    assert cycle.parse_dates(text, date(2026, 11, 28)) == expected


# --- /cycle -----------------------------------------------------------------------------
async def test_marking_the_first_day(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(24), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
        status = ru.CYCLE_STATUS.format(day=1, start="24 ноября 2026")
        marked = ru.CYCLE_MARKED.format(date="24 ноября 2026")
        assert client.last_text() == f"{marked}\n\n{status}"
    with time_machine.travel(noon(28), tick=False):
        await client.send("/cycle")
        assert client.last_text() == ru.CYCLE_STATUS.format(day=5, start="24 ноября 2026")
        # A tap by mistake on the 28th: it is the same period, so the mark moves…
        await client.click_button(ru.BTN_CYCLE_YESTERDAY)
        assert client.last_text().startswith(
            ru.CYCLE_MOVED.format(old="24 ноября 2026", new="27 ноября 2026")
        )
        assert await _marks(db) == [date(2026, 11, 27)]
        # …and "убрать" takes it away again.
        await client.click_button("Убрать отметку 27 ноября 2026")
        assert client.last_text() == (
            f"{ru.CYCLE_REMOVED.format(date='27 ноября 2026')}\n\n{ru.CYCLE_NONE}"
        )
    assert await _marks(db) == []


async def test_entering_earlier_cycles(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(28), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_OTHER)
        assert client.last_text() == ru.CYCLE_ASK_DATE
        await client.send("примерно месяц назад")
        assert client.last_text() == ru.CYCLE_BAD_DATE
        await client.send("27.10, 24.11")  # still waiting for dates
        assert client.last_text() == "\n".join(
            [
                ru.CYCLE_MARKED.format(date="27 октября 2026"),
                ru.CYCLE_MARKED.format(date="24 ноября 2026"),
                "",
                ru.CYCLE_STATUS.format(day=5, start="24 ноября 2026"),
            ]
        )
        await client.send("24.11")  # no longer waiting: an ordinary diary note
        assert client.last_text() == ru.NOTE_SAVED
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("24.11")
        assert client.last_text().startswith(ru.CYCLE_EXISTS.format(date="24 ноября 2026"))
    assert await _marks(db) == [date(2026, 10, 27), date(2026, 11, 24)]


async def test_a_long_gap_is_said_plainly(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(1, month=9), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
    with time_machine.travel(noon(28), tick=False):
        await client.send("/cycle")
        assert client.last_text() == ru.CYCLE_STALE.format(
            start="1 сентября 2026", max=cycle.MAX_CYCLE_DAY
        )
        await client.send("/week")
    assert "день цикла" not in client.documents()[-1].document.data.decode()


# --- reports ----------------------------------------------------------------------------
async def test_cycle_days_in_the_reports(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(26), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(noon(28), tick=False):
        await client.send("/week")
        before = client.documents()[-1].document.data.decode()
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("27.10 24.11")
        await client.send("/week")
        week = client.documents()[-1].document.data.decode()
        await client.send("/session")
        brief = client.documents()[-1].document.data.decode()
        await client.send("/export_all")
        dump = client.documents()[-1].document.data.decode()

    assert "цикл" not in before.lower()  # nothing about it until it is marked
    for text in (week, brief):
        # The week is 22–28 Nov: the 22nd is day 27 of the cycle marked on 27 Oct.
        assert "### Вс, 22 ноября 2026 · день цикла 27\n_нет записей_" in text
        assert "### Пн, 23 ноября 2026 · день цикла 28" in text
        assert "### Вт, 24 ноября 2026 · день цикла 1" in text
        assert "### Чт, 26 ноября 2026 · день цикла 3\n\n**Утро**" in text
        assert "### Сб, 28 ноября 2026 · день цикла 5" in text
        assert ru.CYCLE_COVERAGE.format(dates="27 октября 2026, 24 ноября 2026") in text
    assert '"cycle_starts"' in dump and '"start_date": "2026-11-24"' in dump

    await client.send("/delete_me")
    await client.click_button(ru.BTN_DELETE_YES)
    assert await _marks(db) == []


# --- an opt-in ----------------------------------------------------------------------------
async def _user(db: Factory) -> User:
    async with db() as s:
        user = await s.scalar(select(User))
    assert user is not None
    return user


async def test_cycle_days_are_off_by_default(make_client: Any, db: Factory) -> None:
    """The bot is shared, and not every owner has a cycle: until it is turned
    on, nothing mentions it."""
    client = make_client()
    with time_machine.travel(noon(28), tick=False):
        await client.send("/help")
        assert client.last_text() == ru.HELP and "/cycle" not in ru.HELP
        await client.send("/privacy")
        assert client.last_text() == ru.PRIVACY and "цикл" not in ru.PRIVACY.lower()
        await client.send("/settings")
        assert "цикл" not in client.last_text().lower()
        await client.send("/nonsense")
        assert "/cycle" not in client.last_text()
        assert not (await _user(db)).cycle_enabled

        # Turned on in the settings…
        await client.send("/settings")
        await client.click_button(ru.BTN_SET_EXTRA)
        assert ru.FEATURE_CYCLE_HELP in client.last_text()
        await client.click_button(f"⬜ {ru.FEATURE_CYCLE}")
        assert (await _user(db)).cycle_enabled
        await client.send("/help")
        assert (
            client.last_text() == ru.help_text(cycle=True) and ru.HELP_CYCLE in client.last_text()
        )
        await client.send("/privacy")
        assert ru.PRIVACY_CYCLE in client.last_text()
        await client.send("/settings")
        assert ru.SUMMARY_CYCLE_ON in client.last_text()
        await client.send("/cycle")
        assert client.last_text() == ru.CYCLE_NONE
        await client.click_button(ru.BTN_CYCLE_TODAY)
        await client.send("/week")
        assert "· день цикла 1" in client.documents()[-1].document.data.decode()
        status = client.last_with_keyboard()  # the /cycle message with its buttons

        # …and off again: the mark stays, but nothing shows or reacts.
        await client.send("/settings")
        await client.click_button(ru.BTN_SET_EXTRA)
        await client.click_button(f"✅ {ru.FEATURE_CYCLE}")
        assert not (await _user(db)).cycle_enabled
        await client.send("/week")
        assert "цикл" not in client.documents()[-1].document.data.decode().lower()
        await client.send("/help")
        assert client.last_text() == ru.HELP
        client.session.requests.append(status)  # an old message's button
        await client.click_button(ru.BTN_CYCLE_YESTERDAY)
        assert client.last_text() == ru.CYCLE_OFF
    assert await _marks(db) == [date(2026, 11, 28)]
