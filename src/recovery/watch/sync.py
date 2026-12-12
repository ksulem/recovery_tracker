"""Brings watch data into the bot: sleep sessions, daily steps and active
kilocalories, and the workouts the watch recorded.

Health Connect on the phone writes its scheduled export to Google Drive; a few
times a day the bot looks at that file's modification time and imports it when
it has changed. Nothing is sent anywhere and nothing is asked of the owner:
the import is silent, and a failed one only leaves the previous data in place.

Every export holds the phone's whole history, so the export is the source of
truth from its first day on: rows from that day onwards are replaced, older
rows (if Health Connect has since dropped them) are kept.
"""

import asyncio
import logging
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from recovery.clock import utcnow
from recovery.db.models import User, WatchDailySteps, WatchSleepSession, WatchWorkout
from recovery.watch.drive import DriveError, DriveFile
from recovery.watch.health_connect import Export, UnsupportedExport, extract_db, read_export

logger = logging.getLogger(__name__)

DEFAULT_PACKAGE = "com.xiaomi.wearable"  # Mi Fitness


class Source(Protocol):
    """Where the export file comes from (Google Drive; a local file in tests)."""

    async def modified(self) -> datetime: ...

    async def download(self, dest: Path) -> None: ...


@dataclass(frozen=True)
class WatchSetup:
    source: Source
    package: str = DEFAULT_PACKAGE

    @classmethod
    def from_env(
        cls, file_id: str | None, credentials_b64: str | None, package: str
    ) -> "WatchSetup | None":
        """None unless both the file id and the key are set: the feature is optional."""
        if not file_id or not credentials_b64:
            return None
        return cls(DriveFile(credentials_b64, file_id), package)


class Outcome(StrEnum):
    UPDATED = "updated"
    UNCHANGED = "unchanged"  # the file on Drive is the one already imported
    EMPTY = "empty"  # readable, but nothing from the watch's app in it


@dataclass(frozen=True)
class SyncResult:
    outcome: Outcome
    file_modified: datetime
    sleep_until: date | None  # the last morning there is sleep data for
    steps_until: date | None


class WatchSyncError(Exception):
    """``reason``: 'credentials', 'access', 'unavailable' or 'format'."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def _read(zip_path: Path, workdir: Path, package: str) -> Export:
    return read_export(extract_db(zip_path, workdir), package)


async def _latest(session: AsyncSession, user: User) -> tuple[date | None, date | None]:
    sleep_until = await session.scalar(
        select(func.max(WatchSleepSession.wake_date)).where(WatchSleepSession.user_id == user.id)
    )
    steps_until = await session.scalar(
        select(func.max(WatchDailySteps.local_date)).where(
            WatchDailySteps.user_id == user.id, WatchDailySteps.steps.is_not(None)
        )
    )
    return sleep_until, steps_until


async def store(session: AsyncSession, user: User, export: Export) -> None:
    first = export.first_date
    if first is None:
        return
    await session.execute(
        delete(WatchSleepSession).where(
            WatchSleepSession.user_id == user.id,
            WatchSleepSession.local_start >= datetime.combine(first, time.min),
        )
    )
    await session.execute(
        delete(WatchDailySteps).where(
            WatchDailySteps.user_id == user.id, WatchDailySteps.local_date >= first
        )
    )
    await session.execute(
        delete(WatchWorkout).where(
            WatchWorkout.user_id == user.id, WatchWorkout.local_date >= first
        )
    )
    now = utcnow()
    session.add_all(
        WatchSleepSession(
            user_id=user.id,
            record_uid=s.uid,
            start_at_utc=s.start_utc,
            end_at_utc=s.end_utc,
            local_start=s.local_start,
            local_end=s.local_end,
            wake_date=s.local_end.date(),
            has_stages=s.has_stages,
            asleep_minutes=s.asleep_minutes,
            awake_minutes=s.awake_minutes,
            source_package=export.package,
            imported_at_utc=now,
        )
        for s in export.sleep
    )
    # One row per day: steps and active kilocalories, either of which can be absent.
    steps = {d.local_date: d.steps for d in export.steps}
    energy = {e.local_date: e.active_kcal for e in export.energy}
    session.add_all(
        WatchDailySteps(
            user_id=user.id,
            local_date=day,
            steps=steps.get(day),
            active_kcal=energy.get(day),
            source_package=export.package,
            imported_at_utc=now,
        )
        for day in sorted(steps.keys() | energy.keys())
    )
    session.add_all(
        WatchWorkout(
            user_id=user.id,
            record_uid=w.uid,
            start_at_utc=w.start_utc,
            end_at_utc=w.end_utc,
            local_start=w.local_start,
            local_end=w.local_end,
            local_date=w.local_start.date(),
            exercise_type=w.exercise_type,
            title=w.title,
            source_package=export.package,
            imported_at_utc=now,
        )
        for w in export.workouts
    )
    await session.flush()


async def sync(
    session: AsyncSession, user: User, setup: WatchSetup, *, force: bool = False
) -> SyncResult:
    """Import the export if it changed since the last import (or ``force``)."""
    try:
        modified = await setup.source.modified()
        if not force and user.watch_file_modified_utc == modified:
            return SyncResult(Outcome.UNCHANGED, modified, *await _latest(session, user))
        with tempfile.TemporaryDirectory(prefix="watch-") as tmp:
            zip_path = Path(tmp) / "export.zip"
            await setup.source.download(zip_path)
            # Unzipping and reading SQLite block: keep them off the event loop.
            export = await asyncio.to_thread(_read, zip_path, Path(tmp), setup.package)
    except DriveError as exc:
        raise WatchSyncError(exc.reason, str(exc)) from exc
    except UnsupportedExport as exc:
        raise WatchSyncError("format", str(exc)) from exc
    await store(session, user, export)
    user.watch_file_modified_utc = modified
    user.watch_imported_at_utc = utcnow()
    await session.flush()
    outcome = Outcome.UPDATED if export.first_date is not None else Outcome.EMPTY
    return SyncResult(outcome, modified, *await _latest(session, user))


async def sync_all(session_factory: async_sessionmaker[AsyncSession], setup: WatchSetup) -> None:
    """The scheduled job. Never raises and never messages the owner."""
    async with session_factory() as session:
        users = list((await session.scalars(select(User))).all())
        for user in users:
            try:
                result = await sync(session, user, setup)
                await session.commit()
                logger.info("watch sync: %s", result.outcome)
            except WatchSyncError as exc:
                await session.rollback()
                logger.warning("watch sync failed: %s", exc.reason)
            except Exception:
                await session.rollback()
                logger.exception("watch sync failed")
