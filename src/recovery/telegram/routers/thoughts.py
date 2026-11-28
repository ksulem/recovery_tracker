"""Parked thoughts: /later, picking or reviewing them, the pre-walk offer.

The walk is also for unloading the brain after work, so the offer is light:
one thought, only on request, nothing to decide during the walk. What to do
with it can be marked whenever it suits: with the buttons under the walk
message, at the end of the evening check-in, or — if neither happened — in the
question that comes before the next walk's offer. Never in the morning.
"""

import html
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from recovery import thoughts, winddown
from recovery.clock import local_today
from recovery.db.models import ParkedThought, User
from recovery.domain import ThoughtStatus
from recovery.reports.digest import fmt_date
from recovery.telegram.callbacks import ThoughtCb
from recovery.telegram.keyboards import build, chunk
from recovery.telegram.routers.checkin import suggest_session
from recovery.texts import ru

LIST_LIMIT = 15


class ThoughtStates(StatesGroup):
    waiting = State()


def _parked_reply(user: User, count: int) -> str:
    if winddown.is_late(user):
        return ru.LATE_PARKED
    return ru.PARKED if count == 1 else ru.PARKED_MANY.format(count=count)


ACTION_LABELS = {
    thoughts.Action.DONE: ru.BTN_THOUGHT_DONE,
    thoughts.Action.LATER: ru.BTN_THOUGHT_LATER,
    thoughts.Action.SESSION: ru.BTN_THOUGHT_SESSION,
    thoughts.Action.DROP: ru.BTN_THOUGHT_DROP,
}


def _actions(thought: ParkedThought, op: str) -> list[list[tuple[str, str]]]:
    """The four things one can do with a thought, as two rows of buttons."""
    buttons = [
        (label, ThoughtCb(op=op, t=thought.id.hex, a=action).pack())
        for action, label in ACTION_LABELS.items()
    ]
    return chunk(buttons, 2)


def _resolved_text(thought: ParkedThought, action: str) -> str:
    return ru.THOUGHT_RESOLVED.format(text=html.escape(thought.text), result=ru.THOUGHT_ACK[action])


# --- the pre-walk offer (sent by the scheduler) ------------------------------------
def _offer_keyboard(after: ParkedThought | None = None) -> InlineKeyboardMarkup:
    take = ThoughtCb(op="take", t=after.id.hex if after is not None else "")
    return build(
        [[(ru.BTN_TAKE_ONE, take.pack()), (ru.BTN_JUST_WALK, ThoughtCb(op="walk").pack())]]
    )


async def send_pre_walk(bot: Bot, session: AsyncSession, user: User) -> bool:
    """Only if something is parked, and never in late mode."""
    if winddown.is_late(user):
        return False
    previous = await thoughts.pending_walk_thought(session, user, before=local_today(user.timezone))
    if previous is not None:
        # Taken on an earlier walk and never answered (no evening check-in
        # since): ask about it first instead of offering it again as if new.
        await bot.send_message(
            user.telegram_id,
            ru.PRE_WALK_PREVIOUS.format(text=html.escape(previous.text)),
            reply_markup=build(_actions(previous, "prev")),
        )
        return True
    count = await thoughts.count_open(session, user)
    if count == 0:
        return False
    await bot.send_message(
        user.telegram_id, ru.PRE_WALK.format(count=count), reply_markup=_offer_keyboard()
    )
    return True


def _walk_text(thought: ParkedThought) -> str:
    return ru.WALK_THOUGHT.format(text=html.escape(thought.text))


def _walk_keyboard(thought: ParkedThought) -> InlineKeyboardMarkup:
    # Nothing has to be decided on the walk: the buttons simply wait there, so
    # the thought can be closed afterwards without the evening check-in.
    return build(
        [
            *_actions(thought, "one"),
            [(ru.BTN_ANOTHER, ThoughtCb(op="other", t=thought.id.hex).pack())],
        ]
    )


# --- one thought: reviewing in order, or picked by number ----------------------------
def _review_text(thought: ParkedThought) -> str:
    return ru.THOUGHT_REVIEW.format(
        text=html.escape(thought.text), date=fmt_date(thought.local_date, with_weekday=False)
    )


def _review_keyboard(thought: ParkedThought) -> InlineKeyboardMarkup:
    return build(_actions(thought, "act"))  # then the next thought is shown


def _card_keyboard(thought: ParkedThought) -> InlineKeyboardMarkup:
    return build(_actions(thought, "one"))  # just this thought


def _list_keyboard(listed: list[ParkedThought]) -> InlineKeyboardMarkup:
    numbers = [
        (str(n), ThoughtCb(op="open", t=t.id.hex).pack()) for n, t in enumerate(listed, start=1)
    ]
    return build([*chunk(numbers, 5), [(ru.BTN_REVIEW, ThoughtCb(op="review").pack())]])


async def _show(cb: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None) -> None:
    if cb.message is None:
        return
    try:
        await cb.message.edit_text(text, reply_markup=keyboard)  # type: ignore[union-attr]
    except TelegramBadRequest:
        await cb.message.answer(text, reply_markup=keyboard)


# --- handlers ----------------------------------------------------------------------
async def cmd_later(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    user: User,
    state: FSMContext,
) -> None:
    if command.args and thoughts.split(command.args):
        parked = await thoughts.park(session, user, command.args)
        await message.answer(_parked_reply(user, len(parked)))
        return
    await state.set_state(ThoughtStates.waiting)
    if winddown.is_late(user):
        # Late: no list to read through, just a place to put the thought.
        await message.answer(ru.LATER_PROMPT_LATE)
        return
    open_ = await thoughts.open_thoughts(session, user, limit=LIST_LIMIT)
    if not open_:
        await message.answer(f"{ru.LATER_EMPTY}\n\n{ru.LATER_PROMPT}")
        return
    total = await thoughts.count_open(session, user)
    lines = [ru.LATER_LIST_TITLE.format(count=total)]
    lines += [f"{n}. {html.escape(t.text)}" for n, t in enumerate(open_, start=1)]
    if total > len(open_):
        lines.append(f"… и ещё {total - len(open_)}")
    lines += ["", ru.LATER_PICK_HINT, ru.LATER_PROMPT]
    await message.answer("\n".join(lines), reply_markup=_list_keyboard(open_))


async def on_later_text(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    parked = await thoughts.park(session, user, message.text or "")
    if not parked:
        await message.answer(ru.LATER_PROMPT)
        return
    await state.set_state(None)
    await message.answer(_parked_reply(user, len(parked)))


async def on_thought_button(
    cb: CallbackQuery,
    callback_data: ThoughtCb,
    bot: Bot,
    session: AsyncSession,
    user: User,
) -> None:
    op = callback_data.op
    current = await thoughts.get(session, user, callback_data.t) if callback_data.t else None

    if op == "walk":
        await cb.answer()
        await _show(cb, ru.JUST_WALK, None)
        return
    if op in ("take", "other"):
        if op == "other":
            chosen = await thoughts.take_for_walk(session, user, instead_of=current)
        else:
            chosen = await thoughts.take_for_walk(session, user, after=current)
        if chosen is None:
            await cb.answer(ru.NO_OTHER_THOUGHTS if op == "other" else ru.LATER_EMPTY)
            return
        await cb.answer()
        await _show(cb, _walk_text(chosen), _walk_keyboard(chosen))
        return
    if op == "review":
        await cb.answer()
        first = await thoughts.next_open_after(session, user, None)
        if first is None:
            await _show(cb, ru.LATER_EMPTY, None)
            return
        await _show(cb, _review_text(first), _review_keyboard(first))
        return
    is_open = current is not None and current.status == ThoughtStatus.OPEN
    if op == "prev":
        # The answer about an earlier walk's thought, then today's usual offer.
        parts: list[str] = []
        suggest = False
        if current is not None and is_open:
            suggest = await thoughts.resolve(
                session, user, current, thoughts.Action(callback_data.a)
            )
            await cb.answer(ru.THOUGHT_ACK[callback_data.a])
            parts.append(_resolved_text(current, callback_data.a))
        else:
            await cb.answer(ru.STALE_QUESTION)  # closed elsewhere in the meantime
        count = await thoughts.count_open(session, user)
        parts.append(ru.PRE_WALK.format(count=count) if count else ru.JUST_WALK)
        await _show(cb, "\n\n".join(parts), _offer_keyboard(after=current) if count else None)
        if suggest and current is not None:
            await suggest_session(bot, user, current)
        return
    if current is None or not is_open:
        await cb.answer(ru.STALE_QUESTION)
        if op == "one" and cb.message is not None:
            # A card of an already closed thought: don't leave dead buttons.
            with suppress(TelegramBadRequest):
                await cb.message.edit_reply_markup(reply_markup=None)  # type: ignore[union-attr]
        return
    if op == "open":
        # Picked by number: a card of its own, the list stays as it is.
        await cb.answer()
        if cb.message is not None:
            await cb.message.answer(_review_text(current), reply_markup=_card_keyboard(current))
        return
    if op == "one":
        suggest = await thoughts.resolve(session, user, current, thoughts.Action(callback_data.a))
        await cb.answer(ru.THOUGHT_ACK[callback_data.a])
        await _show(cb, _resolved_text(current, callback_data.a), None)
        if suggest:
            await suggest_session(bot, user, current)
        return
    if op == "act":
        suggest = await thoughts.resolve(session, user, current, thoughts.Action(callback_data.a))
        await cb.answer(ru.THOUGHT_ACK[callback_data.a])
        following = await thoughts.next_open_after(session, user, current)
        if following is None:
            await _show(cb, ru.REVIEW_DONE, None)
        else:
            await _show(cb, _review_text(following), _review_keyboard(following))
        if suggest:
            await suggest_session(bot, user, current)
        return
    if op == "ssn":
        await thoughts.resolve(session, user, current, thoughts.Action.SESSION)
        await cb.answer()
        await _show(cb, ru.THOUGHT_MOVED_TO_SESSION, None)
        return
    if op == "keep":
        await cb.answer()
        await _show(cb, ru.THOUGHT_KEPT, None)


def make_router() -> Router:
    router = Router(name="thoughts")
    router.message.register(cmd_later, Command("later"))
    router.callback_query.register(on_thought_button, ThoughtCb.filter())
    router.message.register(on_later_text, ThoughtStates.waiting, F.text, ~F.text.startswith("/"))
    return router
