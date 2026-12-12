"""Brings the food diary's daily totals into the bot.

A few times a day the bot lists the snapshot folder, takes the newest
``days_*.csv`` and, if it is not the one already imported, reads it. The files
are only ever read. Nothing is asked of the owner and nothing is sent: the
import is silent, and a failed one only leaves the previous data in place.

A snapshot is the source of truth from its first day on: rows from that day
onwards are replaced (recent days can be corrected in a later snapshot), older
rows — if a snapshot ever stops carrying them — are kept.
"""

import logging
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Protocol

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from recovery.clock import utcnow
from recovery.db.models import FoodDay, User
from recovery.foodlog.snapshot import UnsupportedSnapshot, latest, read_days
from recovery.watch.drive import DriveError, DriveFolder, Entry

logger = logging.getLogger(__name__)


class Source(Protocol):
    """Where the snapshots are (a Google Drive folder; a local one in tests)."""

    async def entries(self) -> list[Entry]: ...

    async def read(self, file_id: str) -> bytes: ...


@dataclass(frozen=True)
class FoodSetup:
    source: Source

    @classmethod
    def from_env(cls, folder_id: str | None, credentials_b64: str | None) -> "FoodSetup | None":
        """None unless both the folder id and the key are set: the feature is optional."""
        if not folder_id or not credentials_b64:
            return None
        try:
            return cls(DriveFolder(credentials_b64, folder_id))
        except DriveError:
            logger.warning("food diary: the folder id is unusable; the import stays off")
            return None


class Outcome(StrEnum):
    UPDATED = "updated"
    UNCHANGED = "unchanged"  # the newest snapshot is the one already imported
    EMPTY = "empty"  # readable, but without a single day


@dataclass(frozen=True)
class SyncResult:
    outcome: Outcome
    file_name: str
    days: int  # days the bot now has
    until: date | None  # the last of them


class FoodSyncError(Exception):
    """``reason``: 'credentials', 'access', 'unavailable', 'format' or 'nofile'."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


async def _have(session: AsyncSession, user: User) -> tuple[int, date | None]:
    row = (
        await session.execute(
            select(func.count(), func.max(FoodDay.local_date)).where(FoodDay.user_id == user.id)
        )
    ).one()
    return int(row[0]), row[1]


async def sync(session: AsyncSession, user: User, setup: FoodSetup) -> SyncResult:
    """Import the newest snapshot unless it is the one already imported.
    Raises ``FoodSyncError`` — before anything is written."""
    try:
        entry = latest(await setup.source.entries())
        if entry is None:
            raise FoodSyncError("nofile")
        key = f"{entry.file_id}@{entry.modified.isoformat()}"
        if user.food_snapshot == key:
            return SyncResult(Outcome.UNCHANGED, entry.name, *await _have(session, user))
        rows = read_days(await setup.source.read(entry.file_id))
    except DriveError as exc:
        raise FoodSyncError(exc.reason, str(exc)) from exc
    except UnsupportedSnapshot as exc:
        raise FoodSyncError("format", str(exc)) from exc
    if rows:
        await session.execute(
            delete(FoodDay).where(FoodDay.user_id == user.id, FoodDay.local_date >= rows[0].day)
        )
        now = utcnow()
        session.add_all(
            FoodDay(
                user_id=user.id,
                local_date=row.day,
                kcal_total=row.kcal_total,
                protein_g=row.protein_g,
                fat_g=row.fat_g,
                carbs_g=row.carbs_g,
                meals=row.meals,
                workout=row.workout,
                source_file=entry.name,
                imported_at_utc=now,
            )
            for row in rows
        )
    user.food_snapshot = key
    user.food_imported_at_utc = utcnow()
    await session.flush()
    outcome = Outcome.UPDATED if rows else Outcome.EMPTY
    return SyncResult(outcome, entry.name, *await _have(session, user))


async def sync_all(session_factory: async_sessionmaker[AsyncSession], setup: FoodSetup) -> None:
    """The scheduled job. Never raises and never messages the owner."""
    async with session_factory() as session:
        users = list((await session.scalars(select(User))).all())
        for user in users:
            try:
                result = await sync(session, user, setup)
                await session.commit()
                logger.info("food diary sync: %s", result.outcome)
            except FoodSyncError as exc:
                await session.rollback()
                logger.warning("food diary sync failed: %s", exc.reason)
            except Exception:
                await session.rollback()
                logger.exception("food diary sync failed")
