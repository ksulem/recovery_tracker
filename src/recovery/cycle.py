"""Cycle context: the owner marks a period, the bot counts cycle days.

The watch's app tracks the cycle but doesn't share it with Health Connect (it
has no permission for that category), so it can't arrive with the watch data.
Instead the owner marks the first day herself — one tap, once a cycle.

A period also has an end. Unless marked, it is taken to last
``DEFAULT_PERIOD_DAYS``; from that day on the bot asks once a day whether it
has ended, until the owner says yes (or the question stops being useful). The
end can be set or corrected by hand at any time.

Everything shown is plain date arithmetic from the owner's own marks — a fact,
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
# How long a period is taken to last until its end is marked.
DEFAULT_PERIOD_DAYS = 5
# "Has it ended?" is asked from the default last day through this day of the
# period; after that the end stays unmarked unless the owner sets it herself.
ASK_END_UNTIL_DAY = 10
# /cycle offers to set or change the end for this long after the first day.
END_EDITABLE_DAYS = 15
# A range longer than this is a typo, not a period.
MAX_PERIOD_DAYS = 15

_DATE = re.compile(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}|\d{4}))?$")
_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DASH_BETWEEN_DAYS = re.compile(r"(?<=\d)\s*[–—-]\s*(?=\d)")


@dataclass(frozen=True)
class Period:
    start: date
    end: date | None = None  # marked by the owner
    open_through: date | None = None  # the last day she said it was still going

    @property
    def last_day(self) -> date:
        """The last day counted as a period day: the marked end; otherwise the
        default length, or longer if the owner said it hadn't ended yet."""
        if self.end is not None:
            return self.end
        default = self.start + timedelta(days=DEFAULT_PERIOD_DAYS - 1)
        return max(default, self.open_through or default)

    @property
    def days(self) -> int:
        return (self.last_day - self.start).days + 1


def cycle_day(starts: Sequence[date], day: date) -> int | None:
    """1 on a marked first day, 2 the day after…; None before the first mark
    or when the last mark is too old to go by."""
    earlier = [s for s in starts if s <= day]
    if not earlier:
        return None
    number = (day - max(earlier)).days + 1
    return number if number <= MAX_CYCLE_DAY else None


def period_on(periods: Sequence[Period], day: date) -> Period | None:
    """The period ``day`` falls into, if any."""
    earlier = [p for p in periods if p.start <= day]
    if not earlier:
        return None
    latest = max(earlier, key=lambda p: p.start)
    return latest if day <= latest.last_day else None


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


def _one_period(token: str, today: date) -> Period | None:
    single = _one_date(token, today)
    if single is not None:
        return Period(single) if single <= today else None
    if "-" not in token:
        return None
    # "24.11-28.11": try every dash as the one between the two days.
    for index, char in enumerate(token):
        if char != "-":
            continue
        start, end = _one_date(token[:index], today), _one_date(token[index + 1 :], today)
        if start is None or end is None:
            continue
        if start <= end <= today and (end - start).days < MAX_PERIOD_DAYS:
            return Period(start, end)
    return None


def parse_periods(text: str, today: date) -> list[Period] | None:
    """First days — "24.11", "24.11.2026", "2026-11-24" — optionally with the
    last day: "24.11-28.11". Several separated by commas, spaces or new lines.
    None if anything can't be read or lies in the future."""
    tokens = [t for t in re.split(r"[,;\s]+", _DASH_BETWEEN_DAYS.sub("-", text.strip())) if t]
    periods = [_one_period(token, today) for token in tokens]
    if not periods or any(p is None for p in periods):
        return None
    by_start = {p.start: p for p in periods if p is not None}
    return [by_start[start] for start in sorted(by_start)]


def parse_day(text: str, today: date) -> date | None:
    """One day, not in the future."""
    day = _one_date(text.strip(), today)
    return day if day is not None and day <= today else None


def _period(row: CycleStart) -> Period:
    return Period(row.start_date, row.end_date, row.open_through)


async def _rows(
    session: AsyncSession, user: User, since: date | None = None, until: date | None = None
) -> list[CycleStart]:
    stmt = select(CycleStart).where(CycleStart.user_id == user.id)
    if since is not None:
        stmt = stmt.where(CycleStart.start_date >= since)
    if until is not None:
        stmt = stmt.where(CycleStart.start_date <= until)
    return list((await session.scalars(stmt.order_by(CycleStart.start_date))).all())


async def periods(
    session: AsyncSession, user: User, since: date | None = None, until: date | None = None
) -> list[Period]:
    return [_period(row) for row in await _rows(session, user, since, until)]


class Outcome(StrEnum):
    ADDED = "added"
    MOVED = "moved"  # replaced a mark of the same period
    EXISTS = "exists"


@dataclass(frozen=True)
class Marked:
    outcome: Outcome
    period: Period
    moved_from: date | None = None


async def mark(session: AsyncSession, user: User, day: date, end: date | None = None) -> Marked:
    """Mark ``day`` as a first day, optionally with the period's last day."""
    window = timedelta(days=SAME_PERIOD_DAYS)
    near = await _rows(session, user, since=day - window, until=day + window)
    same = next((row for row in near if row.start_date == day), None)
    if same is not None:
        if end is None or end == same.end_date:
            return Marked(Outcome.EXISTS, _period(same))
        same.end_date, same.open_through = end, None
        await session.flush()
        return Marked(Outcome.ADDED, _period(same))
    moved_from = None
    if near:
        nearest = min(near, key=lambda row: abs((row.start_date - day).days))
        moved_from = nearest.start_date
        if end is None and nearest.end_date is not None and nearest.end_date >= day:
            end = nearest.end_date  # moving the first day keeps the marked end
        await session.execute(
            delete(CycleStart).where(
                CycleStart.user_id == user.id,
                CycleStart.start_date.in_([row.start_date for row in near]),
            )
        )
    row = CycleStart(user_id=user.id, start_date=day, end_date=end, created_at_utc=utcnow())
    session.add(row)
    await session.flush()
    return Marked(Outcome.MOVED if moved_from else Outcome.ADDED, _period(row), moved_from)


async def unmark(session: AsyncSession, user: User, day: date) -> bool:
    result = await session.execute(
        delete(CycleStart)
        .where(CycleStart.user_id == user.id, CycleStart.start_date == day)
        .returning(CycleStart.start_date)
    )
    return result.first() is not None


async def latest(session: AsyncSession, user: User, today: date) -> Period | None:
    rows = await _rows(session, user, until=today)
    return _period(rows[-1]) if rows else None


async def set_end(session: AsyncSession, user: User, start: date, end: date) -> Period | None:
    """Set or change the last day of the period that began on ``start``.
    None if there is no such period or the day can't be its end."""
    row = await session.get(CycleStart, (user.id, start))
    if row is None or not start <= end or (end - start).days >= MAX_PERIOD_DAYS:
        return None
    row.end_date, row.open_through = end, None
    await session.flush()
    return _period(row)


async def not_yet(session: AsyncSession, user: User, start: date, day: date) -> Period | None:
    """The owner said the period that began on ``start`` was still going on ``day``."""
    row = await session.get(CycleStart, (user.id, start))
    if row is None or row.end_date is not None or day < start:
        return None
    row.open_through = max(row.open_through or day, day)
    await session.flush()
    return _period(row)


def end_question_day(period: Period | None, today: date) -> int | None:
    """Which day of the period it is, if today is a day to ask "has it ended?":
    the end isn't marked, it is the default last day or later, the question
    hasn't been answered today, and it isn't too late to be worth asking."""
    if period is None or period.end is not None or period.open_through == today:
        return None
    number = (today - period.start).days + 1
    return number if DEFAULT_PERIOD_DAYS <= number <= ASK_END_UNTIL_DAY else None
