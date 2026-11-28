"""/cycle — mark the first day of a period; see which cycle day it is.

An optional feature, off by default (the bot is shared, and not every owner
has a cycle to track): while it is off, /cycle only offers to turn it on and
nothing about it appears in the help, the settings summary or the reports.

Used once a cycle, on the owner's initiative. Nothing here is ever sent
unprompted: no reminders, no forecasts, no "it should have started by now".
"""

from datetime import date, timedelta

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from recovery import cycle
from recovery.clock import local_today
from recovery.db.models import User
from recovery.reports.digest import fmt_date
from recovery.telegram.callbacks import CycleCb
from recovery.telegram.keyboards import build
from recovery.texts import ru


class CycleStates(StatesGroup):
    waiting = State()


def _d(day: date) -> str:
    return fmt_date(day, with_weekday=False)


async def _status(session: AsyncSession, user: User) -> tuple[str, InlineKeyboardMarkup]:
    today = local_today(user.timezone)
    marks = await cycle.starts(session, user, until=today)
    rows = [
        [
            (ru.BTN_CYCLE_TODAY, CycleCb(op="today").pack()),
            (ru.BTN_CYCLE_YESTERDAY, CycleCb(op="yesterday").pack()),
        ],
        [(ru.BTN_CYCLE_OTHER, CycleCb(op="other").pack())],
    ]
    if not marks:
        return ru.CYCLE_NONE, build(rows)
    last = marks[-1]
    rows.append(
        [(ru.BTN_CYCLE_UNDO.format(date=_d(last)), CycleCb(op="undo", d=last.isoformat()).pack())]
    )
    number = cycle.cycle_day(marks, today)
    if number is None:
        return ru.CYCLE_STALE.format(start=_d(last), max=cycle.MAX_CYCLE_DAY), build(rows)
    return ru.CYCLE_STATUS.format(day=number, start=_d(last)), build(rows)


def _result(marked: cycle.Marked) -> str:
    if marked.outcome == cycle.Outcome.EXISTS:
        return ru.CYCLE_EXISTS.format(date=_d(marked.day))
    if marked.outcome == cycle.Outcome.MOVED and marked.moved_from is not None:
        return ru.CYCLE_MOVED.format(old=_d(marked.moved_from), new=_d(marked.day))
    return ru.CYCLE_MARKED.format(date=_d(marked.day))


def _off_keyboard() -> InlineKeyboardMarkup:
    return build([[(ru.BTN_CYCLE_ENABLE, CycleCb(op="on").pack())]])


async def cmd_cycle(message: Message, session: AsyncSession, user: User) -> None:
    if not user.cycle_enabled:
        await message.answer(ru.CYCLE_OFF, reply_markup=_off_keyboard())
        return
    text, keyboard = await _status(session, user)
    await message.answer(text, reply_markup=keyboard)


async def on_cycle_button(
    cb: CallbackQuery,
    callback_data: CycleCb,
    session: AsyncSession,
    user: User,
    state: FSMContext,
) -> None:
    await cb.answer()
    if cb.message is None:
        return
    await cb.message.edit_reply_markup(reply_markup=None)  # type: ignore[union-attr]
    op = callback_data.op
    if op == "on":
        user.cycle_enabled = True
        text, keyboard = await _status(session, user)
        await cb.message.answer(text, reply_markup=keyboard)
        return
    if not user.cycle_enabled:  # a button of an old message, pressed after turning it off
        await cb.message.answer(ru.CYCLE_OFF, reply_markup=_off_keyboard())
        return
    if op == "other":
        await state.set_state(CycleStates.waiting)
        await cb.message.answer(ru.CYCLE_ASK_DATE)
        return
    today = local_today(user.timezone)
    if op == "undo":
        try:
            day = date.fromisoformat(callback_data.d)
        except ValueError:
            return
        if not await cycle.unmark(session, user, day):
            await cb.message.answer(ru.STALE_QUESTION)
            return
        outcome = ru.CYCLE_REMOVED.format(date=_d(day))
    elif op in ("today", "yesterday"):
        day = today if op == "today" else today - timedelta(days=1)
        outcome = _result(await cycle.mark(session, user, day))
    else:
        return
    text, keyboard = await _status(session, user)
    await cb.message.answer(f"{outcome}\n\n{text}", reply_markup=keyboard)


async def on_cycle_dates(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    if not user.cycle_enabled:
        await state.set_state(None)
        await message.answer(ru.CYCLE_OFF, reply_markup=_off_keyboard())
        return
    days = cycle.parse_dates(message.text or "", local_today(user.timezone))
    if days is None:
        await message.answer(ru.CYCLE_BAD_DATE)  # still waiting: try again or /cancel
        return
    await state.set_state(None)
    outcomes = [_result(await cycle.mark(session, user, day)) for day in days]
    text, keyboard = await _status(session, user)
    await message.answer("\n".join([*outcomes, "", text]), reply_markup=keyboard)


def make_router() -> Router:
    router = Router(name="cycle")
    router.message.register(cmd_cycle, Command("cycle"))
    router.callback_query.register(on_cycle_button, CycleCb.filter())
    router.message.register(on_cycle_dates, CycleStates.waiting, F.text, ~F.text.startswith("/"))
    return router
