"""Marks of held psychologist sessions: put one, move it, take it back.

A mark belongs to a day, one per day. The next brief covers the period since
the latest mark, so a mark on the wrong day shifts every later brief — which is
why it can be moved or removed after the fact.
"""

from datetime import date, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from recovery.clock import utcnow
from recovery.db.models import DiscussionItem, TherapySession, User
from recovery.domain import DiscussionStatus

DEFAULT_PERIOD_DAYS = 7  # a brief without an earlier session covers the last week


async def session_on(session: AsyncSession, user: User, day: date) -> TherapySession | None:
    return await session.scalar(
        select(TherapySession)
        .where(TherapySession.user_id == user.id, TherapySession.session_date == day)
        .order_by(TherapySession.created_at_utc.desc())
        .limit(1)
    )


async def _period_start(session: AsyncSession, user: User, day: date) -> date:
    """The brief for a session on ``day`` starts at the session before it."""
    before = await session.scalar(
        select(TherapySession.session_date)
        .where(TherapySession.user_id == user.id, TherapySession.session_date < day)
        .order_by(TherapySession.session_date.desc())
        .limit(1)
    )
    return before or day - timedelta(days=DEFAULT_PERIOD_DAYS - 1)


async def mark_held(session: AsyncSession, user: User, day: date) -> TherapySession:
    """The mark for ``day``; pressing twice gives the same one."""
    held = await session_on(session, user, day)
    if held is not None:
        return held
    held = TherapySession(
        user_id=user.id,
        session_date=day,
        brief_period_start=await _period_start(session, user, day),
        brief_period_end=day,
        tz_name=user.timezone,
        created_at_utc=utcnow(),
    )
    session.add(held)
    await session.flush()
    return held


async def move(session: AsyncSession, user: User, held: TherapySession, day: date) -> bool:
    """False if another session is already marked on ``day``."""
    other = await session_on(session, user, day)
    if other is not None and other.id != held.id:
        return False
    held.session_date = day
    held.brief_period_start = await _period_start(session, user, day)
    held.brief_period_end = day
    await session.flush()
    return True


async def unmark(session: AsyncSession, user: User, held: TherapySession) -> int:
    """Remove the mark. Items closed as discussed in that session are open
    again; returns how many."""
    result = await session.execute(
        update(DiscussionItem)
        .where(DiscussionItem.user_id == user.id, DiscussionItem.session_id == held.id)
        .values(status=DiscussionStatus.OPEN, session_id=None, resolved_at_utc=None)
    )
    await session.delete(held)
    await session.flush()
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
