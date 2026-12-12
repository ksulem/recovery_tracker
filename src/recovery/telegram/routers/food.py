"""/food — bring in the newest food-diary snapshot now and say how far it reaches.

The regular import runs on its own a few times a day and never writes to the
chat; this command is for setting the connection up and for checking it.
"""

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from recovery.db.models import User
from recovery.foodlog.sync import FoodSetup, FoodSyncError, Outcome, sync
from recovery.reports.digest import fmt_date
from recovery.texts import ru


async def cmd_food(
    message: Message, session: AsyncSession, user: User, food_setup: FoodSetup | None
) -> None:
    if food_setup is None:
        await message.answer(ru.FOOD_NOT_CONFIGURED)
        return
    try:
        result = await sync(session, user, food_setup)
    except FoodSyncError as exc:  # raised before anything is written
        await message.answer(ru.FOOD_ERRORS.get(exc.reason, ru.FOOD_ERRORS["unavailable"]))
        return
    if result.until is None:
        await message.answer(ru.FOOD_EMPTY.format(name=result.file_name))
        return
    text = ru.FOOD_UNCHANGED if result.outcome == Outcome.UNCHANGED else ru.FOOD_UPDATED
    await message.answer(
        text.format(
            name=result.file_name,
            days=result.days,
            until=fmt_date(result.until, with_weekday=False),
        )
    )


def make_router() -> Router:
    router = Router(name="food")
    router.message.register(cmd_food, Command("food"))
    return router
