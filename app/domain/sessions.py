"""Розклад 7 щоденних сесій і старт учасника."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import clock
from app.config import Settings, parse_hhmm
from app.context import AppContext
from app.db.models import Participant, Status, StudySession
from app.domain.allocation import assign_slot
from app.domain.events import BOT, log_event, set_status

DAYS = 7
# Код прийнято ввечері (після DAILY_TIME): завдання дня 1 приходить одразу після вступу,
# а якщо учасник вступ не дочитав — не пізніше ніж через стільки після старту.
EVENING_FALLBACK = timedelta(minutes=30)


def kyiv_today(settings: Settings) -> date:
    return clock.now().astimezone(settings.tz).date()


class JoinCase(StrEnum):
    TODAY = "today"  # до DAILY_TIME: перший день сьогодні о DAILY_TIME
    EVENING = "evening"  # DAILY_TIME..LATE_JOIN_CUTOFF: сьогодні, одразу після вступу
    TOMORROW = "tomorrow"  # з LATE_JOIN_CUTOFF: перший день завтра о DAILY_TIME


def join_case(settings: Settings, moment: datetime) -> JoinCase:
    at = moment.astimezone(settings.tz).time()
    if at >= parse_hhmm(settings.late_join_cutoff):
        return JoinCase.TOMORROW
    if at < parse_hhmm(settings.daily_time):
        return JoinCase.TODAY
    return JoinCase.EVENING


def session_times(start_date: date, daily_time: str, tz: ZoneInfo) -> list[tuple[datetime, datetime]]:
    """(scheduled_for, deadline) у UTC для днів 1..7. День відкритий до 00:00 наступної
    календарної доби за tz; перехід на літній/зимовий час враховано."""
    at = parse_hhmm(daily_time)
    times = []
    for day in range(1, DAYS + 1):
        local_date = start_date + timedelta(days=day - 1)
        scheduled = datetime.combine(local_date, at, tzinfo=tz).astimezone(UTC)
        deadline = datetime.combine(local_date + timedelta(days=1), time(0, 0), tzinfo=tz).astimezone(UTC)
        times.append((scheduled, deadline))
    return times


def dev_session_times(base: datetime, offset_days: int, day_minutes: int) -> list[tuple[datetime, datetime]]:
    """DEV_DAY_MINUTES: «день» триває day_minutes хвилин, відлік від моменту старту."""
    day = timedelta(minutes=day_minutes)
    scheduled = [base + (offset_days + d) * day for d in range(DAYS)]
    deadlines = scheduled[1:] + [scheduled[-1] + day]
    return list(zip(scheduled, deadlines, strict=True))


@dataclass
class StartResult:
    first_instruction_at: datetime
    started_now: bool


async def first_session(session: AsyncSession, participant_id: int) -> StudySession | None:
    return (
        await session.execute(
            select(StudySession).where(StudySession.participant_id == participant_id, StudySession.day == 1)
        )
    ).scalar_one_or_none()


async def start_participant(ctx: AppContext, participant_id: int) -> StartResult | None:
    """Прийнятий код: згода (дана у формі) + слот + статус active + start_date + 7 сесій —
    однією транзакцією, тож учасник не може застрягти між реєстрацією і стартом.
    Повторний виклик повертає той самий результат (started_now=False).
    None — учасник не в стані, з якого можна стартувати."""
    settings = ctx.settings
    async with ctx.allocation_lock:
        async with ctx.db() as session, session.begin():
            participant = await session.get(Participant, participant_id)
            if participant is None:
                return None
            if participant.status not in (Status.REGISTERED, Status.CONSENTED):
                first = await first_session(session, participant_id)
                if first is None:
                    return None
                return StartResult(first.scheduled_for, started_now=False)

            set_status(session, participant, Status.CONSENTED, actor=BOT)
            await assign_slot(session, participant.id, settings)
            now = clock.now()
            case = join_case(settings, now)
            offset = 1 if case == JoinCase.TOMORROW else 0
            participant.randomized_at = now
            participant.reminder_time = settings.daily_time
            participant.start_date = kyiv_today(settings) + timedelta(days=offset)
            set_status(session, participant, Status.ACTIVE, actor=BOT)
            if settings.dev_day_minutes:
                times = dev_session_times(now, offset, settings.dev_day_minutes)
            else:
                times = session_times(participant.start_date, settings.daily_time, settings.tz)
            if case == JoinCase.EVENING:
                # Завдання дня 1 надсилає кнопка «Все зрозуміло»; це — запасний час.
                deadline = times[0][1]
                times[0] = (min(now + EVENING_FALLBACK, now + (deadline - now) / 2), deadline)
            for day, (scheduled_for, deadline) in enumerate(times, start=1):
                session.add(
                    StudySession(
                        participant_id=participant.id, day=day, scheduled_for=scheduled_for, deadline=deadline
                    )
                )
            log_event(session, "randomized", actor=BOT, participant_id=participant.id)
            return StartResult(times[0][0], started_now=True)
