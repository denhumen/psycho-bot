"""«Перше повідомлення» — розгорнута інструкція групи одразу після «Готовий почати».
Це інструкція письма, тож вона єдина (разом із щоденним повідомленням) відрізняється між групами."""

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.sender import SendResult
from app.clock import clock
from app.context import AppContext
from app.db.models import Kind, Participant
from app.domain.allocation import group_of
from app.domain.events import log_event


async def send_intro(ctx: AppContext, participant_id: int, chat_id: int) -> SendResult:
    async with ctx.read() as session:
        group = await group_of(session, participant_id)
    assert group is not None, "перше повідомлення — лише після рандомізації"

    async def mark_sent(session: AsyncSession) -> None:
        await session.execute(
            update(Participant)
            .where(Participant.id == participant_id, Participant.intro_sent_at.is_(None))
            .values(intro_sent_at=clock.now())
        )
        log_event(session, "intro_sent", participant_id=participant_id)

    return await ctx.sender.send(
        chat_id,
        ctx.content.instructions.intro(group),
        participant_id=participant_id,
        kind=Kind.INSTRUCTION,
        text_key="intro",
        after=mark_sent,
    )
