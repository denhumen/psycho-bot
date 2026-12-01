"""«Перше повідомлення» — розгорнута інструкція групи одразу після прийнятого коду, ланцюжком кроків:
під кожним кроком кнопка, що відкриває наступний; під останнім — «Все зрозуміло».
Це інструкція письма, тож вона єдина (разом із щоденним завданням) відрізняється між групами."""

from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards
from app.bot.sender import AfterSent, SendResult
from app.clock import clock
from app.context import AppContext
from app.db.models import Kind, Participant, StudySession
from app.domain.allocation import group_of
from app.domain.events import BOT, log_event
from app.domain.sessions import JoinCase, first_session, join_case


def when_phrase(ctx: AppContext, scheduled_for: datetime) -> str:
    """«сьогодні о 19:00» / «завтра о 19:00» / «05.03 о 19:00» — коли прийде завдання."""
    local = scheduled_for.astimezone(ctx.settings.tz)
    today = clock.now().astimezone(ctx.settings.tz).date()
    at = local.strftime("%H:%M")
    if local.date() == today:
        return ctx.content.t("intro_when_today", time=at)
    if local.date() == today + timedelta(days=1):
        return ctx.content.t("intro_when_tomorrow", time=at)
    return f"{local:%d.%m} о {at}"


def is_evening_start(ctx: AppContext, participant: Participant, first: StudySession) -> bool:
    """Код прийнято ввечері, а завдання дня 1 ще не надіслано і день не скінчився:
    тоді завдання приходить одразу після вступу."""
    return (
        participant.randomized_at is not None
        and join_case(ctx.settings, participant.randomized_at) == JoinCase.EVENING
        and first.sent_at is None
        and first.deadline > clock.now()
    )


def intro_values(ctx: AppContext, participant: Participant, first: StudySession) -> dict[str, str]:
    """{when} і {time} для кроків вступу."""
    if is_evening_start(ctx, participant, first):
        when = ctx.content.t("intro_when_now")
    else:
        when = when_phrase(ctx, first.scheduled_for)
    return {"when": when, "time": ctx.settings.daily_time}


async def send_intro_step(
    ctx: AppContext, participant_id: int, chat_id: int, group: str, step: int, after: AfterSent | None = None
) -> SendResult:
    async with ctx.read() as session:
        participant = await session.get(Participant, participant_id)
        first = await first_session(session, participant_id)
    assert participant is not None and first is not None, "вступ — лише після старту"
    instructions = ctx.content.instructions
    return await ctx.sender.send(
        chat_id,
        instructions.intro_text(group, step, **intro_values(ctx, participant, first)),
        participant_id=participant_id,
        kind=Kind.INSTRUCTION,
        text_key=f"intro_{step}",
        reply_markup=keyboards.intro(instructions.intro(group)[step - 1].button, step),
        html_markup=True,
        after=after,
    )


async def send_intro(ctx: AppContext, participant_id: int, chat_id: int) -> SendResult:
    """Перший крок вступу. Наступні кроки надсилає кнопка (handlers/intro.py)."""
    async with ctx.read() as session:
        group = await group_of(session, participant_id)
    assert group is not None, "перше повідомлення — лише після рандомізації"

    async def mark_sent(session: AsyncSession) -> None:
        await session.execute(
            update(Participant)
            .where(Participant.id == participant_id, Participant.intro_sent_at.is_(None))
            .values(intro_sent_at=clock.now(), intro_step=1)
        )
        log_event(session, "intro_sent", participant_id=participant_id)

    return await send_intro_step(ctx, participant_id, chat_id, group, 1, after=mark_sent)

