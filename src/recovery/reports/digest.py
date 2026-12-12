"""Factual day-by-day digest for /week and the psychologist session brief.

Rules (spec §7, §13): reflect exactly what was recorded; every dimension is
shown separately, never averaged; skipped answers are simply absent; missing
days are stated as such; no interpretation or conclusions.

Watch data (sleep sessions, steps), when connected, is shown next to the
answers under its own heading — as the device recorded it, never merged into
the answers and never counted as the owner's own record of a day.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from recovery import cycle, winddown
from recovery.battery import in_reserve
from recovery.clock import local_today
from recovery.db.models import (
    Checkin,
    CheckinMark,
    CheckinSymptom,
    DayEpisode,
    DiscussionItem,
    FoodDay,
    LoadEvent,
    Message,
    ParkedThought,
    RecoveryEvent,
    TherapySession,
    User,
    WatchDailySteps,
    WatchSleepSession,
    WatchWorkout,
)
from recovery.domain import (
    CheckinStatus,
    CheckinType,
    DiscussionStatus,
    InputType,
    MarkKind,
    ThoughtStatus,
)
from recovery.texts import ru

MONTHS_GENITIVE = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]

SCORES = [
    ("physical_score", "физический"),
    ("emotional_score", "эмоциональный"),
    ("social_score", "социальный"),
    ("cognitive_score", "когнитивный"),
    ("overall_score", "общее самочувствие"),
]


def fmt_date(d: date, with_weekday: bool = True) -> str:
    text = f"{d.day} {MONTHS_GENITIVE[d.month - 1]} {d.year}"
    return f"{ru.WEEKDAYS[d.weekday()]}, {text}" if with_weekday else text


def fmt_period(start: date, end: date) -> str:
    if start == end:
        return fmt_date(end, False)
    if start.year == end.year and start.month == end.month:
        return f"{start.day}–{end.day} {MONTHS_GENITIVE[end.month - 1]} {end.year}"
    return f"{fmt_date(start, False)} – {fmt_date(end, False)}"


@dataclass
class Day:
    date: date
    checkins: list[Checkin] = field(default_factory=list)
    symptoms: dict[uuid.UUID, list[str]] = field(default_factory=lambda: defaultdict(list))
    loads: dict[uuid.UUID | None, list[LoadEvent]] = field(
        default_factory=lambda: defaultdict(list)
    )
    recoveries: dict[uuid.UUID | None, list[RecoveryEvent]] = field(
        default_factory=lambda: defaultdict(list)
    )
    notes: list[Message] = field(default_factory=list)
    episodes: dict[uuid.UUID, list[DayEpisode]] = field(default_factory=lambda: defaultdict(list))
    marks: dict[tuple[uuid.UUID, str], list[str]] = field(default_factory=lambda: defaultdict(list))
    # Check-ins opened and finished without a single answer: not records of the
    # day, kept only because the evening one still says when the day was closed.
    blank: list[Checkin] = field(default_factory=list)
    # From the watch: sleep sessions that ended on this day, steps counted on it.
    sleep: list[WatchSleepSession] = field(default_factory=list)
    steps: int | None = None
    active_kcal: int | None = None
    workouts: list[WatchWorkout] = field(default_factory=list)  # that started on this day
    # The food diary's totals for the day, if the diary is connected.
    food: FoodDay | None = None
    # Counted from the owner's marks of a period's first day; None without them.
    cycle_day: int | None = None
    period: bool = False  # a day of the period itself

    @property
    def has_records(self) -> bool:
        """The owner's own records; watch data doesn't make a day "filled in"."""
        return bool(self.checkins or self.notes)

    @property
    def workout(self) -> str | None:
        """The day's training in a few words: the owner's own description from
        the food diary, else the spans the watch recorded. None: nothing recorded."""
        if self.food is not None and self.food.workout:
            return self.food.workout
        if self.workouts:
            spans = ", ".join(workout_span(w) for w in self.workouts)
            return ru.PAIR_WORKOUT_BY_WATCH.format(spans=spans)
        return None

    def sleep_before_noon(self) -> list[WatchSleepSession]:
        """The night that ended this morning (and any return to sleep before
        noon) — without afternoon and evening naps."""
        noon = datetime.combine(self.date, time(12))
        return [s for s in self.sleep if s.local_start < noon]

    def of_type(self, kind: CheckinType) -> list[Checkin]:
        return [c for c in self.checkins if c.checkin_type == kind]


@dataclass
class Digest:
    start: date
    end: date
    days: list[Day]
    # The periods the days' cycle numbers are counted from.
    cycle_periods: list[cycle.Period] = field(default_factory=list)

    @property
    def total_days(self) -> int:
        return len(self.days)

    @property
    def days_with_records(self) -> int:
        return sum(1 for d in self.days if d.has_records)

    def count(self, kind: CheckinType) -> int:
        return sum(len(d.of_type(kind)) for d in self.days)


def is_empty(c: Checkin) -> bool:
    """No question answered (skips and the "подробнее?" gate don't count) and no note."""
    answered = any(status == "answered" for status in (c.question_status or {}).values())
    return not answered and not c.notes


async def collect(session: AsyncSession, user: User, start: date, end: date) -> Digest:
    days = {start + timedelta(n): Day(start + timedelta(n)) for n in range((end - start).days + 1)}

    checkins = (
        await session.scalars(
            select(Checkin)
            .where(
                Checkin.user_id == user.id,
                Checkin.local_date.between(start, end),
                Checkin.status != CheckinStatus.ABANDONED,
            )
            .order_by(Checkin.created_at_utc)
        )
    ).all()
    # A check-in that was opened and left without a single answer says nothing:
    # it is not a record of the day and is not counted as a check-in.
    for c in checkins:
        if is_empty(c):
            days[c.local_date].blank.append(c)
    checkins = [c for c in checkins if not is_empty(c)]
    by_id = {c.id: c for c in checkins}
    for c in checkins:
        days[c.local_date].checkins.append(c)

    if by_id:
        for s in (
            await session.scalars(
                select(CheckinSymptom).where(CheckinSymptom.checkin_id.in_(by_id))
            )
        ).all():
            days[by_id[s.checkin_id].local_date].symptoms[s.checkin_id].append(s.symptom)
        for mark in (
            await session.scalars(select(CheckinMark).where(CheckinMark.checkin_id.in_(by_id)))
        ).all():
            day = days[by_id[mark.checkin_id].local_date]
            day.marks[(mark.checkin_id, mark.kind)].append(mark.value)
        for e in (
            await session.scalars(select(DayEpisode).where(DayEpisode.checkin_id.in_(by_id)))
        ).all():
            if e.checkin_id is not None:
                days[by_id[e.checkin_id].local_date].episodes[e.checkin_id].append(e)

    loads = (
        await session.scalars(
            select(LoadEvent)
            .where(LoadEvent.user_id == user.id, LoadEvent.local_date.between(start, end))
            .order_by(LoadEvent.created_at_utc)
        )
    ).all()
    for load in loads:
        days[load.local_date].loads[load.checkin_id].append(load)

    recoveries = (
        await session.scalars(
            select(RecoveryEvent)
            .where(RecoveryEvent.user_id == user.id, RecoveryEvent.local_date.between(start, end))
            .order_by(RecoveryEvent.created_at_utc)
        )
    ).all()
    for rec in recoveries:
        days[rec.local_date].recoveries[rec.checkin_id].append(rec)

    notes = (
        await session.scalars(
            select(Message)
            .where(
                Message.user_id == user.id,
                Message.local_date.between(start, end),
                Message.checkin_id.is_(None),
                Message.input_type == InputType.TEXT,
                Message.text.is_not(None),
            )
            .order_by(Message.created_at_utc)
        )
    ).all()
    for m in notes:
        days[m.local_date].notes.append(m)

    sleep = (
        await session.scalars(
            select(WatchSleepSession)
            .where(
                WatchSleepSession.user_id == user.id,
                WatchSleepSession.wake_date.between(start, end),
            )
            .order_by(WatchSleepSession.local_start)
        )
    ).all()
    for night in sleep:
        days[night.wake_date].sleep.append(night)
    steps = (
        await session.scalars(
            select(WatchDailySteps).where(
                WatchDailySteps.user_id == user.id, WatchDailySteps.local_date.between(start, end)
            )
        )
    ).all()
    for row in steps:
        days[row.local_date].steps = row.steps
        days[row.local_date].active_kcal = row.active_kcal
    workouts = (
        await session.scalars(
            select(WatchWorkout)
            .where(WatchWorkout.user_id == user.id, WatchWorkout.local_date.between(start, end))
            .order_by(WatchWorkout.local_start)
        )
    ).all()
    for workout in workouts:
        days[workout.local_date].workouts.append(workout)
    food = (
        await session.scalars(
            select(FoodDay).where(
                FoodDay.user_id == user.id, FoodDay.local_date.between(start, end)
            )
        )
    ).all()
    for entry in food:
        days[entry.local_date].food = entry

    # Cycle days are an opt-in: while off, nothing is shown even if marks exist.
    periods = (
        await cycle.periods(
            session, user, since=start - timedelta(days=cycle.MAX_CYCLE_DAY), until=end
        )
        if user.cycle_enabled
        else []
    )
    starts = [p.start for p in periods]
    for day in days.values():
        day.cycle_day = cycle.cycle_day(starts, day.date)
        day.period = day.cycle_day is not None and cycle.period_on(periods, day.date) is not None
    # Only the periods some day of the report is actually counted from.
    used = {
        day.date - timedelta(days=day.cycle_day - 1)
        for day in days.values()
        if day.cycle_day is not None
    }

    return Digest(
        start, end, [days[d] for d in sorted(days)], [p for p in periods if p.start in used]
    )


# --- rendering ---------------------------------------------------------------------
def _label(value: str, labels: dict[str, str]) -> str:
    """'другое' instead of the long button text 'Другое — опишу своими словами'."""
    return ru.OTHER_SHORT if value == "other" else labels.get(value, value).lower()


def _labels(values: list[str], labels: dict[str, str], note: str | None = None) -> str:
    """'раздражительность, другое: «…»' — the owner's own words after 'другое'."""
    parts = [_label(v, labels) for v in values if v != "other"]
    if "other" in values:
        parts.append(f"{ru.OTHER_SHORT}: «{note}»" if note else ru.OTHER_SHORT)
    return ", ".join(parts)


def _scores_line(c: Checkin) -> str | None:
    parts = [
        f"{name} {getattr(c, column)}" for column, name in SCORES if getattr(c, column) is not None
    ]
    return " · ".join(parts) if parts else None


def _charge(c: Checkin) -> str:
    text = f"{c.battery_pct}%"
    if in_reserve(c.battery_pct, c.battery_reserve_pct):
        text += f" ({ru.BATTERY_IN_RESERVE_MARK})"
    return text


def _marks_line(
    c: Checkin,
    day: Day,
    kind: str,
    qid: str,
    labels: dict[str, str],
    note: str | None = None,
) -> str | None:
    """Marked values; "ничего из этого" when that was the answer; None if skipped."""
    values = day.marks.get((c.id, kind), [])
    if values:
        return _labels(values, labels, note)
    if (c.answers or {}).get(qid) == ["none"]:
        return labels["none"].lower()
    return None


def pressure_label(value: str) -> str:
    return _label(value, ru.PRESSURE_LABELS)


def pressure_text(c: Checkin, values: list[str]) -> str | None:
    """'вина за отдых, другое: «…»'; 'ничего из этого'; None if not asked or skipped."""
    if not values:
        none = (c.answers or {}).get("press") == ["none"]
        return ru.PRESSURE_LABELS["none"].lower() if none else None
    return _labels(values, ru.PRESSURE_LABELS, c.pressure_note)


def episode_name(e: DayEpisode) -> str:
    if e.kind == "other":
        return f"{ru.OTHER_SHORT}: «{e.note}»" if e.note else ru.OTHER_SHORT
    return ru.EPISODE_LABELS[e.kind].lower()


def onset_text(c: Checkin) -> str | None:
    if not c.sleep_onset:
        return None
    text = ru.SLEEP_ONSET_LABELS[c.sleep_onset].lower()
    if c.sleep_onset == "other" and c.sleep_onset_note:
        text += f" («{c.sleep_onset_note}»)"
    return text


def episode_text(e: DayEpisode) -> str:
    """'общение с близкими — и то, и другое (дало: эмоционально; забрало: телу; по желанию)'."""
    text = episode_name(e)
    if e.effect:
        text += f" — {ru.EFFECT_LABELS[e.effect].lower()}"
    details = []
    if e.gave:
        details.append(f"дало: {_labels(e.gave, ru.RESOURCE_LABELS, e.gave_note)}")
    if e.took:
        details.append(f"забрало: {_labels(e.took, ru.RESOURCE_LABELS, e.took_note)}")
    if e.choice:
        details.append(ru.CHOICE_LABELS[e.choice].lower())
    if details:
        text += f" ({'; '.join(details)})"
    return text


def _ordered_episodes(c: Checkin, day: Day) -> list[DayEpisode]:
    order = (c.answers or {}).get("ep") or []
    episodes = day.episodes.get(c.id, [])
    return sorted(episodes, key=lambda e: order.index(e.kind) if e.kind in order else 99)


def _checkin_lines(c: Checkin, day: Day) -> list[str]:
    lines: list[str] = []
    if c.checkin_type == CheckinType.MORNING:
        head = []
        if c.sleep_quality:
            head.append(f"после сна: {ru.SLEEP_LABELS.get(c.sleep_quality, '?').lower()}")
        onset = onset_text(c)
        if onset:
            head.append(f"заснуть: {onset}")
        if c.battery_pct is not None:
            head.append(f"заряд: {_charge(c)}")
        if c.physical_score is not None:
            head.append(f"физическая энергия: {c.physical_score}/10")
        if c.pleasant_desire:
            head.append(f"желание приятного: {ru.DESIRE_LABELS[c.pleasant_desire].lower()}")
        if c.day_outlook:
            head.append(f"день: {ru.OUTLOOK_LABELS[c.day_outlook].lower()}")
        if head:
            lines.append(" · ".join(head))
        pre_sleep = _marks_line(
            c, day, MarkKind.PRE_SLEEP, "presleep", ru.PRE_SLEEP_LABELS, c.pre_sleep_note
        )
        if pre_sleep:
            lines.append(f"Перед сном: {pre_sleep}")
        if c.expected_heavy_load:
            lines.append(f"Ожидалось энергозатратное: «{c.expected_heavy_load}»")
    else:
        if c.comparison_to_morning:
            lines.append(
                f"По сравнению с утром: {ru.COMPARISON_LABELS[c.comparison_to_morning].lower()}"
            )
        if c.battery_pct is not None:
            lines.append(f"Заряд: {_charge(c)}")
        if c.checkin_type == CheckinType.AD_HOC and c.overall_score is not None:
            lines.append(f"Общее состояние: {c.overall_score}/10")
        if c.obligations:
            lines.append(f"Обязательств: {ru.OBLIGATIONS_LABELS[c.obligations].lower()}")
        episodes = _ordered_episodes(c, day)
        if episodes:
            lines.append("Эпизоды дня:")
            lines.extend(f"  - {episode_text(e)}" for e in episodes)
        elif (c.answers or {}).get("ep") == ["none"]:
            lines.append("Эпизоды дня: ничего особенного")
        if c.preoccupation:
            text = f"Занимает мысли: {ru.PREOCCUPATION_LABELS[c.preoccupation].lower()}"
            if c.preoccupation_note:
                text += f" — «{c.preoccupation_note}»"
            lines.append(text)
        loads = day.loads.get(c.id, [])
        if loads:
            lines.append(f"Забирало силы: {_labels([e.category for e in loads], ru.LOAD_LABELS)}")
        recs = day.recoveries.get(c.id, [])
        if recs:
            lines.append(f"Помогало: {_labels([e.activity for e in recs], ru.RECOVERY_LABELS)}")
        if c.pleasant_energy:
            lines.append(f"Силы на приятное: {ru.ENERGY_LABELS[c.pleasant_energy].lower()}")
        pressure = pressure_text(c, day.marks.get((c.id, MarkKind.PRESSURE), []))
        if pressure:
            lines.append(f"Давление на себя: {pressure}")
        scores = None if c.checkin_type == CheckinType.AD_HOC else _scores_line(c)
        if scores:
            lines.append(f"Ресурсы (0–10): {scores}")
        if c.interest_score is not None:
            lines.append(f"Интерес: {c.interest_score}/5")
        symptoms = day.symptoms.get(c.id, [])
        if symptoms:
            signs = _labels(symptoms, ru.SYMPTOM_LABELS, c.signs_note)
            lines.append(f"Признаки перегрузки: {signs}")
        if c.tomorrow_note:
            lines.append(f"На завтра: «{c.tomorrow_note}»")
    if c.notes:
        lines.append(f"Заметки: «{c.notes}»")
    return lines


def fmt_minutes(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    return f"{hours} ч {rest:02d} мин" if hours else f"{rest} мин"


def sleep_span(s: WatchSleepSession) -> str:
    return f"{s.local_start:%H:%M}–{s.local_end:%H:%M}"


def workout_span(w: WatchWorkout) -> str:
    return f"{w.local_start:%H:%M}–{w.local_end:%H:%M}"


def _thousands(value: float) -> str:
    return f"{round(value):,}".replace(",", " ")


def _round_kcal(value: float) -> int:
    """To tens: part of the diary is an estimate, a precise figure would mislead."""
    return int(round(value / 10) * 10)


def _food_block(day: Day, nutrition: bool) -> list[str]:
    """The food diary's day. Without ``nutrition`` only the training is shown."""
    food = day.food
    if food is None:
        return []
    lines = []
    if food.workout:
        lines.append(ru.FOOD_WORKOUT.format(text=food.workout))
    if nutrition:
        parts = []
        if food.kcal_total is not None:
            parts.append(ru.FOOD_KCAL.format(kcal=_thousands(_round_kcal(food.kcal_total))))
        for value, label in (
            (food.protein_g, ru.FOOD_PROTEIN),
            (food.fat_g, ru.FOOD_FAT),
            (food.carbs_g, ru.FOOD_CARBS),
        ):
            if value is not None:
                parts.append(label.format(grams=round(value)))
        if parts:
            lines.append(" · ".join(parts))
        meals = [
            f"{label} {_thousands(_round_kcal(food.meals[key]))}"
            for key, label in ru.FOOD_MEAL_LABELS.items()
            if food.meals.get(key)  # a meal with 0 kcal was not eaten: not listed
        ]
        if meals:
            lines.append(ru.FOOD_MEALS.format(meals=" · ".join(meals)))
    return ["", ru.FOOD_TITLE, *(f"- {line}" for line in lines)] if lines else []


def _watch_block(day: Day) -> list[str]:
    """What the watch recorded, as recorded: no totals across sessions, no rating."""
    lines = []
    for s in day.sleep:
        start, end = f"{s.local_start:%H:%M}", f"{s.local_end:%H:%M}"
        if s.has_stages and s.asleep_minutes is not None:
            asleep = fmt_minutes(s.asleep_minutes)
            lines.append(ru.WATCH_SLEEP.format(start=start, end=end, asleep=asleep))
        else:
            lines.append(ru.WATCH_SLEEP_NO_STAGES.format(start=start, end=end))
    if day.steps is not None:
        lines.append(ru.WATCH_STEPS.format(steps=_thousands(day.steps)))
    if day.active_kcal is not None:
        lines.append(ru.WATCH_ACTIVE_KCAL.format(kcal=_thousands(day.active_kcal)))
    for w in day.workouts:
        minutes = round((w.local_end - w.local_start).total_seconds() / 60)
        line = ru.WATCH_WORKOUT.format(
            start=f"{w.local_start:%H:%M}",
            end=f"{w.local_end:%H:%M}",
            duration=fmt_minutes(minutes),
        )
        lines.append(f"{line} — {w.title}" if w.title else line)
    return ["", ru.WATCH_TITLE, *(f"- {line}" for line in lines)] if lines else []


def render_day(day: Day, cycle_days: bool = True, nutrition: bool = True) -> str:
    header = f"### {fmt_date(day.date)}"
    if cycle_days and day.cycle_day is not None:
        header += ru.CYCLE_DAY_SUFFIX.format(day=day.cycle_day)
        if day.period:
            header += ru.CYCLE_PERIOD_SUFFIX
    out = [header]
    if not day.has_records:
        out.append("_нет записей_")
        out += _watch_block(day)
        out += _food_block(day, nutrition)
        return "\n".join(out)
    out += _watch_block(day)  # the night comes before the morning's answers
    out += _food_block(day, nutrition)
    titles = {
        CheckinType.MORNING: "Утро",
        CheckinType.EVENING: "Вечер",
        CheckinType.AD_HOC: "Отметка",
    }
    for c in day.checkins:
        title = titles[CheckinType(c.checkin_type)]
        if c.checkin_type == CheckinType.AD_HOC:
            title += f" в {c.local_ts:%H:%M}"
        lines = _checkin_lines(c, day)
        if c.status == CheckinStatus.IN_PROGRESS:
            title += " (не закончен)"
        out += ["", f"**{title}**"]  # blank line: keeps Markdown lists apart
        if lines:
            # Lines already formatted as nested items ("  - …") keep their indent.
            out.extend(line if line.startswith("  - ") else f"- {line}" for line in lines)
        else:
            out.append("- ответов нет")
    if day.notes:
        out += ["", "**Записи**"]
        out.extend(f"- {m.local_ts:%H:%M} «{m.text}»" for m in day.notes)
    return "\n".join(out)


def render_days(digest: Digest, cycle_days: bool = True, nutrition: bool = True) -> str:
    return "\n\n".join(render_day(d, cycle_days, nutrition) for d in digest.days)


def reserve_count_line(digest: Digest) -> str | None:
    """How many mornings were at or below the reserve — a count, never an average."""
    mornings = [
        c
        for d in digest.days
        for c in d.of_type(CheckinType.MORNING)
        if c.battery_pct is not None and c.battery_reserve_pct is not None
    ]
    if not mornings:
        return None
    count = sum(1 for c in mornings if in_reserve(c.battery_pct, c.battery_reserve_pct))
    return ru.BATTERY_RESERVE_COUNT.format(count=count, total=len(mornings))


def battery_section(digest: Digest) -> str | None:
    """The day's charges side by side, as recorded (the exercise, step 3)."""
    names = {CheckinType.MORNING: "утро", CheckinType.EVENING: "вечер"}
    rows = []
    for day in digest.days:
        marks = [
            f"{names.get(CheckinType(c.checkin_type), f'в {c.local_ts:%H:%M}')} {_charge(c)}"
            for c in day.checkins
            if c.battery_pct is not None
        ]
        if marks:
            rows.append(f"- {fmt_date(day.date)}: " + " · ".join(marks))
    if not rows:
        return None
    count = reserve_count_line(digest)
    return "\n\n".join([ru.BATTERY_SECTION_TITLE, "\n".join(rows), *([count] if count else [])])


def day_review_line(digest: Digest) -> str | None:
    """Evenings whose check-in was finished at least an hour before sleep —
    the goal agreed with the psychologist. A count, not a score."""
    evenings = [
        c
        for d in digest.days
        # An evening closed without answers still closed the day at that time.
        for c in [*d.of_type(CheckinType.EVENING), *d.blank]
        if c.checkin_type == CheckinType.EVENING
        and c.bedtime is not None
        and c.completed_at_utc is not None
        and c.status == CheckinStatus.COMPLETED
    ]
    if not evenings:
        return None
    count = sum(
        1
        for c in evenings
        if c.bedtime is not None
        and c.completed_at_utc is not None
        and winddown.on_time(c.completed_at_utc.astimezone(ZoneInfo(c.tz_name)).time(), c.bedtime)
    )
    return ru.DAY_REVIEW_ON_TIME.format(count=count, total=len(evenings))


async def thoughts_line(session: AsyncSession, user: User, start: date, end: date) -> str | None:
    rows = (
        await session.scalars(select(ParkedThought).where(ParkedThought.user_id == user.id))
    ).all()

    def resolved_in_period(t: ParkedThought) -> bool:
        if t.resolved_at_utc is None:
            return False
        day = t.resolved_at_utc.astimezone(ZoneInfo(t.tz_name)).date()
        return start <= day <= end

    parked = sum(1 for t in rows if start <= t.local_date <= end)
    resolved = [t for t in rows if resolved_in_period(t)]
    if not parked and not resolved:
        return None

    def count(status: ThoughtStatus) -> int:
        return sum(1 for t in resolved if t.status == status)

    return ru.THOUGHTS_SUMMARY.format(
        parked=parked,
        done=count(ThoughtStatus.DONE),
        session=count(ThoughtStatus.TO_SESSION),
        dropped=count(ThoughtStatus.DROPPED),
        open=sum(1 for t in rows if t.status == ThoughtStatus.OPEN),
    )


async def wind_down_section(session: AsyncSession, user: User, digest: Digest) -> str | None:
    lines = [
        line
        for line in (
            day_review_line(digest),
            await thoughts_line(session, user, digest.start, digest.end),
        )
        if line
    ]
    if not lines:
        return None
    return "\n\n".join([ru.WIND_DOWN_SECTION_TITLE, *lines])


def pattern_sections(digest: Digest) -> list[str]:
    """Evening → next morning, episodes and hypotheses (see reports.patterns)."""
    # Imported here: patterns builds on the Day/Digest types defined in this module.
    from recovery.reports import patterns

    sections = (
        patterns.evening_to_morning_section(digest),
        patterns.episodes_section(digest),
        patterns.hypotheses_section(digest),
    )
    return [s for s in sections if s]


def coverage_line(digest: Digest) -> str:
    return (
        f"Записи есть за {digest.days_with_records} из {digest.total_days} дн. "
        f"Утренних опросов: {digest.count(CheckinType.MORNING)}, "
        f"вечерних: {digest.count(CheckinType.EVENING)}, "
        f"отметок вне расписания: {digest.count(CheckinType.AD_HOC)}."
    )


def watch_line(digest: Digest) -> str | None:
    """How much of the period the watch covers — or nothing, if it isn't connected."""
    nights = sum(1 for d in digest.days if any(s.has_stages for s in d.sleep))
    days = sum(1 for d in digest.days if d.steps is not None)
    if not nights and not days:
        return None
    return ru.WATCH_COVERAGE.format(nights=nights, days=days, total=digest.total_days)


def food_line(digest: Digest) -> str | None:
    """How much of the period the food diary covers — nothing if it isn't connected."""
    days = sum(1 for d in digest.days if d.food is not None and d.food.kcal_total is not None)
    if not days:
        return None
    return ru.FOOD_COVERAGE.format(days=days, total=digest.total_days)


def workout_line(digest: Digest) -> str | None:
    """Days with a recorded training; nothing when none was recorded (which is
    not the same as "there was none")."""
    days = sum(1 for d in digest.days if d.workout)
    if not days:
        return None
    return ru.WORKOUT_COVERAGE.format(days=days, total=digest.total_days)


def fmt_cycle_period(period: cycle.Period) -> str:
    """'24–28 ноября 2026'; an unmarked end is said to be unmarked."""
    if period.end is not None:
        return fmt_period(period.start, period.end)
    return ru.CYCLE_PERIOD_OPEN.format(
        start=fmt_date(period.start, with_weekday=False), days=period.days
    )


def cycle_line(digest: Digest) -> str | None:
    if not digest.cycle_periods:
        return None
    periods = "; ".join(fmt_cycle_period(p) for p in digest.cycle_periods)
    return ru.CYCLE_COVERAGE.format(periods=periods)


def period_note(digest: Digest) -> str | None:
    """For the session brief: only that a period fell within these days — no
    dates and no day numbers (the owner's choice for what she takes to a session)."""
    return ru.CYCLE_SESSION_NOTE if any(day.period for day in digest.days) else None


# --- documents ---------------------------------------------------------------------
async def week_markdown(session: AsyncSession, user: User) -> tuple[str, str]:
    end = local_today(user.timezone)
    start = end - timedelta(days=6)
    digest = await collect(session, user, start, end)
    battery = battery_section(digest)
    wind_down = await wind_down_section(session, user, digest)
    text = "\n\n".join(
        [
            f"# Неделя: {fmt_period(start, end)}",
            coverage_line(digest),
            *([watch] if (watch := watch_line(digest)) else []),
            *([food] if (food := food_line(digest)) else []),
            *([trained] if (trained := workout_line(digest)) else []),
            *([marks] if (marks := cycle_line(digest)) else []),
            "_Только записанные факты, без выводов. Ресурсы показаны по отдельности._",
            *([battery] if battery else []),
            *([wind_down] if wind_down else []),
            *pattern_sections(digest),
            "## По дням",
            render_days(digest),
        ]
    )
    return f"week-{end.isoformat()}.md", text + "\n"


async def last_session(session: AsyncSession, user: User) -> TherapySession | None:
    return await session.scalar(
        select(TherapySession)
        .where(TherapySession.user_id == user.id)
        .order_by(TherapySession.session_date.desc(), TherapySession.created_at_utc.desc())
        .limit(1)
    )


async def open_discussion_items(session: AsyncSession, user: User) -> list[DiscussionItem]:
    return list(
        (
            await session.scalars(
                select(DiscussionItem)
                .where(
                    DiscussionItem.user_id == user.id,
                    DiscussionItem.status == DiscussionStatus.OPEN,
                )
                .order_by(DiscussionItem.created_at_utc)
            )
        ).all()
    )


@dataclass
class SessionBrief:
    start: date
    end: date
    digest: Digest
    items: list[DiscussionItem]
    previous_note: str | None
    filename: str
    markdown: str


async def session_brief(session: AsyncSession, user: User) -> SessionBrief:
    """Period: since the previous session (inclusive), or the last 7 days."""
    end = local_today(user.timezone)
    previous = await last_session(session, user)
    start = previous.session_date if previous else end - timedelta(days=6)
    start = min(start, end)
    digest = await collect(session, user, start, end)
    items = await open_discussion_items(session, user)
    note = previous.post_session_note if previous else None

    parts = [
        f"# Сводка к сессии: {fmt_period(start, end)}",
        "_Фактическая сводка записей: без выводов, интерпретаций и диагнозов._",
        "## Данные за период",
        coverage_line(digest),
        *([watch] if (watch := watch_line(digest)) else []),
        *([trained] if (trained := workout_line(digest)) else []),
        *([period] if (period := period_note(digest)) else []),
        "## Что хочу обсудить",
    ]
    if items:
        parts.append("\n".join(f"- {i.text} _(от {fmt_date(i.local_date, False)})_" for i in items))
    else:
        parts.append("_пунктов нет_")
    if note:
        parts += ["## С прошлой сессии", f"«{note}»"]
    battery = battery_section(digest)
    if battery:
        parts.append(battery)
    wind_down = await wind_down_section(session, user, digest)
    if wind_down:
        parts.append(wind_down)
    parts += pattern_sections(digest)
    # The brief is read by someone else: the training is in it, the food is not.
    parts += ["## По дням", render_days(digest, cycle_days=False, nutrition=False)]
    return SessionBrief(
        start=start,
        end=end,
        digest=digest,
        items=items,
        previous_note=note,
        filename=f"session-brief-{end.isoformat()}.md",
        markdown="\n\n".join(parts) + "\n",
    )
