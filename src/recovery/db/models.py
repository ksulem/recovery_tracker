"""ORM models.

Time convention (plan §2.1): every row that records *when* something happened
stores the UTC instant (``*_at_utc``), the owner's IANA timezone at write time
(``tz_name``) and two generated columns derived from them by Postgres:
``local_ts`` (wall clock) and ``local_date`` (the calendar day all daily and
weekly aggregates group by). Snapshotting ``tz_name`` keeps old days where they
were if the timezone later changes.

Closed vocabularies are TEXT + CHECK constraints built from ``recovery.domain``.
Skipped answers are NULL — never 0.
"""

import uuid
from datetime import date, datetime, time
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from recovery.clock import utcnow
from recovery.db.base import Base
from recovery.domain import (
    BatteryColor,
    CheckinStatus,
    CheckinType,
    Comparison,
    Confidence,
    ConsentKind,
    DayOutlook,
    DiscussionStatus,
    Effect,
    EpisodeChoice,
    EpisodeEffect,
    EpisodeKind,
    FlowVariant,
    InputType,
    Intensity,
    LoadCategory,
    MarkKind,
    Obligations,
    PartOfDay,
    PleasantDesire,
    PleasantEnergy,
    Preoccupation,
    PreSleepActivity,
    PressureSignal,
    PromptKind,
    PromptStatus,
    RecoveryActivity,
    Resource,
    SafetySource,
    SleepOnset,
    SleepQuality,
    Source,
    Symptom,
    ThoughtStatus,
)


def one_of(column: str, enum: type[StrEnum], name: str | None = None) -> CheckConstraint:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return CheckConstraint(f"{column} IN ({values})", name=name or f"{column}_valid")


def between(column: str, low: int, high: int) -> CheckConstraint:
    return CheckConstraint(f"{column} BETWEEN {low} AND {high}", name=f"{column}_range")


def utc_column(*, nullable: bool = False, default: bool = False) -> Mapped[Any]:
    return mapped_column(
        DateTime(timezone=True), nullable=nullable, default=utcnow if default else None
    )


def user_fk() -> Mapped[uuid.UUID]:
    # No single-column index: tables that are queried by user have a composite
    # (user_id, local_date) index, and there is only one user.
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)


class LocalTimeMixin:
    """``created_at_utc`` + ``tz_name`` → generated ``local_ts`` / ``local_date``."""

    created_at_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    tz_name: Mapped[str] = mapped_column(Text, nullable=False)

    @declared_attr
    def local_ts(cls) -> Mapped[datetime]:
        return mapped_column(
            DateTime(timezone=False),
            Computed("created_at_utc AT TIME ZONE tz_name", persisted=True),
        )

    @declared_attr
    def local_date(cls) -> Mapped[date]:
        return mapped_column(
            Date, Computed("(created_at_utc AT TIME ZONE tz_name)::date", persisted=True)
        )


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        between("session_weekday", 0, 6),
        between("session_brief_lead_hours", 0, 48),
        between("battery_reserve_pct", 0, 100),
        one_of("battery_color", BatteryColor),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    timezone: Mapped[str] = mapped_column(Text, nullable=False, default="UTC")
    morning_time: Mapped[time] = mapped_column(Time, nullable=False, default=time(9, 30))
    evening_time: Mapped[time] = mapped_column(Time, nullable=False, default=time(21, 0))
    reminders_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    quiet_hours_start: Mapped[time | None] = mapped_column(Time)
    quiet_hours_end: Mapped[time | None] = mapped_column(Time)
    store_transcripts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # Psychologist session: 0 = Monday … 6 = Sunday, local time.
    session_weekday: Mapped[int | None] = mapped_column(SmallInteger)
    session_time: Mapped[time | None] = mapped_column(Time)
    session_brief_lead_hours: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=3, server_default=text("3")
    )
    onboarding_completed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # "Battery" exercise: a subjective charge (%) the owner estimates herself —
    # the bot never computes one. The reserve is a line she chooses not to go below.
    battery_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    battery_reserve_pct: Mapped[int | None] = mapped_column(SmallInteger)
    battery_color: Mapped[str] = mapped_column(
        Text, nullable=False, default=BatteryColor.GREEN, server_default=text("'green'")
    )
    # Evening wind-down: an hour before bedtime the bot goes quiet and parks any
    # thought for later. Both optional: without them that behaviour is off.
    bedtime: Mapped[time | None] = mapped_column(Time)
    walk_time: Mapped[time | None] = mapped_column(Time)
    # Optional question sets the owner switched off (see flows.FEATURE_SETS).
    disabled_features: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    # Cycle days (see ``recovery.cycle``): off unless the owner turns it on.
    cycle_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Watch data (Health Connect export on Google Drive): which version of the
    # export file was imported last, and when. Both NULL until the first import.
    watch_file_modified_utc: Mapped[datetime | None] = utc_column(nullable=True)
    watch_imported_at_utc: Mapped[datetime | None] = utc_column(nullable=True)
    # Food diary snapshots (see ``recovery.foodlog``): which file was imported
    # last ("<file id>@<its modification time>"), and when.
    food_snapshot: Mapped[str | None] = mapped_column(Text)
    food_imported_at_utc: Mapped[datetime | None] = utc_column(nullable=True)
    created_at_utc: Mapped[datetime] = utc_column(default=True)


class Checkin(LocalTimeMixin, Base):
    __tablename__ = "checkins"
    __table_args__ = (
        one_of("checkin_type", CheckinType),
        one_of("status", CheckinStatus),
        between("physical_score", 0, 10),
        between("emotional_score", 0, 10),
        between("social_score", 0, 10),
        between("cognitive_score", 0, 10),
        between("overall_score", 0, 10),
        between("interest_score", 0, 5),
        between("battery_pct", 0, 100),
        between("battery_reserve_pct", 0, 100),
        one_of("sleep_quality", SleepQuality),
        one_of("comparison_to_morning", Comparison),
        one_of("day_outlook", DayOutlook),
        one_of("pleasant_desire", PleasantDesire),
        one_of("pleasant_energy", PleasantEnergy),
        one_of("flow_variant", FlowVariant),
        one_of("obligations", Obligations),
        one_of("preoccupation", Preoccupation),
        one_of("sleep_onset", SleepOnset),
        # At most one live morning and one live evening check-in per local day;
        # "start over" abandons the old one. Ad-hoc check-ins are unlimited.
        Index(
            "uq_checkins_daily",
            "user_id",
            "checkin_type",
            "local_date",
            unique=True,
            postgresql_where=text("status <> 'abandoned' AND checkin_type <> 'ad_hoc'"),
        ),
        Index("ix_checkins_user_date", "user_id", "local_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    checkin_type: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default=CheckinStatus.IN_PROGRESS)
    completed_at_utc: Mapped[datetime | None] = utc_column(nullable=True)

    physical_score: Mapped[int | None] = mapped_column(SmallInteger)
    emotional_score: Mapped[int | None] = mapped_column(SmallInteger)
    social_score: Mapped[int | None] = mapped_column(SmallInteger)
    cognitive_score: Mapped[int | None] = mapped_column(SmallInteger)
    overall_score: Mapped[int | None] = mapped_column(SmallInteger)
    interest_score: Mapped[int | None] = mapped_column(SmallInteger)
    # Self-estimated battery charge, 0–100 in steps of 10, and the reserve that
    # was set at that moment (a snapshot, like tz_name: later changes to the
    # reserve don't rewrite history).
    battery_pct: Mapped[int | None] = mapped_column(SmallInteger)
    battery_reserve_pct: Mapped[int | None] = mapped_column(SmallInteger)

    sleep_quality: Mapped[str | None] = mapped_column(Text)
    comparison_to_morning: Mapped[str | None] = mapped_column(Text)
    day_outlook: Mapped[str | None] = mapped_column(Text)
    pleasant_desire: Mapped[str | None] = mapped_column(Text)
    pleasant_energy: Mapped[str | None] = mapped_column(Text)
    expected_heavy_load: Mapped[str | None] = mapped_column(Text)
    tomorrow_note: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    # Week-2 hypothesis questions (evening) and sleep questions (morning).
    obligations: Mapped[str | None] = mapped_column(Text)
    preoccupation: Mapped[str | None] = mapped_column(Text)
    preoccupation_note: Mapped[str | None] = mapped_column(Text)
    pressure_note: Mapped[str | None] = mapped_column(Text)  # "другое" in the pressure question
    # "Другое" in the other lists, in the owner's own words.
    pre_sleep_note: Mapped[str | None] = mapped_column(Text)
    signs_note: Mapped[str | None] = mapped_column(Text)
    sleep_onset_note: Mapped[str | None] = mapped_column(Text)
    sleep_onset: Mapped[str | None] = mapped_column(Text)
    # NULL = the regular flow; 'short' = the late-evening version.
    flow_variant: Mapped[str | None] = mapped_column(Text)
    # Bedtime at the time of the check-in (snapshot), to report when the day
    # review happened relative to sleep even if the setting changes later.
    bedtime: Mapped[time | None] = mapped_column(Time)

    # question id -> "answered" | "skipped". Distinguishes "skipped" from
    # "never asked" (both leave the value NULL) and drives resume.
    question_status: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # question id -> raw choice answer (value or list of values). Drives
    # conditional and per-item questions; free text is not copied here.
    answers: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )


class CheckinSymptom(Base):
    __tablename__ = "checkin_symptoms"
    __table_args__ = (one_of("symptom", Symptom), one_of("source", Source))

    checkin_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("checkins.id", ondelete="CASCADE"), primary_key=True
    )
    symptom: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False, default=Source.BUTTON)


def _subset_of(column: str, enum: type[StrEnum]) -> CheckConstraint:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return CheckConstraint(f"{column} <@ ARRAY[{values}]::text[]", name=f"{column}_valid")


class DayEpisode(LocalTimeMixin, Base):
    """Something notable in the day and what it did: gave, took, both or
    neither — and, for "both", which resources it gave and which it took."""

    __tablename__ = "day_episodes"
    __table_args__ = (
        one_of("kind", EpisodeKind),
        one_of("effect", EpisodeEffect),
        one_of("choice", EpisodeChoice),
        one_of("source", Source),
        _subset_of("gave", Resource),
        _subset_of("took", Resource),
        UniqueConstraint("checkin_id", "kind", name="uq_day_episodes_checkin_kind"),
        Index("ix_day_episodes_user_date", "user_id", "local_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    checkin_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("checkins.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    effect: Mapped[str | None] = mapped_column(Text)  # NULL: not rated (cap or skipped)
    gave: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    took: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    choice: Mapped[str | None] = mapped_column(Text)
    # Own words for "Другое": the episode itself, and what else it gave / took.
    note: Mapped[str | None] = mapped_column(Text)
    gave_note: Mapped[str | None] = mapped_column(Text)
    took_note: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, nullable=False, default=Source.BUTTON)


class CheckinMark(Base):
    """Multi-select answers from small closed lists: pressure on oneself
    (evening) and what happened before sleep (morning)."""

    __tablename__ = "checkin_marks"
    __table_args__ = (
        one_of("kind", MarkKind),
        CheckConstraint(
            "(kind = 'pressure' AND value IN ("
            + ", ".join(f"'{v.value}'" for v in PressureSignal)
            + ")) OR (kind = 'pre_sleep' AND value IN ("
            + ", ".join(f"'{v.value}'" for v in PreSleepActivity)
            + "))",
            name="value_valid",
        ),
    )

    checkin_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("checkins.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, primary_key=True)


class Message(LocalTimeMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (
        one_of("input_type", InputType),
        Index("ix_messages_user_date", "user_id", "local_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    input_type: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[str | None] = mapped_column(Text)
    transcript_status: Mapped[str | None] = mapped_column(Text)
    raw_file_reference: Mapped[str | None] = mapped_column(Text)
    checkin_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("checkins.id", ondelete="SET NULL")
    )
    purge_after_utc: Mapped[datetime | None] = utc_column(nullable=True)


class LoadEvent(LocalTimeMixin, Base):
    __tablename__ = "load_events"
    __table_args__ = (
        one_of("category", LoadCategory),
        one_of("intensity", Intensity),
        one_of("occurred_part_of_day", PartOfDay),
        one_of("source", Source),
        one_of("confidence", Confidence),
        CheckConstraint("duration_minutes > 0", name="duration_positive"),
        Index("ix_load_events_user_date", "user_id", "local_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    checkin_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("checkins.id", ondelete="SET NULL")
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("messages.id", ondelete="SET NULL")
    )
    category: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    intensity: Mapped[str] = mapped_column(Text, nullable=False, default=Intensity.UNKNOWN)
    duration_minutes: Mapped[int | None] = mapped_column(Integer)
    occurred_at_utc: Mapped[datetime | None] = utc_column(nullable=True)
    occurred_part_of_day: Mapped[str] = mapped_column(
        Text, nullable=False, default=PartOfDay.UNKNOWN
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str | None] = mapped_column(Text)


class RecoveryEvent(LocalTimeMixin, Base):
    __tablename__ = "recovery_events"
    __table_args__ = (
        one_of("activity", RecoveryActivity),
        between("enjoyment", 0, 5),
        one_of("immediate_effect", Effect),
        one_of("next_morning_effect", Effect),
        one_of("source", Source),
        one_of("confidence", Confidence),
        Index("ix_recovery_events_user_date", "user_id", "local_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    checkin_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("checkins.id", ondelete="SET NULL")
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("messages.id", ondelete="SET NULL")
    )
    activity: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    enjoyment: Mapped[int | None] = mapped_column(SmallInteger)
    immediate_effect: Mapped[str] = mapped_column(Text, nullable=False, default=Effect.UNKNOWN)
    # Filled from the next morning's check-in — never guessed.
    next_morning_effect: Mapped[str] = mapped_column(Text, nullable=False, default=Effect.UNKNOWN)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str | None] = mapped_column(Text)


class DialogState(Base):
    """aiogram FSM storage, so a conversation survives restarts."""

    __tablename__ = "dialog_state"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    updated_at_utc: Mapped[datetime] = utc_column(default=True)


class ScheduledPrompt(Base):
    """One row per prompt per local day: guards against double sends and
    feeds "missed check-ins" in reports."""

    __tablename__ = "scheduled_prompts"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "local_date", name="uq_scheduled_prompts_daily"),
        one_of("kind", PromptKind),
        one_of("status", PromptStatus),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default=PromptStatus.SENDING)
    created_at_utc: Mapped[datetime] = utc_column(default=True)
    sent_at_utc: Mapped[datetime | None] = utc_column(nullable=True)


class TherapySession(LocalTimeMixin, Base):
    """A held psychologist session. The next brief covers the period since
    the latest ``session_date``."""

    __tablename__ = "therapy_sessions"
    __table_args__ = (Index("ix_therapy_sessions_user_date", "user_id", "session_date"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    brief_period_start: Mapped[date | None] = mapped_column(Date)
    brief_period_end: Mapped[date | None] = mapped_column(Date)
    brief_sent_at_utc: Mapped[datetime | None] = utc_column(nullable=True)
    post_session_note: Mapped[str | None] = mapped_column(Text)


class DiscussionItem(LocalTimeMixin, Base):
    """Something marked "обсудить на сессии"."""

    __tablename__ = "discussion_items"
    __table_args__ = (
        one_of("status", DiscussionStatus),
        Index("ix_discussion_items_user_status", "user_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    text: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("messages.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default=DiscussionStatus.OPEN)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("therapy_sessions.id", ondelete="SET NULL")
    )
    resolved_at_utc: Mapped[datetime | None] = utc_column(nullable=True)


class ParkedThought(LocalTimeMixin, Base):
    """A thought written down to be dealt with later ("на потом").

    Note: the ``text`` column shadows ``sqlalchemy.text`` inside this class body,
    hence ``sql_text`` for server defaults.
    """

    __tablename__ = "parked_thoughts"
    __table_args__ = (
        one_of("status", ThoughtStatus),
        Index("ix_parked_thoughts_user_status", "user_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # Insertion order: several thoughts parked from one message share a
    # timestamp, but must keep the order they were written in.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    user_id: Mapped[uuid.UUID] = user_fk()
    text: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("messages.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default=ThoughtStatus.OPEN)
    # Local date it was taken on the evening walk (one thought per day); cleared
    # once the owner answers "пусть полежит" — set means "что с ней?" is pending.
    taken_on: Mapped[date | None] = mapped_column(Date)
    postponed_count: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=sql_text("0")
    )
    session_suggested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sql_text("false")
    )
    discussion_item_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("discussion_items.id", ondelete="SET NULL")
    )
    resolved_at_utc: Mapped[datetime | None] = utc_column(nullable=True)


class WatchSleepSession(Base):
    """A sleep session recorded by the watch, as found in Health Connect's export.

    Local times come from the UTC offsets the device recorded, not from the
    owner's timezone setting. Reports group by ``wake_date``: a night belongs
    to the morning it ends in. ``has_stages`` is false for the short sessions
    a watch writes without a stage breakdown; then ``asleep_minutes`` is NULL —
    never a guess.
    """

    __tablename__ = "watch_sleep_sessions"
    __table_args__ = (
        UniqueConstraint("user_id", "record_uid"),
        Index("ix_watch_sleep_sessions_user_wake", "user_id", "wake_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    record_uid: Mapped[str] = mapped_column(Text, nullable=False)  # Health Connect's record id
    start_at_utc: Mapped[datetime] = utc_column()
    end_at_utc: Mapped[datetime] = utc_column()
    local_start: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    local_end: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    wake_date: Mapped[date] = mapped_column(Date, nullable=False)
    has_stages: Mapped[bool] = mapped_column(Boolean, nullable=False)
    asleep_minutes: Mapped[int | None] = mapped_column(Integer)
    awake_minutes: Mapped[int | None] = mapped_column(Integer)
    source_package: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at_utc: Mapped[datetime] = utc_column(default=True)


class WatchDailySteps(Base):
    """What the watch counted on one local day: steps and active kilocalories
    (one source only: steps from the phone and from the watch are never added
    together). Either can be missing for a day — then it is NULL, not 0."""

    __tablename__ = "watch_daily_steps"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    local_date: Mapped[date] = mapped_column(Date, primary_key=True)
    steps: Mapped[int | None] = mapped_column(Integer)
    active_kcal: Mapped[int | None] = mapped_column(Integer)
    source_package: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at_utc: Mapped[datetime] = utc_column(default=True)


class WatchWorkout(Base):
    """A workout the watch recorded, as found in Health Connect's export.

    Start and end are what the watch wrote: a recording started late covers
    only part of the class, and nothing here corrects it. ``local_date`` is
    the day the workout started on, by the offset the device recorded.
    """

    __tablename__ = "watch_workouts"
    __table_args__ = (
        UniqueConstraint("user_id", "record_uid"),
        Index("ix_watch_workouts_user_date", "user_id", "local_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    record_uid: Mapped[str] = mapped_column(Text, nullable=False)  # Health Connect's record id
    start_at_utc: Mapped[datetime] = utc_column()
    end_at_utc: Mapped[datetime] = utc_column()
    local_start: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    local_end: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    exercise_type: Mapped[int | None] = mapped_column(Integer)  # Health Connect's code
    title: Mapped[str | None] = mapped_column(Text)
    source_package: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at_utc: Mapped[datetime] = utc_column(default=True)


class FoodDay(Base):
    """One finished day of the owner's food diary, as its daily snapshot gives it.

    The diary is kept elsewhere (a spreadsheet); the bot only reads the totals.
    Values are estimates in part, so reports show them rounded. An empty cell
    is NULL — no data, not zero. ``workout`` is the owner's own description of
    the day's training, which the watch's record may cover only partly.
    """

    __tablename__ = "food_days"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    local_date: Mapped[date] = mapped_column(Date, primary_key=True)
    kcal_total: Mapped[float | None] = mapped_column(Float)
    protein_g: Mapped[float | None] = mapped_column(Float)
    fat_g: Mapped[float | None] = mapped_column(Float)
    carbs_g: Mapped[float | None] = mapped_column(Float)
    # kcal by meal: {"breakfast": 445.4, "lunch": 0, ...}; only the meals given.
    meals: Mapped[dict[str, float]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    workout: Mapped[str | None] = mapped_column(Text)
    source_file: Mapped[str] = mapped_column(Text, nullable=False)  # the snapshot's name
    imported_at_utc: Mapped[datetime] = utc_column(default=True)


class CycleStart(Base):
    """One period, marked by the owner (see ``recovery.cycle``): its first day
    and, once she marks it, its last. Without ``end_date`` the period is taken
    to last the default number of days; ``open_through`` is the last day she
    answered that it was still going."""

    __tablename__ = "cycle_starts"
    __table_args__ = (CheckConstraint("end_date >= start_date", name="end_not_before_start"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    start_date: Mapped[date] = mapped_column(Date, primary_key=True)
    end_date: Mapped[date | None] = mapped_column(Date)
    open_through: Mapped[date | None] = mapped_column(Date)
    created_at_utc: Mapped[datetime] = utc_column(default=True)


class Consent(Base):
    __tablename__ = "consents"
    __table_args__ = (one_of("kind", ConsentKind),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    granted_at_utc: Mapped[datetime] = utc_column(default=True)
    revoked_at_utc: Mapped[datetime | None] = utc_column(nullable=True)


class SafetyEvent(LocalTimeMixin, Base):
    """Only the fact that the crisis response was shown — never the text."""

    __tablename__ = "safety_events"
    __table_args__ = (one_of("source", SafetySource),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = user_fk()
    source: Mapped[str] = mapped_column(Text, nullable=False)
