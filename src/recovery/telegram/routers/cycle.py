"""/cycle — mark a period (its first day, and its last); see the cycle day.

An optional feature, off by default (the bot is shared, and not every owner
has a cycle to track): while it is off, /cycle only offers to turn it on and
nothing about it appears in the help, the settings summary or the reports.

The first day is marked on the owner's initiative, once a cycle; the bot never
reminds about it and never forecasts. The one thing it asks on its own is
whether the period has ended: once a day from its default last day (day 5),
until the owner says yes — the end can also be set or changed here by hand.
"""

from datetime import date, timedelta

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from recovery import cycle, winddown
from recovery.clock import local_today
from recovery.db.models import User
from recovery.reports.digest import fmt_cycle_period, fmt_date
from recovery.telegram.callbacks import CycleCb
from recovery.telegram.hooks import SettingsChanged
from recovery.telegram.keyboards import build
from recovery.texts import ru


class CycleStates(StatesGroup):
    waiting = State()  # first day(s), optionally with the last day
    waiting_end = State()  # the last day of the latest period


def _d(day: date) -> str:
    return fmt_date(day, with_weekday=False)


def _end_editable(period: cycle.Period, today: date) -> bool:
    return (today - period.start).days < cycle.END_EDITABLE_DAYS


def _end_buttons(period: cycle.Period, today: date) -> list[list[tuple[str, str]]]:
    """Ways to mark the end of ``period``; "вчера" only if that isn't before it began."""
    row = [(ru.BTN_CYCLE_ENDED_TODAY, CycleCb(op="end", d=today.isoformat()).pack())]
    yesterday = today - timedelta(days=1)
    if yesterday >= period.start:
        row.append(
            (ru.BTN_CYCLE_ENDED_YESTERDAY, CycleCb(op="end", d=yesterday.isoformat()).pack())
        )
    return [row]


async def _status(session: AsyncSession, user: User) -> tuple[str, InlineKeyboardMarkup]:
    today = local_today(user.timezone)
    period = await cycle.latest(session, user, today)
    start_rows = [
        [
            (ru.BTN_CYCLE_TODAY, CycleCb(op="today").pack()),
            (ru.BTN_CYCLE_YESTERDAY, CycleCb(op="yesterday").pack()),
        ],
        [(ru.BTN_CYCLE_OTHER, CycleCb(op="other").pack())],
    ]
    if period is None:
        return ru.CYCLE_NONE, build(start_rows)

    rows: list[list[tuple[str, str]]] = []
    if _end_editable(period, today):
        if period.end is None:
            rows += _end_buttons(period, today)
        rows.append([(ru.BTN_CYCLE_END_OTHER, CycleCb(op="endother").pack())])
    rows += start_rows
    undo = ru.BTN_CYCLE_UNDO.format(date=_d(period.start))
    rows.append([(undo, CycleCb(op="undo", d=period.start.isoformat()).pack())])

    number = cycle.cycle_day([period.start], today)
    if number is None:
        text = ru.CYCLE_STALE.format(start=_d(period.start), max=cycle.MAX_CYCLE_DAY)
    elif period.end is not None:
        text = ru.CYCLE_STATUS_ENDED.format(day=number, period=fmt_cycle_period(period))
        if today <= period.end:  # the marked last day is today
            text = ru.CYCLE_STATUS_PERIOD.format(day=number, start=_d(period.start))
    elif today <= period.last_day:
        text = ru.CYCLE_STATUS_PERIOD.format(day=number, start=_d(period.start))
    else:
        text = ru.CYCLE_STATUS_UNMARKED.format(day=number, start=_d(period.start), days=period.days)
    return text, build(rows)


def _result(marked: cycle.Marked) -> str:
    period = marked.period
    if marked.outcome == cycle.Outcome.EXISTS:
        return ru.CYCLE_EXISTS.format(date=_d(period.start))
    if marked.outcome == cycle.Outcome.MOVED and marked.moved_from is not None:
        return ru.CYCLE_MOVED.format(old=_d(marked.moved_from), new=_d(period.start))
    if period.end is not None:
        return ru.CYCLE_MARKED_PERIOD.format(period=fmt_cycle_period(period))
    return ru.CYCLE_MARKED.format(date=_d(period.start))


def _off_keyboard() -> InlineKeyboardMarkup:
    return build([[(ru.BTN_CYCLE_ENABLE, CycleCb(op="on").pack())]])


# --- the daily question (sent by the scheduler) -----------------------------------------
async def send_cycle_end(bot: Bot, session: AsyncSession, user: User) -> bool:
    """From the period's default last day on, once a day: "has it ended?".
    Not in late mode, and not once the owner has marked the end."""
    if not user.cycle_enabled or winddown.is_late(user):
        return False
    today = local_today(user.timezone)
    period = await cycle.latest(session, user, today)
    number = cycle.end_question_day(period, today)
    if period is None or number is None:
        return False
    rows = [
        [
            (ru.BTN_CYCLE_END_TODAY, CycleCb(op="end", d=today.isoformat()).pack()),
            (
                ru.BTN_CYCLE_END_YESTERDAY,
                CycleCb(op="end", d=(today - timedelta(days=1)).isoformat()).pack(),
            ),
        ],
        [(ru.BTN_CYCLE_NOT_YET, CycleCb(op="notyet", d=today.isoformat()).pack())],
    ]
    await bot.send_message(
        user.telegram_id, ru.CYCLE_END_ASK.format(day=number), reply_markup=build(rows)
    )
    return True


# --- handlers -----------------------------------------------------------------------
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
    settings_changed: SettingsChanged,
) -> None:
    await cb.answer()
    if cb.message is None:
        return
    await cb.message.edit_reply_markup(reply_markup=None)  # type: ignore[union-attr]
    op = callback_data.op
    if op == "on":
        user.cycle_enabled = True
        await settings_changed(user)  # schedules the daily "has it ended?" question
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
    if op == "endother":
        await state.set_state(CycleStates.waiting_end)
        await cb.message.answer(ru.CYCLE_ASK_END)
        return

    today = local_today(user.timezone)
    if op in ("end", "notyet"):
        try:
            day = date.fromisoformat(callback_data.d)
        except ValueError:
            return
        period = await cycle.latest(session, user, today)
        if period is None or period.end is not None or not period.start <= day <= today:
            await cb.message.answer(
                ru.CYCLE_END_STALE if period and period.end else ru.STALE_QUESTION
            )
            return
        if op == "notyet":
            await cycle.not_yet(session, user, period.start, day)
            asked_day = (day - period.start).days + 1
            last = asked_day >= cycle.ASK_END_UNTIL_DAY
            await cb.message.answer(ru.CYCLE_NOT_YET_LAST if last else ru.CYCLE_NOT_YET)
            return
        ended = await cycle.set_end(session, user, period.start, day)
        if ended is None:
            await cb.message.answer(ru.STALE_QUESTION)
            return
        outcome = ru.CYCLE_MARKED_PERIOD.format(period=fmt_cycle_period(ended))
    elif op == "undo":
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
    periods = cycle.parse_periods(message.text or "", local_today(user.timezone))
    if periods is None:
        await message.answer(ru.CYCLE_BAD_DATE)  # still waiting: try again or /cancel
        return
    await state.set_state(None)
    outcomes = [_result(await cycle.mark(session, user, p.start, p.end)) for p in periods]
    text, keyboard = await _status(session, user)
    await message.answer("\n".join([*outcomes, "", text]), reply_markup=keyboard)


async def on_cycle_end_date(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    if not user.cycle_enabled:
        await state.set_state(None)
        await message.answer(ru.CYCLE_OFF, reply_markup=_off_keyboard())
        return
    today = local_today(user.timezone)
    period = await cycle.latest(session, user, today)
    if period is None:
        await state.set_state(None)
        await message.answer(ru.CYCLE_NONE)
        return
    day = cycle.parse_day(message.text or "", today)
    ended = await cycle.set_end(session, user, period.start, day) if day is not None else None
    if ended is None:
        await message.answer(ru.CYCLE_BAD_END.format(start=_d(period.start)))  # still waiting
        return
    await state.set_state(None)
    text, keyboard = await _status(session, user)
    outcome = ru.CYCLE_MARKED_PERIOD.format(period=fmt_cycle_period(ended))
    await message.answer(f"{outcome}\n\n{text}", reply_markup=keyboard)


def make_router() -> Router:
    router = Router(name="cycle")
    router.message.register(cmd_cycle, Command("cycle"))
    router.callback_query.register(on_cycle_button, CycleCb.filter())
    not_command = ~F.text.startswith("/")
    router.message.register(on_cycle_dates, CycleStates.waiting, F.text, not_command)
    router.message.register(on_cycle_end_date, CycleStates.waiting_end, F.text, not_command)
    return router
