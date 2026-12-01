"""«Перше повідомлення» — розгорнута інструкція групи одразу після прийнятого коду, ланцюжком кроків:
під кожним кроком кнопка, що відкриває наступний; під останнім — «Все зрозуміло».
Це інструкція письма, тож вона єдина (разом із щоденним повідомленням) відрізняється між групами."""

from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards
from app.bot.sender import AfterSent, SendResult
from app.clock import clock
from app.context import AppContext
from app.db.models import Kind, Participant
from app.domain.allocation import group_of
from app.domain.events import BOT, log_event
from app.domain.sessions import first_session


def first_reminder_values(ctx: AppContext, scheduled_for: datetime) -> dict[str, str]:
    """{when} і {time} першого щоденного нагадування: «сьогодні»/«завтра» (або дата) і HH:MM."""
    local = scheduled_for.astimezone(ctx.settings.tz)
    today = clock.now().astimezone(ctx.settings.tz).date()
    if local.date() == today:
        when = ctx.content.t("intro_when_today")
    elif local.date() == today + timedelta(days=1):
        when = ctx.content.t("intro_when_tomorrow")
    else:
        when = local.strftime("%d.%m")
    return {"when": when, "time": local.strftime("%H:%M")}


async def send_intro_step(
    ctx: AppContext, participant_id: int, chat_id: int, group: str, step: int, after: AfterSent | None = None
) -> SendResult:
    async with ctx.read() as session:
        first = await first_session(session, participant_id)
    assert first is not None, "вступ — лише після старту"
    instructions = ctx.content.instructions
    return await ctx.sender.send(
        chat_id,
        instructions.intro_text(group, step, **first_reminder_values(ctx, first.scheduled_for)),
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

