"""/watch — bring in the latest watch data now and say how far it reaches.

The regular import runs on its own a few times a day and never writes to the
chat; this command is for setting the connection up and for checking it.
"""

from datetime import date
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from recovery.db.models import User
from recovery.reports.digest import fmt_date
from recovery.texts import ru
from recovery.watch.sync import Outcome, WatchSetup, WatchSyncError, sync


def _day(value: date | None) -> str:
    return fmt_date(value, with_weekday=False) if value else ru.WATCH_NO_DATA_YET


async def cmd_watch(
    message: Message, session: AsyncSession, user: User, watch_setup: WatchSetup | None
) -> None:
    if watch_setup is None:
        await message.answer(ru.WATCH_NOT_CONFIGURED)
        return
    try:
        result = await sync(session, user, watch_setup)
    except WatchSyncError as exc:  # raised before anything is written
        await message.answer(ru.WATCH_ERRORS.get(exc.reason, ru.WATCH_ERRORS["unavailable"]))
        return
    if result.outcome == Outcome.EMPTY:
        await message.answer(ru.WATCH_EMPTY)
        return
    until = ru.WATCH_UNTIL.format(sleep=_day(result.sleep_until), steps=_day(result.steps_until))
    if result.outcome == Outcome.UNCHANGED:
        changed = result.file_modified.astimezone(ZoneInfo(user.timezone)).date()
        await message.answer(ru.WATCH_UNCHANGED.format(date=_day(changed), until=until))
        return
    await message.answer(ru.WATCH_UPDATED.format(until=until))


def make_router() -> Router:
    router = Router(name="watch")
    router.message.register(cmd_watch, Command("watch"))
    return router
