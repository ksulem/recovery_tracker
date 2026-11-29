"""Cycle context: the owner marks the first day of a period, the bot counts days.

The watch's app tracks the cycle but doesn't share it with Health Connect (it
has no permission for that category), so it can't arrive with the watch data.
Instead: one tap, once a cycle. The bot never asks about it and never reminds.

The day number is plain date arithmetic from the owner's own marks — a fact,
not a prediction. No phases, no forecast of the next period, no fertile
window: those would be estimates, and the reports show only what was recorded.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from recovery.clock import utcnow
from recovery.db.models import CycleStart, User

# Past this many days since the last mark the next one was most likely just not
# entered: the day number stops being shown rather than quietly going wrong.
MAX_CYCLE_DAY = 60
# Two first days this close are one period marked twice: the new mark replaces
# the old one (how a mis-tap is corrected).
SAME_PERIOD_DAYS = 10

_DATE = re.compile(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}|\d{4}))?$")
_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def cycle_day(starts: Sequence[date], day: date) -> int | None:
    """1 on a marked first day, 2 the day after…; None before the first mark
    or when the last mark is too old to go by."""
    earlier = [s for s in starts if s <= day]
    if not earlier:
        return None
    number = (day - max(earlier)).days + 1
    return number if number <= MAX_CYCLE_DAY else None


def _one_date(token: str, today: date) -> date | None:
    try:
        if match := _ISO.match(token):
            year, month, day = (int(g) for g in match.groups())
            return date(year, month, day)
        match = _DATE.match(token)
        if not match:
            return None
        day, month = int(match.group(1)), int(match.group(2))
        if match.group(3):
            year = int(match.group(3))
            return date(year + 2000 if year < 100 else year, month, day)
        # No year: the most recent such day that is not in the future.
        candidate = date(today.year, month, day)
        return candidate if candidate <= today else date(today.year - 1, month, day)
    except ValueError:
        return None


def parse_dates(text: str, today: date) -> list[date] | None:
    """ "24.11", "24.11.2026", "2026-11-24"; several separated by commas, spaces
    or new lines. None if anything is not a date or lies in the future."""
    tokens = [t for t in re.split(r"[,;\s]+", text.strip()) if t]
    days = [_one_date(token, today) for token in tokens]
    if not days or any(d is None or d > today for d in days):
        return None
    return sorted({d for d in days if d is not None})


async def starts(
    session: AsyncSession, user: User, since: date | None = None, until: date | None = None
) -> list[date]:
    stmt = select(CycleStart.start_date).where(CycleStart.user_id == user.id)
    if since is not None:
        stmt = stmt.where(CycleStart.start_date >= since)
    if until is not None:
        stmt = stmt.where(CycleStart.start_date <= until)
    return list((await session.scalars(stmt.order_by(CycleStart.start_date))).all())


class Outcome(StrEnum):
    ADDED = "added"
    MOVED = "moved"  # replaced a mark of the same period
    EXISTS = "exists"


@dataclass(frozen=True)
class Marked:
    outcome: Outcome
    day: date
    moved_from: date | None = None


async def mark(session: AsyncSession, user: User, day: date) -> Marked:
    window = timedelta(days=SAME_PERIOD_DAYS)
    near = await starts(session, user, since=day - window, until=day + window)
    if day in near:
        return Marked(Outcome.EXISTS, day)
    if near:
        await session.execute(
            delete(CycleStart).where(CycleStart.user_id == user.id, CycleStart.start_date.in_(near))
        )
    session.add(CycleStart(user_id=user.id, start_date=day, created_at_utc=utcnow()))
    await session.flush()
    if near:
        return Marked(Outcome.MOVED, day, min(near, key=lambda s: abs((s - day).days)))
    return Marked(Outcome.ADDED, day)


async def unmark(session: AsyncSession, user: User, day: date) -> bool:
    result = await session.execute(
        delete(CycleStart)
        .where(CycleStart.user_id == user.id, CycleStart.start_date == day)
        .returning(CycleStart.start_date)
    )
    return result.first() is not None
