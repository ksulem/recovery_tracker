"""/week export and the psychologist session brief (v0: facts only)."""

import html
import uuid
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from recovery import therapy
from recovery.clock import local_today, utcnow
from recovery.cycle import parse_day
from recovery.db.models import DiscussionItem, TherapySession, User
from recovery.domain import DiscussionStatus
from recovery.reports.digest import (
    coverage_line,
    day_review_line,
    fmt_date,
    fmt_period,
    last_session,
    open_discussion_items,
    reserve_count_line,
    session_brief,
    week_markdown,
)
from recovery.telegram.callbacks import SessionCb, SessionDayCb
from recovery.telegram.keyboards import build
from recovery.texts import ru

MAX_ITEMS_IN_MESSAGE = 20
MAX_ITEM_CHARS = 300
MAX_MOVE_BACK_DAYS = 92  # how far back a session mark can be moved


class SessionStates(StatesGroup):
    note = State()
    move = State()  # waiting for another date for a session mark


def _date(day: date) -> str:
    return fmt_date(day, with_weekday=False)


def _mark_keyboard(day: date) -> InlineKeyboardMarkup:
    return build(
        [
            [
                (ru.BTN_SESSION_MOVE, SessionDayCb(op="move", d=day.isoformat()).pack()),
                (ru.BTN_SESSION_UNDO, SessionDayCb(op="undo", d=day.isoformat()).pack()),
            ]
        ]
    )


def _clip(text: str) -> str:
    return text if len(text) <= MAX_ITEM_CHARS else text[: MAX_ITEM_CHARS - 1] + "…"


async def send_session_brief(bot: Bot, session: AsyncSession, user: User) -> None:
    """Used by /session and by the scheduler before the session."""
    brief = await session_brief(session, user)
    lines = [
        ru.SESSION_TITLE.format(period=fmt_period(brief.start, brief.end)),
        coverage_line(brief.digest),
        *([reserve] if (reserve := reserve_count_line(brief.digest)) else []),
        *([review] if (review := day_review_line(brief.digest)) else []),
        "",
    ]
    if brief.items:
        lines.append(ru.SESSION_ITEMS_TITLE)
        lines += [f"• {html.escape(_clip(i.text))}" for i in brief.items[:MAX_ITEMS_IN_MESSAGE]]
        if len(brief.items) > MAX_ITEMS_IN_MESSAGE:
            lines.append(f"… и ещё {len(brief.items) - MAX_ITEMS_IN_MESSAGE} — в файле")
    else:
        lines.append(ru.SESSION_NO_ITEMS)
    if brief.previous_note:
        lines += ["", ru.SESSION_PREVIOUS_NOTE.format(note=html.escape(_clip(brief.previous_note)))]
    lines += ["", ru.SESSION_FILE_HINT]
    # The button carries the day of this brief: pressed later, under an old
    # brief, it marks the session that brief was made for — not today.
    rows = [
        [
            (ru.BTN_SESSION_HELD, SessionDayCb(op="held", d=brief.end.isoformat()).pack()),
            (ru.BTN_CLOSE, SessionCb(op="close").pack()),
        ]
    ]
    previous = await last_session(session, user)
    if previous is not None:
        day = previous.session_date
        rows.append(
            [
                (
                    ru.BTN_LAST_SESSION.format(date=_date(day)),
                    SessionDayCb(op="show", d=day.isoformat()).pack(),
                )
            ]
        )
    keyboard = build(rows)
    await bot.send_message(user.telegram_id, "\n".join(lines), reply_markup=keyboard)
    await bot.send_document(
        user.telegram_id,
        BufferedInputFile(brief.markdown.encode(), filename=brief.filename),
    )


async def cmd_week(message: Message, bot: Bot, session: AsyncSession, user: User) -> None:
    filename, text = await week_markdown(session, user)
    end = local_today(user.timezone)
    await bot.send_document(
        user.telegram_id,
        BufferedInputFile(text.encode(), filename=filename),
        caption=f"Неделя {fmt_period(end - timedelta(days=6), end)}",
    )


async def cmd_session(message: Message, bot: Bot, session: AsyncSession, user: User) -> None:
    await send_session_brief(bot, session, user)


async def _ask_note(bot: Bot, user: User, state: FSMContext) -> None:
    await state.set_state(SessionStates.note)
    await bot.send_message(
        user.telegram_id,
        ru.SESSION_NOTE_PROMPT,
        reply_markup=build([[(ru.BTN_SKIP, SessionCb(op="skipnote").pack())]]),
    )


async def _held(bot: Bot, session: AsyncSession, user: User, state: FSMContext, day: date) -> None:
    held = await therapy.mark_held(session, user, day)
    await state.update_data(therapy_session_id=str(held.id))
    await bot.send_message(
        user.telegram_id,
        ru.SESSION_MARKED.format(date=_date(held.session_date)),
        reply_markup=_mark_keyboard(held.session_date),
    )
    if await open_discussion_items(session, user):
        await bot.send_message(
            user.telegram_id,
            ru.SESSION_ITEMS_QUESTION,
            reply_markup=build(
                [
                    [(ru.BTN_ALL_DISCUSSED, SessionCb(op="all").pack())],
                    [(ru.BTN_KEEP_OPEN, SessionCb(op="keep").pack())],
                ]
            ),
        )
        return
    await _ask_note(bot, user, state)


async def on_session_button(
    cb: CallbackQuery,
    callback_data: SessionCb,
    bot: Bot,
    session: AsyncSession,
    user: User,
    state: FSMContext,
) -> None:
    await cb.answer()
    if cb.message is not None:
        await cb.message.edit_reply_markup(reply_markup=None)  # type: ignore[union-attr]
    op = callback_data.op
    if op == "close":
        return
    if op == "held":
        # A brief sent before the button carried its day: the day it was sent on.
        today = local_today(user.timezone)
        day = today
        if isinstance(cb.message, Message):
            day = min(today, cb.message.date.astimezone(ZoneInfo(user.timezone)).date())
        await _held(bot, session, user, state, day)
        return
    if op == "all":
        raw_id = (await state.get_data()).get("therapy_session_id")
        session_id = uuid.UUID(raw_id) if raw_id else None
        await session.execute(
            update(DiscussionItem)
            .where(
                DiscussionItem.user_id == user.id,
                DiscussionItem.status == DiscussionStatus.OPEN,
            )
            .values(
                status=DiscussionStatus.DISCUSSED,
                session_id=session_id,
                resolved_at_utc=utcnow(),
            )
        )
        await _ask_note(bot, user, state)
        return
    if op == "keep":
        await _ask_note(bot, user, state)
        return
    if op == "skipnote":
        await state.set_state(None)
        await bot.send_message(user.telegram_id, ru.SESSION_NO_NOTE)


async def on_session_day_button(
    cb: CallbackQuery,
    callback_data: SessionDayCb,
    bot: Bot,
    session: AsyncSession,
    user: User,
    state: FSMContext,
) -> None:
    await cb.answer()
    op = callback_data.op
    today = local_today(user.timezone)
    try:
        day = min(today, date.fromisoformat(callback_data.d))
    except ValueError:
        day = today
    if op != "show" and cb.message is not None:  # "show" leaves the brief's buttons in place
        await cb.message.edit_reply_markup(reply_markup=None)  # type: ignore[union-attr]
    if op == "held":
        await _held(bot, session, user, state, day)
        return
    held = await therapy.session_on(session, user, day)
    if held is None:
        await bot.send_message(user.telegram_id, ru.SESSION_GONE)
        return
    if op == "show":
        await bot.send_message(
            user.telegram_id,
            ru.SESSION_MARKED.format(date=_date(day)),
            reply_markup=_mark_keyboard(day),
        )
        return
    in_flow = await state.get_state() in (SessionStates.note.state, SessionStates.move.state)
    if op == "undo":
        reopened = await therapy.unmark(session, user, held)
        if in_flow:  # the note being asked for belonged to this mark
            await state.set_state(None)
        text = ru.SESSION_UNDONE.format(date=_date(day))
        if reopened:
            text += ru.SESSION_UNDONE_ITEMS.format(count=reopened)
        await bot.send_message(user.telegram_id, text)
        return
    if op == "move":
        await state.update_data(
            session_move_id=str(held.id),
            session_move_back=await state.get_state() == SessionStates.note.state,
        )
        await state.set_state(SessionStates.move)
        await bot.send_message(user.telegram_id, ru.SESSION_MOVE_PROMPT)


async def on_session_move_date(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    data = await state.get_data()
    raw_id = data.get("session_move_id")
    held = await session.get(TherapySession, uuid.UUID(raw_id)) if raw_id else None
    if held is None or held.user_id != user.id:
        await state.set_state(None)
        await message.answer(ru.SESSION_GONE)
        return
    today = local_today(user.timezone)
    day = parse_day(message.text or "", today)
    # "13.11" typed on the 12th reads as last year's: a slip, not a session.
    if day is None or (today - day).days > MAX_MOVE_BACK_DAYS:
        await message.answer(ru.SESSION_MOVE_UNCLEAR)  # still waiting: try again or /cancel
        return
    if not await therapy.move(session, user, held, day):
        await message.answer(ru.SESSION_MOVE_TAKEN.format(date=_date(day)))
        return
    # Back to the note that was being asked for when the date was questioned.
    await state.set_state(SessionStates.note if data.get("session_move_back") else None)
    await message.answer(ru.SESSION_MOVED.format(date=_date(day)), reply_markup=_mark_keyboard(day))


async def on_session_note(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    raw_id = (await state.get_data()).get("therapy_session_id")
    held = await session.get(TherapySession, uuid.UUID(raw_id)) if raw_id else None
    if held is not None and held.user_id == user.id:
        text = (message.text or "").strip()
        held.post_session_note = (
            f"{held.post_session_note}\n{text}" if held.post_session_note else text
        )
    await state.set_state(None)
    await message.answer(ru.SESSION_SAVED)


def make_router() -> Router:
    router = Router(name="reports")
    router.message.register(cmd_week, Command("week"))
    router.message.register(cmd_session, Command("session"))
    router.callback_query.register(on_session_button, SessionCb.filter())
    router.callback_query.register(on_session_day_button, SessionDayCb.filter())
    router.message.register(on_session_note, SessionStates.note, F.text, ~F.text.startswith("/"))
    router.message.register(
        on_session_move_date, SessionStates.move, F.text, ~F.text.startswith("/")
    )
    return router
