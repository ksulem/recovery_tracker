from datetime import UTC, date, datetime, time
from typing import Any

import pytest
import time_machine
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from recovery import cycle
from recovery.cycle import Period
from recovery.db.models import CycleStart, ScheduledPrompt, User
from recovery.domain import PromptKind
from recovery.scheduler.service import CheckinScheduler, planned_jobs
from recovery.telegram.routers.cycle import send_cycle_end
from recovery.texts import ru

Factory = async_sessionmaker[AsyncSession]


def noon(day: int, month: int = 11) -> datetime:
    return datetime(2026, month, day, 12, tzinfo=UTC)


def nov(day: int) -> date:
    return date(2026, 11, day)


async def _marks(db: Factory) -> list[date]:
    async with db() as s:
        return list((await s.scalars(select(CycleStart.start_date).order_by("start_date"))).all())


async def _periods(db: Factory) -> list[tuple[date, date | None, date | None]]:
    async with db() as s:
        rows = (await s.scalars(select(CycleStart).order_by(CycleStart.start_date))).all()
    return [(r.start_date, r.end_date, r.open_through) for r in rows]


async def _user(db: Factory) -> User:
    async with db() as s:
        user = await s.scalar(select(User))
    assert user is not None
    return user


async def _enable(client: Any) -> None:
    """Cycle days are off by default; /cycle itself offers to turn them on."""
    await client.send("/cycle")
    assert client.last_text() == ru.CYCLE_OFF
    await client.click_button(ru.BTN_CYCLE_ENABLE)
    assert client.last_text() == ru.CYCLE_NONE


def _buttons(client: Any) -> list[str]:
    keyboard = client.last_with_keyboard().reply_markup.inline_keyboard
    return [b.text for row in keyboard for b in row]


# --- counting days ----------------------------------------------------------------------
def test_cycle_day_counts_from_the_last_mark() -> None:
    marks = [date(2026, 10, 27), nov(24)]
    assert cycle.cycle_day(marks, date(2026, 10, 26)) is None  # before any mark
    assert cycle.cycle_day(marks, date(2026, 10, 27)) == 1
    assert cycle.cycle_day(marks, nov(23)) == 28
    assert cycle.cycle_day(marks, nov(24)) == 1  # the next cycle starts over
    assert cycle.cycle_day(marks, nov(28)) == 5
    assert cycle.cycle_day([], nov(28)) is None


def test_an_old_mark_is_not_counted_from_forever() -> None:
    marks = [date(2026, 9, 1)]
    assert cycle.cycle_day(marks, date(2026, 10, 30)) == cycle.MAX_CYCLE_DAY
    assert cycle.cycle_day(marks, date(2026, 10, 31)) is None  # a mark was probably missed


def test_a_period_lasts_five_days_until_its_end_is_marked() -> None:
    unmarked = Period(nov(24))
    assert (unmarked.last_day, unmarked.days) == (nov(28), 5)
    # "Ещё нет" on day 6 makes it at least that long; a marked end settles it.
    assert Period(nov(24), open_through=nov(29)).last_day == nov(29)
    assert Period(nov(24), end=nov(26), open_through=nov(29)).last_day == nov(26)
    assert Period(nov(24), end=nov(30)).days == 7

    periods = [Period(date(2026, 10, 28), end=nov(1)), unmarked]
    assert cycle.period_on(periods, nov(1)) is periods[0]
    assert cycle.period_on(periods, nov(2)) is None
    assert cycle.period_on(periods, nov(28)) is unmarked
    assert cycle.period_on(periods, nov(29)) is None
    assert cycle.period_on(periods, date(2026, 10, 1)) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("24.11", [Period(nov(24))]),
        ("24.11.2026", [Period(nov(24))]),
        ("24/11/26", [Period(nov(24))]),
        ("2026-11-24", [Period(nov(24))]),
        ("24-11", [Period(nov(24))]),  # a date written with a dash, not a range
        ("27.10, 24.11", [Period(date(2026, 10, 27)), Period(nov(24))]),
        ("24.11\n27.10 24.11", [Period(date(2026, 10, 27)), Period(nov(24))]),
        ("29.11", [Period(date(2025, 11, 29))]),  # no year: the latest one not in the future
        # With the last day.
        ("24.11-28.11", [Period(nov(24), nov(28))]),
        ("24.11 – 28.11", [Period(nov(24), nov(28))]),
        ("28.10.2026-01.11.2026", [Period(date(2026, 10, 28), nov(1))]),
        (
            "28.10-01.11, 24.11",
            [Period(date(2026, 10, 28), nov(1)), Period(nov(24))],
        ),
        ("28.11-24.11", None),  # the end before the start
        ("01.10-28.11", None),  # far too long to be one period
        ("24.11-30.11", None),  # ends in the future
        ("29.11.2026", None),  # tomorrow
        ("31.02", None),
        ("позавчера", None),
        ("24.11, вчера", None),  # one bad token: nothing is taken
        ("", None),
    ],
)
def test_parse_periods(text: str, expected: list[Period] | None) -> None:
    assert cycle.parse_periods(text, nov(28)) == expected


def test_when_the_end_is_asked_about() -> None:
    period = Period(nov(24))
    assert cycle.end_question_day(period, nov(27)) is None  # day 4: too early
    assert cycle.end_question_day(period, nov(28)) == 5
    assert cycle.end_question_day(period, date(2026, 12, 3)) == 10
    assert cycle.end_question_day(period, date(2026, 12, 4)) is None  # not asked forever
    assert cycle.end_question_day(Period(nov(24), end=nov(27)), nov(28)) is None
    # Already answered "ещё нет" today — once a day is enough.
    assert cycle.end_question_day(Period(nov(24), open_through=nov(28)), nov(28)) is None
    assert cycle.end_question_day(Period(nov(24), open_through=nov(28)), nov(29)) == 6
    assert cycle.end_question_day(None, nov(28)) is None


# --- /cycle: the first day ----------------------------------------------------------------
async def test_marking_the_first_day(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(24), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
        status = ru.CYCLE_STATUS_PERIOD.format(day=1, start="24 ноября 2026")
        marked = ru.CYCLE_MARKED.format(date="24 ноября 2026")
        assert client.last_text() == f"{marked}\n\n{status}"
        # On the first day there is no "вчера" to end on.
        assert ru.BTN_CYCLE_ENDED_TODAY in _buttons(client)
        assert ru.BTN_CYCLE_ENDED_YESTERDAY not in _buttons(client)
    with time_machine.travel(noon(26), tick=False):
        await client.send("/cycle")
        assert client.last_text() == ru.CYCLE_STATUS_PERIOD.format(day=3, start="24 ноября 2026")
        # A tap by mistake: it is the same period, so the mark moves…
        await client.click_button(ru.BTN_CYCLE_YESTERDAY)
        assert client.last_text().startswith(
            ru.CYCLE_MOVED.format(old="24 ноября 2026", new="25 ноября 2026")
        )
        assert await _marks(db) == [nov(25)]
        # …and "убрать" takes it away again.
        await client.click_button("Убрать отметку 25 ноября 2026")
        assert client.last_text() == (
            f"{ru.CYCLE_REMOVED.format(date='25 ноября 2026')}\n\n{ru.CYCLE_NONE}"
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
        await client.send("28.10-01.11, 24.11")  # still waiting for dates
        assert client.last_text() == "\n".join(
            [
                ru.CYCLE_MARKED_PERIOD.format(period="28 октября 2026 – 1 ноября 2026"),
                ru.CYCLE_MARKED.format(date="24 ноября 2026"),
                "",
                ru.CYCLE_STATUS_PERIOD.format(day=5, start="24 ноября 2026"),
            ]
        )
        await client.send("24.11")  # no longer waiting: an ordinary diary note
        assert client.last_text() == ru.NOTE_SAVED
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("24.11")
        assert client.last_text().startswith(ru.CYCLE_EXISTS.format(date="24 ноября 2026"))
        # The same first day again, now with its last day: the end is filled in.
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("24.11-27.11")
        assert client.last_text().startswith(
            ru.CYCLE_MARKED_PERIOD.format(period="24–27 ноября 2026")
        )
    assert await _periods(db) == [
        (date(2026, 10, 28), nov(1), None),
        (nov(24), nov(27), None),
    ]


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
        assert ru.BTN_CYCLE_ENDED_TODAY not in _buttons(client)  # far too late for that
        await client.send("/week")
    assert "день цикла" not in client.documents()[-1].document.data.decode()


# --- /cycle: the last day -----------------------------------------------------------------
async def test_marking_the_end_by_hand(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(24), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
    with time_machine.travel(noon(27), tick=False):
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_ENDED_YESTERDAY)  # shorter than the default
        ended = ru.CYCLE_MARKED_PERIOD.format(period="24–26 ноября 2026")
        status = ru.CYCLE_STATUS_ENDED.format(day=4, period="24–26 ноября 2026")
        assert client.last_text() == f"{ended}\n\n{status}"
        # Once marked, it can still be corrected for a while.
        assert ru.BTN_CYCLE_ENDED_TODAY not in _buttons(client)
        await client.click_button(ru.BTN_CYCLE_END_OTHER)
        assert client.last_text() == ru.CYCLE_ASK_END
        await client.send("23.11")  # before the first day
        assert client.last_text() == ru.CYCLE_BAD_END.format(start="24 ноября 2026")
        await client.send("27.11")
        assert client.last_text().startswith(
            ru.CYCLE_MARKED_PERIOD.format(period="24–27 ноября 2026")
        )
    assert await _periods(db) == [(nov(24), nov(27), None)]


async def test_without_an_answer_the_period_counts_five_days(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(20), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
    with time_machine.travel(noon(28), tick=False):
        await client.send("/cycle")
        assert client.last_text() == ru.CYCLE_STATUS_UNMARKED.format(
            day=9, start="20 ноября 2026", days=5
        )
        await client.send("/week")
    week = client.documents()[-1].document.data.decode()
    assert "### Вт, 24 ноября 2026 · день цикла 5, месячные" in week
    assert "### Ср, 25 ноября 2026 · день цикла 6\n" in week
    opened = ru.CYCLE_PERIOD_OPEN.format(start="20 ноября 2026", days=5)
    assert ru.CYCLE_COVERAGE.format(periods=opened) in week


# --- the daily question -------------------------------------------------------------------
def _service(client: Any, db: Factory) -> CheckinScheduler:
    return CheckinScheduler(
        AsyncIOScheduler(timezone="UTC"),
        client.bot,
        db,
        extra_senders={PromptKind.CYCLE_END: send_cycle_end},
    )


async def _ask(client: Any, db: Factory, day: int, month: int = 11) -> list[str]:
    """Fire the daily job on that day; returns what the bot sent."""
    client.clear()
    user = await _user(db)
    with time_machine.travel(datetime(2026, month, day, 20, 30, tzinfo=UTC), tick=False):
        await _service(client, db).fire(user.id, PromptKind.CYCLE_END)
    return client.texts()


async def test_the_end_is_asked_about_from_day_five(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(24), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)

    assert await _ask(client, db, 27) == []  # day 4: nothing yet
    assert await _ask(client, db, 28) == [ru.CYCLE_END_ASK.format(day=5)]
    assert _buttons(client) == [
        ru.BTN_CYCLE_END_TODAY,
        ru.BTN_CYCLE_END_YESTERDAY,
        ru.BTN_CYCLE_NOT_YET,
    ]
    with time_machine.travel(datetime(2026, 11, 28, 21, tzinfo=UTC), tick=False):
        await client.click_button(ru.BTN_CYCLE_NOT_YET)
        assert client.last_text() == ru.CYCLE_NOT_YET
    assert await _periods(db) == [(nov(24), None, nov(28))]

    # Asked again the next day — and the day after, if there is no answer at all.
    assert await _ask(client, db, 29) == [ru.CYCLE_END_ASK.format(day=6)]
    assert await _ask(client, db, 30) == [ru.CYCLE_END_ASK.format(day=7)]
    with time_machine.travel(datetime(2026, 12, 1, 9, tzinfo=UTC), tick=False):
        # Answered the next morning: "вчера" on that message still means its yesterday.
        await client.click_button(ru.BTN_CYCLE_END_YESTERDAY)
        ended = ru.CYCLE_MARKED_PERIOD.format(period="24–29 ноября 2026")
        assert client.last_text().startswith(ended)
    assert await _periods(db) == [(nov(24), nov(29), None)]
    assert await _ask(client, db, 1, month=12) == []  # answered: no more questions

    async with db() as s:
        kinds = (await s.scalars(select(ScheduledPrompt.kind))).all()
    assert set(kinds) == {PromptKind.CYCLE_END}


async def test_not_yet_keeps_the_day_a_period_day(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(22), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
    for day in (26, 27):  # days 5 and 6: "ещё нет"
        await _ask(client, db, day)
        with time_machine.travel(datetime(2026, 11, day, 21, tzinfo=UTC), tick=False):
            await client.click_button(ru.BTN_CYCLE_NOT_YET)
    with time_machine.travel(noon(28), tick=False):
        await client.send("/week")
    week = client.documents()[-1].document.data.decode()
    assert "### Пт, 27 ноября 2026 · день цикла 6, месячные" in week
    assert "### Сб, 28 ноября 2026 · день цикла 7\n" in week  # not answered for yet


async def test_the_question_stops_after_day_ten(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(15), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)
    assert await _ask(client, db, 24) == [ru.CYCLE_END_ASK.format(day=10)]
    with time_machine.travel(datetime(2026, 11, 24, 21, tzinfo=UTC), tick=False):
        await client.click_button(ru.BTN_CYCLE_NOT_YET)
        assert client.last_text() == ru.CYCLE_NOT_YET_LAST
    assert await _ask(client, db, 25) == []
    # The end can still be set by hand.
    with time_machine.travel(noon(25), tick=False):
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_ENDED_YESTERDAY)
    assert await _periods(db) == [(nov(15), nov(24), None)]


async def test_no_question_when_it_would_be_out_of_place(make_client: Any, db: Factory) -> None:
    client = make_client()
    with time_machine.travel(noon(24), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_TODAY)

    # The end was marked before day 5.
    with time_machine.travel(noon(27), tick=False):
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_ENDED_TODAY)
    assert await _ask(client, db, 28) == []

    # A new period, but the feature is switched off.
    with time_machine.travel(noon(1, month=12), tick=False):
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("27.11")  # within 10 days of the 24th: the same period, moved
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("01.12")
    async with db() as s, s.begin():
        user = await s.scalar(select(User))
        assert user is not None
        user.cycle_enabled = False
    assert await _ask(client, db, 5, month=12) == []

    # Switched on again, but it is late evening: the bot stays quiet.
    async with db() as s, s.begin():
        user = await s.scalar(select(User))
        assert user is not None
        user.cycle_enabled, user.bedtime = True, time(21)
    assert await _ask(client, db, 5, month=12) == []


def test_the_job_exists_only_with_the_feature_on() -> None:
    user = User(
        timezone="UTC",
        morning_time=time(9, 30),
        evening_time=time(20, 45),
        reminders_enabled=True,
        cycle_enabled=False,
    )
    assert PromptKind.CYCLE_END not in planned_jobs(user, 120, 45)
    user.cycle_enabled = True
    job = planned_jobs(user, 120, 45)[PromptKind.CYCLE_END]
    fire = job.get_next_fire_time(None, datetime(2026, 11, 28, tzinfo=UTC))
    assert fire.time() == time(20, 30)  # a quarter of an hour before the evening check-in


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
        await client.send("27.10-31.10 24.11-27.11")
        await client.send("/week")
        week = client.documents()[-1].document.data.decode()
        await client.send("/export_all")
        dump = client.documents()[-1].document.data.decode()

    assert "цикл" not in before.lower()  # nothing about it until it is marked
    # The week is 22–28 Nov: the 22nd is day 27 of the cycle marked on 27 Oct.
    assert "### Вс, 22 ноября 2026 · день цикла 27\n_нет записей_" in week
    assert "### Пн, 23 ноября 2026 · день цикла 28\n" in week
    assert "### Вт, 24 ноября 2026 · день цикла 1, месячные" in week
    assert "### Чт, 26 ноября 2026 · день цикла 3, месячные\n\n**Утро**" in week
    assert "### Пт, 27 ноября 2026 · день цикла 4, месячные" in week
    assert "### Сб, 28 ноября 2026 · день цикла 5\n" in week  # the marked end was the 27th
    assert ru.CYCLE_COVERAGE.format(periods="27–31 октября 2026; 24–27 ноября 2026") in week
    assert ru.CYCLE_SESSION_NOTE not in week

    assert '"cycle_starts"' in dump and '"start_date": "2026-11-24"' in dump
    assert '"end_date": "2026-11-27"' in dump

    await client.send("/delete_me")
    await client.click_button(ru.BTN_DELETE_YES)
    assert await _marks(db) == []


async def test_the_session_brief_only_notes_that_there_was_a_period(
    make_client: Any, db: Factory
) -> None:
    """The owner's choice for what goes to a session: one line saying a period
    fell within these days — no dates, no day numbers."""
    client = make_client()
    with time_machine.travel(noon(26), tick=False):
        await client.send("/morning")
        await client.click_button("Хорошо")
        await client.click_button(ru.BTN_FINISH)
    with time_machine.travel(noon(28), tick=False):
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("27.10-31.10")
        await client.send("/session")  # 22–28 Nov: cycle days 27…, but no period days
        without = client.documents()[-1].document.data.decode()
        await client.click_button(ru.BTN_CLOSE)
        await client.send("/cycle")
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("24.11-27.11")
        await client.send("/session")
        brief = client.documents()[-1].document.data.decode()

    assert "цикл" not in without.lower() and "месячн" not in without.lower()
    assert f"\n\n{ru.CYCLE_SESSION_NOTE}\n\n## Что хочу обсудить" in brief
    assert "день цикла" not in brief and "Цикл:" not in brief
    assert "### Чт, 26 ноября 2026\n\n**Утро**" in brief  # a plain day header
    assert brief.lower().count("месячн") == 1  # the note, and nothing else
    assert "С прошлой сессии" not in brief  # and it is not mistaken for anything else


async def test_the_period_note_and_the_last_session_note_keep_apart(
    make_client: Any, db: Factory
) -> None:
    client = make_client()
    with time_machine.travel(noon(21), tick=False):
        await client.send("/session")
        await client.click_button(ru.BTN_SESSION_HELD)
        await client.send("Пробовать паузы между звонками")  # what to keep from the session
        assert client.last_text() == ru.SESSION_SAVED
    with time_machine.travel(noon(28), tick=False):
        await client.send("/session")
        plain = client.documents()[-1].document.data.decode()
        await client.click_button(ru.BTN_CLOSE)
        await _enable(client)
        await client.click_button(ru.BTN_CYCLE_OTHER)
        await client.send("24.11-27.11")
        await client.send("/session")
        brief = client.documents()[-1].document.data.decode()
    previous = "## С прошлой сессии\n\n«Пробовать паузы между звонками»"
    assert previous in plain and ru.CYCLE_SESSION_NOTE not in plain
    assert previous in brief and brief.count(ru.CYCLE_SESSION_NOTE) == 1


# --- an opt-in ----------------------------------------------------------------------------
class Spy:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, user: User) -> None:
        self.calls += 1


async def test_cycle_days_are_off_by_default(make_client: Any, db: Factory) -> None:
    """The bot is shared, and not every owner has a cycle: until it is turned
    on, nothing mentions it."""
    rescheduled = Spy()
    client = make_client(settings_changed=rescheduled)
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
        assert await _ask(client, db, 28) == []

        # Turned on in the settings: the scheduler is told, so the daily job appears.
        await client.send("/settings")
        await client.click_button(ru.BTN_SET_EXTRA)
        assert ru.FEATURE_CYCLE_HELP in client.last_text()
        await client.click_button(f"⬜ {ru.FEATURE_CYCLE}")
        assert (await _user(db)).cycle_enabled and rescheduled.calls == 1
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
        assert "· день цикла 1, месячные" in client.documents()[-1].document.data.decode()
        status = client.last_with_keyboard()  # the /cycle message with its buttons

        # …and off again: the mark stays, but nothing shows or reacts.
        await client.send("/settings")
        await client.click_button(ru.BTN_SET_EXTRA)
        await client.click_button(f"✅ {ru.FEATURE_CYCLE}")
        assert not (await _user(db)).cycle_enabled and rescheduled.calls == 2
        await client.send("/week")
        assert "цикл" not in client.documents()[-1].document.data.decode().lower()
        await client.send("/help")
        assert client.last_text() == ru.HELP
        client.session.requests.append(status)  # an old message's button
        await client.click_button(ru.BTN_CYCLE_YESTERDAY)
        assert client.last_text() == ru.CYCLE_OFF

        # "Включить" under /cycle tells the scheduler too.
        await client.click_button(ru.BTN_CYCLE_ENABLE)
        assert (await _user(db)).cycle_enabled and rescheduled.calls == 3
    assert await _marks(db) == [nov(28)]
